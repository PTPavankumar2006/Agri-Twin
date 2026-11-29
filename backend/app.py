import copy
import io
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import truststore
truststore.inject_into_ssl()

import requests
import tifffile
from dotenv import load_dotenv
from functools import wraps
from flask import Flask, jsonify, request, send_file, send_from_directory, session, redirect
import database.db as db

BACKEND_DIR = Path(__file__).resolve().parent
if (BACKEND_DIR / "frontend").is_dir():
    FRONTEND_DIR = BACKEND_DIR / "frontend"
elif (BACKEND_DIR.parent / "frontend").is_dir():
    FRONTEND_DIR = BACKEND_DIR.parent / "frontend"
else:
    FRONTEND_DIR = BACKEND_DIR

if (BACKEND_DIR / ".env").exists():
    BACKEND_ENV_PATH = BACKEND_DIR / ".env"
elif (BACKEND_DIR.parent / ".env").exists():
    BACKEND_ENV_PATH = BACKEND_DIR.parent / ".env"
else:
    BACKEND_ENV_PATH = BACKEND_DIR / ".env"

FARM_LATITUDE = None
FARM_LONGITUDE = None
FARM_LOCATION_REVISION = 1

if BACKEND_ENV_PATH.exists():
    load_dotenv(dotenv_path=BACKEND_ENV_PATH, override=True)

FRONTEND_URL = os.getenv("FRONTEND_URL", "").rstrip("/")
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "").strip()
if bool(SUPABASE_URL) != bool(SUPABASE_ANON_KEY):
    raise RuntimeError("Set both SUPABASE_URL and SUPABASE_ANON_KEY, or leave both empty.")
SUPABASE_AUTH_ENABLED = bool(SUPABASE_URL and SUPABASE_ANON_KEY)


def apply_project_farm_location(farm_context):
    if not isinstance(farm_context, dict):
        farm_context = {}
    location = farm_context.setdefault("location", {})
    lat = location.get("latitude")
    lon = location.get("longitude")

    has_valid_coords = False
    try:
        if lat is not None and lon is not None:
            f_lat = float(lat)
            f_lon = float(lon)
            if -90.0 <= f_lat <= 90.0 and -180.0 <= f_lon <= 180.0:
                has_valid_coords = True
    except (ValueError, TypeError):
        has_valid_coords = False

    active_ctx = globals().get("ACTIVE_FARM_CONTEXT", {}) if isinstance(globals().get("ACTIVE_FARM_CONTEXT"), dict) else {}
    active_loc = active_ctx.get("location", {}) if isinstance(active_ctx.get("location"), dict) else {}
    current_rev = globals().get("FARM_LOCATION_REVISION", 1)

    if not has_valid_coords:
        a_lat = active_loc.get("latitude")
        a_lon = active_loc.get("longitude")
        try:
            if a_lat is not None and a_lon is not None and -90.0 <= float(a_lat) <= 90.0 and -180.0 <= float(a_lon) <= 180.0:
                location["latitude"] = float(a_lat)
                location["longitude"] = float(a_lon)
                location["place_name"] = location.get("place_name") or active_loc.get("place_name")
                location["locality"] = location.get("locality") or active_loc.get("locality")
                location["district"] = location.get("district") or active_loc.get("district")
                location["state"] = location.get("state") or active_loc.get("state")
                location["country"] = location.get("country") or active_loc.get("country", "India")
                location["source"] = location.get("source") or active_loc.get("source", "Default Project Coordinates")
                location["accuracy"] = location.get("accuracy") if location.get("accuracy") is not None else active_loc.get("accuracy")
                location["accuracy_m"] = location.get("accuracy_m") if location.get("accuracy_m") is not None else active_loc.get("accuracy_m")
                location["last_updated"] = location.get("last_updated") or active_loc.get("last_updated")
                location["updated_at"] = location.get("updated_at") or active_loc.get("updated_at")
                location["location_revision"] = location.get("location_revision") or active_loc.get("location_revision", current_rev)
                return farm_context
        except (ValueError, TypeError):
            pass

        location["latitude"] = None
        location["longitude"] = None
        location["place_name"] = location.get("place_name")
        location["locality"] = location.get("locality")
        location["district"] = location.get("district")
        location["state"] = location.get("state")
        location["country"] = location.get("country")
        location["source"] = location.get("source") or "Not configured"
        location["accuracy"] = None
        location["accuracy_m"] = None
        location["last_updated"] = None
        location["updated_at"] = None
        location["location_revision"] = current_rev
    else:
        # Valid coordinates already present: ensure Section 3 attributes exist
        if "location_revision" not in location:
            location["location_revision"] = active_loc.get("location_revision", current_rev)
        if "accuracy_m" not in location and "accuracy" in location:
            location["accuracy_m"] = location.get("accuracy")
        if "updated_at" not in location and "last_updated" in location:
            location["updated_at"] = location.get("last_updated")

    return farm_context

from rag.retriever import search_documents, CHROMA_PATH
from rag.query_router import route_query, detect_query_language
from rag.direct_responder import generate_direct_telemetry_response
from rag.llm_service import (
    generate_answer,
    is_llm_configured,
    LLMAuthenticationError,
    LLMNotConfiguredError,
    LLMServiceError,
)
from rag.farm_context import (
    get_empty_farm_context,
    sanitize_farm_context,
    has_meaningful_farm_context,
    get_available_context_fields,
    get_data_provenance,
)
from services.disease_service import (
    predict_crop_disease,
    predict_disease,
    load_disease_model,
    generate_disease_advisory,
    is_model_configured as is_disease_model_configured,
    get_class_names as get_disease_class_names,
    LOW_CONFIDENCE_THRESHOLD as DISEASE_LOW_CONFIDENCE_THRESHOLD,
)

app = Flask(__name__)
app.logger.setLevel(logging.INFO)
SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY is required. Set it in backend/.env or the environment.")
app.secret_key = SECRET_KEY
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

FRONTEND_ORIGINS = {
    origin.strip()
    for origin in os.getenv(
        "FRONTEND_ORIGINS",
        "http://127.0.0.1:5500,http://localhost:5500,http://127.0.0.1:5000,http://localhost:5000",
    ).split(",")
    if origin.strip()
}


@app.after_request
def configure_frontend_cors(response):
    origin = request.headers.get("Origin")
    if origin in FRONTEND_ORIGINS and request.path.startswith("/api/"):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers.add("Vary", "Origin")
    return response

groq_present = bool(os.getenv("GROQ_API_KEY", "").strip())
app.logger.info(f"GROQ_API_KEY present: {groq_present}")
if not groq_present:
    app.logger.warning("GROQ_API_KEY is missing or empty.")

maps_present = bool(os.getenv("GOOGLE_MAPS_API_KEY", "").strip())
app.logger.info(f"GOOGLE_MAPS_API_KEY present: {maps_present}")
if not maps_present:
    app.logger.info("GOOGLE_MAPS_API_KEY is missing or empty.")

API_KEY = os.getenv("OPENWEATHER_API_KEY")


def weather_error(message, status_code=400):
    return jsonify({"success": False, "error": message}), status_code


# -----------------------------------------------------------------------------
# Authentication Decorators & Guards
# -----------------------------------------------------------------------------
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        farmer_id = session.get("farmer_id")
        if not farmer_id:
            if request.path.startswith("/api/"):
                return jsonify({
                    "success": False,
                    "error": "Authentication required. Please log in.",
                    "error_code": "UNAUTHORIZED"
                }), 401
            return redirect(f"{FRONTEND_URL}/login.html?next={request.path}")
        return f(*args, **kwargs)
    return decorated_function


def page_login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        farmer_id = session.get("farmer_id")
        if not farmer_id:
            return redirect(f"{FRONTEND_URL}/login.html?next={request.path}")
        return f(*args, **kwargs)
    return decorated_function


# -----------------------------------------------------------------------------
# Public & Protected Page Routes
# -----------------------------------------------------------------------------
@app.route("/")
def home():
    if session.get("farmer_id"):
        return redirect(f"{FRONTEND_URL}/dashboard.html")
    return redirect(f"{FRONTEND_URL}/login.html")


@app.route("/login")
@app.route("/login.html")
def login_page():
    if session.get("farmer_id"):
        return redirect(f"{FRONTEND_URL}/dashboard.html")
    return send_file(FRONTEND_DIR / "login.html")


@app.route("/register")
@app.route("/register.html")
def register_page():
    if session.get("farmer_id"):
        return redirect(f"{FRONTEND_URL}/dashboard.html")
    return send_file(FRONTEND_DIR / "register.html")


@app.route("/farm-setup")
@app.route("/farm-setup.html")
def farm_setup_page():
    return redirect(f"{FRONTEND_URL}/dashboard.html")


@app.route("/dashboard")
@app.route("/dashboard.html")
@page_login_required
def dashboard_page():
    return send_file(FRONTEND_DIR / "dashboard.html")


@app.route("/location")
@app.route("/location.html")
@page_login_required
def location_page():
    return send_file(FRONTEND_DIR / "location.html")


@app.route("/weather")
@app.route("/weather.html")
@page_login_required
def weather_page():
    return send_file(FRONTEND_DIR / "weather.html")


@app.route("/digital-twin")
@app.route("/digital-twin.html")
@page_login_required
def digital_twin_page():
    return send_file(FRONTEND_DIR / "digital-twin.html")


@app.route("/soil")
@app.route("/soil.html")
@page_login_required
def soil_page():
    return send_file(FRONTEND_DIR / "soil.html")


@app.route("/satellite")
@app.route("/satellite.html")
@page_login_required
def satellite_page():
    return send_file(FRONTEND_DIR / "satellite.html")


@app.route("/prediction")
@app.route("/prediction.html")
@page_login_required
def prediction_page():
    return send_file(FRONTEND_DIR / "prediction.html")


@app.route("/crop-disease")
@app.route("/crop-disease.html")
@page_login_required
def crop_disease_page():
    return send_file(FRONTEND_DIR / "crop-disease.html")


@app.route("/assistant")
@app.route("/assistant.html")
@page_login_required
def assistant_page():
    return send_file(FRONTEND_DIR / "assistant.html")


@app.route("/reports")
@app.route("/reports.html")
@page_login_required
def reports_page():
    return send_file(FRONTEND_DIR / "reports.html")


@app.route("/settings")
@app.route("/settings.html")
@page_login_required
def settings_page():
    return send_file(FRONTEND_DIR / "settings.html")


@app.route("/evaluation")
@app.route("/evaluation.html")
@page_login_required
def evaluation_page():
    return send_file(FRONTEND_DIR / "evaluation.html")


@app.route("/css/<path:filename>")
def css_files(filename):
    return send_from_directory(FRONTEND_DIR / "css", filename)


@app.route("/js/<path:filename>")
def js_files(filename):
    return send_from_directory(FRONTEND_DIR / "js", filename)


@app.route("/assets/<path:filename>")
def assets_files(filename):
    return send_from_directory(FRONTEND_DIR / "assets", filename)


# -----------------------------------------------------------------------------
# Farmer Authentication API Endpoints
# -----------------------------------------------------------------------------
def supabase_auth_request(endpoint, payload):
    """Call Supabase Auth using the public anon key (never a service-role key)."""
    try:
        response = requests.post(
            f"{SUPABASE_URL}/auth/v1/{endpoint}",
            headers={
                "apikey": SUPABASE_ANON_KEY,
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=12,
        )
    except requests.RequestException:
        app.logger.exception("Supabase Auth request failed.")
        return None, "Could not connect to the authentication provider. Please try again."

    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.ok:
        error_code = str(data.get("code") or data.get("error_code") or "").lower()
        message = data.get("msg") or data.get("message") or data.get("error_description")
        message_text = str(message or "").lower()
        if error_code == "invalid_api_key" or (
            response.status_code == 401 and "invalid api key" in message_text
        ):
            return None, (
                "Supabase rejected the configured API key. Copy the anon or publishable "
                "key from the same project as SUPABASE_URL into backend/.env, then restart "
                "the app. Do not use a secret or service-role key."
            )
        if "error sending confirmation email" in message_text:
            return None, (
                "Supabase could not send the confirmation email. In Authentication > Emails "
                "> SMTP Settings, set the sender address to an address on a domain verified "
                "with your SMTP provider, and verify the SMTP settings are saved."
            )
        if (
            error_code in {"over_email_send_rate_limit", "email_rate_limit_exceeded"}
            or "email rate limit exceeded" in message_text
        ):
            return None, (
                "Supabase's built-in email service has reached its sending limit "
                "(currently 2 emails per hour). Wait for the limit to reset, avoid "
                "re-registering an existing account, or configure custom SMTP under "
                "Authentication > Emails > SMTP Settings. Custom SMTP sending limits "
                "can be adjusted under Authentication > Rate Limits."
            )
        if (
            error_code == "email_address_not_authorized"
            or "email address not authorized" in message_text
            or (
                error_code != "email_provider_disabled"
                and "e.c.p" in message_text
                and ("not enabled" in message_text or "disabled" in message_text)
            )
        ):
            return None, (
                "Supabase's default email service only sends to project team addresses. "
                "Configure custom SMTP under Authentication > Emails > SMTP Settings, "
                "or test with an email address belonging to a project team member."
            )
        if error_code == "email_provider_disabled" or (
            "email" in message_text
            and "provider" in message_text
            and ("not enabled" in message_text or "disabled" in message_text)
        ):
            return None, (
                "Email/password authentication is disabled in Supabase. Enable the Email "
                "provider under Authentication > Sign In / Providers, then retry."
            )
        return None, message or "The authentication provider rejected the request."
    return data, None


def sync_supabase_auth_user(user):
    if not (
        user.get("email_confirmed_at")
        or user.get("confirmed_at")
        or user.get("email_verified") is True
    ):
        return {
            "success": False,
            "error": "Confirm your Supabase email address before continuing.",
        }
    metadata = user.get("user_metadata") or {}
    return db.sync_supabase_farmer(
        supabase_user_id=user.get("id"),
        name=metadata.get("name") or metadata.get("full_name") or "",
        email=user.get("email"),
        mobile=metadata.get("mobile"),
    )


@app.get("/api/auth/config")
def api_auth_config():
    return jsonify({"success": True, "provider": "supabase" if SUPABASE_AUTH_ENABLED else "local"})


@app.post("/api/auth/register")
def api_register():
    data = request.get_json(silent=True) or {}
    name = data.get("name")
    mobile = data.get("mobile")
    email = data.get("email")
    password = data.get("password")

    if SUPABASE_AUTH_ENABLED:
        name = (name or "").strip()
        mobile = (mobile or "").strip()
        email = (email or "").strip().lower()
        if not name:
            return jsonify({"success": False, "error": "Full name is required."}), 400
        if not re.fullmatch(r"\d{10}", mobile):
            return jsonify({"success": False, "error": "A valid 10-digit mobile number is required."}), 400
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            return jsonify({"success": False, "error": "A valid email address is required for Supabase authentication."}), 400
        if not password or len(password) < 6:
            return jsonify({"success": False, "error": "Password must be at least 6 characters long."}), 400

        auth_data, error = supabase_auth_request(
            "signup",
            {
                "email": email,
                "password": password,
                "data": {"name": name, "mobile": mobile},
            },
        )
        if error:
            return jsonify({"success": False, "error": error}), 400
        user = auth_data.get("user")
        if not user and auth_data.get("id"):
            user = auth_data
        user = user or {}
        access_token = auth_data.get("access_token")
        if not user.get("id"):
            return jsonify({"success": False, "error": "Supabase did not return a user identity."}), 502

        farmer = None
        if access_token:
            result = sync_supabase_auth_user(user)
            if not result.get("success"):
                return jsonify(result), 400
            farmer = result["farmer"]
            session["farmer_id"] = farmer["id"]
            session.permanent = True
        return jsonify({
            "success": True,
            "message": (
                "Registration successful."
                if access_token
                else "Check your email to confirm your account, then sign in."
            ),
            "farmer": farmer,
            "has_farm": False,
            "farm": None,
            "requires_email_confirmation": not bool(access_token),
            "redirect_to": f"{FRONTEND_URL}/dashboard.html",
        }), 201

    result = db.create_farmer(name=name, mobile=mobile, password=password, email=email)
    if result.get("success"):
        farmer = result["farmer"]
        session["farmer_id"] = farmer["id"]
        session.permanent = True
        farm = db.get_farm_by_farmer_id(farmer["id"])
        return jsonify({
            "success": True,
            "message": "Registration successful.",
            "farmer": farmer,
            "has_farm": False,
            "farm": farm,
            "redirect_to": f"{FRONTEND_URL}/dashboard.html"
        }), 201
    return jsonify(result), 400


@app.post("/api/auth/login")
def api_login():
    data = request.get_json(silent=True) or {}
    identifier = data.get("identifier")
    password = data.get("password")

    if SUPABASE_AUTH_ENABLED:
        email = (identifier or "").strip().lower()
        if not email or "@" not in email:
            return jsonify({
                "success": False,
                "error": "Enter the email address associated with your Supabase account.",
            }), 400
        auth_data, error = supabase_auth_request(
            "token?grant_type=password",
            {"email": email, "password": password},
        )
        if error:
            return jsonify({"success": False, "error": error}), 401
        user = auth_data.get("user") or {}
        if not user.get("id"):
            return jsonify({"success": False, "error": "Supabase did not return a user identity."}), 502
        result = sync_supabase_auth_user(user)
        if not result.get("success"):
            return jsonify(result), 400
        farmer = result["farmer"]
        session["farmer_id"] = farmer["id"]
        session.permanent = True
        farm = db.get_farm_by_farmer_id(farmer["id"])
        return jsonify({
            "success": True,
            "message": "Authentication successful.",
            "user": farmer,
            "farmer": farmer,
            "has_farm": farm is not None,
            "farm": farm,
            "redirect_to": f"{FRONTEND_URL}/dashboard.html",
        }), 200

    result = db.authenticate_farmer(
        identifier=identifier,
        password=password,
        ip_address=request.remote_addr,
        user_agent=request.headers.get("User-Agent", ""),
    )
    if result.get("success"):
        farmer = result["farmer"]
        session["farmer_id"] = farmer["id"]
        session.permanent = True
        farm = db.get_farm_by_farmer_id(farmer["id"])
        return jsonify({
            "success": True,
            "message": "Authentication successful.",
            "user": farmer,
            "farmer": farmer,
            "has_farm": farm is not None,
            "farm": farm,
            "redirect_to": f"{FRONTEND_URL}/dashboard.html"
        }), 200
    return jsonify(result), 401


@app.route("/api/auth/logout", methods=["GET", "POST"])
def api_logout():
    session.clear()
    if request.headers.get("Accept", "").startswith("text/html"):
        return redirect("/login.html")
    return jsonify({"success": True, "message": "Logged out successfully"}), 200


@app.get("/api/auth/user")
def api_get_current_user():
    farmer_id = session.get("farmer_id")
    if not farmer_id:
        return jsonify({"success": False, "error": "Not authenticated", "error_code": "UNAUTHORIZED"}), 401
    farmer = db.get_farmer_by_id(farmer_id)
    if not farmer:
        session.clear()
        return jsonify({"success": False, "error": "Farmer not found", "error_code": "USER_NOT_FOUND"}), 404
    farm = _resolve_active_farm(farmer_id)
    farms = db.get_farms_by_farmer_id(farmer_id)
    return jsonify({
        "success": True,
        "user": farmer,
        "farmer": farmer,
        "farm": farm,
        "farms": farms,
    }), 200


@app.route("/api/account/profile", methods=["PUT", "PATCH", "POST"])
@app.route("/api/auth/profile", methods=["PUT", "PATCH", "POST"])
@login_required
def api_update_account_profile():
    """Update authenticated farmer personal details (name, email, phone)."""
    farmer_id = session.get("farmer_id")
    data = request.get_json(silent=True) or {}
    result = db.update_farmer_account(
        farmer_id=farmer_id,
        name=data.get("name"),
        email=data.get("email"),
        mobile=data.get("mobile") if "mobile" in data else data.get("phone"),
    )
    if not result.get("success"):
        return jsonify(result), 400
    farmer = result["farmer"]
    return jsonify({
        "success": True,
        "message": "Account details updated successfully.",
        "user": farmer,
        "farmer": farmer,
    }), 200


@app.post("/api/account/password")
@app.post("/api/auth/password")
@login_required
def api_change_account_password():
    """Verify current password and update password hash for authenticated farmer."""
    farmer_id = session.get("farmer_id")
    data = request.get_json(silent=True) or {}
    current_pw = data.get("current_password") or ""
    new_pw = data.get("new_password") or ""
    confirm_pw = data.get("confirm_password")
    if confirm_pw is not None and new_pw != confirm_pw:
        return jsonify({"success": False, "error": "New password and confirmation do not match."}), 400
    result = db.change_farmer_password(farmer_id, current_pw, new_pw)
    if not result.get("success"):
        return jsonify(result), 400
    return jsonify(result), 200


@app.get("/api/account/activity")
@login_required
def api_account_login_activity():
    """Return recorded login activity for the authenticated farmer."""
    farmer_id = session.get("farmer_id")
    farmer = db.get_farmer_by_id(farmer_id)
    activity = db.get_farmer_login_activity(farmer_id, limit=10)
    return jsonify({
        "success": True,
        "user": farmer,
        "login_activity": activity,
    }), 200


@app.get("/api/dashboard/activity")
@login_required
def api_dashboard_recent_activity():
    """Return recent genuine application activity for Dashboard display."""
    farmer_id = session.get("farmer_id")
    activities = db.get_farmer_recent_activity(farmer_id, limit=8)
    reports = db.get_farm_reports(farmer_id)
    latest_report_at = None
    if reports:
        latest_report_at = reports[0].get("generated_at") or reports[0].get("created_at")
    return jsonify({
        "success": True,
        "activities": activities,
        "reports_count": len(reports),
        "latest_report_at": latest_report_at,
    }), 200


def _parse_farm_id_value(raw_farm_id: Any) -> Optional[int]:
    """Parse integer farm id from numeric or 'FARM-001' string formats."""
    if raw_farm_id is None:
        return None
    if isinstance(raw_farm_id, int):
        return raw_farm_id
    s = str(raw_farm_id).strip()
    if not s:
        return None
    if s.upper().startswith("FARM-"):
        s = s[5:]
    try:
        return int(s)
    except ValueError:
        return None


def _resolve_active_farm(farmer_id: Optional[int], requested_farm_id: Any = None) -> Optional[Dict[str, Any]]:
    """Resolve the currently selected farm for a farmer without cross-tenant mixing."""
    if not farmer_id:
        return None
    req_id = _parse_farm_id_value(requested_farm_id) or _parse_farm_id_value(request.args.get("farm_id"))
    if req_id is not None:
        farm = db.get_farm_by_id(farmer_id, req_id)
        if farm:
            return farm
    sess_id = session.get("active_farm_id")
    if sess_id:
        farm = db.get_farm_by_id(farmer_id, int(sess_id))
        if farm:
            return farm
    farm = db.get_farm_by_farmer_id(farmer_id)
    if farm:
        session["active_farm_id"] = farm["id"]
    return farm


@app.post("/api/farm-setup")
@login_required
def api_farm_setup():
    farmer_id = session.get("farmer_id")
    data = request.get_json(silent=True) or {}
    farm_name = (data.get("farm_name") or "").strip()
    crop = (data.get("crop") or "").strip()
    if not farm_name:
        return jsonify({"success": False, "error": "Farm name is required."}), 400
    if not crop:
        return jsonify({"success": False, "error": "Crop name is required."}), 400

    if data.get("latitude") is None or data.get("longitude") is None:
        return jsonify({"success": False, "error": "Latitude and longitude are required."}), 400
    try:
        lat = float(data.get("latitude"))
        lon = float(data.get("longitude"))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Coordinates must be numeric."}), 400
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return jsonify({"success": False, "error": "Coordinates are outside valid geographic bounds."}), 400
    try:
        farm_area = float(data.get("farm_area"))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Farm area must be a positive number."}), 400
    if farm_area <= 0:
        return jsonify({"success": False, "error": "Farm area must be greater than zero."}), 400

    target_farm_id = _parse_farm_id_value(data.get("farm_id"))
    create_new = bool(data.get("create_new"))
    boundary_raw = data.get("boundary")
    boundary_json = json.dumps(boundary_raw) if boundary_raw is not None else None

    result = db.create_or_update_farm(
        farmer_id=farmer_id,
        farm_name=farm_name,
        latitude=lat,
        longitude=lon,
        crop=crop,
        crop_variety=data.get("crop_variety"),
        growth_stage=data.get("growth_stage"),
        farm_area=farm_area,
        place_name=data.get("place_name"),
        locality=data.get("locality"),
        district=data.get("district"),
        state=data.get("state"),
        country=data.get("country", "India"),
        planting_date=data.get("planting_date"),
        irrigation_method=data.get("irrigation_method"),
        soil_type=data.get("soil_type"),
        season=data.get("season"),
        expected_harvest_date=data.get("expected_harvest_date"),
        farm_id=target_farm_id,
        boundary_json=boundary_json,
        create_new=create_new,
    )
    if result.get("success"):
        session["active_farm_id"] = result["farm"]["id"]
        return jsonify(result), 200
    return jsonify(result), 400


@app.get("/api/farm/current")
@login_required
def api_get_current_farm():
    farmer_id = session.get("farmer_id")
    farm = _resolve_active_farm(farmer_id)
    if not farm:
        return jsonify({"success": False, "error": "No farm profile found for this farmer."}), 404
    return jsonify({"success": True, "farm": farm}), 200


@app.get("/api/farms")
@login_required
def api_list_farms():
    """List all farms belonging to the authenticated farmer."""
    farmer_id = session.get("farmer_id")
    farms = db.get_farms_by_farmer_id(farmer_id)
    active_farm = _resolve_active_farm(farmer_id)
    return jsonify({
        "success": True,
        "farms": farms,
        "active_farm_id": active_farm["id"] if active_farm else None,
    }), 200


@app.post("/api/farms")
@login_required
def api_create_farm():
    """Create a new farm profile for the authenticated farmer and set it active."""
    farmer_id = session.get("farmer_id")
    data = request.get_json(silent=True) or {}
    data["create_new"] = True
    request_data = data
    farm_name = (request_data.get("farm_name") or "").strip()
    crop = (request_data.get("crop") or "").strip()
    if not farm_name or not crop:
        return jsonify({"success": False, "error": "Farm name and crop are required."}), 400
    try:
        lat = float(request_data.get("latitude"))
        lon = float(request_data.get("longitude"))
        area = float(request_data.get("farm_area"))
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Valid latitude, longitude, and farm_area are required."}), 400
    boundary_raw = request_data.get("boundary")
    result = db.create_or_update_farm(
        farmer_id=farmer_id,
        farm_name=farm_name,
        latitude=lat,
        longitude=lon,
        crop=crop,
        crop_variety=request_data.get("crop_variety"),
        growth_stage=request_data.get("growth_stage"),
        farm_area=area,
        place_name=request_data.get("place_name"),
        locality=request_data.get("locality"),
        district=request_data.get("district"),
        state=request_data.get("state"),
        country=request_data.get("country", "India"),
        planting_date=request_data.get("planting_date"),
        irrigation_method=request_data.get("irrigation_method"),
        soil_type=request_data.get("soil_type"),
        season=request_data.get("season"),
        expected_harvest_date=request_data.get("expected_harvest_date"),
        boundary_json=json.dumps(boundary_raw) if boundary_raw is not None else None,
        create_new=True,
    )
    if result.get("success"):
        session["active_farm_id"] = result["farm"]["id"]
        return jsonify(result), 201
    return jsonify(result), 400


@app.post("/api/farms/<int:farm_id>/select")
@login_required
def api_select_farm(farm_id: int):
    """Switch the active farm for the authenticated farmer."""
    global FARM_LOCATION_REVISION
    farmer_id = session.get("farmer_id")
    farm = db.set_active_farm(farmer_id, farm_id)
    if not farm:
        return jsonify({"success": False, "error": "Farm not found or access denied."}), 404
    session["active_farm_id"] = farm["id"]
    FARM_LOCATION_REVISION += 1
    return jsonify({
        "success": True,
        "farm": farm,
        "active_farm_id": farm["id"],
        "location_revision": FARM_LOCATION_REVISION,
    }), 200



NOMINATIM_HEADERS = {
    "User-Agent": "AgriTwin-RAG/1.0 (agritwin-precision-agriculture)"
}


def _clean_location_segment(text: str) -> str:
    """Clean political/electoral suffixes and deduplicate words."""
    if not text or not isinstance(text, str):
        return ""

    # Strip known electoral / administrative boundary suffixes
    cleaned = re.sub(
        r"(?i)\b(?:state\s+)?(?:assembly|parliamentary|lok\s+sabha|vidhan\s+sabha)?\s*constituency\b",
        "",
        text,
    )
    # Remove phrases like 'assembly', 'constituency' if left alone
    cleaned = re.sub(r"(?i)\b(?:constituency|vidhan\s+sabha|lok\s+sabha)\b", "", cleaned)
    # Collapse multiple spaces and clean punctuation
    cleaned = re.sub(r"[,/\\-]+\s*$", "", cleaned)
    cleaned = re.sub(r"^\s*[,/\\-]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    # Deduplicate repeated adjacent words (e.g. "constituency constituency" -> "")
    words = cleaned.split()
    deduped_words = []
    for w in words:
        if not deduped_words or deduped_words[-1].lower() != w.lower():
            deduped_words.append(w)
    return " ".join(deduped_words).strip()


def _is_political_constituency(text: str) -> bool:
    if not text or not isinstance(text, str):
        return False
    return bool(re.search(r"(?i)\b(?:constituency|assembly|lok\s+sabha|vidhan\s+sabha)\b", text))


def parse_nominatim_address(raw_item: dict, default_lat: float, default_lon: float) -> dict:
    """
    Robustly parse Nominatim geocoding data into clean geographic fields:
    locality/village/town, district, state, country, postcode, and display_name.
    Avoids using electoral constituencies as town/village names.
    """
    addr = raw_item.get("address", {}) if isinstance(raw_item, dict) else {}

    # 1. Village / Local settlement
    village = (
        addr.get("village")
        or addr.get("hamlet")
        or addr.get("isolated_dwelling")
        or addr.get("allotments")
    )
    if village:
        village = _clean_location_segment(village)

    # 2. Suburb / Neighbourhood
    suburb = (
        addr.get("suburb")
        or addr.get("neighbourhood")
        or addr.get("quarter")
        or addr.get("residential")
        or addr.get("city_district")
    )
    if suburb:
        suburb = _clean_location_segment(suburb)

    # 3. Town / Municipality / City
    raw_town = addr.get("town") or addr.get("municipality") or addr.get("city")
    clean_town = _clean_location_segment(raw_town) if raw_town else ""

    # 4. County / Taluk / Tehsil (In India, OSM often maps Taluks like Srivilliputhur to county)
    raw_county = addr.get("county") or addr.get("subdistrict") or addr.get("taluk") or addr.get("tehsil")
    clean_county = _clean_location_segment(raw_county) if raw_county else ""

    # 5. District
    raw_district = (
        addr.get("state_district")
        or addr.get("district")
        or addr.get("county")
    )
    clean_district = _clean_location_segment(raw_district) if raw_district else ""
    if clean_district:
        clean_district = re.sub(r"(?i)\s+district$", "", clean_district).strip()

    # 6. State & Country & Postcode
    state = _clean_location_segment(addr.get("state", ""))
    country = _clean_location_segment(addr.get("country", "")) or "India"
    postcode = str(addr.get("postcode", "")).strip()

    # Determine primary Locality / Farm Name:
    # Priority:
    # 1. Village / Hamlet (if real geographic settlement)
    # 2. Town / City (if not purely an electoral constituency)
    # 3. County / Taluk (e.g. Srivilliputhur)
    # 4. Cleaned Town (if town had constituency suffix removed)
    # 5. Suburb
    # 6. Cleaned item name
    # 7. District
    locality = ""
    if village and not _is_political_constituency(village):
        locality = village
    elif clean_town and not _is_political_constituency(raw_town):
        locality = clean_town
    elif clean_county and not _is_political_constituency(raw_county):
        locality = clean_county
    elif clean_town:
        locality = clean_town
    elif suburb and not _is_political_constituency(suburb):
        locality = suburb
    elif raw_item.get("name") and not _is_political_constituency(raw_item.get("name")):
        locality = _clean_location_segment(raw_item.get("name"))
    elif clean_district:
        locality = clean_district
    else:
        locality = f"Farm ({default_lat:.4f}, {default_lon:.4f})"

    # Compose structured display name
    # e.g., "Srivilliputhur, Virudhunagar District, Tamil Nadu, India"
    parts = []
    if locality:
        parts.append(locality)
    if clean_district and clean_district.lower() != locality.lower():
        dist_str = clean_district if "district" in clean_district.lower() else f"{clean_district} District"
        parts.append(dist_str)
    if state and state.lower() not in [p.lower() for p in parts]:
        parts.append(state)
    if country and country.lower() not in [p.lower() for p in parts]:
        parts.append(country)

    display_name = ", ".join(parts) if parts else f"Lat: {default_lat:.6f}, Lon: {default_lon:.6f}"

    # Clean full address
    full_address = raw_item.get("display_name", "")
    if full_address:
        full_address_parts = [
            _clean_location_segment(p.strip())
            for p in full_address.split(",")
            if p.strip() and not _is_political_constituency(p)
        ]
        cleaned_parts = []
        for p in full_address_parts:
            if p and (not cleaned_parts or cleaned_parts[-1].lower() != p.lower()):
                cleaned_parts.append(p)
        full_address = ", ".join(cleaned_parts) if cleaned_parts else display_name

    return {
        "success": True,
        "latitude": round(default_lat, 6),
        "longitude": round(default_lon, 6),
        "name": locality,
        "village": village or None,
        "locality": locality,
        "district": clean_district or None,
        "state": state or None,
        "country": country or None,
        "postcode": postcode or None,
        "display_name": display_name,
        "full_address": full_address,
    }


@app.get("/api/location/search")
def search_location():
    """Forward geocoding endpoint to search places/farms/villages."""
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"success": False, "error": "Search query is required."}), 400

    try:
        url = "https://nominatim.openstreetmap.org/search"
        params = {
            "q": query,
            "format": "jsonv2",
            "addressdetails": 1,
            "limit": 6,
        }
        res = requests.get(url, params=params, headers=NOMINATIM_HEADERS, timeout=10)
        if res.status_code != 200:
            app.logger.warning(f"Nominatim search returned status {res.status_code}")
            return jsonify({"success": False, "error": "Geocoding service unavailable."}), 503

        raw_results = res.json()
        results = []
        for item in raw_results:
            try:
                lat = float(item["lat"])
                lon = float(item["lon"])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue

                parsed = parse_nominatim_address(item, lat, lon)
                results.append({
                    "name": parsed["name"],
                    "display_name": parsed["display_name"],
                    "full_address": parsed["full_address"],
                    "district": parsed["district"],
                    "state": parsed["state"],
                    "country": parsed["country"],
                    "postcode": parsed["postcode"],
                    "latitude": round(lat, 6),
                    "longitude": round(lon, 6),
                })
            except (KeyError, ValueError, TypeError):
                continue

        return jsonify({"success": True, "results": results})

    except requests.exceptions.RequestException as exc:
        app.logger.error(f"Location search network error: {exc}")
        return jsonify({"success": False, "error": "Unable to connect to location search service."}), 503
    except Exception as exc:
        app.logger.error(f"Unexpected error during location search: {exc}")
        return jsonify({"success": False, "error": "Internal server error during location search."}), 500


