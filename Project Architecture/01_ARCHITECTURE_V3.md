# SynthGrid v3 — Diagnostic Report & Phased Hardening Architecture

**Status:** This supersedes `01_ARCHITECTURE.md` for everything it changes, and confirms/keeps everything it doesn't mention. This is not a rewrite — the v2 rebuild got the hard architectural decisions right. What follows is a small number of specific, evidence-backed bugs plus a workflow redesign, organized into phases so an AI coding agent can execute them one at a time without losing context.

**How this document was produced:** every claim below was checked against the actual shipped code (`backend/main.py`, `engine/video_watcher.py`), the actual `watcher.log`, and the actual `synthgrid.db` rows — not assumptions. File/line references are given so the agent can jump straight to the fix.

---

## 0. What's actually wrong (read this section first)

### Verdict on the foundation: keep it

The rebuild did several hard things correctly and they should **not** be touched:

- `ProjectPipelineOrchestrator` (engine/video_watcher.py, class at line ~597) — four independent stage queues (INGEST, TRANSCRIBE, RENDER, QUALITY), each its own daemon thread, with per-stage-per-project claim/release de-duplication. This already means **project B can be drafting while project A is mid-render** — the "make it run independently in the background" ask is structurally already solved here.
- `RecoveryManager` — resumes interrupted work correctly on restart by inspecting durable DB state, never re-does finished work.
- `self_review()` quality gate — ffprobe stream check, volume check, three-point blank-frame check. This is exactly right and is why project 6 correctly landed on `completed` with a real passing report while projects 3–5 correctly did not.
- Fail-loud startup checks for `ffmpeg`/`ffprobe`/`watchdog` — confirmed in the log (`CRITICAL — ffmpeg not found...`, `CRITICAL — watchdog is not installed...`). Exactly the behavior specified.

None of the seven complaints are caused by this foundation being wrong. They're caused by the five specific bugs below, plus one workflow gap.

### The five concrete bugs

| # | Bug | Evidence | Root cause | Maps to your complaint |
|---|---|---|---|---|
| 1 | **Thumbnail/background generation never once succeeds** | Every project's `background_manifest` in `synthgrid.db` (projects 3, 4, 5, 6 — every real run) contains the identical message: `"Gemini thumbnail generation failed (cannot import name 'genai' from 'google' (unknown location)); used local gradient fallback."` | `engine/requirements-engine.txt` does **not** list `google-genai`. It's only in `backend/requirements-backend.txt`. The engine runs in its own separate Python 3.11 venv (`engine/venv311`) by design — that venv has never had `google-genai` installed, so the import fails every single time and silently falls back to the flat-gradient-plus-title placeholder you're seeing in the screenshot. | #1 (looks bad / "stupid title" / green-lines-on-gradient look), #4 (image does not create) |
| 2 | **VAD is eating almost the entire song before transcription runs** | `watcher.log`: `VAD filter removed 02:17.428 of audio` out of a 2:59 song; `VAD filter removed 01:57.402` out of 3:02; `VAD filter removed 03:01.026` out of 3:03 (i.e. ~99% removed, ~2 seconds left). | `transcribe_audio()` (engine/video_watcher.py line ~373) hardcodes `vad_filter=True`. Silero VAD is tuned for clean speech; it misreads a dense, distorted Heavy-Metal/Rock mix as "non-speech" and trims almost all of it away before Whisper ever sees it. What little survives produces almost no word timestamps. | #2 (no lyrics flowing in the video — this is the big one) |
| 3 | **One of those over-trimmed runs crashed outright** | `transcribe stage failed: mkl_malloc: failed to allocate memory` immediately after `VAD filter removed 03:01.026 of audio` for the same file. | Feeding the CPU inference backend a near-zero-length audio buffer (the ~2 seconds VAD left behind) is a degenerate input that ctranslate2's CPU (MKL) path doesn't handle cleanly. This is a direct downstream symptom of bug #2, not a separate root cause — but it needs its own guard regardless. | Contributes to #5 (wasted processing time, unpredictable failures) |
| 4 | **No retry/backoff on any Gemini call** | `backend/main.py` — `_generate_text()` (line ~124) makes one direct call and raises immediately on any exception; same pattern in `generate_thumbnail()`. Confirmed in `synthgrid.db`: project 1's `error_log` is a single unretried `404 models/gemini-1.5-flash is not found...`. | Transient errors (rate limits, brief network blips, momentary 500s) are treated identically to permanent errors (bad model name) — both fail the whole call on the first try, forcing you to notice and click again. | #3 (API call fails multiple times, feels like wasted time) |
| 5 | **Draft and Refine are two separate, fully manual, blocking steps** | `index.html` — `handleDraft()` and `handleRefine()` are independent button handlers, each awaiting its own `fetch()` before anything else happens; `backend/main.py` exposes them as two separate endpoints with no chaining. | This is exactly what it looks like: it was never built to chain. | #5, #6 (not autonomous enough, you have to click and wait twice) |

