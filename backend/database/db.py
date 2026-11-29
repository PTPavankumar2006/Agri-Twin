"""
AgriTwin-RAG Database & Multi-Tenant Persistence Layer (database/db.py)
Manages SQLite database tables for Farmers, Farms, Disease History, and Feedback.
Uses secure Werkzeug password hashing (scrypt / pbkdf2) and parameterized SQL queries.
"""

import os
import sqlite3
import datetime
import secrets
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
from werkzeug.security import generate_password_hash, check_password_hash

DB_DIR = Path(__file__).resolve().parent
DB_PATH = DB_DIR / "agritwin.db"

def get_db_connection() -> sqlite3.Connection:
    """Create and return a row-mapped SQLite database connection."""
    DB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def init_db():
    """Initialize database tables without creating demo farmers or farms."""
    conn = get_db_connection()
    try:
        with conn:
            # 1. Farmers Table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS farmers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    email TEXT UNIQUE,
                    mobile TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    supabase_user_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            farmer_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(farmers)")
            }
            if "supabase_user_id" not in farmer_columns:
                conn.execute("ALTER TABLE farmers ADD COLUMN supabase_user_id TEXT")
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_farmers_supabase_user_id
                ON farmers(supabase_user_id)
            """)

            # 2. Farms Table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS farms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    farmer_id INTEGER NOT NULL,
                    farm_name TEXT NOT NULL,
                    latitude REAL NOT NULL,
                    longitude REAL NOT NULL,
                    place_name TEXT,
                    locality TEXT,
                    district TEXT,
                    state TEXT,
                    country TEXT DEFAULT 'India',
                    crop TEXT NOT NULL,
                    crop_variety TEXT,
                    growth_stage TEXT,
                    farm_area REAL,
                    planting_date TEXT,
                    irrigation_method TEXT,
                    soil_type TEXT,
                    is_active INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE
                )
            """)

            # 3. Crop Disease History
            conn.execute("""
                CREATE TABLE IF NOT EXISTS disease_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    farmer_id INTEGER NOT NULL,
                    farm_id INTEGER,
                    image_filename TEXT,
                    crop_name TEXT,
                    prediction TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    advisory TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE,
                    FOREIGN KEY (farm_id) REFERENCES farms (id) ON DELETE SET NULL
                )
            """)

            # 4. Farmer Feedback
            conn.execute("""
                CREATE TABLE IF NOT EXISTS farmer_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    farmer_id INTEGER NOT NULL,
                    farm_id INTEGER,
                    advisory_id TEXT,
                    advisory_type TEXT,
                    action TEXT NOT NULL,
                    feedback_notes TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE,
                    FOREIGN KEY (farm_id) REFERENCES farms (id) ON DELETE SET NULL
                )
            """)

            # 5. Farm Reports
            conn.execute("""
                CREATE TABLE IF NOT EXISTS farm_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    farmer_id INTEGER NOT NULL,
                    farm_id INTEGER,
                    report_title TEXT NOT NULL,
                    report_type TEXT,
                    summary TEXT,
                    report_payload TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE,
                    FOREIGN KEY (farm_id) REFERENCES farms (id) ON DELETE SET NULL
                )
            """)

            # 6. Soil Measurements (Measured / External / Estimated per farm)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS soil_measurements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    farmer_id INTEGER,
                    farm_id INTEGER NOT NULL,
                    ph REAL,
                    moisture REAL,
                    soil_temperature REAL,
                    ec REAL,
                    organic_carbon REAL,
                    nitrogen REAL,
                    phosphorus REAL,
                    potassium REAL,
                    sand REAL,
                    silt REAL,
                    clay REAL,
                    cec REAL,
                    bulk_density REAL,
                    texture_class TEXT,
                    depth TEXT DEFAULT '0-5 cm',
                    source_type TEXT NOT NULL DEFAULT 'external',
                    source_name TEXT NOT NULL DEFAULT 'ISRIC SoilGrids 2.0',
                    collected_at TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE,
                    FOREIGN KEY (farm_id) REFERENCES farms (id) ON DELETE CASCADE
                )
            """)

            # 7. Satellite Observations (Genuine Sentinel-2 L2A passes per farm)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS satellite_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    farmer_id INTEGER,
                    farm_id INTEGER NOT NULL,
                    item_id TEXT NOT NULL,
                    ndvi REAL NOT NULL,
                    red_band TEXT DEFAULT 'B04',
                    nir_band TEXT DEFAULT 'B08',
                    red_reflectance REAL,
                    nir_reflectance REAL,
                    acquisition_date TEXT NOT NULL,
                    acquisition_datetime TEXT,
                    cloud_percentage REAL,
                    vegetation_condition TEXT,
                    samples_count INTEGER,
                    spatial_resolution TEXT DEFAULT '10 m',
                    preview_url TEXT,
                    bbox_json TEXT,
                    source TEXT DEFAULT 'Sentinel-2 Level-2A',
                    retrieval_timestamp TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (farm_id, item_id),
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE,
                    FOREIGN KEY (farm_id) REFERENCES farms (id) ON DELETE CASCADE
                )
            """)

            # 8. Risk Assessments (Persisted Biophysical Risk Engine runs per farm)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS risk_assessments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    farmer_id INTEGER,
                    farm_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    irrigation_level TEXT,
                    irrigation_score REAL,
                    crop_stress_level TEXT,
                    crop_stress_score REAL,
                    disease_level TEXT,
                    disease_score REAL,
                    overall_level TEXT,
                    overall_score REAL,
                    factors_json TEXT,
                    data_used_json TEXT,
                    missing_inputs_json TEXT,
                    risk_results_json TEXT,
                    model_version TEXT DEFAULT 'v1.0',
                    assessed_at TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE,
                    FOREIGN KEY (farm_id) REFERENCES farms (id) ON DELETE CASCADE
                )
            """)

            # 9. RAG Conversations & Messages (Persistent per-farmer chat threads)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS rag_conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    farmer_id INTEGER NOT NULL,
                    farm_id INTEGER,
                    title TEXT NOT NULL DEFAULT 'Agricultural Consultation',
                    language TEXT DEFAULT 'en',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE,
                    FOREIGN KEY (farm_id) REFERENCES farms (id) ON DELETE SET NULL
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS rag_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id INTEGER NOT NULL,
                    farmer_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    language TEXT DEFAULT 'en',
                    routing_strategy TEXT,
                    intents_json TEXT,
                    sources_json TEXT,
                    data_sources_json TEXT,
                    freshness_json TEXT,
                    farm_context_snapshot TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (conversation_id) REFERENCES rag_conversations (id) ON DELETE CASCADE,
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE
                )
            """)

            # Backward-compatible migrations for existing databases.
            farm_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(farms)").fetchall()
            }
            migrations = {
                "season": "ALTER TABLE farms ADD COLUMN season TEXT",
                "expected_harvest_date": "ALTER TABLE farms ADD COLUMN expected_harvest_date TEXT",
                "boundary_json": "ALTER TABLE farms ADD COLUMN boundary_json TEXT",
            }
            for column_name, statement in migrations.items():
                if column_name not in farm_columns:
                    conn.execute(statement)

            disease_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(disease_history)").fetchall()
            }
            disease_migrations = {
                "model_name": "ALTER TABLE disease_history ADD COLUMN model_name TEXT",
                "model_version": "ALTER TABLE disease_history ADD COLUMN model_version TEXT",
                "top_predictions_json": "ALTER TABLE disease_history ADD COLUMN top_predictions_json TEXT",
                "gradcam_image": "ALTER TABLE disease_history ADD COLUMN gradcam_image TEXT",
                "image_width": "ALTER TABLE disease_history ADD COLUMN image_width INTEGER",
                "image_height": "ALTER TABLE disease_history ADD COLUMN image_height INTEGER",
            }
            for column_name, statement in disease_migrations.items():
                if column_name not in disease_columns:
                    conn.execute(statement)

            report_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(farm_reports)").fetchall()
            }
            report_migrations = {
                "conversation_id": "ALTER TABLE farm_reports ADD COLUMN conversation_id INTEGER",
                "source_references": "ALTER TABLE farm_reports ADD COLUMN source_references TEXT",
                "file_format": "ALTER TABLE farm_reports ADD COLUMN file_format TEXT DEFAULT 'pdf,docx'",
                "file_location": "ALTER TABLE farm_reports ADD COLUMN file_location TEXT",
                "report_status": "ALTER TABLE farm_reports ADD COLUMN report_status TEXT DEFAULT 'generated'",
                "generated_at": "ALTER TABLE farm_reports ADD COLUMN generated_at TEXT",
            }
            for column_name, statement in report_migrations.items():
                if column_name not in report_columns:
                    conn.execute(statement)

            farmer_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(farmers)").fetchall()
            }
            farmer_migrations = {
                "last_login_at": "ALTER TABLE farmers ADD COLUMN last_login_at TEXT",
                "account_status": "ALTER TABLE farmers ADD COLUMN account_status TEXT DEFAULT 'active'",
            }
            for column_name, statement in farmer_migrations.items():
                if column_name not in farmer_columns:
                    conn.execute(statement)

            # 10. Login Activity Table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS login_activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    farmer_id INTEGER NOT NULL,
                    identifier TEXT,
                    ip_address TEXT,
                    user_agent TEXT,
                    status TEXT NOT NULL DEFAULT 'success',
                    logged_in_at TEXT NOT NULL,
                    FOREIGN KEY (farmer_id) REFERENCES farmers (id) ON DELETE CASCADE
                )
            """)
    finally:
        conn.close()

# =============================================================================
# Farmer Operations
# =============================================================================

def create_farmer(name: str, mobile: str, password: str, email: Optional[str] = None) -> Dict[str, Any]:
    """Register a new farmer with hashed password and validations."""
    name = (name or "").strip()
    mobile = (mobile or "").strip()
    email = (email or "").strip().lower() or None

    if not name:
        return {"success": False, "error": "Full name is required."}
    if not mobile or len(mobile) < 10:
        return {"success": False, "error": "A valid 10-digit mobile number is required."}
    if not password or len(password) < 6:
        return {"success": False, "error": "Password must be at least 6 characters long."}

    password_hash = generate_password_hash(password)
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            # Check duplicate mobile
            cursor.execute("SELECT id FROM farmers WHERE mobile = ?", (mobile,))
            if cursor.fetchone():
                return {"success": False, "error": "An account with this mobile number already exists."}

            # Check duplicate email if provided
            if email:
                cursor.execute("SELECT id FROM farmers WHERE email = ?", (email,))
                if cursor.fetchone():
                    return {"success": False, "error": "An account with this email address already exists."}

            cursor.execute("""
                INSERT INTO farmers (name, email, mobile, password_hash)
                VALUES (?, ?, ?, ?)
            """, (name, email, mobile, password_hash))
            farmer_id = cursor.lastrowid

            return {
                "success": True,
                "farmer": {
                    "id": farmer_id,
                    "name": name,
                    "mobile": mobile,
                    "email": email,
                }
            }
    except sqlite3.IntegrityError as e:
        return {"success": False, "error": f"Account registration error: {str(e)}"}
    finally:
        conn.close()


def sync_supabase_farmer(
    supabase_user_id: str,
    name: str,
    email: str,
    mobile: Optional[str] = None,
) -> Dict[str, Any]:
    """Map a verified Supabase identity to the local farmer profile."""
    supabase_user_id = (supabase_user_id or "").strip()
    name = (name or "").strip()
    email = (email or "").strip().lower()
    mobile = (mobile or "").strip()
    if not supabase_user_id or not email:
        return {"success": False, "error": "Supabase did not return a valid user identity."}

    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, name, email, mobile FROM farmers WHERE supabase_user_id = ?",
                (supabase_user_id,),
            )
            row = cursor.fetchone()
            if row:
                return {"success": True, "farmer": dict(row)}

            cursor.execute(
                "SELECT id, name, email, mobile, supabase_user_id FROM farmers WHERE LOWER(email) = ?",
                (email,),
            )
            row = cursor.fetchone()
            if row:
                if row["supabase_user_id"] and row["supabase_user_id"] != supabase_user_id:
                    return {"success": False, "error": "This email is already linked to another account."}
                conn.execute(
                    "UPDATE farmers SET supabase_user_id = ? WHERE id = ?",
                    (supabase_user_id, row["id"]),
                )
                return {
                    "success": True,
                    "farmer": {
                        "id": row["id"],
                        "name": row["name"],
                        "email": row["email"],
                        "mobile": row["mobile"],
                    },
                }

            if not name or not mobile or len(mobile) < 10:
                return {
                    "success": False,
                    "error": "Farmer name and a valid mobile number are required to create the local profile.",
                }
            cursor.execute("SELECT id FROM farmers WHERE mobile = ?", (mobile,))
            if cursor.fetchone():
                return {"success": False, "error": "This mobile number is already linked to another account."}

            # Supabase owns the password; this random, unusable local hash only
            # satisfies the legacy SQLite schema for farmer profiles.
            password_hash = generate_password_hash(secrets.token_urlsafe(48))
            cursor.execute(
                """
                INSERT INTO farmers (name, email, mobile, password_hash, supabase_user_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (name, email, mobile, password_hash, supabase_user_id),
            )
            farmer_id = cursor.lastrowid
            return {
                "success": True,
                "farmer": {
                    "id": farmer_id,
                    "name": name,
                    "email": email,
                    "mobile": mobile,
                },
            }
    except sqlite3.IntegrityError:
        return {"success": False, "error": "This Supabase account is already linked to a farmer profile."}
    finally:
        conn.close()


