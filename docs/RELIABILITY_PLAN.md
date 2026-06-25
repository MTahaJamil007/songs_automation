# SynthGrid Reliability Plan

## Goal

Make the video automation pipeline restartable, stage-independent, and low-complexity while preserving the current SQLite-backed project model.

## What the log showed

| Log evidence | What it means | Fix |
|---|---|---|
| `watcher.log:13` - `FFprobe failed... Defaulting to 180.0s` | The engine guessed audio duration when ffprobe failed. That corrupted downstream timing. | Fail fast on startup if ffmpeg/ffprobe cannot be resolved. Never guess duration. |
| `watcher.log:10-11` - WhisperX missing, Whisper missing, then heuristic fallback | The system faked lyric timing instead of using real word timestamps. | Use one supported CPU transcription path only. Persist transcript JSON so re-renders do not retrigger transcription. |
| `watcher.log:43` - `ImageGenerationModel` does not exist | The image generation SDK call was invalid, so the pipeline always fell back. | Use the current `google-genai` SDK and record a visible fallback when the API is unavailable. |
| `watcher.log:59`, `171`, `173`, `175` - `No pending projects found... Skipping` | The watcher had no recovery logic for a restart or a file that was already associated. | Add idempotent ingestion and a recovery scan on startup. |
| `watcher.log:121`, `182` - FFmpeg failed with `h264_nvenc` | The render selected a GPU encoder that this machine does not support. | Probe encoders at runtime and default to `libx264`. |

## Root cause

The pipeline is treated like a single linear job, but it must actually be a set of independent stage jobs:

1. Draft lyrics
2. Refine lyrics into a Lyria prompt
3. Wait for audio ingestion
4. Transcribe audio
5. Build visuals
6. Render video
7. Quality gate

When one stage fails or is stopped, the system must not lose the project’s last valid checkpoint.

## Reliability model

### 1. State is persisted before and after every stage

Each project row in SQLite is the source of truth. Every stage writes:

- `status`
- stage output fields
- `error_log` or `quality_gate_report`
- timestamps or retry counters when needed

No stage is allowed to keep critical progress only in memory.

### 2. Every stage is idempotent

If the same stage runs twice, it must either:

- no-op because the output already exists, or
- overwrite only its own artifacts safely

Examples:

- Drafting can regenerate `draft_lyrics`
- Refining can regenerate `lyria_prompt`
- Ingestion can skip a file already recorded in `processed_files`
- Rendering can reuse cached transcript JSON

### 3. Recovery is explicit

On startup, the system scans for:

- `audio_pending`
- `video_processing`
- `quality_review`
- `needs_review`

Then it applies rules:

- If the media files exist, continue from the last completed stage.
- If a file is missing or invalid, move the project to `needs_review`.
- If the job was interrupted, clear stale in-memory locks and resume from the last durable checkpoint.

## Parallel execution model

The system must not be globally sequential. It should use separate stage workers:

| Queue | Responsibility |
|---|---|
| Draft queue | Draft new lyrics |
| Refine queue | Convert draft to Lyria prompt |
| Ingest queue | Move audio and measure duration |
| Transcribe queue | Generate word timestamps |
| Render queue | Create video and run quality gate |

This allows one project to be rendering while another is still being drafted or refined.

## Low-complexity OOP design

Keep the design simple and explicit:

| Class | Responsibility |
|---|---|
| `ProjectRepository` | SQLite reads/writes, migrations, recovery queries |
| `ProjectStateMachine` | Valid state transitions and transition guards |
| `HotFolderWatcher` | File detection and stabilization |
| `AudioIngestionService` | Move file, probe duration, register processed file |
| `TranscriptionService` | Faster-whisper transcription and JSON caching |
| `VisualAssetService` | Thumbnail/background generation |
| `VideoRenderService` | FFmpeg render and encoder selection |
| `QualityGateService` | ffprobe, volume, blank-frame checks |
| `RecoveryManager` | Resume interrupted work on startup |
| `StageScheduler` | Dispatch projects to independent stage queues |

Avoid deep inheritance. Prefer composition and small services.

## Practical restart logic

When the watcher restarts:

1. Reload SQLite.
2. Rebuild in-memory queues from durable project state.
3. Re-register already-processed audio files from `processed_files`.
4. Resume only the stages that still need work.
5. Never block the entire system because one project is stalled.

## Fix for the “stopped song blocks new songs” problem

The current issue happens when a project remains in an in-between state or the watcher keeps assuming only one file can be active.

Required fix:

- The watcher must not hold a single global “current song” lock.
- A project can be stopped without poisoning the queue.
- A stopped or failed project must transition to `needs_review` or `failed`.
- New audio files must still be accepted and assigned to the next available `audio_pending` project.

## Quality gate rules

A render is only `completed` if all of these pass:

- ffprobe sees valid audio and video streams
- duration matches the source within tolerance
- audio is not silent
- sampled frames are not blank

If any check fails:

- keep the output file
- write `quality_gate_report`
- mark the project `needs_review`

## Future-safe extensions

This design leaves room for:

- Pexels/Pixabay clip assembly
- re-rendering with different styles
- Shorts mode
- better transcription models
- optional GPU acceleration

None of those should require a redesign of the state machine.

## Implementation order

1. Lock down restartability and project recovery.
2. Keep all stages idempotent.
3. Split work into independent queues.
4. Add visual stock-footage assembly after the core pipeline is stable.
5. Add advanced features only after the recovery path is proven.

## Non-negotiables

- No fabricated duration
- No silent fallback
- No single-project global lock
- No completion without quality review
- No stage may erase the last valid checkpoint
