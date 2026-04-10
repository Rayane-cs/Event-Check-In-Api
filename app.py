import os
import re
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS
import mysql.connector
from mysql.connector import pooling
from werkzeug.exceptions import HTTPException

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

TZ = ZoneInfo("Africa/Algiers")

app = Flask(__name__)


def _parse_origins():
    raw = os.getenv("ALLOWED_ORIGINS", "*").strip()
    if raw == "*":
        return "*"
    return [o.strip() for o in raw.split(",") if o.strip()]


_origins = _parse_origins()
if _origins == "*":
    CORS(app, resources={r"/api/*": {"origins": "*"}}, supports_credentials=False)
else:
    CORS(
        app,
        resources={r"/api/*": {"origins": _origins}},
        supports_credentials=False,
    )

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Requested-With",
}


def _add_cors(response):
    allow = request.headers.get("Origin") if _origins != "*" else "*"
    if _origins != "*" and allow not in _origins:
        allow = _origins[0] if _origins else "*"
    response.headers["Access-Control-Allow-Origin"] = allow if _origins != "*" else "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return response


@app.before_request
def handle_preflight():
    if request.method == "OPTIONS":
        from flask import make_response

        resp = make_response("", 204)
        return _add_cors(resp)


@app.after_request
def after_request(response):
    return _add_cors(response)


@app.errorhandler(Exception)
def handle_exception(e):
    if isinstance(e, HTTPException):
        return _add_cors(e)
    import traceback

    traceback.print_exc()
    response = jsonify({"error": str(e)})
    response.status_code = 500
    return _add_cors(response)


def parse_mysql_url(url: str):
    parsed = urlparse(url)
    if parsed.scheme not in ("mysql", "mysql+mysqlconnector", "mysql+pymysql"):
        raise ValueError(f"Unsupported DB URL scheme: {parsed.scheme}")
    return {
        "host": parsed.hostname or "localhost",
        "port": parsed.port or 3306,
        "user": parsed.username or "root",
        "password": parsed.password or "",
        "database": parsed.path.lstrip("/") or "railway",
    }


def get_db_config():
    for env_name in ("MYSQL_URL", "DATABASE_URL", "DB_URL"):
        val = os.getenv(env_name, "")
        if val.startswith(("mysql://", "mysql+mysqlconnector://", "mysql+pymysql://")):
            return parse_mysql_url(val)
    return {
        "host": os.getenv("DB_HOST", "localhost"),
        "port": int(os.getenv("DB_PORT", 3306)),
        "user": os.getenv("DB_USER", "root"),
        "password": os.getenv("DB_PASSWORD", ""),
        "database": os.getenv("DB_NAME", "railway"),
    }


DB_CONFIG = get_db_config()
connection_pool = None
last_pool_error = None


def init_db_pool():
    global connection_pool, last_pool_error
    if connection_pool is not None:
        return connection_pool
    try:
        connection_pool = pooling.MySQLConnectionPool(
            pool_name="eci_pool",
            pool_size=4,
            **DB_CONFIG,
        )
        last_pool_error = None
        return connection_pool
    except Exception as e:
        last_pool_error = str(e)
        connection_pool = None
        return None


def get_db():
    pool = init_db_pool()
    if pool is None:
        raise RuntimeError(f"Database unavailable: {last_pool_error}")
    return pool.get_connection()


LEVELS = {"L1", "L2", "L3", "M1", "M2"}
SPECIALITY_PRESETS = {"informatique", "mathematique", "physique", "autre"}

SPECIALITY_LABEL = {
    "informatique": "Informatique",
    "mathematique": "Mathématiques",
    "physique": "Physique",
}


def sanitize(s: str, max_len: int) -> str:
    if not s:
        return ""
    s = re.sub(r'[<>"\';\\]', "", str(s))
    return s.strip()[:max_len]


def allowed_dates_today(attendance_date) -> bool:
    raw = os.getenv("CHECKIN_ALLOWED_DATES", "").strip()
    if not raw:
        return True
    allowed = {x.strip() for x in raw.split(",") if x.strip()}
    return str(attendance_date) in allowed


@app.route("/", methods=["GET"])
def root():
    return jsonify({"service": "event-check-in-api", "status": "ok"}), 200


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify(
        {
            "status": "ok",
            "db_pool_error": last_pool_error,
            "timezone": "Africa/Algiers",
        }
    ), 200


@app.route("/api/check-in", methods=["POST"])
def check_in():
    data = request.get_json(force=True) or {}

    full_name = sanitize(data.get("full_name", ""), 255)
    level = (data.get("level") or "").strip().upper()
    speciality_key = (data.get("speciality_key") or "").strip().lower()
    speciality_other = sanitize(data.get("speciality_other", ""), 500)
    feedback_raw = data.get("feedback") or ""
    feedback = sanitize(feedback_raw, 4000) if feedback_raw.strip() else None

    if not full_name:
        return jsonify({"error": "Missing full name"}), 400
    if level not in LEVELS:
        return jsonify({"error": "Invalid level"}), 400
    if speciality_key not in SPECIALITY_PRESETS:
        return jsonify({"error": "Invalid speciality"}), 400

    if speciality_key == "autre":
        if not speciality_other:
            return jsonify({"error": "Please specify your speciality"}), 400
        speciality_final = f"Autre: {speciality_other}"
    else:
        speciality_final = SPECIALITY_LABEL.get(
            speciality_key, speciality_key.capitalize()
        )

    now_local = datetime.now(TZ)
    attendance_date = now_local.date()

    if not allowed_dates_today(attendance_date):
        return jsonify(
            {
                "error": "Check-in is not open today. Please come back on an event day.",
            }
        ), 403

    conn = cur = None
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO event_checkins (full_name, speciality, level, feedback, attendance_date)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (full_name, speciality_final, level, feedback, attendance_date),
        )
        conn.commit()
        new_id = cur.lastrowid
        return (
            jsonify(
                {
                    "message": "Check-in saved",
                    "id": new_id,
                    "attendance_date": str(attendance_date),
                }
            ),
            201,
        )
    except mysql.connector.Error as e:
        if getattr(e, "errno", None) == 1062:
            return jsonify(
                {
                    "error": "You have already checked in for today with these details.",
                }
            ), 409
        print(f"[check-in] {e}")
        return jsonify({"error": "Could not save check-in"}), 500
    except Exception as e:
        print(f"[check-in] {e}")
        return jsonify({"error": "Could not save check-in"}), 500
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