One more thing worth naming so it's not mistaken for a new bug: in an earlier session on the 24th, the FFmpeg render picked `h264_nvenc` on a machine with no working NVIDIA driver (`Cannot load nvcuda.dll`, `Conversion failed!`, two complete render failures — projects 4 and 5 never produced a video at all). By the next morning's log entries the encoder probe was already corrected to default to `libx264` regardless of what `ffmpeg -encoders` lists as compiled-in. **This is fixed and should stay fixed** — Phase 1 includes a regression check for it, because "the encoder is compiled into this ffmpeg build" and "this machine can actually drive that encoder" are different facts, and that gap is exactly what caused the original failure.

---

## 1. Phase 0 — Stop the bleeding (today, two small changes, no redesign)

These two fixes alone should resolve complaints #1, #2, and #4 using the pipeline that already exists. Do this before anything else in this document.

**Fix 1 — close the dependency gap.**
Add `google-genai` to `engine/requirements-engine.txt` (pin the same version installed in `backend/.venv` so behavior matches between processes). Reinstall inside `engine/venv311`. Add a startup self-check next to the existing ffmpeg/watchdog checks in `validate_runtime()`: attempt `from google import genai` once at engine startup and log `CRITICAL` with an actionable message if it fails, exactly like the existing ffmpeg check does — don't let this class of bug go silent again.

**Fix 2 — stop VAD from eating the song.**
In `transcribe_audio()`, change the default to `vad_filter=False`. Make it `.env`-configurable (`TRANSCRIBE_VAD_FILTER=false` default) so it can be revisited later per-genre rather than hardcoded either way. Add a sanity guard immediately after transcription: if the model returns zero words, or if (for whichever VAD mode is active) more than ~70% of the audio was removed, log this as a **CRITICAL** condition in the project's `error_log` and route the project to `needs_review` instead of letting it proceed to a near-captionless "completed" render. A captionless video should never silently pass as done.

*Validation:* re-render one of the existing audio files (e.g. `Crown_of_Steel_and_Flame.mp3`, already in `workspace/audio/`) end-to-end and confirm in `synthgrid.db`: (a) `background_manifest.source == "gemini"`, not `"local_fallback"`, and (b) the cached `transcript_json` contains a word count consistent with an actual sung 3-minute song (expect on the order of 150–400 words depending on lyric density, not a handful).

---

## 2. Phase 1 — Make the audio pipeline robust, not just unblocked

Phase 0 fixes the two acute bugs. Phase 1 makes sure they don't have quieter cousins.

