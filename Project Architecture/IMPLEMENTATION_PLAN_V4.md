# SynthGrid v4 — Implementation Plan

Scope: fix the 5 issues from the v3 review, plus one blocking security issue found
while reviewing the codebase. This plan changes data layout and a few contracts
between the dashboard, the backend, and the watcher — it does not change the
Gemini agent chain you already validated (draft → refine → metadata) or the
transcription/subtitle pipeline, which you confirmed works well.

---

## 0. Stop-ship: secrets are committed in plain text

Before anything else: `.env`, `backend/.env`, **and** `.env.template` /
`backend/.env.template` all contain a real `GEMINI_API_KEY`, plus real
`PEXELS_API_KEY` / `PIXABAY_API_KEY` values, not placeholders. `.env.template`
is the file meant to be safe to commit, so right now the actual keys would go
straight to GitHub the moment you push.

**Action before your first push:**
1. Rotate the Gemini key in Google AI Studio (treat the current one as burned).
2. Rotate the Pexels and Pixabay keys the same way.
3. Replace the values in both `.env.template` files with placeholder text only
   (`GEMINI_API_KEY=your_key_here`), never a real key.
4. Keep real keys only in `.env` / `backend/.env`, which the new `.gitignore`
   (below) excludes from git entirely.

This isn't optional — it's the difference between a private project and a
public key leak the moment `git push` runs.

---

## 1. Thumbnails — quota, not a bug

`watcher.log` shows the real cause directly: every thumbnail call to
`gemini-2.5-flash-image` returns `429 RESOURCE_EXHAUSTED`, and the free tier's
quota for that model is `limit: 0` — i.e. image generation isn't available on
your current plan/key at all, so every project falls back to the gradient
after three retries. The retry/fallback logic itself is working correctly.

**Decisions:**
- **Enable billing on the Gemini key**, or accept the gradient fallback as
  the real default and stop spending retries on a quota that's permanently 0.
  This is your call — Anthropic/SynthGrid can't make Gemini's image tier free.
- **Manual image drop-in (your suggestion):** add a second hot-folder lane,
  mirroring how audio already works. If a matching image file appears in the
  project's own folder (see §3) before rendering, the watcher uses it and
  skips the Gemini call entirely. If Gemini succeeds, that wins; manual image
  is the deliberate override option, not the only option.
- The dashboard's quality detail panel will show *which* thumbnail source was
  used (`gemini` vs `local_fallback` vs `manual`) — `background_manifest` in
  the database already records this; it's just not surfaced in `index.html`
  yet.

---

## 2. Sharper titles and topics

Two separate weaknesses today:

- `database.create_project()` builds the *working* title with
  `f"{genre} Project - {topic_prompt[:25]}..."` — this is what you see while
  the idea is in `ideation`/`drafted` state, and it's deliberately generic
  scaffolding, never meant to be the final name.
- The *real* title comes from `/api/agent/refine`, with the system prompt
  `"Output only one short song title, no quotes, no punctuation, maximum five
  words."` — functionally correct, but with no instruction to be evocative,
  no genre/theme grounding, and no constraint tying it to filenames (see §5).

**Fix:**
- Rewrite the title system prompt to require a title that's specific to the
  song's narrative hook (not the genre name), forbid generic words like
  "Song", "Track", "Untitled", and explicitly optimize for what makes someone
  click a YouTube thumbnail.
- Generate the title in the *same* Gemini call as the Lyria refine step
  (your suggestion in issue 5) instead of a second call — see §5 for the
  combined prompt contract. This also removes one Gemini call per project.
- Apply the same tightening to the `topic_prompt` is unnecessary — that
  field is your raw seed idea and should stay exactly as you typed it. Only
  the *generated* title changes.

---

## 3. One folder per song, consistent end to end

**Current layout** (flat, shared across all projects):
```
workspace/
  audio/synthgrid_8.mp3
  images/synthgrid_8.png
  videos/synthgrid_8.ass
  videos/synthgrid_8.mp4
```

**New layout:**
```
workspace/
  projects/
    8_home-in-your-embrace/
      audio.mp3
      thumbnail.png
      lyrics.txt          <- the Lyria prompt / final lyrics, human-readable
      subtitles.ass
      video.mp4
      manifest.json        <- machine-readable record: title, genre, status, paths
  hotfolder/                <- unchanged: still the drop zone the watcher scans
```

- The folder name is `{project_id}_{slug}`, where `slug` is the title
  slugified (lowercase, spaces → hyphens, non-alphanumerics stripped). The ID
  prefix guarantees uniqueness even if two songs get similar titles; the slug
  makes the folder human-readable in Explorer.
- `build_artifacts(project_id)` in `engine/video_watcher.py` is the single
  place that currently hardcodes the flat `synthgrid_{id}.*` paths. It
  becomes the single place that computes the project folder and the five
  paths inside it — every other function already calls through this
  function or `resolve_audio_artifact`, so the blast radius is contained to
  one function plus the recovery/resolve helpers.
- `lyrics.txt` and `manifest.json` are new artifacts, written once the title
  and final lyrics are known (`database.update_project_refine`), not waiting
  for the video render. That means the folder appears and is inspectable
  from the moment you submit the idea — useful for issue 5 below.
- Old flat-layout projects already in your database keep working: a
  one-time migration (part of this change set) creates the new per-project
  folder for each existing row and copies/moves its files in, using the slug
  derived from its current title. Nothing already rendered is lost or
  reprocessed.

---

## 4. The disappearing-file bug — root cause and fix

Your logs pinpoint this exactly:

