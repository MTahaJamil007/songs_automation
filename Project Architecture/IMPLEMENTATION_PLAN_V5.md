# SynthGrid v5 — Autonomy, Reliability & Visual Quality Plan

Builds on v4 (keep all of it: per-project folders, quarantine, Gemini retry/backoff, manual-thumbnail override, secrets hygiene). Nothing below replaces that — it closes the gaps v4 didn't cover yet, plus a visual-quality pass. Work the phases in order; each is independently testable.

---

## Phase 0 — Stage-level auto-recovery ("smart wait," not blind retry)

**Problem:** `_worker_loop()` in `engine/video_watcher.py` sends *any* exception straight to `fail_project()` → `status="failed"`, once, no retry. That's why a transient `mkl_malloc` crash kills the project instead of being waited out — even though manually waiting and re-triggering fixed it.

**Build:**
- Add `retry_count` (reuse existing column) + a new `next_retry_at` (TEXT/ISO timestamp, nullable) on `projects`.
- In `_worker_loop`, classify the exception before deciding what to do:
  - **Transient** (retry automatically): `mkl_malloc`/`MemoryError`, subprocess timeouts, `ConnectionError`/network exceptions, ffmpeg I/O errors. Match by exception type and a short substring allowlist (`"mkl_malloc"`, `"timed out"`, `"Connection"`).
  - **Permanent** (do not retry, go straight to `needs_review`): missing file, corrupt/zero-length audio, `FileNotFoundError`, JSON parse errors on cached data.
- On a transient failure: increment `retry_count`, compute backoff `min(30 * 2**retry_count, 600)` seconds (30s, 60s, 120s, 240s, capped at 10 min), set `next_retry_at`, set status to a new state `retrying` with `error_log` = `"Attempt {n}/4 failed ({short_reason}); retrying automatically in {wait}s. Your audio file is safe — no action needed."` — that exact reassurance line matters, write it verbatim.
- A lightweight scheduler thread (one more daemon thread, same pattern as the existing stage workers) wakes every ~10s, finds `retrying` projects whose `next_retry_at` has passed, and re-enqueues them on the stage they failed at.
- After 4 failed attempts: status → `needs_review`, `error_log` states clearly that automatic retries are exhausted and what failed, audio file path stays populated. Add `POST /api/projects/{id}/retry-now` (re-enqueue immediately, resets `retry_count` to 0) so the dashboard's "Retry" button (see Phase 1) has something to call instead of the heavier `/reset`.
- **Invariant to test explicitly:** once `audio_file_path` is set by the ingest stage, no failure path anywhere downstream may clear it or change status back to `audio_pending`. Write a one-line regression test asserting this.

*Validation:* force a transient exception (temporarily raise one in `_handle_transcribe`) and confirm the project shows `retrying` with the reassurance message, then automatically resumes and completes without you touching anything.

---

## Phase 1 — Kill the manual refresh

**Problem:** the only always-on interval in `index.html` is a 5-second backend-health check that does *not* refresh data unless the backend was previously offline. Per-project polling only runs for the one currently-open in-progress project.

**Build:**
- Replace that interval with one unconditional loop, `setInterval(..., 3500)`, that always: re-fetches `/api/projects` (sidebar) and, if a project is open, re-fetches `/api/projects/{id}` (detail panel). Delete the separate conditional `pollInterval`/"only if status is in-progress" logic — one loop, always running, is simpler and is exactly what was asked for.
- Remove the standalone `btn-refresh-unmatched` button — quarantine list refreshes for free as part of the same loop.
- Add a small "Updated Ns ago" label next to the sidebar header so it's visibly alive instead of just trusted to be.

*Validation:* open the dashboard, drop a file, and watch status change without clicking anything or reloading the page.

---

## Phase 2 — Model fallback chain, switching on RPD only

**Problem:** confirmed in your log — `gemini-2.5-flash-image` returns `limit: 0` with `quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier`. No fallback model exists today.