def authenticate_farmer(
    identifier: str,
    password: str,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> Dict[str, Any]:
    """Authenticate a farmer via email or mobile number and verify password hash."""
    ident = (identifier or "").strip()
    if not ident or not password:
        return {"success": False, "error": "Please enter your mobile/email and password."}

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, name, email, mobile, password_hash, created_at, updated_at,
                   COALESCE(account_status, 'active') AS account_status
            FROM farmers
            WHERE mobile = ? OR LOWER(email) = LOWER(?)
        """, (ident, ident))
        row = cursor.fetchone()

        if not row:
            return {"success": False, "error": "Invalid credentials. Please check your mobile/email."}

        if not check_password_hash(row["password_hash"], password):
            return {"success": False, "error": "Incorrect password. Please try again."}

        now_iso = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        with conn:
            conn.execute(
                "UPDATE farmers SET last_login_at = ? WHERE id = ?",
                (now_iso, row["id"]),
            )
            conn.execute(
                """
                INSERT INTO login_activity (farmer_id, identifier, ip_address, user_agent, status, logged_in_at)
                VALUES (?, ?, ?, ?, 'success', ?)
                """,
                (row["id"], ident, ip_address, (user_agent or "")[:180], now_iso),
            )

        farmer_dict = {
            "id": row["id"],
            "name": row["name"],
            "email": row["email"],
            "mobile": row["mobile"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_login_at": now_iso,
            "account_status": row["account_status"] or "active",
        }
        return {"success": True, "farmer": farmer_dict}
    finally:
        conn.close()


def get_farmer_by_id(farmer_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve farmer profile by ID (without exposing password hash)."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, name, email, mobile, created_at, updated_at, last_login_at,
                   COALESCE(account_status, 'active') AS account_status
            FROM farmers
            WHERE id = ?
        """, (farmer_id,))
        row = cursor.fetchone()
        if row:
            return dict(row)
        return None
    finally:
        conn.close()


