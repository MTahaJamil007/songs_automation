import json
import os
import re
import shutil
import sqlite3
from datetime import datetime
from typing import Any


WORKSPACE_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "workspace"))
PROJECTS_DIR = os.path.join(WORKSPACE_DIR, "projects")

PROJECT_COLUMNS: dict[str, str] = {
    "audio_source": "TEXT DEFAULT 'gemini_lyria'",
    "audio_duration_seconds": "REAL",
    "lyria_prompt": "TEXT",
    "language": "TEXT",
    "thumbnail_mode": "TEXT DEFAULT 'gemini'",
    "transcript_json": "TEXT",
    "thumbnail_path": "TEXT",
    "background_manifest": "TEXT",
    "video_profile": "TEXT DEFAULT 'long_form'",
    "quality_gate_passed": "INTEGER DEFAULT 0",
    "quality_gate_report": "TEXT",
    "youtube_title": "TEXT",
    "youtube_description": "TEXT",
    "youtube_tags": "TEXT",
    "synthetic_disclosure_required": "INTEGER DEFAULT 1",
    "retry_count": "INTEGER DEFAULT 0",
    "next_retry_at": "TEXT",
    "retry_stage": "TEXT",
    "retry_source_path": "TEXT",
    "project_folder_path": "TEXT",
    "expected_audio_filename": "TEXT",
}


def get_db_path() -> str:
    """Return the SQLite path, assuming DB_PATH may be absolute or unset."""
    db_path = os.environ.get("DB_PATH")
    if not db_path:
        dir_path = os.path.dirname(os.path.abspath(__file__))
        db_path = os.path.join(dir_path, "synthgrid.db")
    return db_path


def get_connection() -> sqlite3.Connection:
    """Open a SQLite connection and ensure the containing directory exists."""
    db_path = get_db_path()
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _column_exists(cursor: sqlite3.Cursor, table: str, column: str) -> bool:
    cursor.execute(f"PRAGMA table_info({table})")
    return column in {row["name"] for row in cursor.fetchall()}


def _migrate_projects_table(cursor: sqlite3.Cursor) -> None:
    for column, definition in PROJECT_COLUMNS.items():
        if not _column_exists(cursor, "projects", column):
            cursor.execute(f"ALTER TABLE projects ADD COLUMN {column} {definition}")


def slugify(value: str, fallback: str = "song") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:80].strip("-") or fallback


def project_folder_name(project_id: int, title: str) -> str:
    return f"{project_id}_{slugify(title)}"


def expected_audio_filename(project: dict[str, Any], suffix: str = ".mp3") -> str:
    return f"{project['id']}_{slugify(str(project.get('title') or 'song'))}{suffix}"


def find_existing_project_folder(project_id: int) -> str | None:
    if not os.path.isdir(PROJECTS_DIR):
        return None
    prefix = f"{project_id}_"
    for name in os.listdir(PROJECTS_DIR):
        path = os.path.join(PROJECTS_DIR, name)
        if name.startswith(prefix) and os.path.isdir(path):
            return path
    return None


def project_folder_path(project: dict[str, Any]) -> str:
    return os.path.join(PROJECTS_DIR, project_folder_name(int(project["id"]), str(project.get("title") or "song")))


def _project_artifact_paths(project: dict[str, Any]) -> dict[str, str]:
    folder = project_folder_path(project)
    return {
        "folder": folder,
        "audio": os.path.join(folder, "audio.mp3"),
        "thumbnail": os.path.join(folder, "thumbnail.png"),
        "lyrics": os.path.join(folder, "lyrics.txt"),
        "subtitles": os.path.join(folder, "subtitles.ass"),
        "video": os.path.join(folder, "video.mp4"),
        "manifest": os.path.join(folder, "manifest.json"),
    }


def _update_project_fields_raw(project_id: int, fields: dict[str, Any]) -> None:
    if not fields:
        return
    conn = get_connection()
    cursor = conn.cursor()
    updates = []
    params: list[Any] = []
    for key, value in fields.items():
        updates.append(f"{key} = ?")
        params.append(value)
    params.append(project_id)
    cursor.execute(f"UPDATE projects SET {', '.join(updates)} WHERE id = ?", params)
    conn.commit()
    conn.close()


def ensure_project_folder(project: dict[str, Any]) -> str:
    os.makedirs(PROJECTS_DIR, exist_ok=True)
    desired = project_folder_path(project)
    existing = find_existing_project_folder(int(project["id"]))
    if existing and os.path.abspath(existing) != os.path.abspath(desired):
        if not os.path.exists(desired):
            os.rename(existing, desired)
        else:
            desired = existing
    os.makedirs(desired, exist_ok=True)
    return desired


