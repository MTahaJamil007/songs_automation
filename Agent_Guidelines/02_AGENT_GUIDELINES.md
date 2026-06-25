# SynthGrid v2 — Agent Guidelines

**Read this before writing or changing any code in this project, every session.** This file is the standing contract for *how* work gets done. `01_ARCHITECTURE.md` is *what* to build; this is the discipline that keeps the rebuild from quietly drifting back into the same failure modes as v1. If something in a future request conflicts with this file, flag the conflict explicitly instead of silently picking one side.

---

## 1. The five failures that must never happen again

These are not generic best practices — they are the literal, named root causes of why v1 didn't work, each traced to a real log line in the original `watcher.log`. Treat each as a hard rule.

1. **No silent fallback without a loud, visible warning.** v1's transcription step fell back from WhisperX → Whisper → a heuristic that fakes timing, and the only trace was a `WARNING` line in a log file nobody was watching. If a fallback path is taken anywhere in this system — wrong model, wrong tool, degraded quality — it must surface in the database (`error_log` / `quality_gate_report`) and in the Dashboard UI, not just in a log file on disk.
2. **No fabricated defaults standing in for real measurements.** v1 defaulted audio duration to `180.0` seconds when `ffprobe` failed, and the rest of the pipeline used that fabricated number as if it were real. If a measurement can't be taken, the pipeline stops and reports why — it does not guess and continue.
3. **"Completed" means passed review, not "exit code 0."** A project's status only becomes `completed` after the self-review gate in `01_ARCHITECTURE.md` §4.7 passes. FFmpeg returning successfully is necessary, not sufficient.
4. **Verify the dependency actually imported before building on it.** v1 was written entirely around the assumption that `whisperx` would be installed and never added a check. Any code path that depends on a heavy/optional library must verify the import succeeded (and ideally that a trivial smoke call works) as part of the phase's validation step, not assume it from the requirements file alone.
5. **Don't hardcode this machine's paths or assume hardware that isn't there.** No NVIDIA-specific encoder flags without a runtime capability probe; no absolute `C:\Users\...` paths in code (only in `.env`, which is git-ignored); no GPU-only library as a hard dependency.

---

## 2. Environment discipline

- The Engine (`/engine`) and the Brain (`/backend`) are **separate Python environments.** Never install Engine dependencies (`faster-whisper`, `ffmpeg-python`, etc.) into the Backend's venv or vice versa. They have different stability requirements and there is no reason to couple them.
- The Engine venv is pinned to **Python 3.11**. Before any Engine work in a session, confirm with `python --version` inside the activated `venv311` — if it reports anything else, stop and fix the venv before writing code, don't write code "for now" against the wrong interpreter.
- Every dependency goes in its environment's `requirements-*.txt` with a pinned or minimum version, never installed ad hoc and left undocumented.
- `.env` (with real keys) is git-ignored. `.env.template` (with placeholder values and a comment explaining each variable's purpose and default) is committed and kept in sync — if you add a new environment variable, add it to the template in the same change.

## 3. Coding standards

- Python: type hints on function signatures for anything touching the database, the filesystem, or an external API. Docstrings on every public function explaining *what it assumes about its inputs* (this project's bugs were mostly bad assumptions, not bad syntax).
- Logging: use the `logging` module consistently (already the pattern in v1 — keep it), but every `WARNING` or higher must also be persisted to the relevant project's `error_log`/`quality_gate_report` column, per Rule 1 above. A log line that only exists in `watcher.log` is invisible to the person actually using the Dashboard.
- No bare `except: pass`. Every `except` block either re-raises, logs at `ERROR` with the actual exception, or explicitly documents in a comment why swallowing it is safe in that specific spot.
- No magic numbers without a named constant or `.env` variable and a comment explaining the choice (e.g. the 0.45s pause-gap threshold for subtitle line breaks, the 38-character line limit, the -50dB silence threshold) — these were tuned for specific reasons documented in `01_ARCHITECTURE.md` and should stay traceable back to it.

## 4. Validation discipline per phase

`01_ARCHITECTURE.md` §10 defines a validation step for every phase. Do not mark a phase done in conversation or in commit messages without actually running that validation and showing the result. If a validation step can't be run (e.g. no test audio file exists yet), the first task of that phase is creating a minimal fixture (a short silent or tone-generated `.wav` is fine for plumbing tests; a short real vocal clip is needed before declaring transcription accuracy acceptable).

When in doubt about whether something is "done," the test is: *would dropping a real audio file into the hot folder right now produce a video, or would it throw partway through?* If the honest answer is "it would throw," the phase isn't done yet, regardless of how much code has been written.

## 5. Things to never reintroduce

This list exists because each item below was tried in v1, failed, and is documented in `01_ARCHITECTURE.md` §0/§2 with the specific failure. Do not re-add any of these without a new, explicit decision recorded in `docs/DECISIONS.md`:

- `import google.generativeai as genai` / `genai.GenerativeModel(...)` — superseded by `from google import genai; genai.Client(...)`.
- `genai.ImageGenerationModel(...)` — does not exist on any current SDK.
- Full `whisperx` (or `pyannote.audio`, or a CUDA-only `torch` install) as a hard dependency.
- A bare `"ffmpeg"`/`"ffprobe"` string with no PATH resolution or startup check.
- A single static background image for an entire song.
- Suno as the music-generation tool, on a free plan, for anything intended to be monetized.
- Marking a project `completed` without running the self-review gate.
- Auto-publishing to YouTube without a human review step (this is a deliberate, permanent scope boundary — see `03_YOUR_GUIDE.md` for why, not just a missing feature to add later).

## 6. Escalation rule

If a spec point in `01_ARCHITECTURE.md` is ambiguous, underspecified, or appears to conflict with something else in the document, write the question into `docs/NOTES.md` with enough context for a human to answer quickly, and make the most reasonable assumption to keep moving — state that assumption in the same note. Do not silently guess on anything that affects cost, monetization eligibility, or what gets uploaded publicly; those three categories get flagged for explicit human sign-off every time, no exceptions.

## 7. Git/commit discipline

- One phase (per `01_ARCHITECTURE.md` §10) ≈ one logical group of commits, each commit scoped to a single change with a message stating what changed and why (not just "fix bug").
- Never commit `.env`, `*.db` with real generated content, or anything under `workspace/audio|images|videos` — these belong in `.gitignore` alongside the existing entries.

## 8. Definition of done (applies to every feature, not just phases)

A feature is done when:
1. It runs against a real (not mocked) dependency at least once, successfully.
2. Its failure modes were deliberately tested at least once (what happens if the API key is missing, the file is corrupt, the network is down) and each fails *loudly and specifically*, per Rule 1.
3. The relevant `.env.template` and `docs/DECISIONS.md` are updated if the feature introduced any new configuration or design choice.
4. The Dashboard surfaces the feature's state (success or failure) somewhere a human will actually see it without opening a log file.