def update_farmer_account(
    farmer_id: int,
    name: str,
    email: Optional[str] = None,
    mobile: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate and update authenticated farmer account profile fields."""
    import re

    clean_name = (name or "").strip()
    clean_email = (email or "").strip().lower() or None
    clean_mobile = re.sub(r"[\s\-()]+", "", (mobile or "").strip())
    if clean_mobile.startswith("+91") and len(clean_mobile) == 13:
        clean_mobile = clean_mobile[3:]

    if not clean_name or len(clean_name) < 2:
        return {"success": False, "error": "Full name must be at least 2 characters long."}
    if clean_email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", clean_email):
        return {"success": False, "error": "Please provide a valid email address."}
    if clean_mobile and not re.match(r"^[0-9]{10,15}$", clean_mobile):
        return {"success": False, "error": "Please provide a valid 10 to 15 digit phone number."}

    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, mobile, email FROM farmers WHERE id = ?", (farmer_id,))
        existing = cur.fetchone()
        if not existing:
            return {"success": False, "error": "Account record not found."}

        target_mobile = clean_mobile if clean_mobile else existing["mobile"]
        if not target_mobile:
            return {"success": False, "error": "Phone number cannot be empty for this account."}

        if clean_email:
            cur.execute("SELECT id FROM farmers WHERE LOWER(email) = LOWER(?) AND id != ?", (clean_email, farmer_id))
            if cur.fetchone():
                return {"success": False, "error": "Another account is already using that email address."}

        cur.execute("SELECT id FROM farmers WHERE mobile = ? AND id != ?", (target_mobile, farmer_id))
        if cur.fetchone():
            return {"success": False, "error": "Another account is already using that phone number."}

        with conn:
            conn.execute(
                """
                UPDATE farmers
                SET name = ?, email = ?, mobile = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (clean_name, clean_email, target_mobile, farmer_id),
            )
        updated = get_farmer_by_id(farmer_id)
        return {"success": True, "farmer": updated}
    finally:
        conn.close()


def change_farmer_password(farmer_id: int, current_password: str, new_password: str) -> Dict[str, Any]:
    """Verify current password and securely update password hash."""
    if not current_password:
        return {"success": False, "error": "Current password is required."}
    if not new_password or len(new_password) < 6:
        return {"success": False, "error": "New password must be at least 6 characters long."}
    if current_password == new_password:
        return {"success": False, "error": "New password must be different from your current password."}

    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT password_hash FROM farmers WHERE id = ?", (farmer_id,))
        row = cur.fetchone()
        if not row:
            return {"success": False, "error": "Account not found."}
        if not check_password_hash(row["password_hash"], current_password):
            return {"success": False, "error": "Current password is incorrect."}

        new_hash = generate_password_hash(new_password)
        with conn:
            conn.execute(
                "UPDATE farmers SET password_hash = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_hash, farmer_id),
            )
        return {"success": True, "message": "Password updated successfully."}
    finally:
        conn.close()