- **Guard the degenerate-input crash (bug #3).** Before calling `model.transcribe()`, check the audio duration via the already-available `ffprobe_json()`; if it's implausibly short for what was ingested, fail clearly instead of letting ctranslate2 hit an edge case. Set an explicit `cpu_threads` value on `WhisperModel` (e.g. 4, matching this CPU's thread count) rather than leaving it to auto-detect, since oversubscription on a 2-core/4-thread CPU is a plausible contributor to memory pressure under load.
- **Re-confirm the encoder fix is permanent.** Add an explicit unit/smoke test (or at minimum a manual one-line check in `how_to_run.txt`) that actually opens `libx264` with a 1-second test clip at startup, not just lists encoder names — this is precisely the gap that let the nvenc bug through the first time (compiled-in ≠ usable).
- **First-run model download shouldn't block forever.** The log shows one project's transcription step sitting idle for nearly an hour between the model-metadata fetch and the next log line, before the watcher was manually shut down — almost certainly a slow/stalled first-time Hugging Face model download with no timeout. Action: instruct the setup step (in `how_to_run.txt`) to pre-warm the `faster-whisper` model cache once, manually, before relying on the automated pipeline; separately, wrap the transcription call with an explicit timeout so a stalled download fails loudly instead of hanging the stage queue indefinitely.
- **Filename-matching fragility.** The log shows several near-duplicate filenames for what was clearly the same generation attempt (`A_Nation_s_Roar.mp3`, `A_Nation's_Roar.mp3`, `A_Nation's_Roar_v2.mp3`) and a couple of "No pending projects found... Skipping" warnings. The de-dup-by-path-and-size logic is working correctly (confirmed: a true duplicate event was correctly ignored), but matching a freshly downloaded file to the *correct* pending project when several are pending is still done by "oldest `audio_pending` row," which is fragile once Phase 3's concurrency improvements mean more than one project can realistically be `audio_pending` at once. Fix: have the Dashboard display the exact expected filename pattern (e.g. `synthgrid_<project_id>_*`) for the user to rename the download to before dropping it, and have `infer_project_id()` parse that ID first, falling back to oldest-pending only when no ID is present.

*Validation:* feed the same audio file through twice in a row (simulating a duplicate browser download) and confirm exactly one project advances; feed a 2-second near-silent clip and confirm a clear `needs_review` outcome instead of a crash.

---

## 3. Phase 2 — Make the video actually look like a video, not a static title card

This was correctly deferred in the last pass (`docs/NOTES.md` calls it out explicitly as scoped-out "Phase 5 work") so it could ship something testable first. Now that Phase 0 makes thumbnail generation actually work, this is the next highest-leverage visual fix.

1. **Thumbnail vs. background are two different jobs — split them.** Keep `generate_thumbnail()` exactly as-is for the one hero image used as the YouTube thumbnail. Stop using that single static image as the *entire video background* for 3 minutes — that's what still reads as "a title card with a waveform," even once the AI image call works.
2. **Add the Pexels/Pixabay stock-footage assembly** (both API keys are already sitting configured and unused in `.env` — `PEXELS_API_KEY`, `PIXABAY_API_KEY`):
   - One cheap Gemini text call derives 3–6 short mood/imagery keywords from `genre` + `topic_prompt`.
   - Fetch 1–2 candidate clips/photos per keyword from Pexels and Pixabay (both free, no GPU needed).
   - Segment the video into ~20–30 second chunks, ideally aligned to the pause gaps already detected in `group_transcript_words()` (you're already computing this for subtitle line breaks — reuse it for visual cut points instead of computing it twice).
   - Crossfade between segments (FFmpeg `xfade`) and apply a slow Ken Burns zoom (`zoompan`) within each segment — the zoompan filter is already in the current FFmpeg command, just keep it per-segment instead of across one image for the whole runtime.
   - Record the chosen sources in `background_manifest` (already has a `mode` field — add `"mode": "stock_assembly"` alongside the existing `"thumbnail_motion"` value so both code paths can coexist during rollout).
3. **Make a fallback visible, not just logged.** Any time `background_manifest.source != "gemini"` (or stock fetch fails and falls back to a single image), the Dashboard must show a visible badge on that project: *"⚠ Used fallback art — &lt;short reason&gt;"*. A failure recorded only inside a JSON column nobody reads is not a fix to the visibility problem, even once the underlying cause (bug #1) is fixed — there will always be some other transient reason this fires occasionally (quota, network), and the person running the system should see it without opening the database.

*Validation:* render one project end-to-end and confirm the output video visibly shows more than one background image with motion between them, not a single frame for the full 3 minutes.

---

## 4. Phase 3 — Collapse the workflow into one human action, not three

This is the fix for "I have to click draft and wait, then click refine and wait" and "I give the idea and it creates both drafts, I just review it."

1. **Add `POST /api/agent/generate`.** Given `project_id`, this endpoint runs draft → refine → metadata as one server-side chain instead of three separate client-triggered calls. It can stay synchronous (the Dashboard already polls project status every few seconds per the existing `setInterval` pattern in `index.html`, so a single longer-running call is fine) — but expose intermediate progress by writing `error_log` breadcrumbs at each step (`"[1/3] Drafting..."`, `"[2/3] Refining into Lyria prompt..."`, `"[3/3] Generating metadata..."`), exactly the pattern already used successfully in the engine's render pipeline (`"[1/6]..."` etc.) — reuse that convention rather than inventing a new one.
2. **The Dashboard's "Generate" button replaces the separate Draft/Refine buttons.** One click: idea + genre go in, a finished Lyria prompt and draft YouTube metadata come back. The user's role becomes exactly what was asked for: *review* the result, not *operate* the pipeline.
3. **Keep exactly one manual checkpoint, by design — don't try to remove it.** After refine, status sits at `audio_pending` so the user can copy the Lyria prompt, paste it into the Gemini app, download the audio, and drop it in the hot folder. There is no public API for that step (it's a deliberate, accepted manual action per your own decision to avoid Suno), so this checkpoint is correct, not a gap. Everything after the file lands in the hot folder is already fully automatic via the existing orchestrator.
4. **Apply the retry/backoff fix here too (bug #4).** Wrap every Gemini call — draft, refine, metadata, and the engine's thumbnail call — in a small shared retry helper: up to 3 attempts with exponential backoff (e.g. 1s, 3s, 8s), but **only** on retryable errors (HTTP 429, 500, 502, 503, or a connection/timeout exception). Do not retry on 400 or 404 (bad request, bad model name) — those need a human to fix the configuration, and blindly retrying them is exactly the "wastage of time" already complained about. Classify the error before deciding whether to retry it.

*Validation:* type one idea, click Generate once, and watch the project move from `ideation` straight to `audio_pending` with a populated, copy-ready Lyria prompt — zero additional clicks. Separately, simulate a transient 503 (or just unplug the network for a second mid-call) and confirm it recovers without surfacing an error to the user.

---

## 5. Phase 4 — Make multi-project concurrency visible (it mostly already works)

The orchestrator already supports this; the gap is almost entirely in what the Dashboard shows you, not in the backend.

1. **Sidebar shows live stage for every project, not just the selected one.** Each row gets a short status chip (`Drafting…`, `Refining…`, `Rendering — transcribe (2/6)`, `Needs review`, `Completed`) sourced straight from each project's `status` + the latest `error_log` breadcrumb — both already exist, this is a rendering change in `index.html`, not a new data model.
2. **Confirm "New idea" is never blocked by another project's state.** Check `handleCreate()` doesn't gate on `activeProjectId` or any in-flight project's status — it currently doesn't appear to, but make this an explicit, tested invariant rather than an accident of the current code.
3. **Run the concurrency test that's never actually been run.** Start two ideas back to back, generate both Lyria prompts, drop both audio files within a minute of each other, and confirm via the sidebar (per item 1) that one project's render stage and the other project's transcribe stage are visibly active at the same time. If this passes — and the orchestrator design strongly suggests it will — complaint #7 is resolved by visibility alone, with zero backend changes.

*Validation:* the two-project drop test above, watched live in the Dashboard rather than only in `watcher.log`.

---

## 6. Out of scope for this pass (unchanged from `01_ARCHITECTURE.md`, still parked)

- Vocal isolation before transcription (only revisit if Phase 0–1's fix is still insufficient on real songs).
- Local GPU-based music generation (ACE-Step) — still blocked on this machine having no dedicated GPU.
- Shorts/vertical auto-clipper.
- Direct YouTube upload via the Data API — still deliberately excluded; a human reviews before anything publishes, per `03_YOUR_GUIDE.md`'s reasoning, which still holds.

---

## 7. Phase order summary

| Phase | Effort | Unblocks |
|---|---|---|
| 0 — close the `google-genai` dependency gap, disable VAD by default | ~30 minutes | #1, #2, #4 |
| 1 — guard the transcription edge cases, fix filename matching | small | reliability around #2, #5 |
| 2 — real multi-clip stock backgrounds | medium | the rest of #1 ("looks good") |
| 3 — chain draft→refine→metadata, add retry/backoff | medium | #3, #5, #6 |
| 4 — surface concurrency in the Dashboard | small | #7 |

Do them in this order. Phase 0 is small enough to do today and will change how the rest of the system looks and feels before any of the other phases are touched.