**Build:**
- `.env`-driven ordered lists, not hardcoded — model names and free limits move fast, so the code reads the chain, it doesn't decide it:
  ```
  GEMINI_TEXT_MODEL_CHAIN=gemini-2.5-flash,gemini-3.5-flash,gemini-3.1-flash-lite,gemma-4-26b
  GEMINI_IMAGE_MODEL_CHAIN=gemini-2.5-flash-image,imagen-4-fast-generate,imagen-4-generate,imagen-4-ultra-generate
  ```
- In `run_gemini_with_retry`, parse the 429 error body's `details[].violations[].quotaId` (it's already structured JSON, visible in your own log). Only advance to the **next model in the chain** when the violation's `quotaId` contains `PerDay` (or the message shows `limit: 0`, meaning that tier has zero access at all). An `RPM`/`PerMinute`-only violation keeps retrying the **same** model with the existing backoff — exactly your instruction: RPD advances the chain, RPM does not.
- Record which model actually served each request in the project's manifest (`background_manifest`/equivalent already has a `source` field — add `model_used`) so you can audit usage later.
- **Flag for you to verify, not assume:** Imagen access through the Gemini API sometimes requires billing enabled even when a model is nominally "free-tier listed" — confirm at ai.google.dev/gemini-api/docs/pricing before relying on the Imagen rungs of the chain, since this table changes without much notice.

*Validation:* with the image model artificially forced to fail (e.g. point `GEMINI_IMAGE_MODEL_CHAIN` at a model you know is exhausted first), confirm it falls through to the next model in the chain within one project's render, and the manifest records which one won.

---

## Phase 3 — Language selection, handled simply