def get_farmer_login_activity(farmer_id: int, limit: int = 10) -> List[Dict[str, Any]]:
    """Return genuine recorded login history for the authenticated farmer."""
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, identifier, ip_address, user_agent, status, logged_in_at
            FROM login_activity
            WHERE farmer_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (farmer_id, limit),
        )
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def get_farmer_recent_activity(farmer_id: int, limit: int = 10) -> List[Dict[str, Any]]:
    """Aggregate real chronological application records for the farmer's Dashboard activity feed."""
    events: List[Dict[str, Any]] = []
    conn = get_db_connection()
    try:
        cur = conn.cursor()

        # 1. Recent RAG Conversations
        cur.execute(
            """
            SELECT id, title, updated_at, created_at
            FROM rag_conversations
            WHERE farmer_id = ?
            ORDER BY id DESC
            LIMIT 5
            """,
            (farmer_id,),
        )
        for r in cur.fetchall():
            events.append({
                "type": "RAG Conversation",
                "title": r["title"] or "Agronomic Consultation",
                "description": f"AI consultation thread #{r['id']}",
                "timestamp": r["updated_at"] or r["created_at"],
                "url": f"assistant.html?conversation_id={r['id']}",
                "icon": "fa-robot",
            })

        # 2. Recently Generated Reports
        cur.execute(
            """
            SELECT id, report_title, generated_at, created_at
            FROM farm_reports
            WHERE farmer_id = ?
            ORDER BY id DESC
            LIMIT 5
            """,
            (farmer_id,),
        )
        for r in cur.fetchall():
            events.append({
                "type": "Farm Report",
                "title": r["report_title"] or f"Report RPT-{r['id']:04d}",
                "description": "Chat-based report saved for PDF & DOCX download",
                "timestamp": r["generated_at"] or r["created_at"],
                "url": "reports.html",
                "icon": "fa-file-alt",
            })

        # 3. Recent Crop Disease Scans
        cur.execute(
            """
            SELECT id, crop_name, prediction, confidence, created_at
            FROM disease_history
            WHERE farmer_id = ?
            ORDER BY id DESC
            LIMIT 5
            """,
            (farmer_id,),
        )
        for r in cur.fetchall():
            conf_pct = round(float(r["confidence"] or 0.0) * 100.0, 1)
            events.append({
                "type": "Disease Scan",
                "title": f"{r['crop_name'] or 'Rice'}: {r['prediction']}",
                "description": f"Image classifier confidence {conf_pct}%",
                "timestamp": r["created_at"],
                "url": "crop-disease.html",
                "icon": "fa-virus",
            })

        # 4. Recent Risk Assessments
        cur.execute(
            """
            SELECT id, overall_level, overall_score, assessed_at, created_at
            FROM risk_assessments
            WHERE farmer_id = ?
            ORDER BY id DESC
            LIMIT 5
            """,
            (farmer_id,),
        )
        for r in cur.fetchall():
            score_txt = f" ({round(float(r['overall_score']), 1)}/100)" if r["overall_score"] is not None else ""
            events.append({
                "type": "Risk Assessment",
                "title": f"Overall Risk: {r['overall_level'] or 'Evaluated'}{score_txt}",
                "description": "Biophysical farm risk model execution",
                "timestamp": r["assessed_at"] or r["created_at"],
                "url": "prediction.html",
                "icon": "fa-shield-alt",
            })

        # 5. Recent Satellite Observations
        cur.execute(
            """
            SELECT id, ndvi, acquisition_date, retrieval_timestamp, created_at
            FROM satellite_observations
            WHERE farmer_id = ?
            ORDER BY id DESC
            LIMIT 5
            """,
            (farmer_id,),
        )
        for r in cur.fetchall():
            ndvi_val = f"{float(r['ndvi']):.4f}" if r["ndvi"] is not None else "--"
            events.append({
                "type": "Satellite Pass",
                "title": f"Sentinel-2 NDVI {ndvi_val}",
                "description": f"Observation date {r['acquisition_date']}",
                "timestamp": r["retrieval_timestamp"] or r["created_at"],
                "url": "satellite.html",
                "icon": "fa-satellite",
            })

        events.sort(key=lambda item: str(item.get("timestamp") or ""), reverse=True)
        return events[:limit]
    finally:
        conn.close()


# =============================================================================
# Farm Operations (Multi-Tenant Farm Profiles)
# =============================================================================