def sync_project_artifacts(project_id: int) -> dict[str, str]:
    project = get_project(project_id)
    if not project:
        raise RuntimeError(f"Project {project_id} not found.")
    folder = ensure_project_folder(project)
    paths = _project_artifact_paths(project)
    paths["folder"] = folder

    final_text = project.get("lyria_prompt") or project.get("final_lyrics")
    if final_text:
        with open(paths["lyrics"], "w", encoding="utf-8") as handle:
            handle.write(str(final_text).strip() + "\n")

    expected = expected_audio_filename(project)
    manifest = {
        "id": project["id"],
        "title": project.get("title"),
        "genre": project.get("genre"),
        "language": project.get("language"),
        "thumbnail_mode": project.get("thumbnail_mode"),
        "status": project.get("status"),
        "expected_audio_filename": expected,
        "paths": paths,
        "thumbnail_source": None,
        "updated_at": datetime.utcnow().isoformat(),
    }
    if project.get("background_manifest"):
        try:
            background_manifest = json.loads(project["background_manifest"])
            manifest["thumbnail_source"] = background_manifest.get("source")
            manifest["background_manifest"] = background_manifest
        except json.JSONDecodeError:
            manifest["background_manifest"] = project["background_manifest"]
    with open(paths["manifest"], "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)

    updates: dict[str, Any] = {
        "project_folder_path": folder,
        "expected_audio_filename": expected,
    }
    if project.get("project_folder_path") != folder or project.get("expected_audio_filename") != expected:
        _update_project_fields_raw(project_id, updates)
    return paths


def init_db() -> None:
    """Create or migrate the database without deleting existing project rows."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            genre TEXT NOT NULL,
            topic_prompt TEXT NOT NULL,
            draft_lyrics TEXT,
            final_lyrics TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            audio_file_path TEXT,
            thumbnail_mode TEXT DEFAULT 'gemini',
            video_file_path TEXT,
            error_log TEXT
        )
        """
    )
    _migrate_projects_table(cursor)
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS processed_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            absolute_path TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            moved_audio_path TEXT,
            project_id INTEGER,
            processed_at TEXT NOT NULL,
            UNIQUE(absolute_path, file_size)
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS unmatched_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_path TEXT NOT NULL,
            quarantine_path TEXT NOT NULL,
            original_filename TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            sidecar_path TEXT,
            status TEXT NOT NULL DEFAULT 'unassigned',
            assigned_project_id INTEGER,
            created_at TEXT NOT NULL,
            assigned_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()
    migrate_existing_project_folders()


def to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def create_project(topic_prompt: str, genre: str, language: str | None = None) -> dict[str, Any]:
    """Create an ideation project from trusted UI text fields."""
    conn = get_connection()
    cursor = conn.cursor()
    created_at = datetime.utcnow().isoformat()
    title = f"{genre} Project - {topic_prompt[:25]}..."

    cursor.execute(
        """
        INSERT INTO projects (title, genre, topic_prompt, status, created_at, language, thumbnail_mode)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (title, genre, topic_prompt, "ideation", created_at, language, "gemini"),
    )
    project_id = cursor.lastrowid
    conn.commit()

    cursor.execute("SELECT * FROM projects WHERE id = ?", (project_id,))
    project = to_dict(cursor.fetchone())
    conn.close()
    if project is None:
        raise RuntimeError("Project insert succeeded but lookup failed.")
    sync_project_artifacts(int(project["id"]))
    project = get_project(int(project["id"])) or project
    return project


def get_projects() -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM projects ORDER BY created_at DESC")
    projects = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return projects


def get_project(project_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM projects WHERE id = ?", (project_id,))
    project = to_dict(cursor.fetchone())
    conn.close()
    return project


def get_projects_by_status(statuses: list[str]) -> list[dict[str, Any]]:
    """Return projects whose current status is one of the requested recovery states."""
    if not statuses:
        return []
    placeholders = ", ".join("?" for _ in statuses)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT * FROM projects WHERE status IN ({placeholders}) ORDER BY created_at ASC",
        statuses,
    )
    projects = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return projects


def get_retrying_projects_due(now_iso: str) -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT * FROM projects
        WHERE status = 'retrying'
          AND next_retry_at IS NOT NULL
          AND next_retry_at <= ?
        ORDER BY next_retry_at ASC
        """,
        (now_iso,),
    )
    projects = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return projects


def set_project_retry_now(project_id: int) -> None:
    update_project_fields(
        project_id,
        status="retrying",
        retry_count=0,
        next_retry_at=datetime.utcnow().isoformat(),
    )


def update_project_fields(project_id: int, **fields: Any) -> None:
    """Update explicit project fields; callers must pass already-validated keys."""
    if not fields:
        return
    _update_project_fields_raw(project_id, fields)
    if set(fields) != {"project_folder_path", "expected_audio_filename"}:
        sync_project_artifacts(project_id)