```
22:59:06 - New audio file detected: A_Nation_s_Roar.mp3
22:59:06 - Duplicate file event ignored before stabilization: ...
22:59:42 - New audio file detected: A_Nation's_Roar.mp3
22:59:44 - WARNING - No pending projects found to associate with file ... Skipping.
23:00:39 - New audio file detected: A_Nation's_Roar_v2.mp3
23:00:40 - WARNING - No pending projects found to associate with file ... Skipping.
```

Two compounding causes:

1. **`infer_project_id()` can't read your filenames.** It only recognizes
   `synthgrid_<id>` patterns; `A_Nation_s_Roar.mp3` matches nothing, so it
   falls back to `database.get_pending_project()`.
2. **`get_pending_project()` returns at most one row** — the single oldest
   project still in `audio_pending`. The moment a file is "Skipped" (no
   match found), it is never retried and never written anywhere — the
   watcher only logs a warning and drops the event. The file itself is still
   sitting untouched in your Downloads folder; SynthGrid never touched or
   moved it. Re-dropping the *same* file then fails `wait_for_stable_file`
   stabilization in a way that looks like the file "disappeared" because the
   duplicate-ignore check fires on identical size+path before the file is
   even re-evaluated.

**Fix (two layers, both shipped together):**

**A. Deterministic naming removes the guesswork (ties into §5).** Once the
dashboard gives you a copy-paste filename like
`8_home-in-your-embrace.mp3`, `infer_project_id` matches the leading integer
unambiguously — no more falling back to "guess the one pending project."
This is the primary fix and makes the failure mode in your log basically
impossible going forward.

**B. A real recovery path for files that still don't match anything.**
Today, "no match" = silently dropped, forever. That's the part that needs to
change regardless of naming discipline, because someone will eventually drop
a file Anthropic — sorry, SynthGrid — can't parse (e.g. a file dragged in
from somewhere else, or multiple projects pending audio at once).

- When `on_file_created` cannot resolve a project ID, instead of just
  logging and returning, it moves the file into a new
  `workspace/hotfolder/_unmatched/` quarantine folder (never deletes, never
  leaves it ambiguous in the original watched directory) and writes a
  matching `.json` sidecar recording the original filename, detected size,
  and timestamp.
- The dashboard's "Waiting audio" project view gains a small "Unmatched
  files in quarantine" list, fed by a new `GET /api/unmatched` endpoint, with
  a one-click "Assign to this project" action that moves the file into the
  right project folder and enqueues ingest. No more re-downloading or
  guessing — the file was never lost, just parked.
- `get_pending_project()` becomes a true fallback used only when exactly one
  project is waiting *and* the filename gave no ID — if two or more projects
  are pending simultaneously with an unparseable filename, the file goes to
  quarantine instead of being silently assigned to the wrong song.

---

## 5. Self-describing filenames, generated by Agent 2 itself

Your instinct here is the right fix for issues 2, 3, and 4 simultaneously, so
it's promoted to the core mechanism rather than a side feature.

**New contract for `/api/agent/refine` (and the equivalent step inside
`/api/agent/generate`):** the system prompt for the Lyria-prompt step is
extended to also require a title line, emitted as part of the same response
instead of a second Gemini call:

```
Style: ...
Vocals: ...
Title: Home in Your Embrace
Lyrics:
[Verse 1]
...
```

The backend parses the `Title:` line out before storing `lyria_prompt`
(everything from `Lyrics:` onward stays the copy-paste block you paste into
Lyria — the `Title:` and `Style:`/`Vocals:` header lines are stripped from
what you copy, so your clipboard contents don't change). The parsed title:

- Becomes `projects.title` (replacing the placeholder from creation time).
- Drives the project's folder slug (§3).
- Is shown on the dashboard next to a single line:
  **"Expected filename: `8_home-in-your-embrace.mp3` — rename your download
  to this, or drop it as-is into the hotfolder and it will be renamed
  automatically once matched."** That second clause matters: you shouldn't
  *have* to rename anything by hand. The watcher already moves files into
  the workspace; it will now also rename on move, using the resolved
  project's slug, regardless of what Lyria called the download.
- This is the same "copyable text" idea you described — the dashboard
  literally gives you the string to use, and the backend enforces that the
  same string is what the watcher expects, so the two can never drift apart.

This removes the second title-generation Gemini call from §2, fixes the
`synthgrid_8.mp4`-style naming from §3, and is the direct fix for the
matching failure in §4 — three issues from one contract change.

---

## Build order

1. **`.gitignore` + secret rotation** (§0) — do this before any `git add`.
2. **`database.py`**: add `manifest`/folder-path helpers; migrate
   `get_pending_project()` to the stricter single-match-only rule (§4);
   add the `unmatched_files` table for quarantine bookkeeping.
3. **`backend/main.py`**: extend the refine/generate title prompt and parser
   (§5); add `GET /api/unmatched` and `POST /api/unmatched/{id}/assign`.
4. **`engine/video_watcher.py`**: rewrite `build_artifacts` and
   `resolve_audio_artifact` around the per-project folder (§3); rewrite
   `infer_project_id`/`on_file_created` for slug matching + quarantine
   fallback (§4); add the manual-image lane to `generate_thumbnail` (§1).
5. **Migration script** (one-off, run once): walk existing DB rows, create
   their project folders, move their existing flat-layout files in.
6. **`index.html`**: surface thumbnail source, expected filename, and the
   unmatched-files panel (§1, §4, §5). Cosmetic only — no endpoint contracts
   change beyond the two new routes in step 3.

Steps 2–4 touch the state machine, so test them against a fresh `audio_pending`
project end-to-end before pointing the watcher at your real Downloads folder
again. The existing `backend/test_pipeline.py` is the right place to add
coverage for the new folder resolution and quarantine logic.
