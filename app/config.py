"""Settings, read from environment variables so no secret lives in the code."""
import os
import secrets
from datetime import timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


class Config:
    # Signs the session cookie and the CSRF tokens. If none is set, a random one is
    # made at start-up (everyone is logged out when the app restarts), so the app
    # never runs with a guessable key.
    SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)

    # PostgreSQL: the app logs in as the least-privilege role from db/roles.sql.
    DATABASE_URL = os.environ.get(
        "DATABASE_URL", "postgresql://grievance_app:app-password@localhost/grievance")
    # MongoDB: D8 complaints_raw and D9 ai_proposals (DFD Level 1). The app logs
    # in as grievance_app (readWrite on this one database; db/mongo_users.py).
    MONGO_URL = os.environ.get("MONGO_URL", "mongodb://grievance_app:app-password@127.0.0.1:27017/grievance")
    MONGO_DB = os.environ.get("MONGO_DB", "grievance")

    # D10 attachment files (DFD 2.0). Outside /static, so photos are only
    # reachable through a route that checks who is asking.
    UPLOAD_FOLDER = Path(os.environ.get("UPLOAD_FOLDER", BASE_DIR / "uploads"))
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024          # 5 MB: larger requests get 413
    ALLOWED_PHOTO_TYPES = {"jpg", "jpeg", "png"}

    # Session cookie (Flask security docs)
    SESSION_COOKIE_HTTPONLY = True                 # JavaScript cannot read it
    SESSION_COOKIE_SAMESITE = "Lax"                # not sent on cross-site POSTs
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "0") == "1"  # 1 behind HTTPS

    # Idle timeout (OWASP Session Management): the login is a "permanent" session
    # that expires 30 minutes after the last request. Flask renews it on every
    # request and checks the age on the server, so an old cookie is refused.
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=30)
    # A form's CSRF token is valid for 30 minutes too.
    WTF_CSRF_TIME_LIMIT = 30 * 60

    # Login lockout: this many failures within the window locks the account
    LOGIN_MAX_FAILURES = 5
    LOGIN_LOCK_MINUTES = 15

    # DFD 3.0 NLP step (Gemini free tier; send demo complaints only: Google may use free-tier data).
    GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
    GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
    NLP_DEADLINE_SECONDS = 60          # hard limit per model call (client timeout was unreliable)
    NLP_MIN_CONFIDENCE = 0.7           # DFD 4.1; below the lowest score seen on correct answers (0.8)
    PENDING_ALERT_MINUTES = 5          # reviewer report "Pending after N minutes"
    COMPLAINTS_PER_HOUR = 5            # per citizen; a safety bound on the shared model quota (chosen, not tuned)