def update_project_draft(project_id: int, draft_lyrics: str) -> None:
    update_project_fields(project_id, draft_lyrics=draft_lyrics, status="drafted")


def update_project_refine(project_id: int, final_lyrics: str, title: str | None = None) -> None:
    fields: dict[str, Any] = {
        "final_lyrics": final_lyrics,
        "lyria_prompt": final_lyrics,
        "status": "audio_pending",
    }
    if title:
        fields["title"] = title
    update_project_fields(project_id, **fields)


def update_project_metadata(
    project_id: int,
    youtube_title: str,
    youtube_description: str,
    youtube_tags: list[str] | str,
) -> None:
    """Persist YouTube metadata generated from final lyrics and project context."""
    if isinstance(youtube_tags, list):
        tags = ", ".join(tag.strip() for tag in youtube_tags if tag.strip())
    else:
        tags = youtube_tags
    update_project_fields(
        project_id,
        youtube_title=youtube_title,
        youtube_description=youtube_description,
        youtube_tags=tags,
    )


def update_project_status(
    project_id: int,
    status: str,
    error_log: str | None = None,
    audio_file_path: str | None = None,
    video_file_path: str | None = None,
    title: str | None = None,
    retry_stage: str | None = None,
    next_retry_at: str | None = None,
) -> None:
    fields: dict[str, Any] = {"status": status}
    if error_log is not None:
        fields["error_log"] = error_log
    if audio_file_path is not None:
        fields["audio_file_path"] = audio_file_path
    if video_file_path is not None:
        fields["video_file_path"] = video_file_path
    if title is not None:
        fields["title"] = title
    if retry_stage is not None:
        fields["retry_stage"] = retry_stage
    if next_retry_at is not None:
        fields["next_retry_at"] = next_retry_at
    update_project_fields(project_id, **fields)


def update_project_lyrics(
    project_id: int,
    draft_lyrics: str | None = None,
    final_lyrics: str | None = None,
) -> None:
    fields: dict[str, Any] = {}
    if draft_lyrics is not None:
        fields["draft_lyrics"] = draft_lyrics
    if final_lyrics is not None:
        fields["final_lyrics"] = final_lyrics
        fields["lyria_prompt"] = final_lyrics
    update_project_fields(project_id, **fields)


def clear_retry_state(project_id: int) -> None:
    update_project_fields(
        project_id,
        retry_count=0,
        next_retry_at=None,
        retry_stage=None,
        retry_source_path=None,
    )


def schedule_retry(
    project_id: int,
    retry_count: int,
    next_retry_at: str,
    retry_stage: str,
    error_log: str,
    retry_source_path: str | None = None,
) -> None:
    update_project_fields(
        project_id,
        status="retrying",
        retry_count=retry_count,
        next_retry_at=next_retry_at,
        retry_stage=retry_stage,
        retry_source_path=retry_source_path,
        error_log=error_log,
    )


def record_audio_ingestion(project_id: int, audio_path: str, duration_seconds: float) -> None:
    """Persist measured audio facts; duration must come from ffprobe."""
    update_project_fields(
        project_id,
        audio_file_path=audio_path,
        audio_duration_seconds=duration_seconds,
        status="video_processing",
        error_log="[0/6] Audio ingested and duration measured.",
    )


def record_transcript(project_id: int, words: list[dict[str, Any]]) -> None:
    """Cache word-level transcript JSON to avoid repeat transcription on re-render."""
    update_project_fields(project_id, transcript_json=json.dumps(words, ensure_ascii=False))


def record_visual_assets(
    project_id: int,
    thumbnail_path: str | None = None,
    background_manifest: dict[str, Any] | list[Any] | None = None,
) -> None:
    fields: dict[str, Any] = {}
    if thumbnail_path is not None:
        fields["thumbnail_path"] = thumbnail_path
    if background_manifest is not None:
        fields["background_manifest"] = json.dumps(background_manifest, ensure_ascii=False)
    update_project_fields(project_id, **fields)


def update_project_thumbnail_mode(project_id: int, thumbnail_mode: str) -> None:
    if thumbnail_mode not in {"gemini", "manual"}:
        raise ValueError("thumbnail_mode must be 'gemini' or 'manual'")
    update_project_fields(project_id, thumbnail_mode=thumbnail_mode)


def record_quality_gate(
    project_id: int,
    passed: bool,
    report: dict[str, Any] | str,
    video_path: str | None = None,
) -> None:
    """Move a project to completed only when self-review passes."""
    report_text = report if isinstance(report, str) else json.dumps(report, indent=2)
    fields: dict[str, Any] = {
        "quality_gate_passed": 1 if passed else 0,
        "quality_gate_report": report_text,
        "status": "completed" if passed else "needs_review",
        "error_log": "" if passed else report_text,
    }
    if video_path is not None:
        fields["video_file_path"] = video_path
    update_project_fields(project_id, **fields)


