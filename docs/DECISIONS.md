# Decisions

## 2026-06-24 - SynthGrid v2 rebuild baseline

| Decision | Outcome | Reason |
|---|---|---|
| Backend Gemini SDK | Use `google-genai`, not `google-generativeai`. | The v1 SDK path is deprecated and the architecture explicitly forbids reintroducing it. |
| Engine transcription | Use `faster-whisper` CPU `int8`; fail loudly if unavailable. | Heuristic alignment was the direct cause of unsynced lyrics. |
| Audio duration | Require ffprobe measurement; no fabricated fallback duration. | A guessed 180 seconds polluted every downstream step in v1. |
| Completion state | `completed` only after self-review passes. | FFmpeg exit code 0 is necessary but not sufficient. |
| Visual MVP | Use a generated or fallback thumbnail with FFmpeg motion treatment in this pass; full Pexels/Pixabay clip assembly remains Phase 5 work. | This avoids a static frame while keeping the first pass executable without API keys. |

## 2026-06-25 - Architecture V3 reliability fixes

| Decision | Outcome | Reason |
|---|---|---|
| Agent generation | Add one `/api/agent/generate` chain for draft, refine, and metadata. | The operator should not manually sequence dependent Gemini calls. |
| Gemini retries | Retry only 429/500/502/503 and timeout/connection failures. | Bad requests, missing models, and bad keys need fast failure, not hidden loops. |
| Engine SDK dependency | Require `google-genai` in the engine environment and validate import at startup. | Thumbnail generation runs inside the engine, not only the backend. |
| Music transcription VAD | Default `TRANSCRIBE_VAD_FILTER=false`; route zero-word or over-trimmed transcripts to `needs_review`. | VAD can remove most vocals from songs, so success must be earned by usable word timings. |

## 2026-06-25 - Architecture V4 project folders and recovery

| Decision | Outcome | Reason |
|---|---|---|
| Song storage | Use `workspace/projects/{id}_{slug}/` with `audio.*`, `thumbnail.png`, `lyrics.txt`, `subtitles.ass`, `video.mp4`, and `manifest.json`. | A per-song folder is easier to inspect and recover than flat shared folders. |
| Audio filename contract | Agent refine returns `Title:` in the same Gemini call; backend stores `id_slug.mp3` as the expected filename. | This removes one Gemini call and makes file matching deterministic. |
| Unmatched files | Move unparseable audio into `workspace/hotfolder/_unmatched/` and expose dashboard assignment. | No downloaded file should be silently skipped or require re-downloading. |
| Thumbnail source | Prefer manual project-folder thumbnails, then Gemini, then local fallback, with source stored in `background_manifest`. | Quota limits are visible operational state, not a hidden failure. |
