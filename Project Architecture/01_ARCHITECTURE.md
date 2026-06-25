# SynthGrid v2 — Architecture & Rebuild Specification

**Status:** Replaces the original `plan.md` / SynthGrid SRS entirely. This is not a patch list — it is the full blueprint for a rebuild that keeps the parts of the original design that were sound (three-tier separation, SQLite state machine, hot-folder watcher) and replaces every part that was actually broken in the shipped code.

**Audience:** An AI coding agent (Claude Code, Cursor, Aider, Cline, etc.) implementing this project, working alongside `02_AGENT_GUIDELINES.md` (which governs *how* to work) and with the human's own copy in `03_YOUR_GUIDE.md`.

**Target machine:** Windows laptop, Intel Core i5-6300U (2 cores / 4 threads), 16GB RAM, Intel HD 520 integrated graphics — **no dedicated GPU, no CUDA**. Every default in this document assumes CPU-only execution. Do not introduce a dependency that hard-requires a GPU.

---

## 0. Diagnosis: what was actually wrong with the v1 build

This isn't theoretical — it's read directly out of the shipped `video_watcher.py`, `main.py`, and `watcher.log`.

| Symptom the user reported | Root cause found in the code | Fix |
|---|---|---|
| Lyrics not synced to the song | `watcher.log` shows `WhisperX failed: No module named 'whisperx'` → `Standard Whisper failed: No module named 'whisper'` → silently falls back to `run_heuristic_aligner()`, which divides total song duration evenly across lyric **lines** with no awareness of the actual vocal audio. Real transcription never once ran. | §4.4 — dedicated Python 3.11 venv for the engine (the pycache files prove the project is running Python 3.14, which has no compatible wheels yet for `torch`/`ctranslate2`), `faster-whisper` instead of full WhisperX, transcribe the *actual audio*, not the typed lyrics. |
| Video looks bad / boring | `generate_background_art()` calls `genai.ImageGenerationModel("imagen-3.0-generate-002")` — this method does not exist on any current Google SDK (legacy or current). It throws every time and falls back to a flat PIL gradient with text on it. Every video you've rendered used the gradient fallback. | §4.5 — current `google-genai` SDK, correct `gemini-2.5-flash-image` ("Nano Banana") call, plus free Pexels/Pixabay stock footage so the background actually moves instead of being one static frame for the whole song. |
| `FFprobe failed... defaulting to 180.0s` in the log | `ffmpeg`/`ffprobe` resolution falls back to bare `"ffprobe"` on `PATH`, but on this machine ffmpeg lives in a Downloads subfolder, not on `PATH`. | §4.3 — engine validates and fails loudly on startup if ffmpeg/ffprobe aren't resolvable; never silently substitutes a magic number. |
| Same file processed twice, second time logs "no pending projects... skipping" | Windows' `ReadDirectoryChangesW` (which `watchdog` uses under the hood) can fire duplicate creation events for one file. The handler has no de-duplication. | §4.2 — a `processed_files` table keyed by absolute path + size, checked before the stabilization loop even starts. |
| Project marked "completed" even when quality was clearly degraded | There is no validation step after FFmpeg exits 0. Exit code 0 is treated as "done," even if the aligner silently downgraded to heuristic mode. | §4.7 — mandatory self-review gate. A render can only become `completed` if it passes ffprobe + audio-level + sample-frame checks. |

The architecture below fixes all five without throwing away anything that worked (CORS setup, SQLite state machine, the Dashboard, the phased build discipline).

---

## 1. System overview (unchanged at the top level)

Three loosely-coupled components, same as before, because this separation was the right call:

1. **The Dashboard** — vanilla HTML/JS/Tailwind, the creative control center. Talks to the Brain over `fetch()`/REST. No build step.
2. **The Brain** — FastAPI + SQLite. Owns the state machine and all Gemini text calls (lyric drafting, refining, metadata generation).
3. **The Engine** — a standalone Python process (separate venv, see §4.1) that watches a hot folder, and on a new audio file runs the full visual + transcription + render pipeline.

