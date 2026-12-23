"""SQLite database helper for IC-FCSEE 2027 Digital Photo Experience Booth."""

import os
import sqlite3
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", "").strip() or BASE_DIR
DB_DIR = os.path.join(DATA_DIR, "database")
DB_PATH = os.path.join(DB_DIR, "conference.db")


def get_connection():
    """Return a SQLite connection with dictionary-like row access."""
    os.makedirs(DB_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Automatically create the database folder, file, photos table, and safe migrations."""
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS photos (
                id TEXT PRIMARY KEY,
                batch_id TEXT,
                participant_name TEXT NOT NULL,
                filename TEXT NOT NULL UNIQUE,
                frame_id TEXT NOT NULL,
                frame_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                archive_consent INTEGER NOT NULL DEFAULT 1,
                whatsapp_number TEXT DEFAULT ''
            )
            """
        )
        # Safe migrations for existing databases
        cols = [row[1] for row in conn.execute("PRAGMA table_info(photos)").fetchall()]
        if "batch_id" not in cols:
            conn.execute("ALTER TABLE photos ADD COLUMN batch_id TEXT")
        if "whatsapp_number" not in cols:
            conn.execute("ALTER TABLE photos ADD COLUMN whatsapp_number TEXT DEFAULT ''")
        conn.commit()


def save_photo(photo_id, participant_name, filename, frame_id, frame_name, archive_consent=True, batch_id=None, whatsapp_number=""):
    """Insert a generated photograph record into SQLite."""
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO photos (id, batch_id, participant_name, filename, frame_id, frame_name, created_at, archive_consent, whatsapp_number)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                photo_id,
                batch_id or photo_id,
                participant_name,
                filename,
                frame_id,
                frame_name,
                created_at,
                1 if archive_consent else 0,
                whatsapp_number or "",
            ),
        )
        conn.commit()
    return created_at


def update_photo_whatsapp(photo_id, whatsapp_number):
    """Update the WhatsApp number associated with a single photo."""
    with get_connection() as conn:
        conn.execute("UPDATE photos SET whatsapp_number = ? WHERE id = ?", (whatsapp_number, photo_id))
        conn.commit()


def update_batch_whatsapp(batch_id, whatsapp_number):
    """Update the WhatsApp number for every photo in a batch."""
    with get_connection() as conn:
        conn.execute(
            "UPDATE photos SET whatsapp_number = ? WHERE batch_id = ? OR id = ?",
            (whatsapp_number, batch_id, batch_id),
        )
        conn.commit()


def get_photo_by_id(photo_id):
    """Fetch a single photo record by its unique ID."""
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
    return dict(row) if row else None


def get_photos_by_batch(batch_id):
    """Fetch all photographs belonging to a multi-frame batch."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM photos
            WHERE batch_id = ? OR id = ?
            ORDER BY rowid ASC
            """,
            (batch_id, batch_id),
        ).fetchall()
    return [dict(r) for r in rows]


def get_all_photos(search_query="", frame_id=""):
    """Fetch every stored photograph (for Gallery and Admin), optionally filtered by name or frame."""
    conditions = []
    params = []
    if search_query:
        conditions.append("participant_name LIKE ?")
        params.append(f"%{search_query}%")
    if frame_id:
        conditions.append("frame_id = ?")
        params.append(frame_id)

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM photos
            {where_sql}
            ORDER BY created_at DESC, rowid DESC
            """,
            tuple(params),
        ).fetchall()
    return [dict(r) for r in rows]


def get_archived_photos(search_query=""):
    """Alias returning stored gallery photos for Admin dashboard."""
    return get_all_photos(search_query=search_query)


def get_stats():
    """Return total generated count and consented archive count."""
    with get_connection() as conn:
        total_generated = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        archived_count = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE archive_consent = 1"
        ).fetchone()[0]
    return {
        "total_generated": total_generated,
        "archived_count": archived_count,
    }


def delete_photo(photo_id):
    """Delete a photo record from SQLite and return the deleted record (if any)."""
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
        conn.commit()
    return dict(row)


def delete_batch(batch_id):
    """Delete all photo records in a batch and return the deleted rows."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM photos WHERE batch_id = ? OR id = ?",
            (batch_id, batch_id),
        ).fetchall()
        if not rows:
            return []
        conn.execute("DELETE FROM photos WHERE batch_id = ? OR id = ?", (batch_id, batch_id))
        conn.commit()
    return [dict(r) for r in rows]