def get_pending_project() -> dict[str, Any] | None:
    """Return a pending project only when exactly one project is waiting for audio."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT * FROM projects
        WHERE status = 'audio_pending'
        ORDER BY created_at ASC
        """
    )
    rows = cursor.fetchall()
    conn.close()
    return to_dict(rows[0]) if len(rows) == 1 else None


def list_unmatched_files() -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT * FROM unmatched_files
        WHERE status = 'unassigned'
        ORDER BY created_at DESC
        """
    )
    rows = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return rows


def get_unmatched_file(unmatched_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM unmatched_files WHERE id = ?", (unmatched_id,))
    row = to_dict(cursor.fetchone())
    conn.close()
    return row


def record_unmatched_file(
    original_path: str,
    quarantine_path: str,
    original_filename: str,
    file_size: int,
    sidecar_path: str | None = None,
) -> dict[str, Any]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO unmatched_files
            (original_path, quarantine_path, original_filename, file_size, sidecar_path, status, created_at)
        VALUES (?, ?, ?, ?, ?, 'unassigned', ?)
        """,
        (
            os.path.abspath(original_path),
            os.path.abspath(quarantine_path),
            original_filename,
            file_size,
            sidecar_path,
            datetime.utcnow().isoformat(),
        ),
    )
    unmatched_id = cursor.lastrowid
    conn.commit()
    cursor.execute("SELECT * FROM unmatched_files WHERE id = ?", (unmatched_id,))
    row = to_dict(cursor.fetchone())
    conn.close()
    if row is None:
        raise RuntimeError("Unmatched file insert succeeded but lookup failed.")
    return row


def mark_unmatched_assigned(unmatched_id: int, project_id: int) -> None:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE unmatched_files
        SET status = 'assigned', assigned_project_id = ?, assigned_at = ?
        WHERE id = ?
        """,
        (project_id, datetime.utcnow().isoformat(), unmatched_id),
    )
    conn.commit()
    conn.close()


def processed_file_exists(absolute_path: str, file_size: int) -> bool:
    """Check whether a hot-folder event has already been accepted for processing."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM processed_files WHERE absolute_path = ? AND file_size = ? LIMIT 1",
        (os.path.abspath(absolute_path), file_size),
    )
    exists = cursor.fetchone() is not None
    conn.close()
    return exists


def get_processed_file_for_project(project_id: int) -> dict[str, Any] | None:
    """Return the latest recorded hot-folder ingestion for a project, if any."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT * FROM processed_files
        WHERE project_id = ?
        ORDER BY processed_at DESC
        LIMIT 1
        """,
        (project_id,),
    )
    row = cursor.fetchone()
    conn.close()
    return to_dict(row)


def mark_processed_file(
    absolute_path: str,
    file_size: int,
    moved_audio_path: str,
    project_id: int,
) -> None:
    """Record a successfully moved source file so duplicate Windows events no-op."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT OR IGNORE INTO processed_files
            (absolute_path, file_size, moved_audio_path, project_id, processed_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            os.path.abspath(absolute_path),
            file_size,
            moved_audio_path,
            project_id,
            datetime.utcnow().isoformat(),
        ),
    )
    conn.commit()
    conn.close()


def migrate_existing_project_folders() -> None:
    """Create per-project folders for existing rows and copy old flat artifacts when present."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM projects ORDER BY id ASC")
    projects = [dict(row) for row in cursor.fetchall()]
    conn.close()

    for project in projects:
        paths = sync_project_artifacts(int(project["id"]))
        project_id = int(project["id"])
        legacy_candidates = [
            (os.path.join(WORKSPACE_DIR, "audio", f"synthgrid_{project_id}.mp3"), paths["audio"], "audio_file_path"),
            (os.path.join(WORKSPACE_DIR, "audio", f"synthgrid_{project_id}.wav"), os.path.join(paths["folder"], "audio.wav"), "audio_file_path"),
            (os.path.join(WORKSPACE_DIR, "images", f"synthgrid_{project_id}.png"), paths["thumbnail"], "thumbnail_path"),
            (os.path.join(WORKSPACE_DIR, "videos", f"synthgrid_{project_id}.ass"), paths["subtitles"], None),
            (os.path.join(WORKSPACE_DIR, "videos", f"synthgrid_{project_id}.mp4"), paths["video"], "video_file_path"),
        ]
        updates: dict[str, Any] = {}
        for source, destination, field in legacy_candidates:
            if os.path.exists(source) and not os.path.exists(destination):
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                shutil.copy2(source, destination)
            if field and os.path.exists(destination) and not project.get(field):
                updates[field] = destination
        if updates:
            _update_project_fields_raw(project_id, updates)
            sync_project_artifacts(project_id)