def create_or_update_farm(
    farmer_id: int,
    farm_name: str,
    latitude: float,
    longitude: float,
    crop: str,
    crop_variety: Optional[str] = None,
    growth_stage: Optional[str] = None,
    farm_area: Optional[float] = None,
    place_name: Optional[str] = None,
    locality: Optional[str] = None,
    district: Optional[str] = None,
    state: Optional[str] = None,
    country: str = "India",
    planting_date: Optional[str] = None,
    irrigation_method: Optional[str] = None,
    soil_type: Optional[str] = None,
    season: Optional[str] = None,
    expected_harvest_date: Optional[str] = None,
    farm_id: Optional[int] = None,
    boundary_json: Optional[str] = None,
    create_new: bool = False,
) -> Dict[str, Any]:
    """Create or update a farmer's farm profile and set it active."""
    farm_name = (farm_name or "").strip()
    crop = (crop or "").strip()
    if not farm_name:
        return {"success": False, "error": "Farm name is required."}
    if not crop:
        return {"success": False, "error": "Crop name is required."}

    try:
        lat_val = float(latitude)
        lon_val = float(longitude)
        area_val = float(farm_area) if farm_area is not None else 0.0
    except (ValueError, TypeError):
        return {"success": False, "error": "Latitude, longitude, and farm area must be valid numbers."}

    if not (-90.0 <= lat_val <= 90.0 and -180.0 <= lon_val <= 180.0):
        return {"success": False, "error": "Coordinates are outside valid geographical bounds."}
    if area_val <= 0:
        return {"success": False, "error": "Farm area must be greater than zero."}

    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            existing = None
            if not create_new:
                if farm_id is not None:
                    cursor.execute("SELECT id, boundary_json FROM farms WHERE id = ? AND farmer_id = ?", (farm_id, farmer_id))
                    existing = cursor.fetchone()
                else:
                    cursor.execute("SELECT id, boundary_json FROM farms WHERE farmer_id = ? AND is_active = 1 ORDER BY id DESC LIMIT 1", (farmer_id,))
                    existing = cursor.fetchone()

            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            if existing:
                target_farm_id = existing["id"]
                resolved_boundary = boundary_json if boundary_json is not None else existing["boundary_json"]
                cursor.execute("UPDATE farms SET is_active = 0 WHERE farmer_id = ? AND id != ?", (farmer_id, target_farm_id))
                cursor.execute("""
                    UPDATE farms
                    SET farm_name = ?, latitude = ?, longitude = ?, place_name = ?,
                        locality = ?, district = ?, state = ?, country = ?,
                        crop = ?, crop_variety = ?, growth_stage = ?, farm_area = ?,
                        planting_date = ?, irrigation_method = ?, soil_type = ?,
                        season = ?, expected_harvest_date = ?, boundary_json = ?,
                        is_active = 1, updated_at = ?
                    WHERE id = ? AND farmer_id = ?
                """, (
                    farm_name, lat_val, lon_val, place_name,
                    locality, district, state, country,
                    crop, crop_variety, growth_stage, area_val,
                    planting_date, irrigation_method, soil_type, season, expected_harvest_date,
                    resolved_boundary, now_str, target_farm_id, farmer_id
                ))
            else:
                cursor.execute("UPDATE farms SET is_active = 0 WHERE farmer_id = ?", (farmer_id,))
                cursor.execute("""
                    INSERT INTO farms (
                        farmer_id, farm_name, latitude, longitude, place_name,
                        locality, district, state, country, crop, crop_variety,
                        growth_stage, farm_area, planting_date, irrigation_method,
                        soil_type, season, expected_harvest_date, boundary_json,
                        is_active, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """, (
                    farmer_id, farm_name, lat_val, lon_val, place_name,
                    locality, district, state, country, crop, crop_variety,
                    growth_stage, area_val, planting_date, irrigation_method,
                    soil_type, season, expected_harvest_date, boundary_json, now_str, now_str
                ))
                target_farm_id = cursor.lastrowid
                resolved_boundary = boundary_json

            return {
                "success": True,
                "farm": {
                    "id": target_farm_id,
                    "farmer_id": farmer_id,
                    "farm_name": farm_name,
                    "latitude": lat_val,
                    "longitude": lon_val,
                    "place_name": place_name,
                    "locality": locality,
                    "district": district,
                    "state": state,
                    "country": country,
                    "crop": crop,
                    "crop_variety": crop_variety,
                    "growth_stage": growth_stage,
                    "farm_area": area_val,
                    "planting_date": planting_date,
                    "irrigation_method": irrigation_method,
                    "soil_type": soil_type,
                    "season": season,
                    "expected_harvest_date": expected_harvest_date,
                    "boundary_json": resolved_boundary,
                    "is_active": 1,
                }
            }
    except Exception as e:
        return {"success": False, "error": f"Failed to save farm profile: {str(e)}"}
    finally:
        conn.close()


def get_farm_by_farmer_id(farmer_id: int) -> Optional[Dict[str, Any]]:
    """Get the active farm profile for a given farmer. It never creates a synthetic farm."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, farmer_id, farm_name, latitude, longitude, place_name,
                   locality, district, state, country, crop, crop_variety,
                   growth_stage, farm_area, planting_date, irrigation_method,
                   soil_type, season, expected_harvest_date, boundary_json,
                   is_active, created_at, updated_at
            FROM farms
            WHERE farmer_id = ? AND is_active = 1
            ORDER BY id DESC
            LIMIT 1
        """, (farmer_id,))
        row = cursor.fetchone()
        if row:
            return dict(row)

        # Fallback if farmer has farms but none marked active
        cursor.execute("""
            SELECT id, farmer_id, farm_name, latitude, longitude, place_name,
                   locality, district, state, country, crop, crop_variety,
                   growth_stage, farm_area, planting_date, irrigation_method,
                   soil_type, season, expected_harvest_date, boundary_json,
                   is_active, created_at, updated_at
            FROM farms
            WHERE farmer_id = ?
            ORDER BY id DESC
            LIMIT 1
        """, (farmer_id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_farms_by_farmer_id(farmer_id: int) -> List[Dict[str, Any]]:
    """List all farms owned by a farmer."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, farmer_id, farm_name, latitude, longitude, place_name,
                   locality, district, state, country, crop, crop_variety,
                   growth_stage, farm_area, planting_date, irrigation_method,
                   soil_type, season, expected_harvest_date, boundary_json,
                   is_active, created_at, updated_at
            FROM farms
            WHERE farmer_id = ?
            ORDER BY is_active DESC, id DESC
        """, (farmer_id,))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def get_farm_by_id(farmer_id: int, farm_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve a specific farm owned by the farmer."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, farmer_id, farm_name, latitude, longitude, place_name,
                   locality, district, state, country, crop, crop_variety,
                   growth_stage, farm_area, planting_date, irrigation_method,
                   soil_type, season, expected_harvest_date, boundary_json,
                   is_active, created_at, updated_at
            FROM farms
            WHERE id = ? AND farmer_id = ?
        """, (farm_id, farmer_id))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def set_active_farm(farmer_id: int, farm_id: int) -> Optional[Dict[str, Any]]:
    """Switch the farmer's active farm."""
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM farms WHERE id = ? AND farmer_id = ?", (farm_id, farmer_id))
            if not cursor.fetchone():
                return None
            cursor.execute("UPDATE farms SET is_active = 0 WHERE farmer_id = ?", (farmer_id,))
            cursor.execute("UPDATE farms SET is_active = 1, updated_at = ? WHERE id = ? AND farmer_id = ?", (
                datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), farm_id, farmer_id
            ))
        return get_farm_by_id(farmer_id, farm_id)
    finally:
        conn.close()


def update_farm_boundary(farmer_id: int, farm_id: int, boundary_json: Optional[str]) -> bool:
    """Persist farm polygon boundary GeoJSON/coordinates for a farm."""
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE farms SET boundary_json = ?, updated_at = ? WHERE id = ? AND farmer_id = ?",
                (boundary_json, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), farm_id, farmer_id),
            )
            return cursor.rowcount > 0
    finally:
        conn.close()