The Brain never blocks on the Engine, and the Engine never blocks on the Brain except through the shared SQLite file. This is correct and stays as-is.

---

## 2. Decision log (the "why" behind every change)

Record this directly in the repo as `docs/DECISIONS.md` so future-you (or the next agent session) doesn't re-litigate it.

| Decision | Old approach | New approach | Why |
|---|---|---|---|
| Vocal/music generation | Manual paste into a music-gen web UI, planned around Suno | Manual paste into **Gemini app's Lyria 3** music tool | Suno's free tier explicitly forbids any monetized use, including YouTube ad revenue, by its own Terms of Service. Google's Gemini terms grant commercial-use rights to the user on the free tier too. Since the stated goal is to eventually earn from this, free Suno is a dead end; free Gemini is not. This is a manual step by design (per the user's decision) — the Brain produces a copy-paste-ready, Lyria-formatted prompt block; the human pastes it into gemini.google.com, generates, and downloads the **audio file** (not the bundled video — we build a better video ourselves). |
| Python runtime for the Engine | Single venv, ended up on Python 3.14 | **Dedicated `venv311`** pinned to Python 3.11 for the Engine only. Backend (FastAPI) can stay on whatever Python the user has. | `faster-whisper`'s underlying `ctranslate2`/`torch` wheels lag behind brand-new Python releases by months. Pinning 3.11 for just the heavy-ML process removes an entire class of "no module named X" failures, while leaving the lightweight FastAPI backend free to use a newer interpreter if desired. |
| Transcription / word timing | WhisperX (never actually installed) | **`faster-whisper`**, CPU, `int8` compute type, `word_timestamps=True` | WhisperX wraps faster-whisper and adds a separate wav2vec2 forced-alignment pass plus optional `pyannote` diarization. Neither extra is needed here (one singer, no speaker separation), and both add Windows/CUDA-version fragility. `faster-whisper` alone gives word-level timestamps directly, has clean CPU-only wheels, and needs no Hugging Face token. |
| Background visuals | Single static image (or PIL gradient fallback) for the entire song | **Multiple free stock clips/photos (Pexels + Pixabay) per song, matched to mood keywords, with crossfades + Ken Burns motion**, plus one AI-generated hero image (Gemini `gemini-2.5-flash-image`) used as the **thumbnail**, not the whole background | A motionless frame for 3+ minutes reads as a "slideshow" to viewers and, per YouTube's own monetization policy, risks classification as low-effort/templated content. Stock footage is free, requires no GPU, and a few seconds of setup per video. |
| Image generation SDK | `google.generativeai` (deprecated), nonexistent `ImageGenerationModel` class | **`google-genai`** (`from google import genai`), `client.models.generate_content(model="gemini-2.5-flash-image", ...)` | This is simply the current, correct API. The old package and call never worked — confirmed by the log. |
| Quality control | None — FFmpeg exit code 0 = "completed" | **Mandatory self-review gate** (ffprobe duration/stream check, `volumedetect` silence check, 3-frame black-frame sample) before status can become `completed` | Prevents "completed" from meaning "technically finished, possibly garbage." Borrowed directly from how production-grade agentic video tools (e.g. OpenMontage) gate their own renders. |
| Hardware acceleration | Assumed `h264_nvenc` might be available | **Always `libx264`** (software), with a runtime capability probe so the code doesn't hardcode an assumption either way | The target machine has no NVIDIA GPU. The probe future-proofs this if the user upgrades hardware later (see §9). |

---

## 3. Updated database schema

Extend, don't replace, the `projects` table (use `ALTER TABLE` migrations, not a fresh `CREATE TABLE`, so existing rows survive):

