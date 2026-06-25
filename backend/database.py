import json
import os
import sqlite3
from datetime import datetime
from typing import Any


PROJECT_COLUMNS: dict[str, str] = {
    "audio_source": "TEXT DEFAULT 'gemini_lyria'",
    "audio_duration_seconds": "REAL",
    "lyria_prompt": "TEXT",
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
    conn.commit()
    conn.close()


def to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def create_project(topic_prompt: str, genre: str) -> dict[str, Any]:
    """Create an ideation project from trusted UI text fields."""
    conn = get_connection()
    cursor = conn.cursor()
    created_at = datetime.utcnow().isoformat()
    title = f"{genre} Project - {topic_prompt[:25]}..."

    cursor.execute(
        """
        INSERT INTO projects (title, genre, topic_prompt, status, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (title, genre, topic_prompt, "ideation", created_at),
    )
    project_id = cursor.lastrowid
    conn.commit()

    cursor.execute("SELECT * FROM projects WHERE id = ?", (project_id,))
    project = to_dict(cursor.fetchone())
    conn.close()
    if project is None:
        raise RuntimeError("Project insert succeeded but lookup failed.")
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


def update_project_fields(project_id: int, **fields: Any) -> None:
    """Update explicit project fields; callers must pass already-validated keys."""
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
    """Return the oldest project waiting for a manually generated audio file."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT * FROM projects
        WHERE status = 'audio_pending'
        ORDER BY created_at ASC
        LIMIT 1
        """
    )
    project = to_dict(cursor.fetchone())
    conn.close()
    return project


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