# =============================================================================
# Disease & Feedback History Operations
# =============================================================================

def save_disease_record(
    farmer_id: int,
    farm_id: Optional[int],
    image_filename: str,
    crop_name: str,
    prediction: str,
    confidence: float,
    advisory: Optional[str] = None,
    model_name: Optional[str] = None,
    model_version: Optional[str] = None,
    top_predictions_json: Optional[str] = None,
    gradcam_image: Optional[str] = None,
    image_width: Optional[int] = None,
    image_height: Optional[int] = None,
) -> int:
    """Record an image diagnosis event under the farmer's account."""
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO disease_history (
                    farmer_id, farm_id, image_filename, crop_name, prediction, confidence,
                    advisory, model_name, model_version, top_predictions_json, gradcam_image,
                    image_width, image_height
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                farmer_id, farm_id, image_filename, crop_name, prediction, confidence,
                advisory, model_name, model_version, top_predictions_json, gradcam_image,
                image_width, image_height
            ))
            return cursor.lastrowid
    finally:
        conn.close()


def get_farmer_disease_history(farmer_id: int, limit: int = 20, farm_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Retrieve historical disease observations for the authenticated farmer (optionally scoped to farm_id)."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        if farm_id is not None:
            cursor.execute("""
                SELECT id, farmer_id, farm_id, image_filename, crop_name, prediction, confidence,
                       advisory, model_name, model_version, top_predictions_json, gradcam_image,
                       image_width, image_height, created_at
                FROM disease_history
                WHERE farmer_id = ? AND farm_id = ?
                ORDER BY id DESC
                LIMIT ?
            """, (farmer_id, farm_id, limit))
        else:
            cursor.execute("""
                SELECT id, farmer_id, farm_id, image_filename, crop_name, prediction, confidence,
                       advisory, model_name, model_version, top_predictions_json, gradcam_image,
                       image_width, image_height, created_at
                FROM disease_history
                WHERE farmer_id = ?
                ORDER BY id DESC
                LIMIT ?
            """, (farmer_id, limit))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def save_soil_measurement(
    farm_id: int,
    farmer_id: Optional[int],
    soil_data: Dict[str, Any],
    source_type: str = "external",
    source_name: str = "ISRIC SoilGrids 2.0",
    collected_at: Optional[str] = None,
) -> int:
    """Persist a farm soil measurement record (measured sensor/lab or external gridded)."""
    ts = collected_at or datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO soil_measurements (
                    farmer_id, farm_id, ph, moisture, soil_temperature, ec,
                    organic_carbon, nitrogen, phosphorus, potassium,
                    sand, silt, clay, cec, bulk_density, texture_class,
                    depth, source_type, source_name, collected_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                farmer_id,
                farm_id,
                soil_data.get("ph"),
                soil_data.get("moisture") if soil_data.get("moisture") is not None else soil_data.get("water_content"),
                soil_data.get("soil_temperature"),
                soil_data.get("ec"),
                soil_data.get("organic_carbon"),
                soil_data.get("nitrogen") if soil_data.get("nitrogen") is not None else soil_data.get("total_nitrogen"),
                soil_data.get("phosphorus"),
                soil_data.get("potassium"),
                soil_data.get("sand"),
                soil_data.get("silt"),
                soil_data.get("clay"),
                soil_data.get("cec"),
                soil_data.get("bulk_density"),
                soil_data.get("texture_class"),
                soil_data.get("depth", "0-5 cm"),
                source_type,
                source_name,
                ts,
            ))
            return cursor.lastrowid
    finally:
        conn.close()