```sql
ALTER TABLE projects ADD COLUMN audio_source TEXT DEFAULT 'gemini_lyria';      -- 'gemini_lyria' | 'manual_upload' | future engines
ALTER TABLE projects ADD COLUMN audio_duration_seconds REAL;                  -- measured by ffprobe right after the file lands
ALTER TABLE projects ADD COLUMN lyria_prompt TEXT;                            -- the exact block the human pasted into Gemini (for reproducibility)
ALTER TABLE projects ADD COLUMN transcript_json TEXT;                        -- raw faster-whisper word-level output, cached so re-renders don't re-transcribe
ALTER TABLE projects ADD COLUMN thumbnail_path TEXT;                         -- AI-generated hero image, used as the YouTube thumbnail
ALTER TABLE projects ADD COLUMN background_manifest TEXT;                    -- JSON list of stock clip/photo sources used, with attribution metadata
ALTER TABLE projects ADD COLUMN video_profile TEXT DEFAULT 'long_form';       -- 'long_form' (1920x1080) | 'shorts' (1080x1920)
ALTER TABLE projects ADD COLUMN quality_gate_passed INTEGER DEFAULT 0;       -- 0/1, set only by the self-review step
ALTER TABLE projects ADD COLUMN quality_gate_report TEXT;                    -- human-readable pass/fail detail per check
ALTER TABLE projects ADD COLUMN youtube_title TEXT;
ALTER TABLE projects ADD COLUMN youtube_description TEXT;
ALTER TABLE projects ADD COLUMN youtube_tags TEXT;                           -- comma-separated
ALTER TABLE projects ADD COLUMN synthetic_disclosure_required INTEGER DEFAULT 1; -- reminder flag, see §8
ALTER TABLE projects ADD COLUMN retry_count INTEGER DEFAULT 0;
```

Updated status enum (superset of the original — old states still valid):

```
ideation -> drafted -> refined -> audio_pending -> video_processing -> quality_review -> completed -> failed
                                                                      \-> needs_review (gate failed, kept for debugging, not silently discarded)
```

`needs_review` is new and important: if the self-review gate fails, the project lands here with the rendered file kept on disk (not deleted) and `quality_gate_report` explaining exactly which check failed, so the human or the next agent session can diagnose it instead of the file just vanishing.

---

## 4. The Engine, redesigned

### 4.1 Environment isolation (do this first, before any other Engine work)

```
/songs_automation
  /backend           <- existing FastAPI app, its own venv, any modern Python 3.x
  /engine            <- video_watcher.py and friends move here
    /venv311         <- dedicated virtualenv, created with `py -3.11 -m venv venv311`
    requirements-engine.txt
```

`requirements-engine.txt` (CPU-only, no CUDA extras):

```
watchdog
faster-whisper
ffmpeg-python
pillow
requests
python-dotenv
plyer
```

Do **not** add `torch` with CUDA extras, `whisperx`, or `pyannote.audio`. They are not needed (see decision log) and they are the single biggest source of "works on the README's machine, not on mine."

The agent must verify `python --version` inside `venv311` reports `3.11.x` before installing anything, and must fail the phase (not silently continue) if it doesn't.

### 4.2 Hot-folder watcher fixes

Keep the `watchdog.Observer` + `FileSystemEventHandler` structure — it's fine. Add:

- **De-duplication table.** Before the size-stabilization loop, check a `processed_files` SQLite table (or even a simple JSON file) for `(absolute_path, file_size)`. If already present, log and return immediately. Insert into this table only after a file is successfully *moved* into `workspace/audio/`.
- **Existence re-check.** Immediately after the stabilization loop exits, re-check `os.path.exists(file_path)` before attempting the move — a duplicate event for an already-moved file should no-op cleanly instead of throwing.
- **ffmpeg/ffprobe resolution at startup, not per-file.** On daemon start, resolve and `subprocess.run([... , "-version"])` both `ffmpeg` and `ffprobe`. If either fails, log a clear, actionable `CRITICAL` message ("ffmpeg not found — set FFMPEG_PATH in backend/.env to the folder containing ffmpeg.exe") and refuse to start, rather than defaulting `get_audio_duration()` to `180.0` seconds silently mid-pipeline.

### 4.3 Audio ingestion

Unchanged conceptually (move to `workspace/audio/`, link to the oldest `audio_pending` project), with one addition: immediately after the move, call `ffprobe` to get the **real** duration and write it to `audio_duration_seconds`. Every downstream step (background image count, ASS timing bounds, render `-shortest` safety) should reference this real number, never a default.