**Problem:** `transcribe_audio()` always passes `language=None` (auto-detect) — log shows `Detected language 'en' with probability 0.90`, i.e. guessing every time, with the real risk being Urdu/Hindi confusion specifically (acoustically close, auto-detect's actual weak spot here — not multi-language *tolerance*, which Whisper handles fine within one pinned pass).

**Build:**
- Add a `language` column to `projects` (nullable, default `null` = auto).
- Add a `<select id="language">` to the idea-creation form: `Auto-detect, English, Urdu, Hindi, Punjabi, Spanish, Other...`, mapped to ISO codes (`en`, `ur`, `hi`, `pa`, `es`).
- Pass it straight through to `model.transcribe(..., language=project["language"])` when set — this alone removes the Urdu/Hindi ambiguity, since you're no longer asking the model to guess between two acoustically-similar languages.
- Also pass the chosen language into the Agent 1/2 prompts ("write these lyrics in {language}") so generation and transcription agree from the start, not just after the fact.
- You do not need a more complex multi-language segmenting system — pinning the dominant language on an otherwise-mixed song (e.g. mostly Urdu, a few English lines) works fine with faster-whisper as-is. Don't over-build this.

*Validation:* generate one Urdu-pinned and one auto-detect project from similar source material; confirm the pinned one's transcript has zero language-guessing log lines and no Hindi/Urdu script confusion.

---

## Phase 4 — Subtitle placement & typography

**Problem:** current ASS style is one font/color for every video, bottom-anchored (`MarginV=140`) directly over the waveform band (`y=820`) — captions and visualizer compete for the same screen real estate.

**Build:**
- Give each zone its own band: visualizer confined to `y=960–1080` (thin strip at the very bottom), captions centered around `y=740–900` — no more overlap.
- Define 3 named style presets (font, primary/secondary color pair, outline weight) instead of one hardcoded `Style:` line — e.g. `aurora` (current cyan/white), `ember` (warm amber/white, bolder outline, for harder genres), `mono` (clean white/grey, minimal outline, for softer/acoustic genres). Pick by genre keyword match, falling back to a rotation by `project_id % 3` so back-to-back same-genre songs still look different.
- Optional "paragraph mode": render the current line plus the next upcoming line (dimmed, smaller) simultaneously, keeping the existing accurate per-word `\k` karaoke highlight on the active line only. This is the look from your reference screenshot, without its plain typography.

*Validation:* render the same song through all 3 presets and confirm no visual collision between captions and the visualizer band in any of them.

---

## Phase 5 — Background variation (cheap wins before the bigger visual rebuild)

**Problem:** one static thumbnail, one zoompan motion, one waveform style (`showwaves`/`cline`), every single video — confirmed directly in `render_video()`'s filter graph.

**Build (all within the existing single-image render, no new asset pipeline yet):**
- 2–3 selectable **visualizer styles** in the filter graph: keep `showwaves` (line) as one, add a circular/radial look (`avectorscope`, or a `geq`-based radial mask) as a second, add a minimal "vignette only, no bars" as a third. Select per project the same way as the caption preset (genre match → rotation fallback), and store the chosen style in the manifest so re-renders stay consistent.
- Extend the existing `zoompan` Ken Burns motion with a slow sine-wave horizontal/vertical drift (a few extra terms in the existing `x=`/`y=` expressions) — gives a "floating," beat-adjacent feel without true beat-detection, which is a much bigger feature and should stay a stretch goal, not a Phase 5 commitment.

*Validation:* render 3 projects back to back and confirm they visibly use different visualizer shapes and caption presets, not the same look three times.

---

## Phase 6 — Real multi-segment backgrounds (the bigger visual fix)

This is the Pexels/Pixabay stock-footage assembly that's been deferred twice now (noted in your own `docs/NOTES.md` from the v3 round). Phase 5 buys variety cheaply; this is what actually fixes "it's just one photo for three minutes." Both API keys are already sitting configured and unused in `.env`.

- One Gemini text call derives 3–6 mood/imagery keywords from genre + topic.
- Fetch 1–2 clips/photos per keyword from Pexels + Pixabay (free, no GPU).
- Cut points aligned to the pause gaps your transcript already detects for subtitle line breaks (`group_transcript_words`) — reuse that, don't recompute it.
- Crossfade (`xfade`) between segments, each with its own slow zoompan.
- Store chosen sources under `workspace/projects/<id>/background/`, recorded in the manifest.

*Validation:* one rendered video visibly changes background more than once across its runtime.

---

## Phase 7 — Thumbnail & title prompts that are actually trying to be clicked on

**Build:**
- Thumbnail prompt rewrite — request a real YouTube-thumbnail composition explicitly: single strong focal subject, high contrast lighting, rule-of-thirds framing, emotion-forward expression or imagery, **no baked-in text or logos** (AI-rendered text is usually garbled; let the platform's own title/thumbnail text overlay handle words if you want any).
- Title prompt rewrite — forbid generic output (`"Song"`, `"Track"`, the genre name, `"Untitled"`), require the title come from a concrete image or emotional beat actually present in the lyrics, 3–6 words, and include 2–3 good/bad few-shot examples directly in the system prompt — concrete examples move title quality more than abstract instructions do. Keep this in the same Gemini call as refine (already true per your v4 build) — no extra API call needed.

*Validation:* generate 5 titles from the new prompt and confirm none of them are genre-named or generic — each should reference something specific from that song's actual lyrics.

---

## Build order

| Phase | Fixes |
|---|---|
| 0 | "asked for the file again," blind-retry waste |
| 1 | manual refresh / felt non-autonomous |
| 2 | thumbnail quota wall |
| 3 | language guessing / Urdu-Hindi risk |
| 4 | caption placement, plain typography |
| 5 | identical-looking videos |
| 6 | single-static-image videos |
| 7 | generic titles, weak thumbnails |

Phases 0–3 are the reliability/autonomy half of this request — do those first, they're what's actually breaking right now. Phases 4–7 are the visual-quality exploration — do them once 0–3 are confirmed stable, since there's no point polishing visuals on top of a pipeline that's still occasionally dying mid-run.