def get_farm_soil_measurements(farm_id: int, limit: int = 10, source_type: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieve stored soil measurements for a farm."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        if source_type:
            cursor.execute("""
                SELECT * FROM soil_measurements
                WHERE farm_id = ? AND source_type = ?
                ORDER BY id DESC LIMIT ?
            """, (farm_id, source_type, limit))
        else:
            cursor.execute("""
                SELECT * FROM soil_measurements
                WHERE farm_id = ?
                ORDER BY id DESC LIMIT ?
            """, (farm_id, limit))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def save_satellite_observation(
    farm_id: int,
    farmer_id: Optional[int],
    obs: Dict[str, Any],
) -> Optional[int]:
    """Store a verified Sentinel-2 observation for a farm (deduplicated per farm + STAC item_id)."""
    item_id = obs.get("item_id")
    ndvi = obs.get("ndvi")
    acq_date = obs.get("acquisition_date")
    if not item_id or ndvi is None or not acq_date:
        return None
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO satellite_observations (
                    farmer_id, farm_id, item_id, ndvi, red_band, nir_band,
                    red_reflectance, nir_reflectance, acquisition_date, acquisition_datetime,
                    cloud_percentage, vegetation_condition, samples_count, spatial_resolution,
                    preview_url, bbox_json, source, retrieval_timestamp
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(farm_id, item_id) DO UPDATE SET
                    ndvi = excluded.ndvi,
                    red_reflectance = excluded.red_reflectance,
                    nir_reflectance = excluded.nir_reflectance,
                    cloud_percentage = excluded.cloud_percentage,
                    vegetation_condition = excluded.vegetation_condition,
                    samples_count = excluded.samples_count,
                    preview_url = excluded.preview_url,
                    retrieval_timestamp = excluded.retrieval_timestamp
            """, (
                farmer_id,
                farm_id,
                str(item_id),
                float(ndvi),
                obs.get("red_band", "B04"),
                obs.get("nir_band", "B08"),
                obs.get("red_reflectance"),
                obs.get("nir_reflectance"),
                str(acq_date),
                obs.get("acquisition_datetime"),
                obs.get("cloud_percentage"),
                obs.get("vegetation_condition"),
                obs.get("samples_count"),
                obs.get("spatial_resolution", "10 m"),
                obs.get("preview_url"),
                obs.get("bbox_json"),
                obs.get("source", "Sentinel-2 Level-2A"),
                obs.get("retrieval_timestamp") or datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            ))
            return cursor.lastrowid
    finally:
        conn.close()


def get_farm_satellite_observations(farm_id: int, limit: int = 20) -> List[Dict[str, Any]]:
    """Retrieve stored genuine Sentinel-2 observations for a farm ordered newest first."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM satellite_observations
            WHERE farm_id = ?
            ORDER BY acquisition_date DESC, id DESC
            LIMIT ?
        """, (farm_id, limit))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def save_risk_assessment(
    farm_id: int,
    farmer_id: Optional[int],
    assessment: Dict[str, Any],
) -> int:
    """Persist a biophysical risk assessment record for a farm."""
    import json
    risks = assessment.get("risks", {})
    rr = assessment.get("risk_results", {})
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO risk_assessments (
                    farmer_id, farm_id, status,
                    irrigation_level, irrigation_score,
                    crop_stress_level, crop_stress_score,
                    disease_level, disease_score,
                    overall_level, overall_score,
                    factors_json, data_used_json, missing_inputs_json, risk_results_json,
                    model_version, assessed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                farmer_id,
                farm_id,
                assessment.get("assessment_status", "completed"),
                risks.get("irrigation_risk"),
                (rr.get("irrigation") or {}).get("score"),
                risks.get("crop_stress_risk"),
                (rr.get("crop_stress") or {}).get("score"),
                risks.get("disease_risk"),
                (rr.get("disease") or {}).get("score"),
                risks.get("overall_farm_risk"),
                (rr.get("overall") or {}).get("score"),
                json.dumps(assessment.get("factors", [])),
                json.dumps(assessment.get("data_used", [])),
                json.dumps(assessment.get("missing_inputs", [])),
                json.dumps(rr),
                (assessment.get("model_attribution") or {}).get("version", "v1.0"),
                assessment.get("assessed_at") or datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            ))
            return cursor.lastrowid
    finally:
        conn.close()


def get_latest_risk_assessment(farm_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve the latest biophysical risk assessment for a farm."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM risk_assessments
            WHERE farm_id = ?
            ORDER BY id DESC
            LIMIT 1
        """, (farm_id,))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def save_farm_report(
    farmer_id: int,
    farm_id: Optional[int],
    report_title: str,
    report_type: str,
    summary: str,
    report_payload_json: str,
    conversation_id: Optional[int] = None,
    source_references: Optional[str] = None,
    file_format: str = "pdf,docx",
    report_status: str = "generated",
    generated_at: Optional[str] = None,
) -> int:
    """Persist a generated chat-based farm report in SQLite."""
    gen_ts = generated_at or datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO farm_reports (
                    farmer_id, farm_id, conversation_id, report_title, report_type,
                    summary, report_payload, source_references, file_format,
                    report_status, generated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                farmer_id,
                farm_id,
                conversation_id,
                report_title,
                report_type,
                summary,
                report_payload_json,
                source_references,
                file_format,
                report_status,
                gen_ts,
            ))
            return cursor.lastrowid
    finally:
        conn.close()


def get_farm_reports(farmer_id: int, farm_id: Optional[int] = None, limit: int = 50) -> List[Dict[str, Any]]:
    """List saved farm reports for a farmer joined with farm and conversation metadata."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        base_sql = """
            SELECT r.*, f.farm_name, f.place_name AS farm_place_name, f.crop AS farm_crop,
                   c.title AS conversation_title
            FROM farm_reports r
            LEFT JOIN farms f ON r.farm_id = f.id
            LEFT JOIN rag_conversations c ON r.conversation_id = c.id
        """
        if farm_id is not None:
            cursor.execute(base_sql + " WHERE r.farmer_id = ? AND r.farm_id = ? ORDER BY r.id DESC LIMIT ?", (farmer_id, farm_id, limit))
        else:
            cursor.execute(base_sql + " WHERE r.farmer_id = ? ORDER BY r.id DESC LIMIT ?", (farmer_id, limit))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def get_farm_report_by_id(farmer_id: int, report_id: int) -> Optional[Dict[str, Any]]:
    """Fetch a single saved farm report owned by the farmer."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT r.*, f.farm_name, f.place_name AS farm_place_name, f.crop AS farm_crop,
                   c.title AS conversation_title
            FROM farm_reports r
            LEFT JOIN farms f ON r.farm_id = f.id
            LEFT JOIN rag_conversations c ON r.conversation_id = c.id
            WHERE r.id = ? AND r.farmer_id = ?
        """, (report_id, farmer_id))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_farm_report_by_conversation(farmer_id: int, conversation_id: int) -> Optional[Dict[str, Any]]:
    """Return latest saved report for a specific conversation if one already exists."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM farm_reports
            WHERE farmer_id = ? AND conversation_id = ? AND report_type = 'rag_conversation'
            ORDER BY id DESC LIMIT 1
        """, (farmer_id, conversation_id))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def delete_farm_report(farmer_id: int, report_id: int) -> bool:
    """Delete a saved report if and only if owned by farmer_id."""
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM farm_reports WHERE id = ? AND farmer_id = ?", (report_id, farmer_id))
            return cursor.rowcount > 0
    finally:
        conn.close()


def get_farmer_report_overview(farmer_id: int) -> Dict[str, Any]:
    """Compute real overview statistics across the farmer's persisted reports."""
    month_prefix = datetime.datetime.utcnow().strftime("%Y-%m")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN COALESCE(generated_at, created_at) LIKE ? THEN 1 ELSE 0 END) AS this_month,
                   MAX(COALESCE(generated_at, created_at)) AS latest_at,
                   COUNT(DISTINCT CASE WHEN farm_id IS NOT NULL THEN farm_id END) AS farms_count,
                   SUM(CASE WHEN farm_id IS NOT NULL THEN 1 ELSE 0 END) AS farm_linked_reports
            FROM farm_reports
            WHERE farmer_id = ?
        """, (f"{month_prefix}%", farmer_id))
        row = dict(cursor.fetchone() or {})
        return {
            "total_reports": int(row.get("total") or 0),
            "this_month_reports": int(row.get("this_month") or 0),
            "latest_generated_at": row.get("latest_at"),
            "farms_with_reports": int(row.get("farms_count") or 0),
            "farm_linked_reports": int(row.get("farm_linked_reports") or 0),
        }
    finally:
        conn.close()


# =============================================================================
# RAG Conversation Persistence Operations
# =============================================================================

def create_rag_conversation(
    farmer_id: int,
    farm_id: Optional[int] = None,
    title: str = "Agronomic Consultation",
    language: str = "en",
) -> Dict[str, Any]:
    """Create and persist a new RAG conversation thread."""
    clean_title = (title or "Agronomic Consultation").strip()[:120]
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO rag_conversations (farmer_id, farm_id, title, language)
                VALUES (?, ?, ?, ?)
            """, (farmer_id, farm_id, clean_title, language or "en"))
            conv_id = cursor.lastrowid
        return get_rag_conversation_header(farmer_id, conv_id) or {
            "id": conv_id,
            "farmer_id": farmer_id,
            "farm_id": farm_id,
            "title": clean_title,
            "language": language or "en",
        }
    finally:
        conn.close()


