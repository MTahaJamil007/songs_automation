# SynthGrid — Agent Guidelines (v2)

Read this before writing or changing any code in this project, every session. This file is the standing contract for *how* work gets done — `01_ARCHITECTURE_V3.md` is *what* to build. This version adds rules earned from real bugs found in the actual v2 build, not hypothetical ones. Where this file and `02_AGENT_GUIDELINES.md` (the original) overlap, this file wins.

---

## 1. The five original failures, plus three new ones, that must never happen again

The original five (no silent fallback, no fabricated measurements, "completed" means reviewed not just exit-code-0, verify a dependency actually imported before building on it, don't hardcode this machine's hardware) still stand. Three more, found in this build:

6. **A dependency used by code in two different processes/venvs must be declared in both requirement files.** There is no shared `site-packages` between `backend/.venv` and `engine/venv311` by design — that separation was deliberate and correct. The cost of that separation is that *every* dependency needed on both sides must be listed twice. The exact bug this rule exists to prevent already happened once: `google-genai` was added to `backend/requirements-backend.txt` and never mirrored into `engine/requirements-engine.txt`, so the engine's thumbnail generation failed silently on every single run. Whenever a new `import` is added anywhere in `engine/` or `backend/`, immediately check both requirement files before moving on.
7. **A caught exception with a working fallback is not the same as a fixed bug.** If a fallback path fires during your own testing, treat that as a bug report, not a success. `generate_thumbnail()` had a fallback that worked exactly as designed — and that's precisely what let a 100%-failure-rate import error go unnoticed for three real runs, because the pipeline kept producing *a* video and never crashed. A fallback that fires is a green light to go investigate why the primary path didn't work, not a reason to consider the feature done.
8. **Tune audio-processing defaults against the actual content this system handles, not against clean speech.** `vad_filter=True` is a reasonable default for transcribing someone talking into a microphone. It is not a reasonable default, untested, for distorted Heavy Metal instrumentation — the log evidence was VAD removing 95–99% of three different songs. Before accepting any audio-processing default (VAD, noise gates, silence thresholds, normalization), test it against a real dense-mix music clip from this project's actual genres, not just a clean spoken-word sample.

## 2. Environment discipline (unchanged, restated because it matters)

- `engine/` and `backend/` are separate Python environments with separate `requirements-*.txt` files. Never assume an install in one is visible to the other (see Rule 6 above).
- The Engine venv is pinned to Python 3.11. Confirm with `python --version` before any Engine work in a session.
- `.env` is git-ignored; `.env.template` is committed and kept in sync whenever a new variable is introduced.

## 3. Retry discipline (new)

Any outbound call to the Gemini API (text or image, backend or engine) goes through one shared retry helper, not ad hoc per-call logic. The helper must:

- Classify the failure before deciding whether to retry: HTTP 429/500/502/503 and connection/timeout errors are retryable; 400/404 and anything indicating a bad model name, bad API key, or malformed request are not.
- Retry retryable errors up to 3 times with exponential backoff (suggested: 1s, 3s, 8s).
- On exhausting retries, or on any non-retryable error, fail exactly the way the existing code already does — clear `error_log`, status set appropriately — retries change *how often* you reach that failure path, not *what happens* once you do.
- Never retry blindly "on any exception." A 404 retried three times is three times the wasted latency for zero additional chance of success — this is the literal complaint that motivated this rule.

## 4. Observability discipline (new)

A degraded/fallback outcome must be visible in at least two places, not one:

1. A distinct log line at `WARNING` or higher (already required by Rule 1 in the original guidelines).
2. A user-facing indicator in whichever Dashboard view shows that project — a database column nobody is shown does not count as "visible," even if it's technically recorded. If `background_manifest.source` is anything other than `"gemini"`/`"stock_assembly"`, or any quality-gate check fails, the person looking at the Dashboard should be able to tell at a glance without opening the database or the log file.

## 5. Coding standards (unchanged)

Type hints on anything touching the database, filesystem, or an external API. Docstrings stating what a function assumes about its inputs. Use `logging` consistently and persist anything `WARNING`+ to the relevant project's `error_log`/`quality_gate_report`. No bare `except: pass`. No magic numbers without a named constant, a `.env` variable, or a comment explaining the choice.

## 6. Validation discipline per phase

Each phase in `01_ARCHITECTURE_V3.md` has a named validation step. Run it and show the result before considering the phase done — "the code compiles and the happy path didn't crash" is not the bar; "I fed it the same kind of input that broke it last time, and it didn't break" is. Where a phase's validation requires a specific test asset (a dense-mix music clip, a near-silent clip, a duplicate filename), create that fixture as the first task of the phase rather than skipping the check because a convenient asset isn't already lying around.

## 7. Things to never reintroduce (extended)

Everything in the original list still applies (legacy `google.generativeai`, the nonexistent `ImageGenerationModel`, full `whisperx`/`pyannote`/CUDA-only torch, unresolved bare `"ffmpeg"` strings, a single static background image for an entire song, Suno on a free plan for anything monetized, marking `completed` without the self-review gate, auto-publishing without a human review step). Add to it:

- `vad_filter=True` as an unconditional default for music transcription, without a per-genre sanity check on how much audio it removed.
- Any new Gemini call added without going through the shared retry helper (Rule 3 above).
- Any new dependency added to only one of the two requirements files when the corresponding code needs to run in both processes.
- A workflow change that requires more manual clicks to reach the same end state than the previous version — the direction of travel is always toward fewer required human actions, with the one deliberate exception of the Gemini-Lyria manual generation step, which stays manual by design.

## 8. Escalation rule (unchanged)

Ambiguous or underspecified points go into `docs/NOTES.md` with enough context for a quick human answer, alongside the most reasonable assumption made to keep moving. Cost, monetization eligibility, and anything that gets uploaded publicly always get explicit human sign-off — no exceptions, regardless of how minor the change seems.

## 9. Definition of done (extended)

A feature is done when, in addition to the original four criteria (runs against a real dependency at least once; failure modes deliberately tested and fail loudly; `.env.template`/`docs/DECISIONS.md` updated; Dashboard surfaces success or failure):

5. If the feature has a fallback path, that fallback has been deliberately *not* triggered in your final test run — you've confirmed the primary path actually succeeds, not just that the fallback catches it gracefully when it doesn't.