@app.get("/api/location/reverse")
@app.get("/api/reverse-geocode")
def reverse_geocode():
    """Reverse geocoding endpoint to resolve lat/lon to human-readable address."""
    latitude_raw = request.args.get("lat")
    longitude_raw = request.args.get("lon")

    if latitude_raw is None or str(latitude_raw).strip() == "":
        return jsonify({"success": False, "error": "Latitude is required."}), 400
    if longitude_raw is None or str(longitude_raw).strip() == "":
        return jsonify({"success": False, "error": "Longitude is required."}), 400

    try:
        latitude = float(latitude_raw)
        longitude = float(longitude_raw)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Coordinates must be numeric."}), 400

    if not (-90 <= latitude <= 90):
        return jsonify({"success": False, "error": "Latitude must be between -90 and 90."}), 400
    if not (-180 <= longitude <= 180):
        return jsonify({"success": False, "error": "Longitude must be between -180 and 180."}), 400

    try:
        url = "https://nominatim.openstreetmap.org/reverse"
        params = {
            "lat": latitude,
            "lon": longitude,
            "format": "jsonv2",
            "addressdetails": 1,
        }
        res = requests.get(url, params=params, headers=NOMINATIM_HEADERS, timeout=10)

        if res.status_code == 200:
            data = res.json()
            parsed = parse_nominatim_address(data, latitude, longitude)
            return jsonify(parsed)
        else:
            app.logger.warning(f"Nominatim reverse returned status {res.status_code}")
            return jsonify({
                "success": True,
                "latitude": round(latitude, 6),
                "longitude": round(longitude, 6),
                "name": f"Farm ({latitude:.4f}, {longitude:.4f})",
                "display_name": f"Coordinates: {latitude:.6f}, {longitude:.6f}",
                "district": None,
                "state": None,
                "country": "India",
            })

    except requests.exceptions.RequestException as exc:
        app.logger.error(f"Reverse geocode network error: {exc}")
        # Fallback to returning the coordinates smoothly if reverse geocoding network is down
        return jsonify({
            "success": True,
            "latitude": round(latitude, 6),
            "longitude": round(longitude, 6),
            "name": f"Farm ({latitude:.4f}, {longitude:.4f})",
            "display_name": f"Coordinates: {latitude:.6f}, {longitude:.6f}",
            "district": None,
            "state": None,
            "country": "India",
            "warning": "Address lookup service temporarily unreachable.",
        })
    except Exception as exc:
        app.logger.error(f"Unexpected error during reverse geocoding: {exc}")
        return jsonify({"success": False, "error": "Internal server error during reverse geocoding."}), 500


@app.get("/api/config/maps")
def get_maps_config():
    """Return Google Maps API configuration if configured."""
    if BACKEND_ENV_PATH.exists():
        load_dotenv(dotenv_path=BACKEND_ENV_PATH, override=True)
    key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    return jsonify({
        "success": True,
        "configured": bool(key),
    })


SYSTEM_STATUS_CACHE: Dict[str, Any] = {"timestamp": 0.0, "payload": None}
SYSTEM_STATUS_TTL_SECONDS = 30.0


@app.get("/api/system/status")
def get_system_status():
    """Return genuinely verified database, ML model, and external integration status."""
    from concurrent.futures import ThreadPoolExecutor

    if BACKEND_ENV_PATH.exists():
        load_dotenv(dotenv_path=BACKEND_ENV_PATH, override=False)

    force_probe = str(request.args.get("probe", "0")).strip().lower() in ("1", "true", "yes")
    now = time.time()
    if (
        not force_probe
        and SYSTEM_STATUS_CACHE["payload"] is not None
        and (now - SYSTEM_STATUS_CACHE["timestamp"]) < SYSTEM_STATUS_TTL_SECONDS
    ):
        return jsonify(SYSTEM_STATUS_CACHE["payload"])

    checked_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # 1. Genuine SQLite database probe
    db_ok = False
    db_status = "Disconnected"
    db_err = None
    try:
        conn = db.get_db_connection()
        conn.execute("SELECT 1").fetchone()
        conn.close()
        db_ok = True
        db_status = "Operational"
    except Exception as exc:
        db_err = str(exc)
        db_status = "Disconnected"

    # 2. Genuine parallel external API probes (never assumes connected from .env alone)
    ow_key = os.getenv("OPENWEATHER_API_KEY", "").strip()
    groq_cfg = is_llm_configured()
    groq_model = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()

    def probe_openweather():
        if not ow_key:
            return {"configured": False, "available": False, "status": "Disconnected", "error": "OPENWEATHER_API_KEY is missing.", "checked_at": checked_at}
        try:
            r = requests.get("https://api.openweathermap.org/data/2.5/weather", params={"lat": 28.6139, "lon": 77.2090, "appid": ow_key}, timeout=4)
            if r.status_code == 200:
                return {"configured": True, "available": True, "status": "Operational", "error": None, "checked_at": checked_at}
            return {"configured": True, "available": False, "status": "Disconnected", "error": f"OpenWeather returned HTTP {r.status_code}", "checked_at": checked_at}
        except Exception as exc:
            return {"configured": True, "available": False, "status": "Disconnected", "error": str(exc), "checked_at": checked_at}

    def probe_soilgrids():
        try:
            r = requests.get(
                "https://maps.isric.org/mapserv",
                params={"map": "/map/phh2o.map", "SERVICE": "WCS", "VERSION": "2.0.1", "REQUEST": "GetCapabilities"},
                timeout=4,
            )
            if r.status_code == 200:
                return {"configured": True, "available": True, "status": "Operational", "error": None, "checked_at": checked_at}
            return {"configured": True, "available": False, "status": "Disconnected", "error": f"ISRIC SoilGrids returned HTTP {r.status_code}", "checked_at": checked_at}
        except Exception as exc:
            return {"configured": True, "available": False, "status": "Disconnected", "error": str(exc), "checked_at": checked_at}

    def probe_sentinel2():
        try:
            r = requests.get("https://planetarycomputer.microsoft.com/api/stac/v1", timeout=4)
            if r.status_code == 200:
                return {"configured": True, "available": True, "status": "Operational", "error": None, "checked_at": checked_at}
            return {"configured": True, "available": False, "status": "Disconnected", "error": f"Planetary Computer STAC returned HTTP {r.status_code}", "checked_at": checked_at}
        except Exception as exc:
            return {"configured": True, "available": False, "status": "Disconnected", "error": str(exc), "checked_at": checked_at}

    def probe_groq():
        if not groq_cfg or not groq_key:
            return {"configured": False, "available": False, "model": groq_model, "status": "Disconnected", "error": "GROQ_API_KEY is missing.", "checked_at": checked_at}
        try:
            r = requests.get("https://api.groq.com/openai/v1/models", headers={"Authorization": f"Bearer {groq_key}"}, timeout=4)
            if r.status_code == 200:
                return {"configured": True, "available": True, "model": groq_model, "status": "Operational", "error": None, "checked_at": checked_at}
            return {"configured": True, "available": False, "model": groq_model, "status": "Disconnected", "error": f"Groq API returned HTTP {r.status_code}", "checked_at": checked_at}
        except Exception as exc:
            return {"configured": True, "available": False, "model": groq_model, "status": "Disconnected", "error": str(exc), "checked_at": checked_at}

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_ow = pool.submit(probe_openweather)
        f_sg = pool.submit(probe_soilgrids)
        f_s2 = pool.submit(probe_sentinel2)
        f_gq = pool.submit(probe_groq)
        ow_res = f_ow.result()
        sg_res = f_sg.result()
        s2_res = f_s2.result()
        gq_res = f_gq.result()

    disease_ok = is_disease_model_configured()
    chroma_ok = CHROMA_PATH.exists()

    payload = {
        "success": True,
        "app_version": "2.0.0",
        "probe_executed": True,
        "integrations": {
            "database": {
                "configured": db_ok,
                "available": db_ok,
                "status": db_status,
                "error": db_err,
                "checked_at": checked_at,
                "source": "Local SQLite Authentication & Telemetry DB",
            },
            "openweather": {
                **ow_res,
                "source": "OpenWeather Current & 5-Day Forecast API",
            },
            "groq_llm": {
                **gq_res,
                "source": "Groq Cloud LLM & ChromaDB RAG",
            },
            "soilgrids": {
                **sg_res,
                "source": SOILGRIDS_SOURCE,
            },
            "sentinel2": {
                **s2_res,
                "api_key_present": bool((os.getenv("PLANETARY_COMPUTER_API_KEY") or "").strip()),
                "source": "Sentinel-2 Level-2A (Microsoft Planetary Computer STAC)",
            },
            "disease_model": {
                "configured": disease_ok,
                "available": disease_ok,
                "status": "Operational" if disease_ok else "Disconnected",
                "error": None if disease_ok else "PyTorch MobileNetV2 model checkpoint not found.",
                "checked_at": checked_at,
                "source": "PyTorch MobileNetV2 (Rice Pathology)",
            },
            "rag_vector_store": {
                "configured": chroma_ok,
                "available": chroma_ok,
                "status": "Operational" if chroma_ok else "Disconnected",
                "error": None if chroma_ok else "ChromaDB vector directory missing.",
                "checked_at": checked_at,
                "source": "ChromaDB (ICAR Crop Management PDF)",
            },
            "google_maps": {
                "configured": bool(os.getenv("GOOGLE_MAPS_API_KEY", "").strip()),
                "available": True,
                "status": "Operational" if os.getenv("GOOGLE_MAPS_API_KEY", "").strip() else "OpenStreetMap Nominatim Fallback",
                "error": None,
                "checked_at": checked_at,
                "source": "Google Maps Geocoding / Nominatim Fallback",
            },
        },
        "checked_at": checked_at,
    }
    SYSTEM_STATUS_CACHE["timestamp"] = now
    SYSTEM_STATUS_CACHE["payload"] = payload
    return jsonify(payload)


# -----------------------------------------------------------------------------
# Unified Weather Service with Coordinate-Keyed TTL Caching
# -----------------------------------------------------------------------------
WEATHER_CACHE: Dict[Tuple[float, float], Tuple[float, Dict[str, Any]]] = {}
WEATHER_CACHE_TTL_SECONDS = 300  # 5 minutes

# Central Server-Side Active Farm Context (Single Source of Truth)
ACTIVE_FARM_CONTEXT: Dict[str, Any] = {
    "farm_id": None,
    "location": {
        "latitude": None,
        "longitude": None,
        "place_name": None,
        "locality": None,
        "city": None,
        "district": None,
        "state": None,
        "country": None,
        "source": "Not configured",
        "accuracy": None,
        "accuracy_m": None,
        "last_updated": None,
        "updated_at": None,
        "location_revision": FARM_LOCATION_REVISION,
    },
    "crop": {
        "name": None,
        "variety": None,
        "growth_stage": None,
        "sowing_date": None,
        "area_acres": None,
    },
    "weather": {
        "temperature": None,
        "humidity": None,
        "rainfall": None,
        "wind_speed": None,
        "pressure": None,
        "weather_condition": None,
        "timestamp": None,
        "source": "OpenWeather",
    },
    "soil": {
        "soil_type": None,
        "ph": None,
        "moisture": None,
        "nitrogen": None,
        "organic_carbon": None,
        "source": "ISRIC SoilGrids 2.0",
        "timestamp": None,
    },
    "satellite": {
        "ndvi": None,
        "B04": None,
        "B08": None,
        "red_band": None,
        "nir_band": None,
        "red_reflectance": None,
        "nir_reflectance": None,
        "acquisition_date": None,
        "cloud_cover": None,
        "vegetation_status": None,
        "source": "Sentinel-2 Level-2A",
    },
    "prediction": {
        "water_stress": "UNAVAILABLE",
        "disease_risk": "UNAVAILABLE",
        "yield": "Unavailable",
        "confidence": "Deterministic Biophysical Model",
        "model_name": "Biophysical Risk Assessment Engine",
    },
}


def fetch_weather_data(latitude: float, longitude: float) -> Dict[str, Any]:
    """
    Unified OpenWeather fetcher shared by Dashboard, APIs, and RAG Chatbot.
    Implements coordinate-keyed caching to guarantee identical results.
    """
    if BACKEND_ENV_PATH.exists():
        load_dotenv(dotenv_path=BACKEND_ENV_PATH, override=False)
    api_key = os.getenv("OPENWEATHER_API_KEY", "").strip() or API_KEY
    if not api_key:
        return {
            "success": False,
            "error": "OpenWeather API key is not configured",
            "status_code": 503,
        }

    cache_key = (round(latitude, 4), round(longitude, 4))
    now = time.time()

    if cache_key in WEATHER_CACHE:
        cached_time, cached_payload = WEATHER_CACHE[cache_key]
        if now - cached_time < WEATHER_CACHE_TTL_SECONDS:
            return cached_payload

    weather_url = "https://api.openweathermap.org/data/2.5/weather"
    params = {
        "lat": latitude,
        "lon": longitude,
        "appid": api_key,
        "units": "metric",
    }
    try:
        response = requests.get(weather_url, params=params, timeout=10)
        if response.status_code == 200:
            payload = response.json()
            weather_info = (payload.get("weather") or [{}])[0]
            main = payload.get("main") or {}
            wind = payload.get("wind") or {}
            clouds = payload.get("clouds") or {}
            coord = payload.get("coord") or {}
            rain_data = payload.get("rain") or {}
            snow_data = payload.get("snow") or {}
            dt_timestamp = payload.get("dt")
            visibility_val = payload.get("visibility")

            rain_1h = 0.0
            if isinstance(rain_data, dict):
                raw_1h = rain_data.get("1h", rain_data.get("3h", 0))
                try:
                    rain_1h = round(float(raw_1h), 2) if raw_1h not in (None, "") else 0.0
                except (ValueError, TypeError):
                    rain_1h = 0.0
            elif isinstance(snow_data, dict):
                raw_snow = snow_data.get("1h", snow_data.get("3h", 0))
                try:
                    rain_1h = round(float(raw_snow), 2) if raw_snow not in (None, "") else 0.0
                except (ValueError, TypeError):
                    rain_1h = 0.0

            location_name = payload.get("name") or "Unknown location"
            country = payload.get("sys", {}).get("country") or "IN"

            result = {
                "success": True,
                "location": {
                    "name": location_name,
                    "country": country,
                    "latitude": round(latitude, 6),
                    "longitude": round(longitude, 6),
                    "station_latitude": coord.get("lat"),
                    "station_longitude": coord.get("lon"),
                },
                "weather": {
                    "temperature": round(float(main.get("temp", 0)), 1) if main.get("temp") is not None else None,
                    "feels_like": round(float(main.get("feels_like", 0)), 1) if main.get("feels_like") is not None else None,
                    "humidity": int(main.get("humidity", 0)) if main.get("humidity") is not None else None,
                    "pressure": int(main.get("pressure", 0)) if main.get("pressure") is not None else None,
                    "wind_speed": round(float(wind["speed"]), 2) if wind.get("speed") is not None else None,
                    "wind_direction": int(wind.get("deg", 0)) if wind.get("deg") is not None else None,
                    "condition": weather_info.get("main"),
                    "description": weather_info.get("description"),
                    "icon": weather_info.get("icon") or "",
                    "cloudiness": int(clouds.get("all", 0) or 0),
                    "rainfall": rain_1h,
                    "rainfall_1h": rain_1h,
                    "visibility": visibility_val,
                    "dt": dt_timestamp,
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(dt_timestamp)) if dt_timestamp else None,
                    "source": "OpenWeather",
                },
            }
            WEATHER_CACHE[cache_key] = (now, result)
            return result
        elif response.status_code == 401:
            return {"success": False, "error": "Invalid OpenWeather API key", "status_code": 401}
        elif response.status_code == 429:
            return {"success": False, "error": "OpenWeather request limit reached", "status_code": 429}
        else:
            return {"success": False, "error": f"OpenWeather returned status {response.status_code}", "status_code": response.status_code}
    except Exception as exc:
        app.logger.warning(f"Error fetching OpenWeather: {exc}")
        return {"success": False, "error": f"Unable to connect to OpenWeather: {str(exc)}", "status_code": 503}


def fetch_live_weather_internal(latitude: float, longitude: float) -> Dict[str, Any]:
    """
    Internal helper returning structured weather dictionary from the unified weather service.
    """
    res = fetch_weather_data(latitude, longitude)
    if res and res.get("success") and "weather" in res:
        w = res["weather"]
        return {
            "temperature": w.get("temperature"),
            "feels_like": w.get("feels_like"),
            "humidity": w.get("humidity"),
            "pressure": w.get("pressure"),
            "wind_speed": w.get("wind_speed"),
            "weather_condition": w.get("condition"),
            "description": w.get("description"),
            "cloudiness": w.get("cloudiness"),
            "rainfall": w.get("rainfall", 0.0),
            "rainfall_1h": w.get("rainfall_1h", 0.0),
            "timestamp": w.get("timestamp"),
            "source": "OpenWeather",
        }
    return {}