### 4.4 Transcription (the actual lyric-sync fix)

```python
from faster_whisper import WhisperModel

model = WhisperModel("small", device="cpu", compute_type="int8")
# "small" is the default for this hardware; expose WHISPER_MODEL_SIZE in .env
# so it can be bumped to "medium" later without a code change.

segments, info = model.transcribe(
    audio_path,
    word_timestamps=True,
    language=None,        # auto-detect; or pin via .env if the genre is consistently one language
    vad_filter=True,       # trims silence/instrumental-only stretches, improves timing accuracy
    beam_size=5,
)

words = []
for segment in segments:
    for w in segment.words:
        words.append({"word": w.word.strip(), "start": w.start, "end": w.end})
```

Cache the resulting word list as JSON into `transcript_json` immediately — this means a later re-render (e.g. after tweaking ASS styling) never needs to re-transcribe.

**On this CPU** (2 cores, no AVX-512): `tiny`/`base` are fast but miss words on sung audio with instrumental backing; `small` is the recommended default trade-off; `medium` is noticeably better but expect several minutes per song — fine for an unattended background job, not fine if you expect instant turnaround. Document this trade-off in `.env.template` as a comment.

**Known limitation, write this into the code as a comment, not just here:** Whisper-family models are trained on speech, not singing. Sustained notes, melisma, and an instrumental bed under the vocal will always be harder than spoken word. If sync quality on a real song is still unsatisfactory after switching off the heuristic aligner, the next lever (not required for v1, listed in §9) is vocal isolation before transcription.

**Line-grouping for subtitles — do not reuse the old logic.** The v1 bug grouped subtitle lines from the *typed lyric text*, independent of the audio. v2 must group the **transcribed words** into subtitle lines using the actual timing:

```
new_line_triggers = (
    gap_to_previous_word > 0.45 seconds   # a real pause in the vocal
    or current_line_char_count > 38       # readability limit on a 1920-wide frame
)
```

This produces subtitle lines that track however the song actually phrases things, not however the lyric sheet happened to be formatted.

### 4.5 Visual pipeline (background art + thumbnail)

Two different jobs, two different tools — don't conflate them:

**Thumbnail (one image, worth spending the cheap API call on):**

```python
from google import genai
from google.genai import types

client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

response = client.models.generate_content(
    model="gemini-2.5-flash-image",
    contents=thumbnail_prompt,   # built from genre + topic + title, see §6
    config=types.GenerateContentConfig(
        response_modalities=["TEXT", "IMAGE"],
        image_config=types.ImageConfig(aspect_ratio="16:9", image_size="1K"),
    ),
)
for part in response.parts:
    if part.inline_data is not None:
        part.as_image().save(thumbnail_path)
```

This is the *correct* replacement for the broken `genai.ImageGenerationModel(...)` call. Current pricing is roughly $0.039/image on the paid tier, with a free-tier daily allowance reported in the low hundreds of requests/day as of early 2026 — comfortably enough for one thumbnail per song at hobby scale. Verify current limits at `ai.google.dev/gemini-api/docs/pricing` since Google has changed these quotas before without much notice.

**Background motion (the visual backbone of the whole video, must be free and must not be one static frame):**