def get_rag_conversation_header(farmer_id: int, conversation_id: int) -> Optional[Dict[str, Any]]:
    """Fetch conversation metadata only if owned by farmer_id."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT c.*, f.farm_name, f.place_name AS farm_place_name, f.crop AS farm_crop
            FROM rag_conversations c
            LEFT JOIN farms f ON c.farm_id = f.id
            WHERE c.id = ? AND c.farmer_id = ?
        """, (conversation_id, farmer_id))
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_rag_conversations(farmer_id: int, limit: int = 50) -> List[Dict[str, Any]]:
    """List saved conversations owned by farmer_id ordered by latest activity."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT c.*, f.farm_name, f.crop AS farm_crop,
                   (SELECT COUNT(*) FROM rag_messages m WHERE m.conversation_id = c.id) AS message_count,
                   (SELECT COUNT(*) FROM rag_messages m WHERE m.conversation_id = c.id AND m.role = 'user') AS user_turns
            FROM rag_conversations c
            LEFT JOIN farms f ON c.farm_id = f.id
            WHERE c.farmer_id = ?
            ORDER BY c.updated_at DESC, c.id DESC
            LIMIT ?
        """, (farmer_id, limit))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


def append_rag_message(
    conversation_id: int,
    farmer_id: int,
    role: str,
    content: str,
    language: str = "en",
    routing_strategy: Optional[str] = None,
    intents_json: Optional[str] = None,
    sources_json: Optional[str] = None,
    data_sources_json: Optional[str] = None,
    freshness_json: Optional[str] = None,
    farm_context_snapshot: Optional[str] = None,
) -> int:
    """Append a user or assistant message to an owned conversation."""
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, title FROM rag_conversations WHERE id = ? AND farmer_id = ?", (conversation_id, farmer_id))
            conv = cursor.fetchone()
            if not conv:
                raise PermissionError("Conversation does not exist or does not belong to the authenticated farmer.")

            cursor.execute("""
                INSERT INTO rag_messages (
                    conversation_id, farmer_id, role, content, language,
                    routing_strategy, intents_json, sources_json, data_sources_json,
                    freshness_json, farm_context_snapshot
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                conversation_id,
                farmer_id,
                role,
                content,
                language or "en",
                routing_strategy,
                intents_json,
                sources_json,
                data_sources_json,
                freshness_json,
                farm_context_snapshot,
            ))
            msg_id = cursor.lastrowid

            # Set conversation title from first user prompt if still generic
            if role == "user" and (conv["title"] in ("Agronomic Consultation", "New Conversation", "")):
                snippet = " ".join(content.strip().split())
                if len(snippet) > 72:
                    snippet = snippet[:69] + "..."
                cursor.execute(
                    "UPDATE rag_conversations SET title = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (snippet, conversation_id),
                )
            else:
                cursor.execute(
                    "UPDATE rag_conversations SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (conversation_id,),
                )
            return msg_id
    finally:
        conn.close()


def get_rag_conversation_with_messages(farmer_id: int, conversation_id: int) -> Optional[Dict[str, Any]]:
    """Retrieve a conversation and all its ordered messages if owned by farmer_id."""
    header = get_rag_conversation_header(farmer_id, conversation_id)
    if not header:
        return None
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM rag_messages
            WHERE conversation_id = ? AND farmer_id = ?
            ORDER BY id ASC
        """, (conversation_id, farmer_id))
        messages = [dict(r) for r in cursor.fetchall()]
        return {"conversation": header, "messages": messages}
    finally:
        conn.close()


def save_feedback(farmer_id: int, farm_id: Optional[int], advisory_id: str, action: str, notes: str, advisory_type: str = "RAG") -> int:
    """Save farmer feedback record for an advisory."""
    conn = get_db_connection()
    try:
        with conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO farmer_feedback (farmer_id, farm_id, advisory_id, advisory_type, action, feedback_notes)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (farmer_id, farm_id, advisory_id, advisory_type, action, notes))
            return cursor.lastrowid
    finally:
        conn.close()


def get_farmer_feedback(farmer_id: int, farm_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Retrieve feedback records submitted by the authenticated farmer."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        if farm_id is not None:
            cursor.execute("""
                SELECT id, farmer_id, farm_id, advisory_id, advisory_type, action, feedback_notes, created_at
                FROM farmer_feedback
                WHERE farmer_id = ? AND farm_id = ?
                ORDER BY id DESC
            """, (farmer_id, farm_id))
        else:
            cursor.execute("""
                SELECT id, farmer_id, farm_id, advisory_id, advisory_type, action, feedback_notes, created_at
                FROM farmer_feedback
                WHERE farmer_id = ?
                ORDER BY id DESC
            """, (farmer_id,))
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()


# Initialize database automatically upon import
init_db()
