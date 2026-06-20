import sqlite3
import os
from datetime import datetime

# DB helper function
def get_db_path():
    db_path = os.environ.get("DB_PATH")
    if not db_path:
        # Default to a local DB in the same directory
        dir_path = os.path.dirname(os.path.abspath(__file__))
        db_path = os.path.join(dir_path, "synthgrid.db")
    return db_path

def get_connection():
    db_path = get_db_path()
    # Ensure directory exists
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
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
    """)
    conn.commit()
    conn.close()

def to_dict(row):
    if row is None:
        return None
    return dict(row)

def create_project(topic_prompt, genre):
    conn = get_connection()
    cursor = conn.cursor()
    created_at = datetime.utcnow().isoformat()
    # Initial status is 'ideation'
    status = "ideation"
    # Create a simple default title from topic/genre
    title = f"{genre} Project - {topic_prompt[:25]}..."
    
    cursor.execute("""
        INSERT INTO projects (title, genre, topic_prompt, status, created_at)
        VALUES (?, ?, ?, ?, ?)
    """, (title, genre, topic_prompt, status, created_at))
    project_id = cursor.lastrowid
    conn.commit()
    
    cursor.execute("SELECT * FROM projects WHERE id = ?", (project_id,))
    project = to_dict(cursor.fetchone())
    conn.close()
    return project

def get_projects():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM projects ORDER BY created_at DESC")
    rows = cursor.fetchall()
    projects = [to_dict(r) for r in rows]
    conn.close()
    return projects

def get_project(project_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM projects WHERE id = ?", (project_id,))
    project = to_dict(cursor.fetchone())
    conn.close()
    return project

def update_project_draft(project_id, draft_lyrics):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE projects
        SET draft_lyrics = ?, status = 'drafted'
        WHERE id = ?
    """, (draft_lyrics, project_id))
    conn.commit()
    conn.close()

def update_project_refine(project_id, final_lyrics, title=None):
    conn = get_connection()
    cursor = conn.cursor()
    if title:
        cursor.execute("""
            UPDATE projects
            SET final_lyrics = ?, title = ?, status = 'audio_pending'
            WHERE id = ?
        """, (final_lyrics, title, project_id))
    else:
        cursor.execute("""
            UPDATE projects
            SET final_lyrics = ?, status = 'audio_pending'
            WHERE id = ?
        """, (final_lyrics, project_id))
    conn.commit()
    conn.close()

def update_project_status(project_id, status, error_log=None, audio_file_path=None, video_file_path=None, title=None):
    conn = get_connection()
    cursor = conn.cursor()
    
    updates = []
    params = []
    
    updates.append("status = ?")
    params.append(status)
    
    if error_log is not None:
        updates.append("error_log = ?")
        params.append(error_log)
    if audio_file_path is not None:
        updates.append("audio_file_path = ?")
        params.append(audio_file_path)
    if video_file_path is not None:
        updates.append("video_file_path = ?")
        params.append(video_file_path)
    if title is not None:
        updates.append("title = ?")
        params.append(title)
        
    params.append(project_id)
    
    query = f"UPDATE projects SET {', '.join(updates)} WHERE id = ?"
    cursor.execute(query, params)
    conn.commit()
    conn.close()

def get_pending_project():
    """Gets the oldest 'audio_pending' project that we can associate with a newly discovered audio file."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM projects 
        WHERE status = 'audio_pending' 
        ORDER BY created_at ASC 
        LIMIT 1
    """)
    row = cursor.fetchone()
    project = to_dict(row)
    conn.close()
    return project

def update_project_lyrics(project_id, draft_lyrics=None, final_lyrics=None):
    conn = get_connection()
    cursor = conn.cursor()
    updates = []
    params = []
    if draft_lyrics is not None:
        updates.append("draft_lyrics = ?")
        params.append(draft_lyrics)
    if final_lyrics is not None:
        updates.append("final_lyrics = ?")
        params.append(final_lyrics)
    if updates:
        params.append(project_id)
        query = f"UPDATE projects SET {', '.join(updates)} WHERE id = ?"
        cursor.execute(query, params)
        conn.commit()
    conn.close()