1. Derive 3–6 short mood/imagery keywords from the genre + topic using a cheap Gemini text call (e.g. "Urdu trap, heartbreak, rain, neon city" → `["rain on neon street at night", "city skyline dusk moody", "lonely figure silhouette urban"]`).
2. Query the Pexels API (`api.pexels.com/v1/search` for photos, `/videos/search` for clips — both free, just need a free API key) and/or Pixabay's API for each keyword, pick the top 1–2 results per keyword that meet a minimum resolution.
3. Store the chosen source URLs + attribution metadata in `background_manifest` (good practice even though neither license requires attribution — keeps a record of what was used).
4. Assemble these into the video as a sequence of segments (one per ~20–30 seconds of song, aligned where possible to verse/chorus boundaries detected from the transcript's pause gaps), each with:
   - A slow Ken Burns zoom (FFmpeg `zoompan`) so nothing is ever a truly static frame.
   - A 0.5–1s crossfade between segments (FFmpeg `xfade`).

This is the single highest-leverage visual-quality fix available on this hardware: free, no GPU required, and it directly solves "the video doesn't look good" by replacing a flat gradient with moving, mood-matched footage.

### 4.6 Subtitle (.ass) generation v2

Keep the `{\k}` karaoke-tag approach from v1 — the ASS syntax itself was correct (`PrimaryColour` = already-sung, `SecondaryColour` = not-yet-sung is the standard convention, and that's what the old style line did). What changes is *only* the input: real per-word timestamps from §4.4, grouped into lines per the pause/char-limit rule in §4.4, not the old fixed line-per-lyric-line split.

Suggested style upgrade for readability on both desktop and mobile playback (the old 55pt was reasonable; keep similar sizing but verify against a 9:16 export if you build the Shorts profile from §7):

```
Style: Default,Outfit,58,&H00FFFFFF,&H0000FFFF,&H00101010,&H00000000,-1,0,0,0,100,100,0,0,1,3,1.5,2,10,10,140,1
```

(Slightly thicker outline, small shadow added, margin nudged up — minor legibility polish, not a structural change.)

### 4.7 FFmpeg render + mandatory self-review gate

Render exactly as before structurally (background video stream + waveform overlay + burned `.ass`), with two changes:

1. **Capability probe instead of an assumption.** At engine startup, run `ffmpeg -hide_banner -encoders` once, grep for `h264_nvenc` / `hevc_videotoolbox` / `h264_qsv`. On this machine none will be present, so the code path resolves to `-c:v libx264 -preset veryfast -crf 21` — `veryfast` rather than `ultrafast` is worth the small time cost on a 2-core CPU for a real quality bump; tune empirically once the pipeline runs end to end.
2. **Self-review gate — this is new and mandatory before `completed`:**

```python
def self_review(video_path, expected_duration):
    report = {}

    # 1. Container sanity
    probe = ffprobe_json(video_path)
    report["has_video_stream"] = any(s["codec_type"] == "video" for s in probe["streams"])
    report["has_audio_stream"] = any(s["codec_type"] == "audio" for s in probe["streams"])
    report["duration_delta_ok"] = abs(float(probe["format"]["duration"]) - expected_duration) < 2.0

    # 2. Audio isn't silent
    vol = run_volumedetect(video_path)
    report["audio_not_silent"] = vol["mean_volume_db"] > -50.0

    # 3. Not a black/blank frame at start, middle, end
    for pct, label in [(0.1, "early"), (0.5, "mid"), (0.9, "late")]:
        frame = extract_frame(video_path, at_seconds=expected_duration * pct)
        report[f"frame_{label}_not_blank"] = frame_mean_brightness(frame) not in (0, 255)

    passed = all(report.values())
    return passed, report
```

If `passed` is `False`: status → `needs_review`, write `quality_gate_report` as readable text, **do not delete the rendered file**. If `True`: status → `completed`, proceed to notification.

This single gate is what turns "the system thinks it's done but it isn't" into "the system tells you exactly what's wrong," which was the actual complaint behind "the output video is not good."

---

## 5. Updated Brain (FastAPI) responsibilities

Keep the existing endpoint shapes (`GET/POST /api/projects`, `/api/agent/draft`, `/api/agent/refine`) — the REST contract was fine. Fix the implementation:

- Migrate from `import google.generativeai as genai; genai.configure(...); genai.GenerativeModel(...)` to the current `from google import genai; client = genai.Client(api_key=...)` SDK, used consistently across draft, refine, title, and thumbnail calls.
- Make model IDs `.env`-configurable (`GEMINI_DRAFT_MODEL`, `GEMINI_REFINE_MODEL`, `GEMINI_IMAGE_MODEL`) rather than hardcoded — the original spec hardcoded `gemini-1.5-flash`/`gemini-1.5-pro`, which are old and likely to be deprecated on a fast-moving model lineup. Default to a current Flash-tier model for both agents (Pro-tier reasoning is no longer reliably available on the free API tier as of early 2026 in most reports — verify current availability at `ai.google.dev` before assuming Pro is reachable for free); a strong Flash model handles this creative-writing task well and keeps cost at $0.
- **Add a third lightweight agent call**: `POST /api/agent/metadata` — given `final_lyrics` + `genre` + `topic_prompt`, generate `youtube_title`, `youtube_description`, and `youtube_tags`. This didn't exist in v1 and the user has to write it manually every time otherwise. The description should include a short, honest line that the music and lyrics are AI-generated — see §8.
- **Rewrite Agent 2's system prompt to target Lyria 3's actual prompt grammar**, not a generic "Suno or Udio" instruction (see §6 below — this is the most important Brain-side change, because it's the literal interface between your system and the manual step the human performs).

---

## 6. Agent 2 (refine) prompt — rewritten for Lyria 3

Lyria 3 responds best to a structured block with genre/era, tempo, instruments, vocal description, and a `Lyrics:` section with `[Verse]`/`[Chorus]`/`[Bridge]` tags, lyrics kept clearly separate from the style direction. Replace the old "optimize for Suno or Udio" system instruction with:

```
You are a music-prompt engineer preparing a finished, copy-paste-ready prompt for
Google Gemini's Lyria 3 music generator. Output ONLY the final prompt block, no
commentary, in exactly this structure:

Style: <genre, era, 2-3 production/instrument descriptors, tempo feel>
Vocals: <gender, timbre, range — e.g. "raspy male baritone", "airy female alto">
Lyrics:
[Verse 1]
...
[Chorus]
...
[Verse 2]
...
[Bridge]
...
[Chorus]
...
[Outro]
...

Rules:
- Never name a real, identifiable artist, band, or song. Describe style in terms
  of genre, era, and sonic qualities only.
- Keep the lyrics from the draft's meaning and emotional core, but you may smooth
  meter and fix weak rhymes.
- Total sung duration should fit naturally within roughly 2.5-3 minutes.
```

This is a structural rewrite of the old refine endpoint's system instruction, not a tweak — the old one was written for a different downstream tool. Update `update_project_refine()` to store this output verbatim in the new `lyria_prompt` column so the Dashboard can show a "Copy prompt" button.

---

## 7. Render profiles

Default to `video_profile = 'long_form'` (1920x1080, 16:9) per the stated priority. Build the pipeline so a second profile is a parameter, not a rewrite:

| Profile | Resolution | Notes |
|---|---|---|
| `long_form` | 1920x1080 | Default. Full song, waveform + karaoke captions as designed above. |
| `shorts` | 1080x1920 | Stretch goal, not MVP — see §9. Auto-select the highest-energy ~45–55s window (the chorus, found via the transcript's repeated-line detection) and recompose background crops to vertical. |

Don't build `shorts` in the same pass as the MVP rebuild — get `long_form` fully working and quality-gated first (it's the explicit priority), then revisit.

---

## 8. Compliance fields, baked into the pipeline, not bolted on after

- `synthetic_disclosure_required` defaults to `1` for every project (the music and vocals are always AI-generated here) — surface this as a checklist item in the Dashboard's "ready to publish" view: *"Remember to toggle 'Altered or synthetic content' → Yes in YouTube Studio before publishing."* This cannot currently be set reliably through the public YouTube Data API for ordinary creator accounts as far as published documentation shows — treat it as a manual Studio-upload step, not something to automate away.
- The generated `youtube_description` (from the new metadata agent, §5) should always include one honest sentence disclosing AI involvement in the music. Per YouTube's own stated policy, disclosure does not reduce reach or demonetize a video — omission, if later detected, is what causes penalties.
- Never let the pipeline auto-publish. The last step is always: render → quality gate → human review and pick → human uploads. This is a deliberate scope boundary, not a missing feature — see `03_YOUR_GUIDE.md` for the reasoning.

---

## 9. Explicitly out of scope for v1 (parking lot for later, once the core pipeline is solid)

- **Vocal isolation before transcription** (e.g. Demucs) to improve word-timing accuracy further. Worth revisiting if sync is still imperfect after the faster-whisper switch, but it's a heavy model and this CPU is already the bottleneck — don't add it until the simpler fix is proven insufficient.
- **Local music generation (ACE-Step 1.5)** as a free, fully-automated replacement for the manual Gemini-Lyria step. Genuinely excellent and MIT-licensed, but requires a CUDA/ROCm GPU with a few GB of VRAM, which this machine doesn't have. Revisit if/when a GPU becomes available.
- **Shorts/vertical auto-clipper** (§7).
- **Direct YouTube upload via the Data API.** Possible, but combined with the "never auto-publish" rule in §8, there's limited value in automating the upload call itself while a human still has to review first.

---

## 10. Phased build plan

Same discipline as the original spec (small, validated phases), corrected content:

**Phase 0 — Environment hygiene (do this before touching any pipeline code).**
Create `engine/venv311` pinned to Python 3.11; create `requirements-engine.txt` and `requirements-backend.txt` separately; verify `ffmpeg -version` and `ffprobe -version` resolve from `.env`'s `FFMPEG_PATH`. *Validation: a one-line script in each venv prints its Python version and confirms ffmpeg is callable. Do not proceed until this passes.*

**Phase 1 — Database migration.**
Apply the `ALTER TABLE` statements from §3; write the `processed_files` dedup table. *Validation: existing rows in `synthgrid.db` survive with new columns NULL/defaulted.*

**Phase 2 — Brain SDK migration + new agents.**
Swap to `google-genai`; rewrite Agent 2's prompt per §6; add the metadata agent. *Validation: `/docs` Swagger UI exercises draft → refine → metadata end to end against a real API key, and the refine output visibly matches the `Style:/Vocals:/Lyrics:` structure.*

**Phase 3 — Frontend updates.**
Add: a "Copy Lyria prompt" button, a publish-readiness checklist (quality gate status + synthetic-disclosure reminder), and a `needs_review` state in the sidebar so failed renders are visible instead of disappearing. *Validation: full create → draft → refine → see prompt → (manual Gemini step) → drop file → watch status progress in the sidebar without a page reload.*

**Phase 4 — Engine core (file handling + transcription).**
Rebuild the watcher with dedup + ffmpeg startup probe; wire in `faster-whisper`; cache `transcript_json`. *Validation: drop a known test audio file in the hot folder, confirm correct word-level timestamps are produced and cached, confirm a duplicate-event drop of the same file is a clean no-op.*

**Phase 5 — Visual pipeline + ASS v2.**
Wire in Pexels/Pixabay fetch + Ken Burns/crossfade assembly; wire in the corrected Gemini image call for the thumbnail; rewrite ASS line-grouping per §4.6. *Validation: a rendered preview clip visibly shows moving background footage (not one static frame) with captions that highlight in time with a known test vocal.*

**Phase 6 — Final render + quality gate.**
Wire in the capability probe and the full `self_review()` gate from §4.7. *Validation: intentionally feed a corrupt/silent audio file and confirm the project lands in `needs_review` with a specific, readable failure reason — then feed a good file and confirm `completed`.*

---

## 11. Cost ledger

| Item | Cost |
|---|---|
| Lyrics drafting/refining/metadata (Gemini Flash-tier text) | $0, free tier |
| Background music + vocals (Gemini app, Lyria 3) | $0, free tier (length may be capped at 30s without a Google AI subscription — verify current limits before relying on 3-minute output) |
| Thumbnail image (`gemini-2.5-flash-image`) | $0 within free daily allowance at hobby scale; ~$0.039/image beyond it |
| Background stock footage (Pexels + Pixabay) | $0, free API keys |
| Transcription (`faster-whisper`, local) | $0, CPU electricity only |
| Video render (FFmpeg, local) | $0, CPU electricity only |
| **Total recurring cost at this scale** | **$0/month** |

The only place real money enters the picture is if you later decide Suno Pro ($10/mo) or a Google AI subscription is worth it for quality/length — neither is required for this architecture to function.
