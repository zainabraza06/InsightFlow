"""
Auth — dual mode: Firestore (FIRESTORE_ENABLED=true) or JSON flat file.
Firestore collection: `users`  — each doc keyed by email.
"""
import json
import hashlib
import hmac
import secrets
import time
import os
import re
from pathlib import Path
import jwt
from fastapi import HTTPException, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

SECRET      = os.getenv("JWT_SECRET", "")
if len(SECRET) < 32:
    if os.getenv("K_SERVICE"):  # set by Cloud Run
        raise RuntimeError("JWT_SECRET must be set to a random value of at least 32 characters")
    SECRET = secrets.token_urlsafe(48)
    print("[AUTH] JWT_SECRET not set: using a temporary one, logins reset on restart")
MIN_PASSWORD = 10
USERS_FILE  = Path(__file__).parent / "users.json"
_FIRESTORE  = os.environ.get("FIRESTORE_ENABLED", "false").lower() == "true"
_GCP_PROJECT = os.environ.get("GCP_PROJECT", "insightflow-496519")
bearer = HTTPBearer(auto_error=False)

def _make_token(email: str) -> str:
    return jwt.encode({"sub": email, "exp": int(time.time()) + 604800}, SECRET, algorithm="HS256")

def _decode_token(token: str) -> str:
    return jwt.decode(token, SECRET, algorithms=["HS256"])["sub"]


# ── Firestore client (lazy) ────────────────────────────────────────────────────
_fs = None

def _firestore():
    global _fs
    if _fs is None:
        from google.cloud import firestore
        _fs = firestore.Client(project=_GCP_PROJECT)
    return _fs


# ── User record helpers ────────────────────────────────────────────────────────

def _get_user(email: str) -> dict | None:
    if _FIRESTORE:
        doc = _firestore().collection("users").document(email).get()
        return doc.to_dict() if doc.exists else None
    else:
        return _load_users().get(email)

def _put_user(email: str, record: dict):
    if _FIRESTORE:
        _firestore().collection("users").document(email).set(record)
    else:
        users = _load_users()
        users[email] = record
        _save_users(users)

def _load_users() -> dict:
    if USERS_FILE.exists():
        return json.loads(USERS_FILE.read_text(encoding="utf-8"))
    return {}

def _save_users(users: dict):
    USERS_FILE.write_text(json.dumps(users, indent=2), encoding="utf-8")

def _hash(password: str, salt: str) -> str:
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


# ── Public API ─────────────────────────────────────────────────────────────────

_failures: dict = {}  # email -> recent failed login times (per instance)

def register_user(name: str, email: str, password: str) -> dict:
    name, key = str(name).strip(), str(email).strip().lower()
    if not name or len(name) > 100 or len(key) > 254 or not re.fullmatch(r"[^@\s/]+@[^@\s/]+\.[^@\s/]+", key):
        raise HTTPException(status_code=422, detail="A name and a valid email are required")
    _check_password(password)
    if _get_user(key):
        raise HTTPException(status_code=400, detail="Email already registered")
    salt = secrets.token_hex(16)
    _put_user(key, {"name": name, "email": key, "salt": salt,
                    "password": _hash(password, salt), "is_admin": False})
    return {"token": _make_token(key), "user": {"name": name, "email": key, "is_admin": False}}


def _check_password(password):
    if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= 128:
        raise HTTPException(status_code=422, detail=f"Password must be {MIN_PASSWORD} to 128 characters")


def login_user(email: str, password: str) -> dict:
    key = str(email).strip().lower()
    now = time.time()
    recent = [t for t in _failures.get(key, []) if now - t < 900]
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="Too many failed logins. Try again in 15 minutes")
    u = _get_user(key) if key and "/" not in key else None
    ok = (isinstance(password, str) and len(password) <= 128 and u is not None
          and hmac.compare_digest(_hash(password, u["salt"]), u["password"]))
    if not ok:
        _failures[key] = recent + [now]
        raise HTTPException(status_code=401, detail="Invalid email or password")
    _failures.pop(key, None)
    return {"token": _make_token(key), "user": {"name": u["name"], "email": key, "is_admin": u.get("is_admin", False)}}


def get_current_user(creds: HTTPAuthorizationCredentials = Security(bearer)) -> str:
    if not creds:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        email = _decode_token(creds.credentials)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if not _get_user(email):
        raise HTTPException(status_code=401, detail="Account no longer exists")
    return email


def get_user_info(email: str) -> dict:
    u = _get_user(email) or {}
    return {"name": u.get("name", ""), "email": email, "is_admin": u.get("is_admin", False)}


def is_admin_user(email: str) -> bool:
    u = _get_user(email) or {}
    return u.get("is_admin", False)


def update_user(email: str, name: str | None = None, password: str | None = None) -> dict:
    u = _get_user(email)
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    if name:
        u["name"] = str(name).strip()[:100]
    if password:
        _check_password(password)
        salt = secrets.token_hex(16)
        u["salt"] = salt
        u["password"] = _hash(password, salt)
    _put_user(email, u)
    return {"name": u["name"], "email": email}


def toggle_user_admin_role(email: str) -> dict:
    key = email.strip().lower()
    u = _get_user(key)
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    u["is_admin"] = not u.get("is_admin", False)
    _put_user(key, u)
    return {"email": key, "is_admin": u["is_admin"]}


def get_all_users_list() -> list:
    if _FIRESTORE:
        docs = _firestore().collection("users").stream()
        return [{"name": d.to_dict().get("name", ""), "email": d.id,
                 "is_admin": d.to_dict().get("is_admin", False)} for d in docs]
    else:
        users = _load_users()
        return [{"name": u.get("name", ""), "email": email, "is_admin": u.get("is_admin", False)}
                for email, u in users.items()]


def seed_admin():
    """Create the first admin from ADMIN_EMAIL / ADMIN_PASSWORD; there is no default password."""
    admin_email = os.getenv("ADMIN_EMAIL", "admin@insightflow.ai").strip().lower()
    password = os.getenv("ADMIN_PASSWORD", "")
    if len(password) < 16 or _get_user(admin_email):
        return
    salt = secrets.token_hex(16)
    _put_user(admin_email, {
        "name": "InsightFlow Admin",
        "email": admin_email,
        "salt": salt,
        "password": _hash(password, salt),
        "is_admin": True,
    })
    print("[AUTH] Admin seeded")