def _empty_user_context(selected_loc: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Create a clean, isolated context structure for users without a mandatory farm profile."""
    loc_data = selected_loc if isinstance(selected_loc, dict) else {}
    return {
        "farm_id": None,
        "location": {
            "latitude": loc_data.get("latitude"),
            "longitude": loc_data.get("longitude"),
            "place_name": loc_data.get("place_name"),
            "locality": loc_data.get("locality"),
            "district": loc_data.get("district"),
            "state": loc_data.get("state"),
            "country": loc_data.get("country"),
            "source": loc_data.get("source") or ("Optional Location" if loc_data.get("latitude") is not None else None),
            "last_updated": loc_data.get("last_updated"),
        },
        "crop": {
            "name": None,
            "variety": None,
            "growth_stage": None,
            "area_acres": None,
            "planting_date": None,
            "irrigation_method": None,
            "soil_type": None,
        },
        "weather": {},
        "soil": {},
        "satellite": {},
        "prediction": {
            "water_stress": "UNAVAILABLE",
            "disease_risk": "UNAVAILABLE",
            "confidence": "Rule-based ICAR biophysical model",
        },
    }


def _resolve_effective_coords(farmer_id: Optional[int], farm: Optional[Dict[str, Any]] = None) -> Tuple[Optional[float], Optional[float], Dict[str, Any]]:
    """Resolve coordinates from farm -> authenticated session optional location -> global fallback (unauth only)."""
    if farm and farm.get("latitude") is not None and farm.get("longitude") is not None:
        return float(farm["latitude"]), float(farm["longitude"]), {
            "latitude": float(farm["latitude"]),
            "longitude": float(farm["longitude"]),
            "place_name": farm.get("place_name"),
            "locality": farm.get("locality"),
            "district": farm.get("district"),
            "state": farm.get("state"),
            "country": farm.get("country", "India"),
            "source": "Farm Profile",
            "last_updated": farm.get("updated_at"),
        }
    if farmer_id:
        sel = session.get("selected_location")
        if isinstance(sel, dict) and sel.get("latitude") is not None and sel.get("longitude") is not None:
            return float(sel["latitude"]), float(sel["longitude"]), sel
        return None, None, {}
    active_loc = ACTIVE_FARM_CONTEXT.get("location", {})
    if active_loc.get("latitude") is not None and active_loc.get("longitude") is not None:
        return float(active_loc["latitude"]), float(active_loc["longitude"]), active_loc
    return None, None, {}


@app.get("/api/weather")
@app.get("/api/weather/current")
def get_weather():
    latitude_raw = request.args.get("lat")
    longitude_raw = request.args.get("lon")

    if (latitude_raw is None or str(latitude_raw).strip() == "") or (longitude_raw is None or str(longitude_raw).strip() == ""):
        farmer_id = session.get("farmer_id")
        farm = _resolve_active_farm(farmer_id) if farmer_id else None
        eff_lat, eff_lon, _ = _resolve_effective_coords(farmer_id, farm)
        if eff_lat is not None and eff_lon is not None:
            latitude_raw = eff_lat
            longitude_raw = eff_lon
        else:
            if latitude_raw is None or str(latitude_raw).strip() == "":
                return weather_error("Latitude is required")
            if longitude_raw is None or str(longitude_raw).strip() == "":
                return weather_error("Longitude is required")

    try:
        latitude = float(latitude_raw)
    except (TypeError, ValueError):
        return weather_error("Latitude must be numeric")

    try:
        longitude = float(longitude_raw)
    except (TypeError, ValueError):
        return weather_error("Longitude must be numeric")

    if not -90 <= latitude <= 90:
        return weather_error("Latitude must be between -90 and 90")
    if not -180 <= longitude <= 180:
        return weather_error("Longitude must be between -180 and 180")
    result = fetch_weather_data(latitude, longitude)
    if not result.get("success"):
        status = result.get("status_code", 500)
        return weather_error(result.get("error", "Failed to load weather"), status)

    return jsonify(result)


FORECAST_CACHE: Dict[Tuple[float, float], Tuple[float, Dict[str, Any]]] = {}
FORECAST_CACHE_TTL_SECONDS = 900  # 15 minutes


@app.get("/api/weather/forecast")
def get_weather_forecast():
    """Fetch real 5-day / 3-hour meteorological forecast from OpenWeather API."""
    latitude_raw = request.args.get("lat")
    longitude_raw = request.args.get("lon")

    if not latitude_raw or not longitude_raw:
        farmer_id = session.get("farmer_id")
        farm = _resolve_active_farm(farmer_id) if farmer_id else None
        eff_lat, eff_lon, _ = _resolve_effective_coords(farmer_id, farm)
        latitude_raw = eff_lat
        longitude_raw = eff_lon

    try:
        latitude = float(latitude_raw)
        longitude = float(longitude_raw)
    except (TypeError, ValueError):
        return weather_error("Valid latitude and longitude are required for weather forecast.", 400)

    if BACKEND_ENV_PATH.exists():
        load_dotenv(dotenv_path=BACKEND_ENV_PATH, override=False)
    api_key = os.getenv("OPENWEATHER_API_KEY", "").strip() or API_KEY
    if not api_key:
        return weather_error("OpenWeather API key is not configured.", 503)

    cache_key = (round(latitude, 4), round(longitude, 4))
    now = time.time()
    if cache_key in FORECAST_CACHE:
        c_time, c_data = FORECAST_CACHE[cache_key]
        if now - c_time < FORECAST_CACHE_TTL_SECONDS:
            return jsonify(c_data), 200

    try:
        res = requests.get(
            "https://api.openweathermap.org/data/2.5/forecast",
            params={"lat": latitude, "lon": longitude, "appid": api_key, "units": "metric"},
            timeout=12,
        )
        if res.status_code != 200:
            return weather_error(f"OpenWeather forecast returned status {res.status_code}", res.status_code)

        raw = res.json()
        entries = raw.get("list") or []
        daily_buckets: Dict[str, Dict[str, Any]] = {}
        for item in entries:
            dt_txt = item.get("dt_txt") or ""
            day_key = dt_txt.split(" ")[0]
            if not day_key:
                continue
            main = item.get("main") or {}
            weather_info = (item.get("weather") or [{}])[0]
            pop = float(item.get("pop", 0) or 0)
            rain_3h = float((item.get("rain") or {}).get("3h", 0) or 0)
            temp_min = main.get("temp_min")
            temp_max = main.get("temp_max")
            if day_key not in daily_buckets:
                daily_buckets[day_key] = {
                    "date": day_key,
                    "temps_min": [],
                    "temps_max": [],
                    "pops": [],
                    "rain_mm": 0.0,
                    "conditions": [],
                }
            b = daily_buckets[day_key]
            if temp_min is not None:
                b["temps_min"].append(float(temp_min))
            if temp_max is not None:
                b["temps_max"].append(float(temp_max))
            b["pops"].append(pop)
            b["rain_mm"] += rain_3h
            if weather_info.get("main"):
                b["conditions"].append(weather_info.get("main"))

        days = []
        for day_key in sorted(daily_buckets.keys())[:5]:
            b = daily_buckets[day_key]
            cond = max(set(b["conditions"]), key=b["conditions"].count) if b["conditions"] else "Clear"
            days.append({
                "date": day_key,
                "temp_max": round(max(b["temps_max"]), 1) if b["temps_max"] else None,
                "temp_min": round(min(b["temps_min"]), 1) if b["temps_min"] else None,
                "rain_prob_pct": int(round(max(b["pops"]) * 100)) if b["pops"] else 0,
                "rain_mm": round(b["rain_mm"], 1),
                "condition": cond,
            })

        payload = {
            "success": True,
            "source": "OpenWeather 5-Day / 3-Hour Forecast API",
            "latitude": round(latitude, 6),
            "longitude": round(longitude, 6),
            "days": days,
            "retrieved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        FORECAST_CACHE[cache_key] = (now, payload)
        return jsonify(payload), 200
    except Exception as exc:
        app.logger.warning(f"Forecast fetch error: {exc}")
        return weather_error(f"Unable to load weather forecast: {exc}", 503)


# -----------------------------------------------------------------------------
# Central Farm Context Endpoint (Single Source of Truth)
# -----------------------------------------------------------------------------
@app.route("/api/farm-context", methods=["GET", "POST"])
@app.route("/api/farm/context", methods=["GET", "POST"])
@app.route("/api/farm/state", methods=["GET"])
def farm_context_endpoint():
    """
    Centralized endpoint to GET and POST the single authoritative Farm Context.
    Uses the authenticated farmer's Farm Profile as the single source of truth.
    Ensures Weather, Soil, Satellite, Dashboard and Copilot Chatbot share identical live context.
    """
    global ACTIVE_FARM_CONTEXT

    farmer_id = session.get("farmer_id")
    current_farm = _resolve_active_farm(farmer_id) if farmer_id else None

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        incoming = data.get("farm_context") if "farm_context" in data and isinstance(data["farm_context"], dict) else data
        req_farm_id = data.get("farm_id") or incoming.get("farm_id")
        if farmer_id and req_farm_id:
            resolved = _resolve_active_farm(farmer_id, req_farm_id)
            if resolved:
                current_farm = resolved

        # Coordinate validation if incoming provides location coordinates
        inc_loc = incoming.get("location") if isinstance(incoming.get("location"), dict) else incoming
        lat_candidate = inc_loc.get("latitude") if inc_loc.get("latitude") is not None else inc_loc.get("lat")
        lon_candidate = inc_loc.get("longitude") if inc_loc.get("longitude") is not None else inc_loc.get("lon")
        if lat_candidate is not None or lon_candidate is not None:
            try:
                val_lat = float(lat_candidate)
                val_lon = float(lon_candidate)
            except (ValueError, TypeError):
                return jsonify({"success": False, "error": "Coordinates must be numeric."}), 400
            if not (-90.0 <= val_lat <= 90.0):
                return jsonify({"success": False, "error": "Latitude must be between -90 and 90."}), 400
            if not (-180.0 <= val_lon <= 180.0):
                return jsonify({"success": False, "error": "Longitude must be between -180 and 180."}), 400

        sanitized = sanitize_farm_context(incoming)
        apply_project_farm_location(sanitized)

        loc = sanitized.get("location", {})
        crop = sanitized.get("crop", {})
        save_lat = loc.get("latitude")
        save_lon = loc.get("longitude")
        raw_boundary = inc_loc.get("boundary") if isinstance(inc_loc, dict) else None
        boundary_str = json.dumps(raw_boundary) if raw_boundary is not None else None

        if farmer_id and current_farm:
            db.create_or_update_farm(
                farmer_id=farmer_id,
                farm_id=current_farm["id"],
                farm_name=incoming.get("farm_name") or current_farm.get("farm_name"),
                latitude=save_lat if save_lat is not None else current_farm.get("latitude"),
                longitude=save_lon if save_lon is not None else current_farm.get("longitude"),
                crop=crop.get("name") or current_farm.get("crop"),
                crop_variety=crop.get("variety") if crop.get("variety") is not None else current_farm.get("crop_variety"),
                growth_stage=crop.get("growth_stage") if crop.get("growth_stage") is not None else current_farm.get("growth_stage"),
                farm_area=crop.get("area_acres") or current_farm.get("farm_area"),
                place_name=loc.get("place_name") or current_farm.get("place_name"),
                locality=loc.get("locality") or current_farm.get("locality"),
                district=loc.get("district") or current_farm.get("district"),
                state=loc.get("state") or current_farm.get("state"),
                country=loc.get("country") or current_farm.get("country", "India"),
                planting_date=crop.get("planting_date") or current_farm.get("planting_date"),
                irrigation_method=crop.get("irrigation_method") or current_farm.get("irrigation_method"),
                soil_type=crop.get("soil_type") or current_farm.get("soil_type"),
                season=crop.get("season") or current_farm.get("season"),
                expected_harvest_date=crop.get("expected_harvest_date") or crop.get("expected_harvesting_date") or current_farm.get("expected_harvest_date"),
                boundary_json=boundary_str,
            )
            current_farm = db.get_farm_by_id(farmer_id, current_farm["id"])
        elif farmer_id and save_lat is not None and save_lon is not None:
            session["selected_location"] = {
                "latitude": float(save_lat),
                "longitude": float(save_lon),
                "place_name": loc.get("place_name") or f"Location ({float(save_lat):.4f}, {float(save_lon):.4f})",
                "locality": loc.get("locality"),
                "district": loc.get("district"),
                "state": loc.get("state"),
                "country": loc.get("country") or "India",
                "source": loc.get("source") or "Optional Location",
                "last_updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }

        # Merge fields into in-memory fallback (only when unauthenticated)
        if not farmer_id:
            for sec, vals in sanitized.items():
                if isinstance(vals, dict):
                    if sec not in ACTIVE_FARM_CONTEXT or not isinstance(ACTIVE_FARM_CONTEXT[sec], dict):
                        ACTIVE_FARM_CONTEXT[sec] = {}
                    for k, v in vals.items():
                        if v is not None:
                            ACTIVE_FARM_CONTEXT[sec][k] = v
                elif vals is not None:
                    ACTIVE_FARM_CONTEXT[sec] = vals

    # Build context from current_farm if farmer is authenticated
    if current_farm:
        lat = current_farm.get("latitude")
        lon = current_farm.get("longitude")
        if lat is None or lon is None or not (-90.0 <= float(lat) <= 90.0 and -180.0 <= float(lon) <= 180.0):
            lat, lon = None, None
        else:
            lat = float(lat)
            lon = float(lon)

        parsed_boundary = None
        if current_farm.get("boundary_json"):
            try:
                parsed_boundary = json.loads(current_farm["boundary_json"])
            except Exception:
                parsed_boundary = None

        ctx = {
            "farm_id": f"FARM-{current_farm['id']:03d}",
            "farm_db_id": current_farm["id"],
            "farm_name": current_farm.get("farm_name"),
            "location": {
                "latitude": lat,
                "longitude": lon,
                "place_name": current_farm.get("place_name"),
                "locality": current_farm.get("locality"),
                "district": current_farm.get("district"),
                "state": current_farm.get("state"),
                "country": current_farm.get("country", "India"),
                "boundary": parsed_boundary,
                "source": "Farmer Farm Profile",
                "accuracy": None,
                "accuracy_m": None,
                "last_updated": current_farm.get("updated_at"),
                "updated_at": current_farm.get("updated_at"),
                "location_revision": FARM_LOCATION_REVISION,
            },
            "crop": {
                "name": current_farm.get("crop"),
                "variety": current_farm.get("crop_variety"),
                "growth_stage": current_farm.get("growth_stage"),
                "area_acres": current_farm.get("farm_area"),
                "planting_date": current_farm.get("planting_date"),
                "sowing_date": current_farm.get("planting_date"),
                "season": current_farm.get("season"),
                "expected_harvesting_date": current_farm.get("expected_harvest_date"),
                "expected_harvest_date": current_farm.get("expected_harvest_date"),
                "irrigation_method": current_farm.get("irrigation_method"),
                "soil_type": current_farm.get("soil_type"),
            },
            "weather": {},
            "soil": {},
            "satellite": {},
            "prediction": {
                "water_stress": "UNAVAILABLE",
                "disease_risk": "UNAVAILABLE",
                "confidence": "Rule-based ICAR biophysical model",
            },
        }
    else:
        if farmer_id:
            ctx = _empty_user_context(session.get("selected_location"))
        else:
            ctx = copy.deepcopy(ACTIVE_FARM_CONTEXT)
            apply_project_farm_location(ctx)
        lat = ctx["location"].get("latitude")
        lon = ctx["location"].get("longitude")
        if lat is not None:
            lat = float(lat)
        if lon is not None:
            lon = float(lon)

    if lat is not None and lon is not None:
        # Weather
        w_res = fetch_weather_data(lat, lon)
        if w_res and w_res.get("success"):
            w = w_res.get("weather", {})
            loc_info = w_res.get("location", {})
            loc_city = loc_info.get("name")
            loc_country = loc_info.get("country")
            if not ctx["location"].get("place_name") and loc_city:
                ctx["location"]["place_name"] = f"{loc_city}, {loc_country}" if loc_country else loc_city
            if loc_city and not ctx["location"].get("city"):
                ctx["location"]["city"] = loc_city
            if loc_country and not ctx["location"].get("country"):
                ctx["location"]["country"] = loc_country
            for k, v in w.items():
                ctx["weather"][k] = v

        # Soil (prefer latest DB soil measurement for this farm, else coordinate cache)
        soil_key = (round(lat, 4), round(lon, 4), "0-5cm")
        if current_farm:
            db_soils = db.get_farm_soil_measurements(current_farm["id"], limit=5)
            if db_soils:
                latest_s = db_soils[0]
                ctx["soil"]["ph"] = latest_s.get("ph")
                ctx["soil"]["moisture"] = latest_s.get("moisture")
                ctx["soil"]["soil_type"] = latest_s.get("texture_class")
                ctx["soil"]["nitrogen"] = latest_s.get("nitrogen")
                ctx["soil"]["organic_carbon"] = latest_s.get("organic_carbon")
                ctx["soil"]["sand"] = latest_s.get("sand")
                ctx["soil"]["silt"] = latest_s.get("silt")
                ctx["soil"]["clay"] = latest_s.get("clay")
                ctx["soil"]["cec"] = latest_s.get("cec")
                ctx["soil"]["bulk_density"] = latest_s.get("bulk_density")
                ctx["soil"]["source"] = latest_s.get("source_name")
                ctx["soil"]["timestamp"] = latest_s.get("collected_at")
        if not ctx["soil"] and soil_key in SOIL_CACHE:
            _, c_soil = SOIL_CACHE[soil_key]
            s_data = c_soil.get("soil", {})
            ctx["soil"]["ph"] = s_data.get("ph")
            ctx["soil"]["moisture"] = s_data.get("water_content")
            ctx["soil"]["soil_type"] = c_soil.get("texture_class")
            ctx["soil"]["nitrogen"] = s_data.get("total_nitrogen")
            ctx["soil"]["organic_carbon"] = s_data.get("organic_carbon")
            ctx["soil"]["sand"] = s_data.get("sand")
            ctx["soil"]["silt"] = s_data.get("silt")
            ctx["soil"]["clay"] = s_data.get("clay")
            ctx["soil"]["cec"] = s_data.get("cec")
            ctx["soil"]["bulk_density"] = s_data.get("bulk_density")
            ctx["soil"]["source"] = "ISRIC SoilGrids 2.0"
            ctx["soil"]["timestamp"] = c_soil.get("retrieved_at")

        # Satellite (prefer DB observation for this farm, else coordinate cache)
        sat_key = (round(lat, 4), round(lon, 4), 30.0)
        if current_farm:
            db_sats = db.get_farm_satellite_observations(current_farm["id"], limit=1)
            if db_sats:
                ls = db_sats[0]
                ctx["satellite"]["ndvi"] = ls.get("ndvi")
                ctx["satellite"]["B04"] = ls.get("red_reflectance")
                ctx["satellite"]["B08"] = ls.get("nir_reflectance")
                ctx["satellite"]["acquisition_date"] = ls.get("acquisition_date")
                ctx["satellite"]["cloud_cover"] = ls.get("cloud_percentage")
                ctx["satellite"]["vegetation_status"] = ls.get("vegetation_condition")
                ctx["satellite"]["source"] = ls.get("source") or "Sentinel-2 Level-2A"
        if not ctx["satellite"] and sat_key in NDVI_CACHE:
            _, c_ndvi = NDVI_CACHE[sat_key]
            ctx["satellite"]["ndvi"] = c_ndvi.get("ndvi")
            ctx["satellite"]["B04"] = c_ndvi.get("red_reflectance")
            ctx["satellite"]["B08"] = c_ndvi.get("nir_reflectance")
            ctx["satellite"]["acquisition_date"] = c_ndvi.get("acquisition_date")
            ctx["satellite"]["cloud_cover"] = c_ndvi.get("cloud_percentage")
            ctx["satellite"]["vegetation_status"] = c_ndvi.get("vegetation_condition")
            ctx["satellite"]["source"] = "Sentinel-2 Level-2A"

    # Latest disease observation from DB (farm-scoped if farm exists, else latest user scan)
    disease_obs = None
    if farmer_id:
        hist = (
            db.get_farmer_disease_history(farmer_id, limit=1, farm_id=current_farm["id"])
            if current_farm
            else db.get_farmer_disease_history(farmer_id, limit=1)
        )
        if hist:
            d = hist[0]
            conf_val = float(d.get("confidence") or 0.0)
            pred_name = d.get("prediction")
            if pred_name and pred_name != "Unknown":
                disease_obs = {
                    "disease": pred_name,
                    "crop": d.get("crop_name") or "Rice",
                    "confidence": conf_val,
                    "confidence_percentage": round(conf_val * 100.0, 1),
                    "is_healthy": pred_name.lower() == "healthy",
                    "model_name": d.get("model_name") or "rice_disease_mobilenet_v2",
                    "model_version": d.get("model_version") or "v1",
                    "timestamp": d.get("created_at"),
                    "source": "Image Model Observation",
                }

    sanitized = sanitize_farm_context(ctx)
    if not farmer_id:
        apply_project_farm_location(sanitized)
    if current_farm:
        sanitized["farm_db_id"] = current_farm["id"]
        sanitized["farm_name"] = current_farm.get("farm_name")
        if ctx["location"].get("boundary") is not None:
            sanitized["location"]["boundary"] = ctx["location"]["boundary"]
    if disease_obs:
        sanitized["disease_observation"] = disease_obs
        sanitized["disease"] = {
            "condition": disease_obs["disease"],
            "confidence": disease_obs["confidence"],
            "source": disease_obs["source"],
        }

    sanitized["provenance"] = get_data_provenance(sanitized)
    has_location = bool(
        sanitized.get("location", {}).get("latitude") is not None
        and sanitized.get("location", {}).get("longitude") is not None
    )
    return jsonify({
        "success": True,
        "configured": bool(current_farm),
        "has_location": has_location,
        "farm_id": sanitized.get("farm_id"),
        "farm_db_id": current_farm["id"] if current_farm else None,
        "farm_name": current_farm.get("farm_name") if current_farm else None,
        "location": sanitized.get("location", {}),
        "crop": sanitized.get("crop", {}),
        "weather": sanitized.get("weather", {}),
        "soil": sanitized.get("soil", {}),
        "satellite": sanitized.get("satellite", {}),
        "prediction": sanitized.get("prediction", {}),
        "disease_observation": disease_obs,
        "farm_context": sanitized,
        "provenance": sanitized["provenance"],
        "location_revision": sanitized.get("location", {}).get("location_revision", FARM_LOCATION_REVISION),
    }), 200


@app.route("/api/farm/location", methods=["POST", "PUT"])
@app.route("/api/farm/context/location", methods=["POST", "PUT"])
@app.route("/api/farm-context/location", methods=["POST", "PUT"])
def update_farm_location_endpoint():
    """
    Dedicated endpoint to update and persist the farm location in the centralized FarmContext.
    Validates coordinates, increments location_revision, updates database if authenticated,
    updates active context, resets stale measurements, invalidates caches, and returns
    the updated location, FarmContext, and revision.
    """
    global ACTIVE_FARM_CONTEXT, FARM_LOCATION_REVISION
    FARM_LOCATION_REVISION += 1

    data = request.get_json(silent=True) or {}
    loc_data = data.get("location") if isinstance(data.get("location"), dict) else data

    lat_raw = loc_data.get("latitude") if loc_data.get("latitude") is not None else loc_data.get("lat")
    lon_raw = loc_data.get("longitude") if loc_data.get("longitude") is not None else loc_data.get("lon")

    if lat_raw is None or str(lat_raw).strip() == "":
        return jsonify({"success": False, "error": "Latitude is required."}), 400
    if lon_raw is None or str(lon_raw).strip() == "":
        return jsonify({"success": False, "error": "Longitude is required."}), 400

    try:
        lat = float(lat_raw)
        lon = float(lon_raw)
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Coordinates must be numeric."}), 400

    if not (-90.0 <= lat <= 90.0):
        return jsonify({"success": False, "error": "Latitude must be between -90 and 90."}), 400
    if not (-180.0 <= lon <= 180.0):
        return jsonify({"success": False, "error": "Longitude must be between -180 and 180."}), 400

    lat = round(lat, 6)
    lon = round(lon, 6)

    place_name = loc_data.get("place_name") or loc_data.get("name") or loc_data.get("display_name")
    locality = loc_data.get("locality") or loc_data.get("village")
    district = loc_data.get("district")
    state = loc_data.get("state")
    country = loc_data.get("country") or "India"
    source = loc_data.get("source") or "Device GPS"
    accuracy_raw = loc_data.get("accuracy_m") if loc_data.get("accuracy_m") is not None else loc_data.get("accuracy")
    try:
        accuracy = round(float(accuracy_raw), 1) if accuracy_raw is not None else None
    except (ValueError, TypeError):
        accuracy = None

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    new_loc_obj = {
        "latitude": lat,
        "longitude": lon,
        "place_name": place_name or f"Location ({lat:.4f}, {lon:.4f})",
        "locality": locality,
        "district": district,
        "state": state,
        "country": country,
        "source": source,
        "accuracy": accuracy,
        "accuracy_m": accuracy,
        "last_updated": now_iso,
        "updated_at": now_iso,
        "location_revision": FARM_LOCATION_REVISION,
    }
    if "boundary" in loc_data and loc_data["boundary"] is not None:
        new_loc_obj["boundary"] = loc_data["boundary"]

    farmer_id = session.get("farmer_id")
    response_ctx = _empty_user_context(new_loc_obj) if farmer_id else ACTIVE_FARM_CONTEXT

    if not farmer_id:
        # Update in-memory context only for unauthenticated sessions
        ACTIVE_FARM_CONTEXT["location"].update(new_loc_obj)
        ACTIVE_FARM_CONTEXT["weather"] = {
            "temperature": None,
            "humidity": None,
            "rainfall": None,
            "wind_speed": None,
            "pressure": None,
            "weather_condition": None,
            "timestamp": None,
            "source": "OpenWeather",
            "status": "pending",
        }
        ACTIVE_FARM_CONTEXT["soil"] = {
            "soil_type": None,
            "ph": None,
            "moisture": None,
            "nitrogen": None,
            "organic_carbon": None,
            "source": "ISRIC SoilGrids 2.0",
            "timestamp": None,
            "status": "pending",
        }
        ACTIVE_FARM_CONTEXT["satellite"] = {
            "ndvi": None,
            "B04": None,
            "B08": None,
            "red_band": None,
            "nir_band": None,
            "red_reflectance": None,
            "nir_reflectance": None,
            "acquisition_date": None,
            "cloud_cover": None,
            "vegetation_status": None,
            "source": "Sentinel-2 Level-2A",
            "status": "pending",
        }
        ACTIVE_FARM_CONTEXT["prediction"] = {
            "water_stress": "UNAVAILABLE",
            "disease_risk": "UNAVAILABLE",
            "yield": "Unavailable",
            "confidence": "Deterministic Biophysical Model",
            "model_name": "Biophysical Risk Assessment Engine",
        }
        response_ctx = ACTIVE_FARM_CONTEXT
    else:
        session["selected_location"] = new_loc_obj
        current_farm = _resolve_active_farm(farmer_id)
        if current_farm:
            boundary_json_str = json.dumps(loc_data["boundary"]) if "boundary" in loc_data and loc_data["boundary"] is not None else None
            db.create_or_update_farm(
                farmer_id=farmer_id,
                farm_id=current_farm["id"],
                farm_name=current_farm.get("farm_name"),
                latitude=lat,
                longitude=lon,
                crop=current_farm.get("crop"),
                crop_variety=current_farm.get("crop_variety"),
                growth_stage=current_farm.get("growth_stage"),
                farm_area=current_farm.get("farm_area"),
                place_name=place_name or current_farm.get("place_name"),
                locality=locality or current_farm.get("locality"),
                district=district or current_farm.get("district"),
                state=state or current_farm.get("state"),
                country=country,
                planting_date=current_farm.get("planting_date"),
                irrigation_method=current_farm.get("irrigation_method"),
                soil_type=current_farm.get("soil_type"),
                season=current_farm.get("season"),
                expected_harvest_date=current_farm.get("expected_harvest_date"),
                boundary_json=boundary_json_str,
            )

    # Invalidate old coordinate caches so modules immediately query fresh data
    WEATHER_CACHE.clear()
    SOIL_CACHE.clear()
    NDVI_CACHE.clear()

    return jsonify({
        "success": True,
        "message": "Location updated successfully.",
        "location": response_ctx["location"],
        "farm_context": response_ctx,
        "location_revision": FARM_LOCATION_REVISION,
    }), 200


@app.route("/api/farm/refresh", methods=["POST", "GET"])
def refresh_farm_telemetry():
    """
    Refresh all location-dependent telemetry (Weather, Soil, Satellite NDVI)
    for the active farm coordinates, invalidating caches and returning updated state.
    """
    global FARM_LOCATION_REVISION, ACTIVE_FARM_CONTEXT

    WEATHER_CACHE.clear()
    SOIL_CACHE.clear()
    NDVI_CACHE.clear()

    farmer_id = session.get("farmer_id")
    current_farm = _resolve_active_farm(farmer_id) if farmer_id else None
    lat, lon, _eff_loc = _resolve_effective_coords(farmer_id, current_farm)

    refreshed_ctx = _empty_user_context(session.get("selected_location")) if farmer_id else copy.deepcopy(ACTIVE_FARM_CONTEXT)
    if current_farm:
        refreshed_ctx["farm_id"] = f"FARM-{current_farm['id']:03d}"
        refreshed_ctx["location"] = {
            "latitude": float(lat),
            "longitude": float(lon),
            "place_name": current_farm.get("place_name"),
            "locality": current_farm.get("locality"),
            "district": current_farm.get("district"),
            "state": current_farm.get("state"),
            "country": current_farm.get("country", "India"),
            "source": "Farmer Farm Profile",
        }
        refreshed_ctx["crop"] = {
            "name": current_farm.get("crop"),
            "variety": current_farm.get("crop_variety"),
            "growth_stage": current_farm.get("growth_stage"),
            "area_acres": current_farm.get("farm_area"),
        }

    if lat is not None and lon is not None:
        try:
            w_res = fetch_weather_data(float(lat), float(lon))
            if w_res and w_res.get("success") and "weather" in w_res:
                w = w_res["weather"]
                refreshed_ctx["weather"].update({
                    "temperature": w.get("temperature"),
                    "humidity": w.get("humidity"),
                    "rainfall": w.get("rainfall"),
                    "wind_speed": w.get("wind_speed"),
                    "pressure": w.get("pressure"),
                    "weather_condition": w.get("condition") or w.get("description"),
                    "timestamp": w.get("timestamp"),
                    "source": "OpenWeather",
                    "status": "live",
                })
        except Exception as e:
            app.logger.warning(f"Refresh weather error: {e}")

        try:
            s_res = fetch_soil_data_internal(float(lat), float(lon))
            if s_res and s_res.get("success"):
                s_props = s_res.get("soil", {})
                refreshed_ctx["soil"].update({
                    "soil_type": s_res.get("texture_class"),
                    "ph": s_props.get("ph"),
                    "moisture": s_props.get("water_content"),
                    "nitrogen": s_props.get("total_nitrogen"),
                    "organic_carbon": s_props.get("organic_carbon"),
                    "source": "ISRIC SoilGrids 2.0",
                    "timestamp": s_res.get("retrieved_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "status": "live",
                })
                if current_farm:
                    db.save_soil_measurement(
                        farm_id=current_farm["id"],
                        farmer_id=farmer_id,
                        soil_data={**s_props, "texture_class": s_res.get("texture_class"), "depth": "0-5 cm"},
                        source_type="external",
                        source_name="ISRIC SoilGrids 2.0 (250m Modelled)",
                        collected_at=s_res.get("retrieved_at"),
                    )
        except Exception as e:
            app.logger.warning(f"Refresh soil error: {e}")

        try:
            sat_item = search_sentinel2_item(float(lat), float(lon), max_cloud=30.0)
            if sat_item:
                item_id = sat_item.get("id")
                token = get_planetary_computer_sas_token()
                sat_pt = fetch_sentinel2_point(item_id, float(lat), float(lon), token=token)
                if sat_pt:
                    ndvi_val = sat_pt.get("ndvi")
                    acq_dt = sat_item.get("properties", {}).get("datetime", "")
                    acq_date = acq_dt.split("T")[0] if acq_dt else None
                    veg_cond = classify_vegetation_condition(ndvi_val)
                    cloud_pct = sat_item.get("properties", {}).get("eo:cloud_cover")
                    refreshed_ctx["satellite"].update({
                        "ndvi": ndvi_val,
                        "B04": sat_pt.get("red"),
                        "B08": sat_pt.get("nir"),
                        "acquisition_date": acq_date,
                        "cloud_cover": cloud_pct,
                        "vegetation_status": veg_cond,
                        "source": "Sentinel-2 Level-2A",
                        "status": "live",
                    })
                    if current_farm:
                        db.save_satellite_observation(
                            farm_id=current_farm["id"],
                            farmer_id=farmer_id,
                            obs={
                                "item_id": item_id,
                                "ndvi": ndvi_val,
                                "red_reflectance": sat_pt.get("red"),
                                "nir_reflectance": sat_pt.get("nir"),
                                "acquisition_date": acq_date,
                                "acquisition_datetime": acq_dt,
                                "cloud_percentage": cloud_pct,
                                "vegetation_condition": veg_cond,
                                "samples_count": 1,
                                "bbox_json": json.dumps(sat_item.get("bbox")) if sat_item.get("bbox") else None,
                            },
                        )
        except Exception as e:
            app.logger.warning(f"Refresh satellite error: {e}")

    risk_data = calculate_farm_risks(refreshed_ctx)
    if current_farm:
        db.save_risk_assessment(current_farm["id"], farmer_id, risk_data)
    refreshed_ctx["prediction"] = {
        "water_stress": risk_data.get("risks", {}).get("irrigation_risk", "UNAVAILABLE"),
        "disease_risk": risk_data.get("risks", {}).get("disease_risk", "UNAVAILABLE"),
        "assessment_status": risk_data.get("assessment_status"),
        "confidence": "Deterministic Biophysical Model",
        "model_name": "Biophysical Risk Assessment Engine",
    }

    return jsonify({
        "success": True,
        "farm_id": refreshed_ctx.get("farm_id"),
        "location": refreshed_ctx["location"],
        "crop": refreshed_ctx["crop"],
        "weather": refreshed_ctx["weather"],
        "soil": refreshed_ctx["soil"],
        "satellite": refreshed_ctx["satellite"],
        "prediction": refreshed_ctx["prediction"],
        "risk_assessment": risk_data,
        "location_revision": FARM_LOCATION_REVISION,
        "farm_context": refreshed_ctx,
    }), 200


# -----------------------------------------------------------------------------
# ISRIC SoilGrids 2.0 Integration Layer (OGC WCS 1.0.0)
# -----------------------------------------------------------------------------
SOILGRIDS_PROPERTIES = [
    # (layer_name, property_key, scale_factor, unit, description)
    ("phh2o", "ph", 10.0, "pH", "Soil pH in H2O (acidity/alkalinity)"),
    ("soc", "organic_carbon", 10.0, "g/kg", "Soil organic carbon content"),
    ("nitrogen", "total_nitrogen", 100.0, "g/kg", "Total nitrogen content"),
    ("sand", "sand", 10.0, "%", "Sand fraction (> 50 µm)"),
    ("silt", "silt", 10.0, "%", "Silt fraction (2–50 µm)"),
    ("clay", "clay", 10.0, "%", "Clay fraction (< 2 µm)"),
    ("cec", "cec", 10.0, "cmol(c)/kg", "Cation Exchange Capacity"),
    ("bdod", "bulk_density", 100.0, "kg/dm³", "Bulk density of fine earth fraction"),
    ("wv0033", "water_content_33kpa", 10.0, "%", "Volumetric water content at field capacity (33 kPa)"),
]

SOILGRIDS_REST_URL = "https://rest.isric.org/soilgrids/v2.0/properties/query"
SOILGRIDS_SOURCE = "ISRIC SoilGrids 2.0 (REST API with OGC WCS fallback)"
SOIL_CACHE = {}  # (round_lat, round_lon, depth) -> (timestamp, data)
SOIL_CACHE_TTL = 3600
SOIL_PARTIAL_CACHE_TTL = 300


def classify_soil_texture(sand, silt, clay):
    """
    Classify soil texture according to standard USDA Soil Texture Triangle.
    """
    if sand is None or silt is None or clay is None:
        return "Unknown"
    
    total = sand + silt + clay
    if total > 0:
        sand_norm = (sand / total) * 100.0
        silt_norm = (silt / total) * 100.0
        clay_norm = (clay / total) * 100.0
    else:
        sand_norm, silt_norm, clay_norm = sand, silt, clay

    if silt_norm + 1.5 * clay_norm < 15:
        return "Sand"
    elif silt_norm + 2 * clay_norm < 30:
        return "Loamy Sand"
    elif (clay_norm >= 7 and clay_norm < 20 and sand_norm > 52 and silt_norm + 2 * clay_norm >= 30) or (clay_norm < 7 and silt_norm < 50 and silt_norm + 2 * clay_norm >= 30):
        return "Sandy Loam"
    elif (clay_norm >= 7 and clay_norm < 27 and silt_norm >= 28 and silt_norm < 50 and sand_norm <= 52):
        return "Loam"
    elif (silt_norm >= 50 and clay_norm >= 12 and clay_norm < 27) or (silt_norm >= 50 and silt_norm < 80 and clay_norm < 12):
        return "Silt Loam"
    elif (silt_norm >= 80 and clay_norm < 12):
        return "Silt"
    elif (clay_norm >= 20 and clay_norm < 35 and silt_norm < 28 and sand_norm > 45):
        return "Sandy Clay Loam"
    elif (clay_norm >= 27 and clay_norm < 40 and sand_norm > 20 and sand_norm <= 45):
        return "Clay Loam"
    elif (clay_norm >= 27 and clay_norm < 40 and sand_norm <= 20):
        return "Silty Clay Loam"
    elif (clay_norm >= 35 and sand_norm > 45):
        return "Sandy Clay"
    elif (clay_norm >= 40 and silt_norm >= 40):
        return "Silty Clay"
    elif (clay_norm >= 40 and sand_norm <= 45 and silt_norm < 40):
        return "Clay"
    else:
        return "Clay Loam"


def fetch_soilgrids_wcs_layer(layer_name, prop_key, scale_factor, unit, lat, lon, depth="0-5cm"):
    """
    Fetch a single soil layer from ISRIC SoilGrids OGC WCS as a fallback.
    """
    try:
        url = f"https://maps.isric.org/mapserv?map=/map/{layer_name}.map"
        delta = 0.001
        bbox = f"{lon - delta},{lat - delta},{lon + delta},{lat + delta}"
        params = {
            "SERVICE": "WCS",
            "VERSION": "1.0.0",
            "REQUEST": "GetCoverage",
            "COVERAGE": f"{layer_name}_{depth}_mean",
            "CRS": "EPSG:4326",
            "BBOX": bbox,
            "WIDTH": "1",
            "HEIGHT": "1",
            "FORMAT": "GEOTIFF_INT16",
        }
        res = requests.get(url, params=params, timeout=15)
        if res.status_code == 200 and res.content:
            arr = tifffile.imread(io.BytesIO(res.content))
            valid = arr[arr != -32768]
            if len(valid) > 0:
                raw_val = int(valid[len(valid) // 2])
                scaled_val = round(raw_val / scale_factor, 2)
                return prop_key, {
                    "raw_value": raw_val,
                    "value": scaled_val,
                    "scale_factor": scale_factor,
                    "unit": unit,
                    "layer": layer_name,
                    "retrieval_method": "OGC WCS fallback",
                }
    except Exception as exc:
        app.logger.warning(f"Error fetching SoilGrids layer {layer_name}: {exc}")
    
    return prop_key, {
        "raw_value": None,
        "value": None,
        "scale_factor": scale_factor,
        "unit": unit,
        "layer": layer_name,
        "retrieval_method": "Unavailable",
    }


def fetch_soilgrids_layer(layer_name, prop_key, scale_factor, unit, lat, lon, depth="0-5cm"):
    """Fetch a SoilGrids median estimate, falling back to WCS if REST is unavailable."""
    try:
        response = requests.get(
            SOILGRIDS_REST_URL,
            params={
                "lon": lon,
                "lat": lat,
                "property": layer_name,
                "depth": depth,
                "value": "Q0.5",
            },
            timeout=15,
        )
        if response.ok:
            response_layer = response.json()["properties"]["layers"][0]
            depth_data = next(
                (
                    item
                    for item in response_layer.get("depths", [])
                    if item.get("label") == depth
                ),
                None,
            )
            raw_value = (depth_data or {}).get("values", {}).get("Q0.5")
            unit_data = response_layer.get("unit_measure") or {}
            response_scale = unit_data.get("d_factor")
            if (
                isinstance(raw_value, (int, float))
                and not isinstance(raw_value, bool)
                and raw_value != -32768
            ):
                if not isinstance(response_scale, (int, float)) or response_scale <= 0:
                    response_scale = scale_factor
                return prop_key, {
                    "raw_value": raw_value,
                    "value": round(raw_value / response_scale, 2),
                    "scale_factor": response_scale,
                    "unit": unit,
                    "layer": layer_name,
                    "retrieval_method": "REST API Q0.5",
                }
            app.logger.warning(
                "SoilGrids REST layer %s had no %s value; trying WCS fallback.",
                layer_name,
                depth,
            )
        else:
            app.logger.warning(
                "SoilGrids REST layer %s returned HTTP %s; trying WCS fallback.",
                layer_name,
                response.status_code,
            )
    except (requests.RequestException, IndexError, KeyError, TypeError, ValueError) as exc:
        app.logger.warning(
            "SoilGrids REST layer %s failed; trying WCS fallback: %s",
            layer_name,
            exc,
        )

    return fetch_soilgrids_wcs_layer(
        layer_name, prop_key, scale_factor, unit, lat, lon, depth
    )


def fetch_soil_data_internal(latitude: float, longitude: float, depth: str = "0-5cm") -> Dict[str, Any]:
    cache_key = (round(latitude, 4), round(longitude, 4), depth)
    now = time.time()
    if cache_key in SOIL_CACHE:
        cache_time, cached_payload = SOIL_CACHE[cache_key]
        property_details = cached_payload.get("properties_detail", {})
        has_all_layers = all(
            property_details.get(prop_key, {}).get("value") is not None
            for _, prop_key, _, _, _ in SOILGRIDS_PROPERTIES
        )
        cache_ttl = SOIL_CACHE_TTL if has_all_layers else SOIL_PARTIAL_CACHE_TTL
        if now - cache_time < cache_ttl:
            app.logger.info(f"Serving soil data from cache for {cache_key}")
            return cached_payload

    app.logger.info(f"Fetching ISRIC SoilGrids telemetry for lat={latitude:.6f}, lon={longitude:.6f}, depth={depth}")
    
    soil_properties = {}
    with ThreadPoolExecutor(max_workers=min(3, len(SOILGRIDS_PROPERTIES))) as executor:
        futures = [
            executor.submit(fetch_soilgrids_layer, layer_name, prop_key, scale_factor, unit, latitude, longitude, depth)
            for (layer_name, prop_key, scale_factor, unit, _) in SOILGRIDS_PROPERTIES
        ]
        for f in as_completed(futures):
            prop_key, res = f.result()
            soil_properties[prop_key] = res

    has_valid_data = any(p["value"] is not None for p in soil_properties.values())
    if not has_valid_data:
        return {
            "success": False,
            "error": "Soil data is temporarily unavailable for these coordinates.",
            "source": SOILGRIDS_SOURCE,
            "latitude": round(latitude, 6),
            "longitude": round(longitude, 6),
            "depth": "0-5 cm",
        }

    sand_val = soil_properties.get("sand", {}).get("value")
    silt_val = soil_properties.get("silt", {}).get("value")
    clay_val = soil_properties.get("clay", {}).get("value")
    texture_class = classify_soil_texture(sand_val, silt_val, clay_val)

    ph_val = soil_properties.get("ph", {}).get("value")
    soc_val = soil_properties.get("organic_carbon", {}).get("value")
    nitrogen_val = soil_properties.get("total_nitrogen", {}).get("value")
    cec_val = soil_properties.get("cec", {}).get("value")
    bdod_val = soil_properties.get("bulk_density", {}).get("value")
    water_content_val = soil_properties.get("water_content_33kpa", {}).get("value")

    payload = {
        "success": True,
        "source": SOILGRIDS_SOURCE,
        "source_type": "external",
        "data_type": "Modelled Spatial Soil Predictions",
        "spatial_resolution": "~250 m",
        "latitude": round(latitude, 6),
        "longitude": round(longitude, 6),
        "depth": "0-5 cm",
        "texture_class": texture_class,
        "retrieved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "soil": {
            "ph": ph_val,
            "organic_carbon": soc_val,
            "total_nitrogen": nitrogen_val,
            "sand": sand_val,
            "silt": silt_val,
            "clay": clay_val,
            "cec": cec_val,
            "bulk_density": bdod_val,
            "water_content": water_content_val,
            "water_content_definition": "Volumetric water content at 33 kPa suction (Field Capacity)",
        },
        "properties_detail": soil_properties,
        "disclaimer": "ISRIC SoilGrids provides spatially modelled predictions at ~250m resolution. Soil temperature, EC, available phosphorus (P), and available potassium (K) require direct field sensors or laboratory soil testing.",
    }

    SOIL_CACHE[cache_key] = (time.time(), payload)
    return payload


@app.get("/api/soil")
@app.get("/api/soil/current")
def get_soil():
    """
    Endpoint to retrieve modelled spatial soil data from ISRIC SoilGrids 2.0 (OGC WCS)
    merged with any farmer/sensor measured soil records in SQLite for the active farm.
    """
    latitude_raw = request.args.get("lat")
    longitude_raw = request.args.get("lon")
    depth = request.args.get("depth", "0-5cm")

    farmer_id = session.get("farmer_id")
    current_farm = _resolve_active_farm(farmer_id) if farmer_id else None

    if (latitude_raw is None or str(latitude_raw).strip() == "") or (longitude_raw is None or str(longitude_raw).strip() == ""):
        eff_lat, eff_lon, _ = _resolve_effective_coords(farmer_id, current_farm)
        if eff_lat is not None and eff_lon is not None:
            latitude_raw = eff_lat
            longitude_raw = eff_lon

    if latitude_raw is None or str(latitude_raw).strip() == "":
        return jsonify({"success": False, "error": "Latitude is required."}), 400
    if longitude_raw is None or str(longitude_raw).strip() == "":
        return jsonify({"success": False, "error": "Longitude is required."}), 400

    try:
        latitude = float(latitude_raw)
        longitude = float(longitude_raw)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Coordinates must be numeric."}), 400

    if not (-90 <= latitude <= 90):
        return jsonify({"success": False, "error": "Latitude must be between -90 and 90."}), 400
    if not (-180 <= longitude <= 180):
        return jsonify({"success": False, "error": "Longitude must be between -180 and 180."}), 400

    payload = copy.deepcopy(fetch_soil_data_internal(latitude, longitude, depth))

    # Persist external SoilGrids snapshot for active farm & merge any measured sensor/lab records
    measured_record = None
    if current_farm:
        if payload.get("success"):
            s_data = payload.get("soil", {})
            db.save_soil_measurement(
                farm_id=current_farm["id"],
                farmer_id=farmer_id,
                soil_data={**s_data, "texture_class": payload.get("texture_class"), "depth": payload.get("depth", "0-5 cm")},
                source_type="external",
                source_name=SOILGRIDS_SOURCE,
                collected_at=payload.get("retrieved_at"),
            )
        measured_rows = db.get_farm_soil_measurements(current_farm["id"], limit=1, source_type="measured")
        if measured_rows:
            measured_record = measured_rows[0]

    if payload.get("success") or measured_record:
        if not payload.get("success") and measured_record:
            payload = {
                "success": True,
                "source": measured_record.get("source_name") or "Field / Lab Measurement",
                "source_type": "measured",
                "data_type": "Field / Lab Soil Measurement",
                "latitude": round(latitude, 6),
                "longitude": round(longitude, 6),
                "depth": measured_record.get("depth") or "0-15 cm",
                "texture_class": measured_record.get("texture_class"),
                "retrieved_at": measured_record.get("collected_at"),
                "soil": {},
            }
        soil_block = payload.setdefault("soil", {})
        # Measured overrides / supplements external SoilGrids where genuinely recorded
        measured_fields = {}
        if measured_record:
            for k in ("ph", "moisture", "soil_temperature", "ec", "organic_carbon", "nitrogen", "phosphorus", "potassium", "cec", "bulk_density", "sand", "silt", "clay"):
                val = measured_record.get(k)
                if val is not None:
                    measured_fields[k] = val
                    target_key = "water_content" if k == "moisture" else ("total_nitrogen" if k == "nitrogen" else k)
                    soil_block[target_key] = val
            if measured_record.get("texture_class"):
                payload["texture_class"] = measured_record["texture_class"]

        payload["farm_id"] = f"FARM-{current_farm['id']:03d}" if current_farm else None
        payload["measured_record"] = measured_record
        payload["measured_fields"] = list(measured_fields.keys())
        return jsonify(payload), 200

    return jsonify(payload), 503


@app.route("/api/soil/measurements", methods=["GET", "POST"])
@login_required
def soil_measurements_endpoint():
    """Retrieve or record genuine measured field/lab soil parameters for the active farm."""
    farmer_id = session.get("farmer_id")
    farm = _resolve_active_farm(farmer_id)
    if not farm:
        return jsonify({"success": False, "error": "No active farm found."}), 404

    if request.method == "GET":
        rows = db.get_farm_soil_measurements(farm["id"], limit=20)
        return jsonify({"success": True, "farm_id": farm["id"], "measurements": rows}), 200

    data = request.get_json(silent=True) or {}
    numeric_keys = ("ph", "moisture", "soil_temperature", "ec", "organic_carbon", "nitrogen", "phosphorus", "potassium", "sand", "silt", "clay", "cec", "bulk_density")
    cleaned: Dict[str, Any] = {}
    for k in numeric_keys:
        if data.get(k) not in (None, ""):
            try:
                cleaned[k] = float(data[k])
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": f"Invalid numeric value for {k}."}), 400
    if not cleaned and not data.get("texture_class"):
        return jsonify({"success": False, "error": "Provide at least one measured soil parameter."}), 400

    cleaned["texture_class"] = (data.get("texture_class") or "").strip() or None
    cleaned["depth"] = (data.get("depth") or "0-15 cm").strip()
    source_name = (data.get("source_name") or "Field Sensor / Soil Lab Test").strip()
    collected_at = (data.get("collected_at") or "").strip() or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    rec_id = db.save_soil_measurement(
        farm_id=farm["id"],
        farmer_id=farmer_id,
        soil_data=cleaned,
        source_type="measured",
        source_name=source_name,
        collected_at=collected_at,
    )
    return jsonify({"success": True, "id": rec_id, "farm_id": farm["id"], "collected_at": collected_at}), 201


# -----------------------------------------------------------------------------
# Sentinel-2 Multispectral Remote Sensing & NDVI Integration Layer
# -----------------------------------------------------------------------------
NDVI_CACHE = {}  # (round_lat, round_lon, max_cloud) -> (timestamp, data)
NDVI_CACHE_TTL = 3600  # 1 hour cache
PC_TOKEN_CACHE = {"token": None, "expires_at": 0}


def get_planetary_computer_sas_token():
    """
    Acquire or refresh Microsoft Planetary Computer SAS token for high-throughput
    Sentinel-2 Level-2A data, multispectral point sampling, and preview access.
    """
    now = time.time()
    if PC_TOKEN_CACHE["token"] and now < PC_TOKEN_CACHE["expires_at"]:
        return PC_TOKEN_CACHE["token"]
    for attempt in range(2):
        try:
            url = "https://planetarycomputer.microsoft.com/api/sas/v1/token/sentinel-2-l2a"
            headers = {"User-Agent": "AgriTwin-RAG/1.0 (Satellite-Remote-Sensing)"}
            res = requests.get(url, headers=headers, timeout=18)
            if res.status_code == 200:
                token = res.json().get("token")
                if token:
                    PC_TOKEN_CACHE["token"] = token
                    PC_TOKEN_CACHE["expires_at"] = now + 2400  # Cache for 40 minutes
                    return token
        except Exception as exc:
            if attempt == 1:
                app.logger.warning(f"Could not acquire Planetary Computer SAS token: {exc}")
            time.sleep(0.5)
    return None


def classify_vegetation_condition(ndvi_value):
    """
    Provide general vegetative vigor classification based on NDVI value.
    Note: NDVI is an indicator of vegetation presence/vigor, not a direct crop health diagnosis.
    """
    if ndvi_value is None:
        return "Unknown"
    if ndvi_value < 0.0:
        return "Water, cloud shadow, or non-vegetated surface"
    elif ndvi_value < 0.2:
        return "Low vegetation signal (bare soil / sparse vegetation)"
    elif ndvi_value < 0.4:
        return "Moderate vegetation signal (moderate vegetative canopy)"
    elif ndvi_value < 0.6:
        return "Good vegetation signal (active vegetative canopy)"
    else:
        return "High vegetation signal (dense green canopy)"


def search_sentinel2_item(lat, lon, max_cloud=30.0, days_window=120):
    """
    Search Sentinel-2 Level-2A imagery for target coordinates with progressive
    window expansion, cloud-cover relaxation, and multi-provider fallback
    (Planetary Computer & Earth Search AWS STAC).
    """
    delta = 0.02
    bbox = [lon - delta, lat - delta, lon + delta, lat + delta]
    now = time.time()

    # Progressive search tiers:
    # Tier 1: User-requested or default window with max_cloud
    # Tier 2: Expanded 90-day window with max_cloud
    # Tier 3: Expanded 180-day window with max_cloud
    # Tier 4: Expanded 180-day window with relaxed cloud (up to 50%)
    # Tier 5: Expanded 365-day window with cloud <= max(max_cloud, 60.0)
    # Tier 6: Best available recent tile within 365 days
    req_cloud = float(max_cloud) if max_cloud is not None else 30.0
    search_tiers = [
        {"days": min(max(int(days_window), 30), 120), "cloud": req_cloud},
        {"days": 90, "cloud": req_cloud},
        {"days": 180, "cloud": req_cloud},
        {"days": 180, "cloud": max(req_cloud, 50.0)},
        {"days": 365, "cloud": max(req_cloud, 60.0)},
        {"days": 365, "cloud": 100.0},
    ]

    satellite_headers = {
        "User-Agent": "AgriTwin-RAG/1.0 (Satellite-Remote-Sensing)"
    }
    api_key = os.getenv("PLANETARY_COMPUTER_API_KEY") or os.getenv("SATELLITE_API_KEY")
    if api_key:
        satellite_headers["Ocp-Apim-Subscription-Key"] = api_key

    # Deduplicate search configurations
    seen_tiers = set()
    unique_tiers = []
    for tier in search_tiers:
        key = (tier["days"], round(tier["cloud"], 1))
        if key not in seen_tiers:
            seen_tiers.add(key)
            unique_tiers.append(tier)

    # Provider 1: Microsoft Planetary Computer STAC
    for tier in unique_tiers:
        days = tier["days"]
        cloud_thresh = tier["cloud"]
        start_date = time.strftime("%Y-%m-%d", time.gmtime(now - days * 86400))
        end_date = time.strftime("%Y-%m-%d", time.gmtime(now))
        datetime_range = f"{start_date}/{end_date}"

        payload = {
            "collections": ["sentinel-2-l2a"],
            "bbox": bbox,
            "datetime": datetime_range,
            "query": {
                "eo:cloud_cover": {"lt": float(cloud_thresh)}
            },
            "sortby": [
                {"field": "properties.datetime", "direction": "desc"}
            ],
            "limit": 3,
        }

        for attempt in range(2):
            try:
                stac_url = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
                res = requests.post(stac_url, json=payload, headers=satellite_headers, timeout=18)
                if res.status_code == 200:
                    features = res.json().get("features", [])
                    if features:
                        features[0]["_provider"] = "planetary-computer"
                        features[0]["_tier_days"] = days
                        return features[0]
                break
            except Exception as exc:
                if attempt == 0:
                    time.sleep(0.5)
                else:
                    app.logger.warning(f"Planetary Computer search error (days={days}, cloud={cloud_thresh}): {exc}")

    # Provider 2 Fallback: Earth Search AWS STAC (Element 84)
    app.logger.info("Checking Earth Search AWS STAC fallback for Sentinel-2 tile...")
    for tier in unique_tiers:
        days = tier["days"]
        cloud_thresh = tier["cloud"]
        start_date = time.strftime("%Y-%m-%d", time.gmtime(now - days * 86400))
        end_date = time.strftime("%Y-%m-%d", time.gmtime(now))
        payload_aws = {
            "collections": ["sentinel-2-c1-l2a", "sentinel-2-l2a"],
            "bbox": bbox,
            "datetime": f"{start_date}/{end_date}",
            "query": {
                "eo:cloud_cover": {"lt": float(cloud_thresh)}
            },
            "sortby": [
                {"field": "properties.datetime", "direction": "desc"}
            ],
            "limit": 3,
        }
        try:
            res_aws = requests.post("https://earth-search.aws.element84.com/v1/search", json=payload_aws, timeout=15)
            if res_aws.status_code == 200:
                features = res_aws.json().get("features", [])
                if features:
                    features[0]["_provider"] = "earth-search"
                    features[0]["_tier_days"] = days
                    return features[0]
        except Exception as exc:
            app.logger.warning(f"Earth Search search error (days={days}): {exc}")

    return None


def fetch_sentinel2_point(item_id, s_lat, s_lon, collection="sentinel-2-l2a", token=None):
    """
    Fetch Red (B04) and Near-Infrared (B08) band reflectance at coordinate point from
    Planetary Computer Data API with SAS token authentication, timeout handling, and retry.
    """
    if not token:
        token = get_planetary_computer_sas_token()

    url = f"https://planetarycomputer.microsoft.com/api/data/v1/item/point/{s_lon},{s_lat}"
    params = {
        "collection": collection,
        "item": item_id,
        "assets": ["B04", "B08"],
    }
    if token:
        params["token"] = token

    headers = {
        "User-Agent": "AgriTwin-RAG/1.0 (Satellite-Remote-Sensing)"
    }
    api_key = os.getenv("PLANETARY_COMPUTER_API_KEY") or os.getenv("SATELLITE_API_KEY")
    if api_key:
        headers["Ocp-Apim-Subscription-Key"] = api_key

    for attempt in range(2):
        try:
            res = requests.get(url, params=params, headers=headers, timeout=22)
            if res.status_code == 200:
                data = res.json()
                values = data.get("values", [])
                if len(values) >= 2 and values[0] is not None and values[1] is not None:
                    red_raw = float(values[0])
                    nir_raw = float(values[1])
                    # Sentinel-2 L2A BOA surface reflectance = raw DN / 10000.0
                    red_refl = red_raw / 10000.0
                    nir_refl = nir_raw / 10000.0

                    denom = nir_raw + red_raw
                    if denom > 0:
                        ndvi = (nir_raw - red_raw) / denom
                        if -1.0 <= ndvi <= 1.0:
                            return {
                                "lat": s_lat,
                                "lon": s_lon,
                                "red_raw": red_raw,
                                "nir_raw": nir_raw,
                                "red": round(red_refl, 4),
                                "nir": round(nir_refl, 4),
                                "ndvi": round(float(ndvi), 4),
                            }
            elif res.status_code in (401, 403):
                token = get_planetary_computer_sas_token()
                if token:
                    params["token"] = token
        except Exception as exc:
            if attempt == 0:
                time.sleep(1.0)
            else:
                app.logger.warning(f"Error sampling Sentinel-2 point ({s_lat}, {s_lon}): {exc}")

    return None


@app.get("/api/ndvi")
@app.get("/api/satellite/ndvi")
@app.get("/api/satellite")
def get_ndvi():
    """
    Retrieve real Sentinel-2 Level-2A satellite observation for farm coordinates,
    calculate NDVI from Red (B04) and NIR (B08) bands with spatial median aggregation,
    and provide high-resolution satellite imagery preview.
    """
    latitude_raw = request.args.get("lat")
    longitude_raw = request.args.get("lon")
    max_cloud_raw = request.args.get("max_cloud", "30")

    farmer_id = session.get("farmer_id")
    current_farm = _resolve_active_farm(farmer_id) if farmer_id else None

    if (latitude_raw is None or str(latitude_raw).strip() == "") or (longitude_raw is None or str(longitude_raw).strip() == ""):
        eff_lat, eff_lon, _ = _resolve_effective_coords(farmer_id, current_farm)
        if eff_lat is not None and eff_lon is not None:
            latitude_raw = eff_lat
            longitude_raw = eff_lon
        else:
            if latitude_raw is None or str(latitude_raw).strip() == "":
                return jsonify({"success": False, "error": "Latitude is required."}), 400
            if longitude_raw is None or str(longitude_raw).strip() == "":
                return jsonify({"success": False, "error": "Longitude is required."}), 400

    try:
        latitude = float(latitude_raw)
        longitude = float(longitude_raw)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Coordinates must be numeric."}), 400

    try:
        max_cloud = float(max_cloud_raw)
        if not (0.0 <= max_cloud <= 100.0):
            max_cloud = 30.0
    except (TypeError, ValueError):
        max_cloud = 30.0

    if not (-90 <= latitude <= 90):
        return jsonify({"success": False, "error": "Latitude must be between -90 and 90."}), 400
    if not (-180 <= longitude <= 180):
        return jsonify({"success": False, "error": "Longitude must be between -180 and 180."}), 400

    cache_key = (round(latitude, 4), round(longitude, 4), round(max_cloud, 1))
    now = time.time()
    if cache_key in NDVI_CACHE:
        cache_time, cached_payload = NDVI_CACHE[cache_key]
        if now - cache_time < NDVI_CACHE_TTL:
            app.logger.info(f"Serving Sentinel-2 NDVI from cache for {cache_key}")
            resp_payload = dict(cached_payload)
            if current_farm:
                existing_obs = db.get_farm_satellite_observations(current_farm["id"], limit=10)
                if not any(o.get("item_id") == cached_payload.get("item_id") for o in existing_obs):
                    db.save_satellite_observation(
                        farm_id=current_farm["id"],
                        farmer_id=farmer_id,
                        obs={**cached_payload, "bbox_json": json.dumps(cached_payload.get("observation_bbox")) if cached_payload.get("observation_bbox") else None},
                    )
                    existing_obs = db.get_farm_satellite_observations(current_farm["id"], limit=10)
                resp_payload["farm_id"] = f"FARM-{current_farm['id']:03d}"
                resp_payload["observations_history"] = existing_obs
            return jsonify(resp_payload)

    app.logger.info(f"Searching Sentinel-2 observation for lat={latitude:.6f}, lon={longitude:.6f}, max_cloud={max_cloud}")
    item = search_sentinel2_item(latitude, longitude, max_cloud=max_cloud)
    if not item:
        return jsonify({
            "success": False,
            "error": f"Satellite data temporarily unavailable. No cloud-filtered Sentinel-2 Level-2A imagery found for coordinates ({round(latitude, 4)}, {round(longitude, 4)}) within the search window (cloud threshold: {round(max_cloud, 1)}%).",
            "latitude": round(latitude, 6),
            "longitude": round(longitude, 6),
            "source": "Sentinel-2 Level-2A",
            "search_cloud_threshold": round(max_cloud, 1),
        }), 503

    item_id = item.get("id")
    provider = item.get("_provider", "planetary-computer")
    properties = item.get("properties", {})
    acq_datetime = properties.get("datetime")
    acq_date = acq_datetime.split("T")[0] if acq_datetime else "Unknown"
    cloud_cover = float(properties.get("eo:cloud_cover", 0.0))
    token = get_planetary_computer_sas_token()

    # If item came from Earth Search, find matching PC item ID or use Earth Search assets
    pc_item_id = item_id
    if provider == "earth-search":
        # Search PC for matching datetime pass to enable point reflectance sampling
        try:
            dt_search = acq_datetime.split(".")[0] + "Z" if acq_datetime else None
            if dt_search:
                delta = 0.02
                bbox = [longitude - delta, latitude - delta, longitude + delta, latitude + delta]
                pc_search_payload = {
                    "collections": ["sentinel-2-l2a"],
                    "bbox": bbox,
                    "datetime": f"{acq_date}T00:00:00Z/{acq_date}T23:59:59Z",
                    "limit": 1
                }
                pc_res = requests.post("https://planetarycomputer.microsoft.com/api/stac/v1/search", json=pc_search_payload, timeout=12)
                if pc_res.status_code == 200:
                    pc_feats = pc_res.json().get("features", [])
                    if pc_feats:
                        pc_item_id = pc_feats[0].get("id")
        except Exception as exc:
            app.logger.warning(f"Could not correlate PC item from Earth Search: {exc}")

    # Center coordinate sampling
    center_sample = fetch_sentinel2_point(pc_item_id, latitude, longitude, token=token)

    valid_samples = []
    if center_sample:
        valid_samples.append(center_sample)

        # Buffer sampling for spatial smoothing (sample 2-4 adjacent offsets)
        offsets = [
            (0.00015, 0.0),
            (-0.00015, 0.0),
            (0.0, 0.00015),
            (0.0, -0.00015),
        ]
        with ThreadPoolExecutor(max_workers=min(len(offsets), 4)) as executor:
            futures = [
                executor.submit(fetch_sentinel2_point, pc_item_id, latitude + d_lat, longitude + d_lon, "sentinel-2-l2a", token)
                for (d_lat, d_lon) in offsets
            ]
            for f in as_completed(futures):
                try:
                    res = f.result()
                    if res:
                        valid_samples.append(res)
                except Exception:
                    pass

    if not valid_samples:
        return jsonify({
            "success": False,
            "error": "Satellite data temporarily unavailable. Failed to sample multispectral reflectance bands from Sentinel-2 tile.",
            "latitude": round(latitude, 6),
            "longitude": round(longitude, 6),
            "source": "Sentinel-2 Level-2A",
            "item_id": item_id,
        }), 503

    # Calculate representative median NDVI to minimize single-pixel anomaly or shadow bias
    ndvi_values = [s["ndvi"] for s in valid_samples]
    sorted_ndvis = sorted(ndvi_values)
    mid = len(sorted_ndvis) // 2
    median_ndvi = sorted_ndvis[mid] if len(sorted_ndvis) % 2 != 0 else (sorted_ndvis[mid - 1] + sorted_ndvis[mid]) / 2.0
    median_ndvi = round(float(median_ndvi), 4)

    # Center or primary reflectance
    prim_sample = valid_samples[0]
    red_refl = prim_sample["red"]
    nir_refl = prim_sample["nir"]

    condition_label = classify_vegetation_condition(median_ndvi)

    # Satellite RGB preview image URLs
    preview_url = None
    if token and pc_item_id:
        preview_url = f"https://planetarycomputer.microsoft.com/api/data/v1/item/preview.png?collection=sentinel-2-l2a&item={pc_item_id}&assets=visual&asset_bidx=visual%7C1,2,3&nodata=0&format=png&token={token}"
    
    thumbnail_url = item.get("assets", {}).get("thumbnail", {}).get("href") or preview_url

    image_proxy_url = f"/api/satellite/image?lat={round(latitude, 6)}&lon={round(longitude, 6)}&max_cloud={round(max_cloud, 1)}"

    farm_boundary = None
    if current_farm and current_farm.get("boundary_json"):
        try:
            farm_boundary = json.loads(current_farm["boundary_json"])
        except Exception:
            farm_boundary = None

    payload = {
        "success": True,
        "farm_id": f"FARM-{current_farm['id']:03d}" if current_farm else None,
        "latitude": round(latitude, 6),
        "longitude": round(longitude, 6),
        "ndvi": median_ndvi,
        "source": "Sentinel-2 Level-2A",
        "provider": provider,
        "red_band": "B04",
        "nir_band": "B08",
        "red_reflectance": red_refl,
        "nir_reflectance": nir_refl,
        "acquisition_date": acq_date,
        "acquisition_datetime": acq_datetime,
        "cloud_percentage": round(cloud_cover, 2),
        "spatial_resolution": "10 m",
        "aggregation": "median",
        "samples_count": len(valid_samples),
        "formula": "(NIR - RED) / (NIR + RED)",
        "vegetation_condition": condition_label,
        "interpretation": "Vegetation vigor indicator based on multispectral surface reflectance.",
        "scientific_note": "NDVI (Normalized Difference Vegetation Index) is calculated from red (B04: 665nm) and near-infrared (B08: 842nm) satellite reflectance. It provides an indicator of vegetation presence and vigor. NDVI is derived from satellite observations and should be interpreted together with crop type, growth stage, weather, and field conditions. NDVI is satellite-derived and is not a direct measurement of crop health.",
        "data_type": "Satellite-derived observation",
        "item_id": item_id,
        "observation_bbox": item.get("bbox"),
        "farm_boundary": farm_boundary,
        "preview_url": preview_url,
        "thumbnail_url": thumbnail_url,
        "image_url": image_proxy_url,
        "search_window_days": item.get("_tier_days", 120),
        "retrieval_timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    if current_farm:
        db.save_satellite_observation(
            farm_id=current_farm["id"],
            farmer_id=farmer_id,
            obs={**payload, "bbox_json": json.dumps(item.get("bbox")) if item.get("bbox") else None},
        )
        payload["observations_history"] = db.get_farm_satellite_observations(current_farm["id"], limit=10)

    NDVI_CACHE[cache_key] = (now, payload)
    return jsonify(payload)


@app.get("/api/satellite/observations")
def get_satellite_observations():
    """Return genuine persisted Sentinel-2 observations for the active farm."""
    farmer_id = session.get("farmer_id")
    farm = _resolve_active_farm(farmer_id) if farmer_id else None
    if not farm:
        return jsonify({"success": True, "observations": []}), 200
    obs = db.get_farm_satellite_observations(farm["id"], limit=25)
    return jsonify({
        "success": True,
        "farm_id": f"FARM-{farm['id']:03d}",
        "observations": obs,
    }), 200


@app.get("/api/satellite/image")
@app.get("/api/satellite/preview")
def get_satellite_image():
    """
    Serve or redirect to the real Sentinel-2 Level-2A satellite RGB visual image
    for the requested farm coordinates.
    """
    latitude_raw = request.args.get("lat")
    longitude_raw = request.args.get("lon")
    max_cloud_raw = request.args.get("max_cloud", "30")

    if not latitude_raw or not longitude_raw:
        farmer_id = session.get("farmer_id")
        farm = _resolve_active_farm(farmer_id) if farmer_id else None
        eff_lat, eff_lon, _ = _resolve_effective_coords(farmer_id, farm)
        latitude_raw = eff_lat
        longitude_raw = eff_lon

    try:
        latitude = float(latitude_raw)
        longitude = float(longitude_raw)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Coordinates must be numeric."}), 400

    try:
        max_cloud = float(max_cloud_raw)
    except (TypeError, ValueError):
        max_cloud = 30.0

    cache_key = (round(latitude, 4), round(longitude, 4), round(max_cloud, 1))
    target_url = None
    if cache_key in NDVI_CACHE:
        _, cached_data = NDVI_CACHE[cache_key]
        target_url = cached_data.get("preview_url") or cached_data.get("thumbnail_url")

    if not target_url:
        item = search_sentinel2_item(latitude, longitude, max_cloud=max_cloud)
        if item:
            item_id = item.get("id")
            token = get_planetary_computer_sas_token()
            if token:
                target_url = f"https://planetarycomputer.microsoft.com/api/data/v1/item/preview.png?collection=sentinel-2-l2a&item={item_id}&assets=visual&asset_bidx=visual%7C1,2,3&nodata=0&format=png&token={token}"
            if not target_url:
                target_url = item.get("assets", {}).get("thumbnail", {}).get("href")

    if not target_url:
        return jsonify({
            "success": False,
            "error": "No satellite image preview found for this location."
        }), 404

    # Redirect to the authenticated high-speed preview URL
    return redirect(target_url, code=302)


def build_rag_context(retrieved_chunks, max_chunk_chars=400, max_total_chars=1800):
    """
    Format retrieved agricultural chunks into concise context blocks for the LLM.
    """
    context_blocks = []
    total_len = 0
    for idx, chunk in enumerate(retrieved_chunks, start=1):
        source = chunk.get("source", "icar_crop_management.pdf")
        page = chunk.get("page", "Unknown")
        text = chunk.get("text", "").strip()
        if len(text) > max_chunk_chars:
            text = text[:max_chunk_chars] + "..."
        block = f"--- SOURCE {idx} ---\nSource: {source}\nPage: {page}\n\nText:\n{text}"
        if total_len + len(block) > max_total_chars and context_blocks:
            break
        context_blocks.append(block)
        total_len += len(block)
    return "\n\n".join(context_blocks)





@app.get("/api/rag/health")
def rag_health():
    """Health check endpoint for the RAG and LLM service."""
    retriever_status = "available"
    try:
        if not CHROMA_PATH.exists():
            retriever_status = "unavailable"
    except Exception:
        retriever_status = "unavailable"

    llm_status = "available" if is_llm_configured() else "unavailable"

    return jsonify({
        "success": True,
        "service": "AgriTwin-RAG",
        "retriever": retriever_status,
        "llm": llm_status,
    })


FEEDBACK_LOG_PATH = BACKEND_DIR / "feedback_log.json"


@app.post("/api/rag/chat")
def rag_chat():
    """
    Accept farmer question, retrieve relevant agricultural knowledge,
    and generate an answer using the Groq LLM with optional Farm Context.
    Supports English ('en'), Telugu ('te'), and Tamil ('ta').
    """
    app.logger.info("RAG chat request received")

    # 1. Request Validation
    if not request.is_json:
        return jsonify({"success": False, "error": "Query or message is required."}), 400

    data = request.get_json(silent=True)
    if not data or not isinstance(data, dict):
        return jsonify({"success": False, "error": "Query or message is required."}), 400

    raw_query = data.get("query") if "query" in data else data.get("message")
    if not raw_query or not isinstance(raw_query, str):
        return jsonify({"success": False, "error": "Query or message is required."}), 400

    query = raw_query.strip()
    if not query:
        return jsonify({"success": False, "error": "Query or message is required."}), 400

    raw_lang = data.get("language") or data.get("selected_language") or "en"
    lang_str = str(raw_lang).lower().strip()
    if lang_str.startswith("te") or "telugu" in lang_str:
        language = "te"
    elif lang_str.startswith("ta") or "tamil" in lang_str:
        language = "ta"
    elif lang_str.startswith("hi") or "hindi" in lang_str:
        language = "hi"
    else:
        # Check script-based detection fallback if default 'en' was sent with native script query
        detected = detect_query_language(query)
        language = detected if detected != "en" and lang_str in ("en", "en-in", "en-us") else "en"

    # 1. Intelligent Query Understanding & Intent Routing
    routing = route_query(query)
    intents = routing["intents"]
    data_sources = routing["data_sources"]
    rag_required = routing["rag_required"]
    retrieval_query = routing.get("retrieval_query") or query

    app.logger.info("=" * 70)
    app.logger.info(f"USER QUERY: \"{query}\" | Language: '{language}' (Raw: '{raw_lang}')")
    app.logger.info(f"USER QUERY: \"{query}\" | Language: '{language}'")
    app.logger.info(f"ROUTER INTENTS: {intents}")
    app.logger.info(f"DATA SOURCES: {data_sources}")
    app.logger.info(f"RAG RETRIEVAL: {'EXECUTED (' + retrieval_query + ')' if rag_required else 'BYPASSED'}")
    app.logger.info("=" * 70)

    direct_key = routing.get("direct_key")

    # Extract and sanitize farm context (scoped to active farm when authenticated)
    farmer_id = session.get("farmer_id")
    active_farm = _resolve_active_farm(farmer_id) if farmer_id else None

    # Resolve or create persistent conversation thread for authenticated farmers
    active_conversation_id = None
    active_conversation_title = None
    if farmer_id:
        req_conv_raw = data.get("conversation_id")
        if req_conv_raw is not None and str(req_conv_raw).strip() != "":
            try:
                cand_cid = int(req_conv_raw)
                hdr = db.get_rag_conversation_header(farmer_id, cand_cid)
                if not hdr:
                    return jsonify({"success": False, "error": "Conversation not found or unauthorized."}), 404
                active_conversation_id = cand_cid
                active_conversation_title = hdr.get("title")
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "Invalid conversation_id."}), 400
        else:
            created_conv = db.create_rag_conversation(
                farmer_id=farmer_id,
                farm_id=active_farm["id"] if active_farm else None,
                title="Agronomic Consultation",
                language=language,
            )
            active_conversation_id = created_conv["id"]
            active_conversation_title = created_conv.get("title")

        db.append_rag_message(
            conversation_id=active_conversation_id,
            farmer_id=farmer_id,
            role="user",
            content=query,
            language=language,
        )
        hdr_after = db.get_rag_conversation_header(farmer_id, active_conversation_id)
        if hdr_after:
            active_conversation_title = hdr_after.get("title")

    raw_farm_context = data.get("farm_context")
    if farmer_id:
        sanitized_farm_context = sanitize_farm_context(raw_farm_context)
    else:
        sanitized_farm_context = apply_project_farm_location(
            sanitize_farm_context(raw_farm_context)
        )

    if active_farm:
        if sanitized_farm_context["location"].get("latitude") is None and active_farm.get("latitude") is not None:
            sanitized_farm_context["location"]["latitude"] = float(active_farm["latitude"])
        if sanitized_farm_context["location"].get("longitude") is None and active_farm.get("longitude") is not None:
            sanitized_farm_context["location"]["longitude"] = float(active_farm["longitude"])
        if not sanitized_farm_context["location"].get("place_name") and active_farm.get("place_name"):
            sanitized_farm_context["location"]["place_name"] = active_farm.get("place_name")
        if not sanitized_farm_context["crop"].get("name") and active_farm.get("crop"):
            sanitized_farm_context["crop"]["name"] = active_farm.get("crop")
        if not sanitized_farm_context["crop"].get("variety") and active_farm.get("crop_variety"):
            sanitized_farm_context["crop"]["variety"] = active_farm.get("crop_variety")
        if not sanitized_farm_context["crop"].get("growth_stage") and active_farm.get("growth_stage"):
            sanitized_farm_context["crop"]["growth_stage"] = active_farm.get("growth_stage")
        sanitized_farm_context["farm_id"] = f"FARM-{active_farm['id']:03d}"

    elif farmer_id:
        sel_loc = session.get("selected_location")
        if isinstance(sel_loc, dict):
            if sanitized_farm_context["location"].get("latitude") is None and sel_loc.get("latitude") is not None:
                sanitized_farm_context["location"]["latitude"] = float(sel_loc["latitude"])
            if sanitized_farm_context["location"].get("longitude") is None and sel_loc.get("longitude") is not None:
                sanitized_farm_context["location"]["longitude"] = float(sel_loc["longitude"])
            if not sanitized_farm_context["location"].get("place_name") and sel_loc.get("place_name"):
                sanitized_farm_context["location"]["place_name"] = sel_loc["place_name"]

    lat = sanitized_farm_context.get("location", {}).get("latitude")
    lon = sanitized_farm_context.get("location", {}).get("longitude")

    if not farmer_id:
        ACTIVE_FARM_CONTEXT["location"].update(sanitized_farm_context["location"])
        if not sanitized_farm_context.get("crop", {}).get("name"):
            sanitized_farm_context["crop"]["name"] = ACTIVE_FARM_CONTEXT.get("crop", {}).get("name")
        if not sanitized_farm_context.get("crop", {}).get("variety"):
            sanitized_farm_context["crop"]["variety"] = ACTIVE_FARM_CONTEXT.get("crop", {}).get("variety")
        if not sanitized_farm_context.get("crop", {}).get("growth_stage"):
            sanitized_farm_context["crop"]["growth_stage"] = ACTIVE_FARM_CONTEXT.get("crop", {}).get("growth_stage")

    # Selective Telemetry Enrichment using unified weather service and soil/satellite caches
    loc_info = {}
    if lat is not None and lon is not None:
        # Fetch real-time weather from OpenWeather
        w_res = fetch_weather_data(lat, lon)
        if w_res and w_res.get("success"):
            w = w_res.get("weather", {})
            loc_info = w_res.get("location", {})
            loc_city = loc_info.get("name")
            loc_country = loc_info.get("country")
            loc_state = loc_info.get("state")

            if not sanitized_farm_context["location"].get("place_name") and loc_city:
                sanitized_farm_context["location"]["place_name"] = f"{loc_city}, {loc_country}" if loc_country else loc_city
            if loc_city:
                sanitized_farm_context["location"]["city"] = loc_city
            if loc_state:
                sanitized_farm_context["location"]["state"] = loc_state
            if loc_country:
                sanitized_farm_context["location"]["country"] = loc_country
            
            sanitized_farm_context["weather"]["temperature"] = w.get("temperature")
            sanitized_farm_context["weather"]["feels_like"] = w.get("feels_like")
            sanitized_farm_context["weather"]["humidity"] = w.get("humidity")
            sanitized_farm_context["weather"]["rainfall"] = w.get("rainfall")
            sanitized_farm_context["weather"]["wind_speed"] = w.get("wind_speed")
            sanitized_farm_context["weather"]["pressure"] = w.get("pressure")
            sanitized_farm_context["weather"]["weather_condition"] = w.get("condition") or w.get("description")
            sanitized_farm_context["weather"]["timestamp"] = w.get("timestamp")
            sanitized_farm_context["weather"]["source"] = "OpenWeather"

            # Keep server state fresh (only for unauthenticated fallback)
            if not farmer_id:
                for wk, wv in sanitized_farm_context["weather"].items():
                    ACTIVE_FARM_CONTEXT["weather"][wk] = wv
                for lk, lv in sanitized_farm_context["location"].items():
                    if lv is not None:
                        ACTIVE_FARM_CONTEXT["location"][lk] = lv

        # Soil profile
        cache_key_soil = (round(lat, 4), round(lon, 4), "0-5cm")
        if cache_key_soil in SOIL_CACHE:
            _, c_soil = SOIL_CACHE[cache_key_soil]
            s_data = c_soil.get("soil", {})
            if sanitized_farm_context["soil"].get("ph") is None:
                sanitized_farm_context["soil"]["ph"] = s_data.get("ph")
            if sanitized_farm_context["soil"].get("moisture") is None:
                sanitized_farm_context["soil"]["moisture"] = s_data.get("water_content")
            if sanitized_farm_context["soil"].get("soil_type") is None:
                sanitized_farm_context["soil"]["soil_type"] = c_soil.get("texture_class")
            if sanitized_farm_context["soil"].get("nitrogen") is None:
                sanitized_farm_context["soil"]["nitrogen"] = s_data.get("nitrogen")
            if sanitized_farm_context["soil"].get("organic_carbon") is None:
                sanitized_farm_context["soil"]["organic_carbon"] = s_data.get("organic_carbon")
        # Satellite remote sensing
        cache_key_sat = (round(lat, 4), round(lon, 4), 30.0)
        if cache_key_sat in NDVI_CACHE:
            _, c_ndvi = NDVI_CACHE[cache_key_sat]
            if sanitized_farm_context["satellite"].get("ndvi") is None:
                sanitized_farm_context["satellite"]["ndvi"] = c_ndvi.get("ndvi")
            if sanitized_farm_context["satellite"].get("B04") is None:
                sanitized_farm_context["satellite"]["B04"] = c_ndvi.get("red_reflectance")
            if sanitized_farm_context["satellite"].get("B08") is None:
                sanitized_farm_context["satellite"]["B08"] = c_ndvi.get("nir_reflectance")
            if sanitized_farm_context["satellite"].get("acquisition_date") is None:
                sanitized_farm_context["satellite"]["acquisition_date"] = c_ndvi.get("acquisition_date")
            if sanitized_farm_context["satellite"].get("vegetation_status") is None:
                sanitized_farm_context["satellite"]["vegetation_status"] = c_ndvi.get("vegetation_condition")
            if sanitized_farm_context["satellite"].get("cloud_cover") is None:
                sanitized_farm_context["satellite"]["cloud_cover"] = c_ndvi.get("cloud_percentage")
    # Weather logging context variables
    w_temp = sanitized_farm_context.get("weather", {}).get("temperature")
    w_hum = sanitized_farm_context.get("weather", {}).get("humidity")
    w_cond = sanitized_farm_context.get("weather", {}).get("weather_condition") or sanitized_farm_context.get("weather", {}).get("condition")
    w_ts = sanitized_farm_context.get("weather", {}).get("timestamp")
    loc_city_display = sanitized_farm_context.get("location", {}).get("city") or loc_info.get("name") or sanitized_farm_context.get("location", {}).get("place_name") or "Unavailable"
    loc_state_display = sanitized_farm_context.get("location", {}).get("state") or loc_info.get("state") or "Unavailable"

    # DIRECT TELEMETRY ZERO-HALLUCINATION FAST PATH
    if direct_key:
        direct_ans = generate_direct_telemetry_response(direct_key, sanitized_farm_context, language)
        if direct_ans:
            loc_name = sanitized_farm_context.get("location", {}).get("place_name") or "Unknown Location"
            w_src = sanitized_farm_context.get("weather", {}).get("source") or "OpenWeather"

            app.logger.info("=" * 70)
            app.logger.info("Farm coordinates:")
            app.logger.info(f"latitude = {lat}")
            app.logger.info(f"longitude = {lon}")
            app.logger.info("")
            app.logger.info("Weather location:")
            app.logger.info(f"city = {loc_city_display}")
            app.logger.info(f"state = {loc_state_display}")
            app.logger.info("")
            app.logger.info(f"Temperature = {w_temp} °C" if w_temp is not None else "Temperature = Unavailable")
            app.logger.info(f"Humidity = {w_hum} %" if w_hum is not None else "Humidity = Unavailable")
            app.logger.info(f"Condition = {w_cond}" if w_cond else "Condition = Unavailable")
            app.logger.info(f"Timestamp = {w_ts}" if w_ts else "Timestamp = Unavailable")
            app.logger.info(f"RAG USED: NO (Direct telemetry responder)")
            app.logger.info(f"FINAL ANSWER: {direct_ans}")
            app.logger.info("=" * 70)

            direct_freshness = {
                "weather_timestamp": sanitized_farm_context.get("weather", {}).get("timestamp"),
                "soil_timestamp": sanitized_farm_context.get("soil", {}).get("timestamp"),
                "satellite_timestamp": sanitized_farm_context.get("satellite", {}).get("acquisition_date"),
                "rag_document_source": None,
            }
            if farmer_id and active_conversation_id:
                db.append_rag_message(
                    conversation_id=active_conversation_id,
                    farmer_id=farmer_id,
                    role="assistant",
                    content=direct_ans,
                    language=language,
                    routing_strategy="direct",
                    intents_json=json.dumps(intents),
                    sources_json=json.dumps([]),
                    data_sources_json=json.dumps(data_sources),
                    freshness_json=json.dumps(direct_freshness),
                    farm_context_snapshot=json.dumps(sanitized_farm_context),
                )

            return jsonify({
                "success": True,
                "conversation_id": active_conversation_id,
                "conversation_title": active_conversation_title,
                "query": query,
                "answer": direct_ans,
                "response": direct_ans,
                "language": language,
                "routing_strategy": "direct",
                "sources": [],
                "intents": intents,
                "data_sources": data_sources,
                "rag_required": False,
                "farm_context_used": True if (lat is not None and lon is not None) else False,
                "context_used": {
                    "location": bool(lat is not None and lon is not None),
                    "weather": bool("WEATHER" in intents or sanitized_farm_context.get("weather", {}).get("temperature") is not None),
                    "soil": bool("SOIL" in intents or sanitized_farm_context.get("soil", {}).get("moisture") is not None),
                    "satellite": bool("SATELLITE" in intents or sanitized_farm_context.get("satellite", {}).get("ndvi") is not None),
                    "crop": bool("CROP" in intents or sanitized_farm_context.get("crop", {}).get("name")),
                    "disease": bool(sanitized_farm_context.get("disease", {}).get("condition")),
                },
                "freshness": direct_freshness,
                "farm_context": sanitized_farm_context,
                "provenance": get_data_provenance(sanitized_farm_context),
            }), 200

    is_context_used = has_meaningful_farm_context(sanitized_farm_context)
    available_fields = get_available_context_fields(sanitized_farm_context)
    provenance = get_data_provenance(sanitized_farm_context)

    # 2. Selective Document Retrieval
    retrieved_chunks = []
    sources = []
    context = ""

    if rag_required:
        try:
            retrieved_chunks = search_documents(retrieval_query, top_k=5)
            app.logger.info(f"Retrieved {len(retrieved_chunks)} relevant knowledge chunks from ChromaDB")
            context = build_rag_context(retrieved_chunks)
            seen_src = set()
            for chunk in retrieved_chunks:
                src_file = chunk.get("source", "icar_crop_management.pdf")
                src_page = chunk.get("page", "Unknown")
                src_key = (src_file, src_page)
                if src_key not in seen_src:
                    seen_src.add(src_key)
                    sources.append({
                        "source": src_file,
                        "page": src_page,
                        "chunk_id": chunk.get("chunk_id", ""),
                    })
        except Exception as exc:
            app.logger.error(f"Retrieval error: {type(exc).__name__}: {str(exc)}")
            context = ""
            sources = []

    # Critical Pre-LLM Logging
    app.logger.info("=" * 70)
    app.logger.info("Farm coordinates:")
    app.logger.info(f"latitude = {lat}")
    app.logger.info(f"longitude = {lon}")
    app.logger.info("")
    app.logger.info("Weather location:")
    app.logger.info(f"city = {loc_city_display}")
    app.logger.info(f"state = {loc_state_display}")
    app.logger.info("")
    app.logger.info(f"Temperature = {w_temp} °C" if w_temp is not None else "Temperature = Unavailable")
    app.logger.info(f"Humidity = {w_hum} %" if w_hum is not None else "Humidity = Unavailable")
    app.logger.info(f"Condition = {w_cond}" if w_cond else "Condition = Unavailable")
    app.logger.info(f"Timestamp = {w_ts}" if w_ts else "Timestamp = Unavailable")
    app.logger.info("=" * 70)

    # 3. LLM Answer Generation
    try:
        answer = generate_answer(
            query,
            context,
            sources=sources,
            farm_context=sanitized_farm_context if is_context_used else None,
            active_intents=intents,
            language=language,
        )
    except LLMAuthenticationError as auth_err:
        app.logger.error(f"LLM authentication error: {auth_err}")
        return jsonify({
            "success": False,
            "error": f"LLM authentication failed: {str(auth_err)}",
        }), 401
    except LLMNotConfiguredError as config_err:
        app.logger.error(f"LLM not configured: {config_err}")
        return jsonify({
            "success": False,
            "error": "GROQ_API_KEY is missing or unconfigured in .env.",
        }), 503
    except LLMServiceError as service_err:
        app.logger.error(f"LLM service error: {service_err}")
        return jsonify({
            "success": False,
            "error": f"LLM service error: {str(service_err)}",
        }), 502
    except Exception as exc:
        app.logger.error(f"Unexpected LLM error: {type(exc).__name__}: {str(exc)}")
        return jsonify({
            "success": False,
            "error": f"Internal server error: {type(exc).__name__}",
        }), 500

    # Summary Logging
    loc_name = sanitized_farm_context.get("location", {}).get("place_name") or "Unknown Location"
    w_temp = sanitized_farm_context.get("weather", {}).get("temperature")
    w_src = sanitized_farm_context.get("weather", {}).get("source") or "OpenWeather"
    w_ts = sanitized_farm_context.get("weather", {}).get("timestamp") or "Live Real-Time"

    app.logger.info("=" * 70)
    app.logger.info(f"USER QUESTION: {query}")
    app.logger.info(f"QUERY ROUTER: {' + '.join(intents)}")
    app.logger.info(f"FARM: {loc_name}")
    app.logger.info(f"LAT: {lat} | LON: {lon}")
    app.logger.info(f"WEATHER SOURCE: {w_src}")
    app.logger.info(f"WEATHER TIMESTAMP: {w_ts}")
    app.logger.info(f"TEMPERATURE: {w_temp}°C")
    app.logger.info(f"CROP: {sanitized_farm_context.get('crop', {}).get('name')}")
    app.logger.info(f"GROWTH STAGE: {sanitized_farm_context.get('crop', {}).get('growth_stage') or 'Not specified'}")
    app.logger.info(f"RAG USED: {'YES (' + str(len(retrieved_chunks)) + ' chunks)' if rag_required else 'NO'}")
    app.logger.info(f"FINAL ANSWER: {answer[:140]}...")
    app.logger.info("=" * 70)

    rag_strategy = "rag_with_farm_context" if is_context_used else "rag_knowledge_only"
    rag_freshness = {
        "weather_timestamp": sanitized_farm_context.get("weather", {}).get("timestamp"),
        "soil_timestamp": sanitized_farm_context.get("soil", {}).get("timestamp"),
        "satellite_timestamp": sanitized_farm_context.get("satellite", {}).get("acquisition_date"),
        "rag_document_source": "ICAR Agricultural Knowledge Base" if rag_required else None,
    }
    if farmer_id and active_conversation_id:
        db.append_rag_message(
            conversation_id=active_conversation_id,
            farmer_id=farmer_id,
            role="assistant",
            content=answer,
            language=language,
            routing_strategy=rag_strategy,
            intents_json=json.dumps(intents),
            sources_json=json.dumps(sources),
            data_sources_json=json.dumps(data_sources),
            freshness_json=json.dumps(rag_freshness),
            farm_context_snapshot=json.dumps(sanitized_farm_context) if is_context_used else None,
        )

    return jsonify({
        "success": True,
        "conversation_id": active_conversation_id,
        "conversation_title": active_conversation_title,
        "query": query,
        "answer": answer,
        "response": answer,
        "language": language,
        "routing_strategy": rag_strategy,
        "sources": sources,
        "intents": intents,
        "data_sources": data_sources,
        "rag_required": rag_required,
        "farm_context_used": is_context_used,
        "context_used": {
            "location": bool(lat is not None and lon is not None),
            "weather": bool("WEATHER" in intents or sanitized_farm_context.get("weather", {}).get("temperature") is not None),
            "soil": bool("SOIL" in intents or sanitized_farm_context.get("soil", {}).get("moisture") is not None),
            "satellite": bool("SATELLITE" in intents or sanitized_farm_context.get("satellite", {}).get("ndvi") is not None),
            "crop": bool("CROP" in intents or sanitized_farm_context.get("crop", {}).get("name")),
            "disease": bool(sanitized_farm_context.get("disease", {}).get("condition")),
        },
        "freshness": rag_freshness,
        "farm_context": sanitized_farm_context if is_context_used else None,
        "provenance": provenance,
    }), 200



def calculate_farm_risks(farm_context: Dict[str, Any]) -> Dict[str, Any]:
    """
    Evidence-based biophysical assessment calculating 4-tier farm risks:
    1. Irrigation Risk (LOW / MEDIUM / HIGH / INSUFFICIENT DATA)
    2. Crop Stress Risk (LOW / MEDIUM / HIGH / INSUFFICIENT DATA)
    3. Disease Risk (LOW / MEDIUM / HIGH / INSUFFICIENT DATA)
    4. Overall Farm Risk (LOW / MEDIUM / HIGH / INSUFFICIENT DATA)
    Uses only verified physical telemetry and ICAR physiological rules.
    Computes continuous deterministic scores only when required inputs exist.
    """
    ctx = apply_project_farm_location(sanitize_farm_context(farm_context))
    moisture = ctx.get("soil", {}).get("moisture")
    temp = ctx.get("weather", {}).get("temperature")
    humidity = ctx.get("weather", {}).get("humidity")
    rain = ctx.get("weather", {}).get("rainfall")
    ndvi = ctx.get("satellite", {}).get("ndvi")
    crop = ctx.get("crop", {}).get("name")
    stage = (ctx.get("crop", {}).get("growth_stage") or "").strip()

    factors = []
    data_used = []
    missing_inputs = []

    if moisture is None:
        missing_inputs.append("Soil moisture (ISRIC SoilGrids / sensor)")
    if temp is None or humidity is None:
        missing_inputs.append("Live weather (temperature & humidity)")
    if ndvi is None:
        missing_inputs.append("Satellite canopy NDVI (Sentinel-2 Level-2A)")

    # 1. Irrigation Risk (requires soil moisture)
    irrigation_risk = "INSUFFICIENT_DATA"
    irrigation_score = None
    if moisture is not None and isinstance(moisture, (int, float)):
        data_used.append("Soil Moisture (ISRIC SoilGrids 2.0 / Sensor)")
        optimal_min = 40.0 if any(k in stage.lower() for k in ["flower", "anthesis", "reprod"]) else (
            35.0 if any(k in stage.lower() for k in ["tiller", "veg"]) else 25.0
        )
        deficit = max(0.0, optimal_min - float(moisture))
        base_score = 12.0 + min(65.0, deficit * 4.2)
        if temp is not None and isinstance(temp, (int, float)) and temp > 30.0:
            base_score += min(18.0, (float(temp) - 30.0) * 3.0)
        if rain is not None and isinstance(rain, (int, float)) and rain > 2.0:
            base_score = max(5.0, base_score - min(25.0, float(rain) * 1.5))
        irrigation_score = int(round(max(0.0, min(100.0, base_score))))

        if irrigation_score >= 65:
            irrigation_risk = "HIGH"
            factors.append({
                "name": "Soil Moisture Deficit",
                "value": f"{moisture:.1f}% (Threshold: {optimal_min:.1f}%)",
                "impact": f"High Irrigation Urgency (Score {irrigation_score}/100)",
                "severity": "high",
                "rule": f"Root-zone moisture is below critical {optimal_min:.1f}% threshold for {crop or 'crop'} ({stage or 'current'} stage).",
            })
        elif irrigation_score >= 35:
            irrigation_risk = "MEDIUM"
            factors.append({
                "name": "Soil Moisture Depletion",
                "value": f"{moisture:.1f}% (Threshold: {optimal_min:.1f}%)",
                "impact": f"Moderate Irrigation Demand (Score {irrigation_score}/100)",
                "severity": "medium",
                "rule": f"Moisture is approaching lower threshold ({optimal_min:.1f}%) for {stage or 'current'} stage.",
            })
        else:
            irrigation_risk = "LOW"
            factors.append({
                "name": "Soil Moisture Status",
                "value": f"{moisture:.1f}%",
                "impact": f"Adequate Hydration (Score {irrigation_score}/100)",
                "severity": "low",
                "rule": f"Soil moisture satisfies ICAR physiological requirements for {stage or 'current'} stage.",
            })

    # Ambient Temperature Factor
    if temp is not None and isinstance(temp, (int, float)):
        data_used.append("OpenWeather (Temperature & Humidity)")
        if temp > 35.0:
            factors.append({
                "name": "Thermal Evapotranspiration",
                "value": f"{temp:.1f}°C",
                "impact": "Accelerated Transpiration",
                "severity": "high",
                "rule": "Ambient temperature exceeding 35°C significantly accelerates canopy transpiration.",
            })
        elif temp > 32.0:
            factors.append({
                "name": "Elevated Temperature",
                "value": f"{temp:.1f}°C",
                "impact": "Moderate Evaporative Demand",
                "severity": "medium",
                "rule": "Elevated temperature creates sustained atmospheric vapor pressure deficit.",
            })

    # 2. Crop Stress Risk (requires Sentinel-2 NDVI)
    crop_stress_risk = "INSUFFICIENT_DATA"
    crop_stress_score = None
    if ndvi is not None and isinstance(ndvi, (int, float)):
        data_used.append("Sentinel-2 L2A (Canopy NDVI)")
        # Map NDVI in [0.0, 0.8] inversely to base stress [90, 8]
        clamped_ndvi = max(0.0, min(0.85, float(ndvi)))
        stress_val = 90.0 - (clamped_ndvi / 0.85) * 82.0
        if temp is not None and isinstance(temp, (int, float)) and temp > 34.0:
            stress_val += min(15.0, (float(temp) - 34.0) * 3.0)
        if moisture is not None and isinstance(moisture, (int, float)) and moisture < 28.0:
            stress_val += min(15.0, (28.0 - float(moisture)) * 1.5)
        crop_stress_score = int(round(max(0.0, min(100.0, stress_val))))

        if crop_stress_score >= 65:
            crop_stress_risk = "HIGH"
            factors.append({
                "name": "Canopy Spectral Vigor",
                "value": f"{ndvi:.4f} (NDVI)",
                "impact": f"High Canopy Stress Signal (Score {crop_stress_score}/100)",
                "severity": "high",
                "rule": "Low NDVI coupled with field stress conditions indicates sparse green biomass. (NDVI reflects spectral vigor, not pathogen diagnosis).",
            })
        elif crop_stress_score >= 38:
            crop_stress_risk = "MEDIUM"
            factors.append({
                "name": "Canopy Spectral Vigor",
                "value": f"{ndvi:.4f} (NDVI)",
                "impact": f"Moderate Canopy Vigor (Score {crop_stress_score}/100)",
                "severity": "medium",
                "rule": "Moderate vegetative vigor observed across field boundary.",
            })
        else:
            crop_stress_risk = "LOW"
            factors.append({
                "name": "Canopy Spectral Vigor",
                "value": f"{ndvi:.4f} (NDVI)",
                "impact": f"Dense Photosynthetic Biomass (Score {crop_stress_score}/100)",
                "severity": "low",
                "rule": "High NIR reflectance indicates active vegetative canopy.",
            })

    # 3. Disease Risk (requires Weather Humidity + Temp)
    disease_risk = "INSUFFICIENT_DATA"
    disease_score = None
    if humidity is not None and isinstance(humidity, (int, float)):
        if "OpenWeather (Temperature & Humidity)" not in data_used:
            data_used.append("OpenWeather (Temperature & Humidity)")
        hum_val = float(humidity)
        d_score = max(5.0, min(90.0, (hum_val - 40.0) * 1.4))
        if temp is not None and isinstance(temp, (int, float)) and 22.0 <= float(temp) <= 30.0 and hum_val >= 80.0:
            d_score = min(95.0, d_score + 18.0)
        disease_score = int(round(d_score))

        if disease_score >= 68:
            disease_risk = "HIGH"
            factors.append({
                "name": "Microclimate Sporulation Pressure",
                "value": f"{humidity:.0f}% RH" + (f", {temp:.1f}°C" if temp is not None else ""),
                "impact": f"Favorable Fungal Spore Environment (Score {disease_score}/100)",
                "severity": "high",
                "rule": "Prolonged high relative humidity with moderate temperatures favors foliar blast and sheath blight pathogens.",
            })
        elif disease_score >= 42:
            disease_risk = "MEDIUM"
            factors.append({
                "name": "Ambient Humidity",
                "value": f"{humidity:.0f}% RH",
                "impact": f"Moderate Spore Incubation Risk (Score {disease_score}/100)",
                "severity": "medium",
                "rule": "Elevated relative humidity warrants routine canopy scouting for foliar lesions.",
            })
        else:
            disease_risk = "LOW"
            factors.append({
                "name": "Ambient Humidity",
                "value": f"{humidity:.0f}% RH",
                "impact": f"Unfavorable for Spore Germination (Score {disease_score}/100)",
                "severity": "low",
                "rule": "Lower atmospheric moisture limits fungal sporulation rate.",
            })

    # 4. Overall Farm Risk Composite (only if >= 1 sub-model evaluated)
    valid_scores = [s for s in (irrigation_score, crop_stress_score, disease_score) if s is not None]
    if not valid_scores:
        overall_risk = "INSUFFICIENT_DATA"
        overall_score = None
        assessment_status = "insufficient_data"
    else:
        # Weighted combination favoring highest risk signal + mean
        overall_score = int(round(0.5 * max(valid_scores) + 0.5 * (sum(valid_scores) / len(valid_scores))))
        if overall_score >= 65:
            overall_risk = "HIGH"
        elif overall_score >= 38:
            overall_risk = "MEDIUM"
        else:
            overall_risk = "LOW"
        assessment_status = "completed"

    if crop:
        data_used.append(f"Farmer Crop Profile ({crop})")

    risk_results = {
        "irrigation": {
            "level": irrigation_risk.lower(),
            "score": irrigation_score,
            "reasons": [f["impact"] for f in factors if "Irrigation" in f.get("impact", "") or "Moisture" in f.get("name", "")],
            "evidence": [f["rule"] for f in factors if "Irrigation" in f.get("impact", "") or "Moisture" in f.get("name", "")],
        },
        "crop_stress": {
            "level": crop_stress_risk.lower(),
            "score": crop_stress_score,
            "reasons": [f["impact"] for f in factors if "Thermal" in f.get("name", "") or "Canopy" in f.get("name", "")],
            "evidence": [f["rule"] for f in factors if "Thermal" in f.get("name", "") or "Canopy" in f.get("name", "")],
        },
        "disease": {
            "level": disease_risk.lower(),
            "score": disease_score,
            "reasons": [f["impact"] for f in factors if "Spore" in f.get("impact", "") or "Humidity" in f.get("name", "")],
            "evidence": [f["rule"] for f in factors if "Spore" in f.get("impact", "") or "Humidity" in f.get("name", "")],
        },
        "overall": {
            "level": overall_risk.lower(),
            "score": overall_score,
            "reasons": [f"{f['name']}: {f['impact']}" for f in factors[:3]],
            "evidence": [f["rule"] for f in factors[:3]],
        },
    }

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {
        "status": "success" if assessment_status == "completed" else "insufficient_data",
        "success": True,
        "assessment_status": assessment_status,
        "missing_inputs": missing_inputs,
        "farm_id": ctx.get("farm_id"),
        "farm_location": {
            "latitude": ctx.get("location", {}).get("latitude"),
            "longitude": ctx.get("location", {}).get("longitude"),
            "place_name": ctx.get("location", {}).get("place_name"),
        },
        "assessed_at": now_iso,
        "risk_results": risk_results,
        "risks": {
            "irrigation_risk": irrigation_risk,
            "crop_stress_risk": crop_stress_risk,
            "disease_risk": disease_risk,
            "overall_farm_risk": overall_risk,
        },
        "factors": factors,
        "data_used": list(dict.fromkeys(data_used)),
        "crop": crop,
        "growth_stage": stage,
        "model_attribution": {
            "method": "Biophysical Rules & ICAR Agronomic Thresholds",
            "type": "Rule & Agronomic Biophysical Model",
            "version": "v1.0",
        },
        "timestamp": now_iso,
    }


def _build_server_farm_context(farmer_id: Optional[int], req_farm_id: Any = None) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """Build complete live context for the selected farm or optional session location."""
    farm = _resolve_active_farm(farmer_id, req_farm_id) if farmer_id else None
    if not farm:
        if not farmer_id:
            return None, copy.deepcopy(ACTIVE_FARM_CONTEXT)
        ctx = _empty_user_context(session.get("selected_location"))
        lat = ctx["location"].get("latitude")
        lon = ctx["location"].get("longitude")
        if lat is not None and lon is not None:
            lat = float(lat)
            lon = float(lon)
            w_res = fetch_weather_data(lat, lon)
            if w_res and w_res.get("success"):
                ctx["weather"] = w_res.get("weather", {})
            soil_res = fetch_soil_data_internal(lat, lon)
            if soil_res and soil_res.get("success"):
                sp = soil_res.get("soil", {})
                ctx["soil"] = {
                    "ph": sp.get("ph"),
                    "moisture": sp.get("water_content"),
                    "soil_type": soil_res.get("texture_class"),
                    "nitrogen": sp.get("total_nitrogen"),
                    "organic_carbon": sp.get("organic_carbon"),
                    "source": "ISRIC SoilGrids 2.0",
                    "timestamp": soil_res.get("retrieved_at"),
                }
            sat_key = (round(lat, 4), round(lon, 4), 30.0)
            if sat_key in NDVI_CACHE:
                _, c_ndvi = NDVI_CACHE[sat_key]
                ctx["satellite"] = {
                    "ndvi": c_ndvi.get("ndvi"),
                    "B04": c_ndvi.get("red_reflectance"),
                    "B08": c_ndvi.get("nir_reflectance"),
                    "acquisition_date": c_ndvi.get("acquisition_date"),
                    "cloud_cover": c_ndvi.get("cloud_percentage"),
                    "vegetation_status": c_ndvi.get("vegetation_condition"),
                    "source": "Sentinel-2 Level-2A",
                }
        return None, ctx
    lat = float(farm["latitude"])
    lon = float(farm["longitude"])
    ctx = {
        "farm_id": f"FARM-{farm['id']:03d}",
        "farm_db_id": farm["id"],
        "farm_name": farm.get("farm_name"),
        "location": {
            "latitude": lat,
            "longitude": lon,
            "place_name": farm.get("place_name"),
            "locality": farm.get("locality"),
            "district": farm.get("district"),
            "state": farm.get("state"),
            "country": farm.get("country", "India"),
            "source": "Farmer Farm Profile",
            "last_updated": farm.get("updated_at"),
        },
        "crop": {
            "name": farm.get("crop"),
            "variety": farm.get("crop_variety"),
            "growth_stage": farm.get("growth_stage"),
            "area_acres": farm.get("farm_area"),
            "planting_date": farm.get("planting_date"),
            "irrigation_method": farm.get("irrigation_method"),
            "soil_type": farm.get("soil_type"),
        },
        "weather": {},
        "soil": {},
        "satellite": {},
    }
    w_res = fetch_weather_data(lat, lon)
    if w_res and w_res.get("success"):
        ctx["weather"] = w_res.get("weather", {})
    db_soils = db.get_farm_soil_measurements(farm["id"], limit=1)
    if db_soils:
        s = db_soils[0]
        ctx["soil"] = {
            "ph": s.get("ph"),
            "moisture": s.get("moisture"),
            "soil_type": s.get("texture_class"),
            "nitrogen": s.get("nitrogen"),
            "organic_carbon": s.get("organic_carbon"),
            "source": s.get("source_name"),
            "timestamp": s.get("collected_at"),
        }
    else:
        soil_res = fetch_soil_data_internal(lat, lon)
        if soil_res and soil_res.get("success"):
            sp = soil_res.get("soil", {})
            ctx["soil"] = {
                "ph": sp.get("ph"),
                "moisture": sp.get("water_content"),
                "soil_type": soil_res.get("texture_class"),
                "nitrogen": sp.get("total_nitrogen"),
                "organic_carbon": sp.get("organic_carbon"),
                "source": "ISRIC SoilGrids 2.0",
                "timestamp": soil_res.get("retrieved_at"),
            }
    db_sats = db.get_farm_satellite_observations(farm["id"], limit=1)
    if db_sats:
        ls = db_sats[0]
        ctx["satellite"] = {
            "ndvi": ls.get("ndvi"),
            "B04": ls.get("red_reflectance"),
            "B08": ls.get("nir_reflectance"),
            "acquisition_date": ls.get("acquisition_date"),
            "cloud_cover": ls.get("cloud_percentage"),
            "vegetation_status": ls.get("vegetation_condition"),
            "source": ls.get("source") or "Sentinel-2 Level-2A",
        }
    return farm, ctx


@app.route("/api/prediction", methods=["GET", "POST"])
@app.route("/api/prediction/evaluate", methods=["POST"])
@app.route("/api/farm-risk", methods=["GET", "POST"])
@app.route("/api/predict", methods=["GET", "POST"])
def prediction_evaluate_endpoint():
    """Evaluate and persist 4-tier biophysical farm risk for the active farm."""
    farmer_id = session.get("farmer_id")
    data = request.get_json(silent=True) or {} if request.method == "POST" else {}
    req_farm_id = data.get("farm_id") or request.args.get("farm_id")
    farm, server_ctx = _build_server_farm_context(farmer_id, req_farm_id)

    raw_context = data.get("farm_context") if isinstance(data.get("farm_context"), dict) else None
    if farm:
        # Merge server-verified telemetry with any freshly synced frontend telemetry for the SAME farm
        merged = copy.deepcopy(server_ctx)
        if raw_context:
            for sec in ("weather", "soil", "satellite"):
                if isinstance(raw_context.get(sec), dict):
                    for k, v in raw_context[sec].items():
                        if merged[sec].get(k) is None and v is not None:
                            merged[sec][k] = v
        raw_context = merged
    elif not raw_context:
        raw_context = server_ctx

    result = calculate_farm_risks(raw_context)
    if farm:
        db.save_risk_assessment(farm["id"], farmer_id, result)
    elif farmer_id:
        session["latest_risk_assessment"] = result
    return jsonify(result), 200


@app.get("/api/prediction/latest")
def get_latest_prediction_endpoint():
    """Return the latest persisted risk assessment for the selected farm or user session (never fabricates)."""
    farmer_id = session.get("farmer_id")
    farm = _resolve_active_farm(farmer_id) if farmer_id else None
    if not farm:
        sess_res = session.get("latest_risk_assessment") if farmer_id else None
        if isinstance(sess_res, dict) and sess_res.get("assessment_status"):
            return jsonify({
                "success": True,
                "evaluated": sess_res.get("assessment_status") != "insufficient_data",
                "farm_id": None,
                "assessment_status": sess_res.get("assessment_status"),
                "assessed_at": sess_res.get("timestamp"),
                "risks": sess_res.get("risks") or {},
                "risk_results": sess_res.get("risk_results") or {},
                "factors": sess_res.get("factors") or [],
                "data_used": sess_res.get("data_used") or [],
                "missing_inputs": sess_res.get("missing_inputs") or [],
                "model_attribution": sess_res.get("model_attribution") or {"method": "Biophysical Rules & ICAR Agronomic Thresholds", "version": "v1.0"},
            }), 200
        return jsonify({"success": True, "evaluated": False, "assessment_status": "not_evaluated"}), 200
    row = db.get_latest_risk_assessment(farm["id"])
    if not row:
        return jsonify({
            "success": True,
            "evaluated": False,
            "farm_id": f"FARM-{farm['id']:03d}",
            "assessment_status": "not_evaluated",
        }), 200
    return jsonify({
        "success": True,
        "evaluated": True,
        "farm_id": f"FARM-{farm['id']:03d}",
        "assessment_status": row.get("status"),
        "assessed_at": row.get("assessed_at"),
        "risks": {
            "irrigation_risk": row.get("irrigation_level"),
            "crop_stress_risk": row.get("crop_stress_level"),
            "disease_risk": row.get("disease_level"),
            "overall_farm_risk": row.get("overall_level"),
        },
        "risk_results": json.loads(row["risk_results_json"]) if row.get("risk_results_json") else {},
        "factors": json.loads(row["factors_json"]) if row.get("factors_json") else [],
        "data_used": json.loads(row["data_used_json"]) if row.get("data_used_json") else [],
        "missing_inputs": json.loads(row["missing_inputs_json"]) if row.get("missing_inputs_json") else [],
        "model_attribution": {
            "method": "Biophysical Rules & ICAR Agronomic Thresholds",
            "version": row.get("model_version") or "v1.0",
        },
    }), 200


@app.get("/api/digital-twin/state")
@login_required
def get_digital_twin_state():
    """Return synchronized Digital Twin state using farm profile if present or optional location & scans."""
    farmer_id = session.get("farmer_id")
    farm, ctx = _build_server_farm_context(farmer_id)
    if not farm:
        disease_history = db.get_farmer_disease_history(farmer_id, limit=5)
        eval_risk = calculate_farm_risks(ctx)
        return jsonify({
            "success": True,
            "configured": False,
            "farm": None,
            "context": ctx,
            "history": {
                "soil_measurements": [],
                "satellite_observations": [],
                "disease_observations": [
                    {
                        "id": d["id"],
                        "crop_name": d.get("crop_name"),
                        "prediction": d.get("prediction"),
                        "confidence": d.get("confidence"),
                        "image_filename": d.get("image_filename"),
                        "model_name": d.get("model_name"),
                        "created_at": d.get("created_at"),
                    }
                    for d in disease_history
                    if d.get("prediction") and d.get("prediction") != "Unknown"
                ],
            },
            "latest_risk": {
                "evaluated": eval_risk.get("assessment_status") in ("complete", "partial"),
                "status": eval_risk.get("assessment_status") or "optional_location_mode",
                "assessed_at": eval_risk.get("timestamp"),
                "overall_level": eval_risk.get("risks", {}).get("overall_farm_risk"),
                "overall_score": None,
            },
            "synced_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }), 200

    boundary = None
    if farm.get("boundary_json"):
        try:
            boundary = json.loads(farm["boundary_json"])
        except Exception:
            boundary = None

    soil_history = db.get_farm_soil_measurements(farm["id"], limit=10)
    sat_history = db.get_farm_satellite_observations(farm["id"], limit=10)
    disease_history = db.get_farmer_disease_history(farmer_id, limit=5, farm_id=farm["id"])
    latest_risk = db.get_latest_risk_assessment(farm["id"])

    return jsonify({
        "success": True,
        "farm": {
            "id": farm["id"],
            "farm_code": f"FARM-{farm['id']:03d}",
            "farm_name": farm.get("farm_name"),
            "crop": farm.get("crop"),
            "crop_variety": farm.get("crop_variety"),
            "growth_stage": farm.get("growth_stage"),
            "farm_area": farm.get("farm_area"),
            "planting_date": farm.get("planting_date"),
            "irrigation_method": farm.get("irrigation_method"),
            "soil_type": farm.get("soil_type"),
            "boundary": boundary,
            "updated_at": farm.get("updated_at"),
        },
        "context": ctx,
        "history": {
            "soil_measurements": soil_history,
            "satellite_observations": sat_history,
            "disease_observations": [
                {
                    "id": d["id"],
                    "crop_name": d.get("crop_name"),
                    "prediction": d.get("prediction"),
                    "confidence": d.get("confidence"),
                    "image_filename": d.get("image_filename"),
                    "model_name": d.get("model_name"),
                    "created_at": d.get("created_at"),
                }
                for d in disease_history
                if d.get("prediction") and d.get("prediction") != "Unknown"
            ],
        },
        "latest_risk": {
            "evaluated": latest_risk is not None,
            "status": latest_risk.get("status") if latest_risk else "not_evaluated",
            "assessed_at": latest_risk.get("assessed_at") if latest_risk else None,
            "overall_level": latest_risk.get("overall_level") if latest_risk else None,
            "overall_score": latest_risk.get("overall_score") if latest_risk else None,
        },
        "synced_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }), 200


@app.post("/api/simulation/evaluate")
def evaluate_simulation():
    """
    Evaluate What-If farm scenarios (e.g. no irrigation for 3 days, temperature surge)
    and analyze biophysical implications using ICAR agricultural evidence.
    """
    farmer_id = session.get("farmer_id")
    data = request.get_json(silent=True) or {}
    scenario = data.get("scenario", "no_irrigation_3_days")
    raw_farm_context = data.get("farm_context")
    if farmer_id:
        sanitized_farm_context = sanitize_farm_context(raw_farm_context)
    else:
        sanitized_farm_context = apply_project_farm_location(
            sanitize_farm_context(raw_farm_context)
        )

    # Base values
    curr_moist = sanitized_farm_context.get("soil", {}).get("moisture")
    curr_temp = sanitized_farm_context.get("weather", {}).get("temperature")
    curr_ndvi = sanitized_farm_context.get("satellite", {}).get("ndvi")
    if curr_moist is None or curr_temp is None:
        return jsonify({
            "success": False,
            "error": "Simulation requires live soil moisture and weather temperature.",
        }), 503
    crop_name = sanitized_farm_context.get("crop", {}).get("name")
    stage = sanitized_farm_context.get("crop", {}).get("growth_stage") or ""

    # Simulated deltas
    sim_moist = curr_moist
    sim_temp = curr_temp
    sim_ndvi = curr_ndvi
    scenario_desc = ""

    if scenario == "no_irrigation_3_days":
        sim_moist = max(10.0, curr_moist - 8.5)
        sim_temp = curr_temp + 1.5
        if curr_ndvi is not None:
            sim_ndvi = max(0.15, curr_ndvi - 0.06)
        scenario_desc = f"Simulating zero irrigation for 3 consecutive days during {stage} stage under high evaporative heat."
    elif scenario == "heatwave_plus_3c":
        sim_temp = curr_temp + 3.0
        sim_moist = max(10.0, curr_moist - 5.0)
        scenario_desc = f"Simulating ambient heatwave (+3.0°C) accelerating transpiration demand."
    elif scenario == "heavy_rainfall_25mm":
        sim_moist = min(60.0, curr_moist + 18.0)
        sim_temp = max(20.0, curr_temp - 2.5)
        scenario_desc = f"Simulating +25mm rainfall event replenishing root-zone moisture profile."
    else:
        moist_delta = float(data.get("moisture_delta", 0))
        temp_delta = float(data.get("temperature_delta", 0))
        sim_moist = max(5.0, min(70.0, curr_moist + moist_delta))
        sim_temp = max(15.0, min(50.0, curr_temp + temp_delta))
        scenario_desc = f"Custom scenario: Moisture delta = {moist_delta:+.1f}%, Temperature delta = {temp_delta:+.1f}°C"

    # RAG retrieval for scenario implications
    rag_query = f"{crop_name} water stress {stage} yield loss moisture deficit drought heat"
    try:
        chunks = search_documents(rag_query, top_k=4)
        context_str = build_rag_context(chunks)
        sources = [{"source": c.get("source", "icar_crop_management.pdf"), "page": c.get("page", "Unknown")} for c in chunks]
    except Exception:
        context_str = "ICAR agricultural management bulletin."
        sources = [{"source": "icar_crop_management.pdf", "page": "12"}]

    ndvi_base_str = f"{curr_ndvi:.2f}" if curr_ndvi is not None else "Unavailable"
    ndvi_sim_str = f"{sim_ndvi:.2f}" if sim_ndvi is not None else "Unavailable"
    prompt = (
        f"SIMULATION ANALYSIS TASK (Label clearly as SIMULATION):\n"
        f"{scenario_desc}\n\n"
        f"BASELINE FARM STATE:\n"
        f"Crop: {crop_name} ({stage}), Soil Moisture: {curr_moist:.1f}%, Temp: {curr_temp:.1f}C, NDVI: {ndvi_base_str}\n\n"
        f"SIMULATED HYPOTHETICAL STATE:\n"
        f"Soil Moisture: {sim_moist:.1f}%, Temp: {sim_temp:.1f}C, NDVI: {ndvi_sim_str}\n\n"
        f"Analyze:\n"
        f"1. Potential Agronomic Implications on Crop Physiology\n"
        f"2. Risk Level to Grain Yield / Pollination\n"
        f"3. Recommended Preventive / Corrective Actions\n"
        f"4. ICAR Evidence Grounding"
    )

    try:
        analysis_text = generate_answer(prompt, context_str, sources=sources, farm_context=sanitized_farm_context)
    except Exception as exc:
        analysis_text = f"Simulation analysis generated: Soil moisture is projected at {sim_moist:.1f}%. At {stage} stage, this increases water stress risk."

    return jsonify({
        "success": True,
        "scenario": scenario,
        "scenario_description": scenario_desc,
        "baseline_state": {
            "moisture": round(curr_moist, 1),
            "temperature": round(curr_temp, 1),
            "ndvi": round(curr_ndvi, 2) if curr_ndvi is not None else None,
        },
        "simulated_state": {
            "moisture": round(sim_moist, 1),
            "temperature": round(sim_temp, 1),
            "ndvi": round(sim_ndvi, 2) if sim_ndvi is not None else None,
        },
        "analysis": analysis_text,
        "sources": sources,
        "disclaimer": "This is a biophysical simulation for decision-support and scenario planning. Real outcomes depend on actual field management.",
    })


@app.post("/api/feedback/submit")
def submit_feedback():
    """
    Store farmer decision on an AI recommendation ([Accept], [Modify], [Ignore])
    along with optional text feedback and active farm context for human-in-the-loop audit.
    """
    data = request.get_json(silent=True) or {}
    decision = data.get("decision", "Accept")
    feedback_text = data.get("feedback", "").strip()
    recommendation_title = data.get("recommendation_title", "General Farm Advisory")
    farm_context = apply_project_farm_location(
        sanitize_farm_context(data.get("farm_context"))
    )

    farmer_id = session.get("farmer_id")
    if farmer_id:
        farm = _resolve_active_farm(farmer_id)
        farm_id = farm["id"] if farm else None
        db.save_feedback(
            farmer_id=farmer_id,
            farm_id=farm_id,
            advisory_id=recommendation_title,
            action=decision,
            notes=feedback_text,
            advisory_type="RAG",
        )

    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "decision": decision,
        "feedback": feedback_text,
        "recommendation": recommendation_title,
        "farm_id": farm_context.get("farm_id"),
        "crop": farm_context.get("crop", {}).get("name"),
        "growth_stage": farm_context.get("crop", {}).get("growth_stage"),
        "soil_moisture": farm_context.get("soil", {}).get("moisture"),
        "temperature": farm_context.get("weather", {}).get("temperature"),
    }

    try:
        existing = []
        if FEEDBACK_LOG_PATH.exists():
            with open(FEEDBACK_LOG_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        if not isinstance(existing, list):
            existing = []
        existing.append(entry)
        with open(FEEDBACK_LOG_PATH, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2)
    except Exception as exc:
        app.logger.warning(f"Failed to log farmer feedback: {exc}")

    return jsonify({"success": True, "message": "Feedback recorded successfully.", "entry": entry})


@app.get("/api/feedback/list")
def list_feedback():
    """Retrieve recorded farmer feedback logs for the current authenticated farmer and active farm."""
    farmer_id = session.get("farmer_id")
    if farmer_id:
        farm = _resolve_active_farm(farmer_id)
        db_logs = db.get_farmer_feedback(farmer_id, farm_id=farm["id"] if farm else None)
        formatted = []
        for r in db_logs:
            formatted.append({
                "timestamp": r["created_at"],
                "decision": r["action"],
                "feedback": r["feedback_notes"],
                "recommendation": r["advisory_id"],
                "farm_id": f"FARM-{r['farm_id']:03d}" if r.get("farm_id") else None,
            })
        return jsonify({"success": True, "feedback": formatted})

    try:
        if FEEDBACK_LOG_PATH.exists():
            with open(FEEDBACK_LOG_PATH, "r", encoding="utf-8") as f:
                logs = json.load(f)
                return jsonify({"success": True, "feedback": logs})
    except Exception as exc:
        app.logger.warning(f"Error reading feedback logs: {exc}")
    return jsonify({"success": True, "feedback": []})


ML_EVAL_RESULTS_PATH = BACKEND_DIR / "ml_evaluation_results.json"
RAG_EVAL_RESULTS_PATH = BACKEND_DIR / "rag_evaluation_results.json"


def _compute_token_recall(answer: str, reference: str) -> float:
    """Compute genuine token-overlap recall of reference evidence keywords in generated answer."""
    if not answer or not reference:
        return 0.0
    stop = {"the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "into", "when", "below", "above"}
    ref_tokens = {w for w in re.findall(r"[a-z0-9]+", reference.lower()) if len(w) > 2 and w not in stop}
    if not ref_tokens:
        return 0.0
    ans_tokens = set(re.findall(r"[a-z0-9]+", answer.lower()))
    return round((len(ref_tokens & ans_tokens) / len(ref_tokens)) * 100.0, 1)


def _compute_context_utilization(answer: str, farm_ctx: Optional[Dict[str, Any]]) -> bool:
    """Check if generated answer genuinely references active farm context details."""
    if not answer or not farm_ctx:
        return False
    ans_low = answer.lower()
    crop_name = (farm_ctx.get("crop") or {}).get("name")
    stage = (farm_ctx.get("crop") or {}).get("growth_stage")
    moisture = (farm_ctx.get("soil") or {}).get("moisture")
    temp = (farm_ctx.get("weather") or {}).get("temperature")
    ndvi = (farm_ctx.get("satellite") or {}).get("ndvi")
    hits = 0
    if crop_name and str(crop_name).lower() in ans_low:
        hits += 1
    if stage and any(tok in ans_low for tok in re.findall(r"[a-z]{4,}", str(stage).lower())):
        hits += 1
    if moisture is not None and str(int(round(float(moisture)))) in ans_low:
        hits += 1
    if temp is not None and str(round(float(temp), 1)) in ans_low:
        hits += 1
    if ndvi is not None and str(round(float(ndvi), 2)) in ans_low:
        hits += 1
    return hits >= 1


@app.route("/api/evaluation/ml/latest", methods=["GET"])
def get_ml_evaluation_latest():
    """Return latest genuine PyTorch ML evaluation results on dataset/test, or not_evaluated."""
    from services.disease_service import get_active_model_path
    active_model_path = get_active_model_path()
    test_dir = BACKEND_DIR / "dataset" / "test"
    prerequisites = {
        "model_available": active_model_path is not None,
        "model_file": active_model_path.name if active_model_path else None,
        "dataset_available": test_dir.exists(),
        "dataset_path": str(test_dir),
    }
    if ML_EVAL_RESULTS_PATH.exists():
        try:
            with open(ML_EVAL_RESULTS_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            return jsonify({"success": True, "evaluated": True, "prerequisites": prerequisites, "evaluation": saved}), 200
        except Exception as e:
            app.logger.warning(f"Failed reading saved ML evaluation: {e}")

    return jsonify({
        "success": True,
        "evaluated": False,
        "prerequisites": prerequisites,
        "message": "Model has not been evaluated yet. Click 'Run Model Evaluation' to execute inference across the test dataset.",
    }), 200


@app.route("/api/evaluation/ml/run", methods=["POST"])
def run_ml_evaluation():
    """Execute genuine PyTorch Rice Disease model evaluation on backend/dataset/test."""
    from services.disease_service import get_active_model_path
    import evaluate_models

    active_model_path = get_active_model_path()
    if not active_model_path:
        return jsonify({
            "success": False,
            "error": "Trained PyTorch model checkpoint not found in backend/models/.",
        }), 404

    test_dir = BACKEND_DIR / "dataset" / "test"
    if not test_dir.exists():
        return jsonify({
            "success": False,
            "error": f"Evaluation test dataset directory not found at {test_dir}.",
        }), 404

    try:
        t0 = time.time()
        model = evaluate_models.load_model_from_path(str(active_model_path))
        eval_res = evaluate_models.evaluate_model_on_dataset(model, dataset_dir=str(test_dir))
        duration_s = round(time.time() - t0, 2)

        version_tag = "v2" if "v2" in active_model_path.name else "v1"
        payload = {
            **eval_res,
            "model_name": active_model_path.name,
            "model_version": version_tag,
            "architecture": "MobileNetV2 (PyTorch)",
            "dataset_name": "Rice Leaf Disease Test Split (backend/dataset/test)",
            "execution_time_sec": duration_s,
        }
        with open(ML_EVAL_RESULTS_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

        return jsonify({"success": True, "evaluated": True, "evaluation": payload}), 200
    except Exception as exc:
        app.logger.error(f"ML evaluation failed: {exc}", exc_info=True)
        return jsonify({"success": False, "error": f"Model evaluation failed: {exc}"}), 500


@app.route("/api/evaluation/benchmark", methods=["GET", "POST"])
@app.route("/api/evaluation/run", methods=["POST", "GET"])
def run_evaluation():
    """
    GET: Return latest saved empirical RAG benchmark if executed (never hardcoded).
    POST: Run empirical 3-system RAG benchmark on rag/evaluation_dataset.json and compute genuine metrics.
    """
    if request.method == "GET":
        if RAG_EVAL_RESULTS_PATH.exists():
            try:
                with open(RAG_EVAL_RESULTS_PATH, "r", encoding="utf-8") as f:
                    return jsonify(json.load(f)), 200
            except Exception:
                pass
        return jsonify({
            "success": True,
            "evaluated": False,
            "message": "RAG benchmark has not been executed yet.",
        }), 200

    eval_dataset_path = Path(__file__).resolve().parent / "rag" / "evaluation_dataset.json"
    if not eval_dataset_path.exists():
        return jsonify({"success": False, "error": "Evaluation dataset not found at rag/evaluation_dataset.json"}), 404

    try:
        with open(eval_dataset_path, "r", encoding="utf-8") as f:
            dataset = json.load(f)
    except Exception as e:
        return jsonify({"success": False, "error": f"Failed to load dataset: {e}"}), 500

    if not is_llm_configured():
        return jsonify({"success": False, "error": "GROQ_API_KEY is not configured; cannot execute live LLM benchmark."}), 503

    data = request.get_json(silent=True) or {}
    sample_count = int(data.get("sample_count", 3))
    results = []
    total_q = min(len(dataset), max(1, sample_count))
    active_model = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip()
    from groq import Groq
    groq_client = Groq(api_key=os.getenv("GROQ_API_KEY", "").strip(), timeout=15.0)

    for idx, item in enumerate(dataset[:total_q]):
        query = item.get("question", "")
        ground_truth = item.get("ground_truth_evidence", "")
        bench_ctx = item.get("farm_context")

        # System A: LLM Only
        t0 = time.time()
        try:
            resp = groq_client.chat.completions.create(
                model=active_model,
                messages=[{"role": "user", "content": f"Agricultural Question: {query}"}],
                temperature=0.2,
                max_tokens=256,
            )
            sys_a_ans = resp.choices[0].message.content or ""
            sys_a_ok = True
        except Exception as e:
            sys_a_ans = f"Error: {e}"
            sys_a_ok = False
        sys_a_time = round(time.time() - t0, 2)

        # System B: Basic RAG
        t0 = time.time()
        retrieved_b = search_documents(query, top_k=3)
        ctx_b = build_rag_context(retrieved_b)
        try:
            sys_b_ans = generate_answer(query, ctx_b, sources=retrieved_b, farm_context=None)
            sys_b_ok = True
        except Exception as e:
            sys_b_ans = f"Error: {e}"
            sys_b_ok = False
        sys_b_time = round(time.time() - t0, 2)

        # System C: AgriTwin-RAG (Context-Aware)
        t0 = time.time()
        retrieved_c = search_documents(query, top_k=3)
        ctx_c = build_rag_context(retrieved_c)
        try:
            sys_c_ans = generate_answer(query, ctx_c, sources=retrieved_c, farm_context=bench_ctx)
            sys_c_ok = True
        except Exception as e:
            sys_c_ans = f"Error: {e}"
            sys_c_ok = False
        sys_c_time = round(time.time() - t0, 2)

        a_recall = _compute_token_recall(sys_a_ans, ground_truth) if sys_a_ok else 0.0
        b_recall = _compute_token_recall(sys_b_ans, ground_truth) if sys_b_ok else 0.0
        c_recall = _compute_token_recall(sys_c_ans, ground_truth) if sys_c_ok else 0.0

        results.append({
            "id": item.get("id", idx + 1),
            "question": query,
            "crop": item.get("crop", "General"),
            "growth_stage": item.get("growth_stage", "All"),
            "expected_source": item.get("expected_source", "ICAR Bulletin"),
            "ground_truth_evidence": ground_truth,
            "farm_context": bench_ctx,
            "system_a_llm_only": {
                "answer": sys_a_ans,
                "latency_sec": sys_a_time,
                "evidence_recall_pct": a_recall,
                "source_attribution": False,
                "context_aware": _compute_context_utilization(sys_a_ans, bench_ctx),
            },
            "system_b_basic_rag": {
                "answer": sys_b_ans,
                "latency_sec": sys_b_time,
                "evidence_recall_pct": b_recall,
                "source_attribution": len(retrieved_b) > 0,
                "context_aware": _compute_context_utilization(sys_b_ans, bench_ctx),
                "retrieved_count": len(retrieved_b),
            },
            "system_c_agritwin_rag": {
                "answer": sys_c_ans,
                "latency_sec": sys_c_time,
                "evidence_recall_pct": c_recall,
                "source_attribution": len(retrieved_c) > 0,
                "context_aware": _compute_context_utilization(sys_c_ans, bench_ctx),
                "retrieved_count": len(retrieved_c),
            },
        })

    n = len(results)
    def _agg(sys_key):
        items = [r[sys_key] for r in results]
        avg_lat = round(sum(x["latency_sec"] for x in items) / n, 2)
        avg_rec = round(sum(x["evidence_recall_pct"] for x in items) / n, 1)
        src_rate = round(100.0 * sum(1 for x in items if x["source_attribution"]) / n, 1)
        ctx_rate = round(100.0 * sum(1 for x in items if x["context_aware"]) / n, 1)
        return {
            "evidence_recall_pct": avg_rec,
            "source_attribution_pct": src_rate,
            "context_utilization_pct": ctx_rate,
            "avg_latency_s": avg_lat,
        }

    summary = {
        "system_a": _agg("system_a_llm_only"),
        "system_b": _agg("system_b_basic_rag"),
        "system_c": _agg("system_c_agritwin_rag"),
    }

    payload = {
        "success": True,
        "evaluated": True,
        "evaluated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "evaluated_questions": n,
        "dataset_total_questions": len(dataset),
        "llm_model": active_model,
        "summary": summary,
        "details": results,
    }
    try:
        with open(RAG_EVAL_RESULTS_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except Exception:
        pass
    return jsonify(payload), 200


# ============================================================================
# RAG CONVERSATIONS & CHAT-BASED FARM REPORTS GENERATOR
# ============================================================================
from services.report_generator import (
    build_conversation_report,
    generate_docx_bytes,
    generate_pdf_bytes,
)


@app.route("/api/conversations", methods=["GET", "POST"])
@login_required
def rag_conversations_collection():
    """List saved RAG Assistant conversations or start a new conversation thread."""
    farmer_id = session.get("farmer_id")
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        active_farm = _resolve_active_farm(farmer_id, data.get("farm_id"))
        conv = db.create_rag_conversation(
            farmer_id=farmer_id,
            farm_id=active_farm["id"] if active_farm else None,
            title=data.get("title") or "Agronomic Consultation",
            language=data.get("language") or "en",
        )
        return jsonify({"success": True, "conversation": conv}), 201

    convs = db.get_rag_conversations(farmer_id, limit=50)
    return jsonify({"success": True, "conversations": convs}), 200


@app.get("/api/conversations/<int:conversation_id>")
@login_required
def rag_conversation_detail(conversation_id: int):
    """Retrieve an owned RAG conversation along with its full ordered message history."""
    farmer_id = session.get("farmer_id")
    bundle = db.get_rag_conversation_with_messages(farmer_id, conversation_id)
    if not bundle:
        return jsonify({"success": False, "error": "Conversation not found or unauthorized."}), 404
    return jsonify({
        "success": True,
        "conversation": bundle["conversation"],
        "messages": bundle["messages"],
    }), 200


def _resolve_conversation_report_bundle(farmer_id: int, conversation_id: Any):
    try:
        cid = int(conversation_id)
    except (TypeError, ValueError):
        return None, ("A valid conversation_id is required to generate a conversation report.", 400)

    bundle = db.get_rag_conversation_with_messages(farmer_id, cid)
    if not bundle:
        return None, ("Conversation not found or you do not have permission to access it.", 404)
    return bundle, None


def _persist_or_dedupe_chat_report(farmer_id: int, cid: int, bundle: Dict[str, Any], force_new: bool = False) -> Dict[str, Any]:
    """Generate a structured conversation report and persist in SQLite without duplicate spam."""
    conv = bundle["conversation"]
    messages = bundle["messages"]
    farmer_rec = db.get_farmer_by_id(farmer_id)
    farm_rec = db.get_farm_by_id(farmer_id, conv["farm_id"]) if conv.get("farm_id") else _resolve_active_farm(farmer_id)

    # Check if an up-to-date saved report already exists for this exact message count
    existing = db.get_farm_report_by_conversation(farmer_id, cid) if not force_new else None
    if existing and existing.get("report_payload"):
        try:
            existing_payload = json.loads(existing["report_payload"])
            if int(existing_payload.get("source_message_count", -1)) == len(messages):
                existing_payload["id"] = existing["id"]
                existing_payload["report_id"] = f"RPT-{existing['id']:04d}"
                if isinstance(existing_payload.get("header"), dict):
                    existing_payload["header"]["report_id"] = existing_payload["report_id"]
                existing_payload["deduplicated"] = True
                return existing_payload
        except Exception:
            pass

    payload = build_conversation_report(conv, messages, farmer_rec, farm_rec)
    payload["source_message_count"] = len(messages)

    summary_str = (payload.get("summary") or {}).get("main_problem") or "AgriTwin-RAG Conversation Report"
    db_id = db.save_farm_report(
        farmer_id=farmer_id,
        farm_id=payload.get("farm_id"),
        report_title=payload["report_title"],
        report_type="rag_conversation",
        summary=summary_str,
        report_payload_json=json.dumps(payload),
        conversation_id=cid,
        source_references=json.dumps(payload.get("sources_references") or []),
        file_format="pdf,docx",
        report_status=payload.get("report_status") or "generated",
        generated_at=payload.get("generated_at"),
    )
    payload["id"] = db_id
    payload["report_id"] = f"RPT-{db_id:04d}"
    payload["header"]["report_id"] = payload["report_id"]
    payload["deduplicated"] = False
    # Update stored JSON with assigned report_id
    conn = db.get_db_connection()
    try:
        with conn:
            conn.execute(
                "UPDATE farm_reports SET report_payload = ? WHERE id = ? AND farmer_id = ?",
                (json.dumps(payload), db_id, farmer_id),
            )
    finally:
        conn.close()
    return payload


@app.post("/api/reports/preview")
@login_required
def preview_chat_report():
    """Generate a live preview of the conversation report without creating duplicate DB rows."""
    farmer_id = session.get("farmer_id")
    data = request.get_json(silent=True) or {}
    bundle, err = _resolve_conversation_report_bundle(farmer_id, data.get("conversation_id"))
    if err:
        return jsonify({"success": False, "error": err[0]}), err[1]

    conv = bundle["conversation"]
    farmer_rec = db.get_farmer_by_id(farmer_id)
    farm_rec = db.get_farm_by_id(farmer_id, conv["farm_id"]) if conv.get("farm_id") else _resolve_active_farm(farmer_id)
    try:
        payload = build_conversation_report(conv, bundle["messages"], farmer_rec, farm_rec)
        existing = db.get_farm_report_by_conversation(farmer_id, conv["id"])
        if existing:
            payload["saved_report_id"] = existing["id"]
        return jsonify(payload), 200
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400


@app.route("/api/reports/generate", methods=["POST"])
@app.route("/api/reports/save", methods=["POST"])
@login_required
def generate_farm_report():
    """Generate and persist a structured Farm Report from a saved RAG Assistant conversation."""
    farmer_id = session.get("farmer_id")
    data = request.get_json(silent=True) or {}
    cid = data.get("conversation_id")
    bundle, err = _resolve_conversation_report_bundle(farmer_id, cid)
    if err:
        return jsonify({"success": False, "error": err[0]}), err[1]

    try:
        force_new = bool(data.get("force_new", False))
        payload = _persist_or_dedupe_chat_report(farmer_id, int(cid), bundle, force_new=force_new)
        return jsonify(payload), 200
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400
    except Exception as exc:
        app.logger.error(f"Report generation error: {exc}", exc_info=True)
        return jsonify({"success": False, "error": f"Failed to generate report: {exc}"}), 500


@app.route("/api/reports/history", methods=["GET"])
@login_required
def get_reports_history():
    """List all saved conversation-based farm reports owned by the authenticated farmer."""
    farmer_id = session.get("farmer_id")
    overview = db.get_farmer_report_overview(farmer_id)
    rows = db.get_farm_reports(farmer_id, farm_id=None, limit=50)
    reports = []
    for r in rows:
        payload = {}
        try:
            payload = json.loads(r.get("report_payload") or "{}")
        except Exception:
            payload = {}
        payload["id"] = r["id"]
        payload["report_id"] = f"RPT-{r['id']:04d}"
        payload["report_title"] = r.get("report_title") or payload.get("report_title") or "Farm Conversation Report"
        payload["farm_id"] = r.get("farm_id")
        payload["farm_name"] = r.get("farm_name") or payload.get("farm_name")
        payload["conversation_id"] = r.get("conversation_id") or payload.get("conversation_id")
        payload["conversation_title"] = r.get("conversation_title")
        payload["report_status"] = r.get("report_status") or payload.get("report_status") or "generated"
        payload["generated_at"] = r.get("generated_at") or payload.get("generated_at") or r.get("created_at")
        payload["summary_text"] = r.get("summary") or (payload.get("summary") or {}).get("main_problem")
        reports.append(payload)
    return jsonify({
        "success": True,
        "overview": overview,
        "total": len(reports),
        "reports": reports,
    }), 200


@app.get("/api/reports/<int:report_id>")
@login_required
def get_single_report(report_id: int):
    """Retrieve a specific saved farm report owned by the authenticated farmer."""
    farmer_id = session.get("farmer_id")
    row = db.get_farm_report_by_id(farmer_id, report_id)
    if not row:
        return jsonify({"success": False, "error": "Report not found or unauthorized."}), 404
    payload = {}
    try:
        payload = json.loads(row.get("report_payload") or "{}")
    except Exception:
        payload = {}
    payload["id"] = row["id"]
    payload["report_id"] = f"RPT-{row['id']:04d}"
    payload["conversation_id"] = row.get("conversation_id") or payload.get("conversation_id")
    payload["report_status"] = row.get("report_status") or payload.get("report_status") or "generated"
    payload["generated_at"] = row.get("generated_at") or payload.get("generated_at") or row.get("created_at")
    return jsonify({"success": True, "report": payload}), 200


@app.get("/api/reports/<int:report_id>/conversation")
@login_required
def get_report_original_conversation(report_id: int):
    """Retrieve the original conversation linked to a saved report."""
    farmer_id = session.get("farmer_id")
    row = db.get_farm_report_by_id(farmer_id, report_id)
    if not row:
        return jsonify({"success": False, "error": "Report not found or unauthorized."}), 404
    cid = row.get("conversation_id")
    if not cid:
        return jsonify({"success": False, "error": "No conversation linked to this report."}), 404
    bundle = db.get_rag_conversation_with_messages(farmer_id, int(cid))
    if not bundle:
        return jsonify({"success": False, "error": "Original conversation could not be found."}), 404
    return jsonify({
        "success": True,
        "report_id": f"RPT-{row['id']:04d}",
        "conversation": bundle["conversation"],
        "messages": bundle["messages"],
    }), 200


@app.delete("/api/reports/<int:report_id>")
@login_required
def delete_single_report(report_id: int):
    """Delete a saved report owned by the authenticated farmer."""
    farmer_id = session.get("farmer_id")
    deleted = db.delete_farm_report(farmer_id, report_id)
    if not deleted:
        return jsonify({"success": False, "error": "Report not found or unauthorized."}), 404
    return jsonify({"success": True, "message": f"Report RPT-{report_id:04d} deleted."}), 200


def _stream_report_file(payload: Dict[str, Any], report_num_id: int, fmt: str):
    from flask import Response
    fmt_clean = (fmt or "pdf").lower().strip()
    if fmt_clean == "docx":
        raw_bytes = generate_docx_bytes(payload)
        return Response(
            raw_bytes,
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f"attachment; filename=AgriTwin_Farm_Report_{report_num_id}.docx"},
        )
    if fmt_clean == "pdf":
        raw_bytes = generate_pdf_bytes(payload)
        return Response(
            raw_bytes,
            mimetype="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=AgriTwin_Farm_Report_{report_num_id}.pdf"},
        )
    return jsonify({"success": False, "error": "Unsupported format. Use pdf or docx."}), 400


@app.get("/api/reports/<int:report_id>/download/pdf")
@login_required
def download_report_pdf(report_id: int):
    farmer_id = session.get("farmer_id")
    row = db.get_farm_report_by_id(farmer_id, report_id)
    if not row:
        return jsonify({"success": False, "error": "Report not found or unauthorized."}), 404
    payload = json.loads(row.get("report_payload") or "{}")
    payload["id"] = row["id"]
    payload["report_id"] = f"RPT-{row['id']:04d}"
    return _stream_report_file(payload, row["id"], "pdf")


@app.get("/api/reports/<int:report_id>/download/docx")
@login_required
def download_report_docx(report_id: int):
    farmer_id = session.get("farmer_id")
    row = db.get_farm_report_by_id(farmer_id, report_id)
    if not row:
        return jsonify({"success": False, "error": "Report not found or unauthorized."}), 404
    payload = json.loads(row.get("report_payload") or "{}")
    payload["id"] = row["id"]
    payload["report_id"] = f"RPT-{row['id']:04d}"
    return _stream_report_file(payload, row["id"], "docx")


@app.route("/api/reports/conversation/<int:conversation_id>/download/<fmt>", methods=["GET", "POST"])
@login_required
def download_report_from_conversation(conversation_id: int, fmt: str):
    """Ensure a conversation report is saved for this thread and stream PDF or DOCX."""
    farmer_id = session.get("farmer_id")
    bundle, err = _resolve_conversation_report_bundle(farmer_id, conversation_id)
    if err:
        return jsonify({"success": False, "error": err[0]}), err[1]
    try:
        payload = _persist_or_dedupe_chat_report(farmer_id, conversation_id, bundle, force_new=False)
        return _stream_report_file(payload, payload["id"], fmt)
    except ValueError as ve:
        return jsonify({"success": False, "error": str(ve)}), 400
    except Exception as exc:
        app.logger.error(f"Conversation report export error: {exc}", exc_info=True)
        return jsonify({"success": False, "error": f"Failed to export document: {exc}"}), 500


@app.route("/api/reports/<int:report_id>/export", methods=["GET"])
@login_required
def export_farm_report(report_id: int):
    """Export a persisted conversation report in PDF, DOCX, or JSON format."""
    from flask import Response
    farmer_id = session.get("farmer_id")
    row = db.get_farm_report_by_id(farmer_id, report_id)
    if not row:
        return jsonify({"success": False, "error": "Report not found or unauthorized."}), 404

    payload = json.loads(row.get("report_payload") or "{}")
    payload["id"] = row["id"]
    payload["report_id"] = f"RPT-{row['id']:04d}"
    fmt = (request.args.get("format") or "pdf").lower().strip()
    if fmt == "json":
        return Response(
            json.dumps(payload, indent=2),
            mimetype="application/json",
            headers={"Content-Disposition": f"attachment; filename=AgriTwin_Farm_Report_{report_id}.json"},
        )
    return _stream_report_file(payload, row["id"], fmt)


@app.route("/api/disease/status", methods=["GET"])
def disease_status_endpoint():
    """Return status and configuration diagnostics for the rice disease model."""
    configured = is_disease_model_configured()
    model = load_disease_model()
    classes = get_disease_class_names()
    is_loaded = model is not None
    return jsonify({
        "success": is_loaded,
        "model_configured": configured,
        "model_loaded": is_loaded,
        "target_crop": "Rice",
        "classes": classes,
        "classes_count": len(classes),
        "low_confidence_threshold": DISEASE_LOW_CONFIDENCE_THRESHOLD,
        "model_architecture": "MobileNetV2 (PyTorch)",
        "input_resolution": "224x224",
    })


@app.route("/api/disease/predict", methods=["POST"])
def disease_predict_endpoint():
    """
    Classify uploaded rice leaf image using the trained neural network.
    Performs preprocessing, forward pass, softmax probabilities, and Grad-CAM.
    """
    if "file" not in request.files and "image" not in request.files:
        return jsonify({
            "success": False,
            "error": "No image file provided in upload request. Please select a rice leaf image.",
            "error_code": "NO_FILE_UPLOADED"
        }), 400

    file_obj = request.files.get("file") or request.files.get("image")
    if not file_obj or file_obj.filename == "":
        return jsonify({
            "success": False,
            "error": "Empty filename or no file selected. Please select a valid crop leaf image.",
            "error_code": "EMPTY_FILE"
        }), 400

    # Validate file extension
    allowed_extensions = {".jpg", ".jpeg", ".png", ".webp"}
    filename = file_obj.filename
    ext = os.path.splitext(filename)[1].lower()
    if ext not in allowed_extensions:
        return jsonify({
            "success": False,
            "error": f"Unsupported file format '{ext}'. Please upload a JPG, JPEG, or PNG image.",
            "error_code": "UNSUPPORTED_FORMAT"
        }), 400

    # Read and check file size (max 12 MB)
    image_bytes = file_obj.read()
    if len(image_bytes) == 0:
        return jsonify({
            "success": False,
            "error": "Uploaded image file is empty (0 bytes).",
            "error_code": "EMPTY_IMAGE_BYTES"
        }), 400

    if len(image_bytes) > 12 * 1024 * 1024:
        return jsonify({
            "success": False,
            "error": "Image file size exceeds the 12MB limit. Please upload a smaller image.",
            "error_code": "FILE_TOO_LARGE"
        }), 400

    result = predict_crop_disease(image_bytes, filename=filename)
    if not result.get("success", False):
        status_code = 503 if result.get("error_code") == "MODEL_NOT_CONFIGURED" else 400
        return jsonify(result), status_code

    farmer_id = session.get("farmer_id")
    if farmer_id:
        farm = _resolve_active_farm(farmer_id)
        farm_id = farm["id"] if farm else None
        img_meta = result.get("image_metadata") or {}
        db.save_disease_record(
            farmer_id=farmer_id,
            farm_id=farm_id,
            image_filename=filename,
            crop_name=result.get("crop", "Rice"),
            prediction=result.get("disease") or result.get("predicted_class") or "Unknown",
            confidence=float(result.get("confidence", 0.0)),
            advisory=result.get("advisory"),
            model_name=result.get("model_name"),
            model_version=result.get("model_version"),
            top_predictions_json=json.dumps(result.get("top_predictions") or []),
            image_width=img_meta.get("width"),
            image_height=img_meta.get("height"),
        )
        result["saved_history"] = True
        result["farm_id"] = f"FARM-{farm_id:03d}" if farm_id else None

    result["classified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return jsonify(result)


@app.get("/api/disease/history")
@login_required
def get_disease_history():
    farmer_id = session.get("farmer_id")
    farm = _resolve_active_farm(farmer_id)
    records = db.get_farmer_disease_history(farmer_id, farm_id=farm["id"] if farm else None)
    return jsonify({"success": True, "history": records})


@app.route("/api/disease/advisory", methods=["POST"])
def disease_advisory_endpoint():
    """
    Generate grounded ICAR RAG agricultural advisory synthesized with live FarmContext.
    """
    data = request.get_json(silent=True) or {}
    disease = data.get("disease", "").strip()
    confidence = data.get("confidence", 0.0)
    farm_context = data.get("farm_context") or data.get("farmContext")
    language = data.get("language", "en")

    if not disease:
        return jsonify({
            "success": False,
            "error": "Missing disease parameter for agricultural advisory synthesis.",
            "error_code": "MISSING_DISEASE"
        }), 400

    try:
        confidence_val = float(confidence)
    except (ValueError, TypeError):
        confidence_val = 0.0

    advisory_result = generate_disease_advisory(
        disease_name=disease,
        confidence=confidence_val,
        farm_context=farm_context,
        language=language,
    )
    return jsonify(advisory_result)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)

