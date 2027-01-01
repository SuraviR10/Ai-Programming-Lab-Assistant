"""
Authentication Routes
POST /api/auth/register — Registers a new student account with salted PBKDF2 password hash
POST /api/auth/login — Authenticates student or faculty, verifies password when set, and returns signed token
GET  /api/auth/me — Validates bearer token and returns current user profile
"""

import os
import hmac
import json
import time
import base64
import hashlib
import secrets
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException, Header
from pydantic import BaseModel
from sqlalchemy.orm import Session
from database import get_db, User

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT_DIR = os.path.dirname(_BACKEND_DIR)
load_dotenv(os.path.join(_ROOT_DIR, ".env"))
load_dotenv(os.path.join(_BACKEND_DIR, ".env"), override=False)

router = APIRouter(prefix="/api/auth", tags=["auth"])

_AUTH_SECRET = (os.getenv("AUTH_SECRET") or secrets.token_hex(32)).encode("utf-8")
_TOKEN_TTL_SECONDS = 60 * 60 * 24  # 24 hours


class LoginRequest(BaseModel):
    user_id: str
    role: str = "student"
    password: str | None = None


class RegisterRequest(BaseModel):
    user_id: str
    full_name: str
    password: str
    email: str | None = None
    section: str = "A"
    role: str = "student"


def _hash_password(password: str, salt: str | None = None) -> str:
    salt_val = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_val.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256${salt_val}${dk.hex()}"


def _verify_password(password: str, stored_hash: str | None) -> bool:
    if not stored_hash:
        return True
    try:
        algo, salt_val, hex_digest = stored_hash.split("$", 2)
        if algo != "pbkdf2_sha256":
            return False
        candidate = _hash_password(password, salt=salt_val)
        return hmac.compare_digest(candidate, stored_hash)
    except Exception:
        return False


def create_access_token(user_id: str, role: str) -> str:
    payload = {
        "sub": user_id,
        "role": role,
        "exp": int(time.time()) + _TOKEN_TTL_SECONDS,
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).rstrip(b"=")
    sig = hmac.new(_AUTH_SECRET, encoded, hashlib.sha256).digest()
    encoded_sig = base64.urlsafe_b64encode(sig).rstrip(b"=")
    return f"{encoded.decode('ascii')}.{encoded_sig.decode('ascii')}"


def verify_access_token(token: str) -> dict | None:
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        encoded_str, sig_str = parts
        expected_sig = hmac.new(_AUTH_SECRET, encoded_str.encode("ascii"), hashlib.sha256).digest()
        actual_sig = base64.urlsafe_b64decode(sig_str + "=" * (-len(sig_str) % 4))
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(encoded_str + "=" * (-len(encoded_str) % 4)).decode("utf-8"))
        if payload.get("exp", 0) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def _user_response(user: User, token: str | None = None) -> dict:
    data = {
        "success": True,
        "user_id": user.user_id,
        "full_name": user.full_name,
        "role": user.role,
        "email": user.email or f"{user.user_id.lower()}@college.edu",
        "current_xp": user.current_xp,
        "level": user.level,
        "rank": user.rank,
        "streak_days": user.streak_days,
        "section": user.section,
    }
    if token:
        data["access_token"] = token
        data["token_type"] = "bearer"
    return data


@router.post("/register", status_code=201)
def register(request: RegisterRequest, db: Session = Depends(get_db)):
    user_id = request.user_id.strip()
    full_name = request.full_name.strip()
    password = request.password or ""

    if not user_id or not full_name:
        raise HTTPException(status_code=400, detail="User ID and full name are required.")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long.")
    if len(user_id) > 64:
        raise HTTPException(status_code=400, detail="User ID must be 64 characters or fewer.")

    existing = db.query(User).filter(User.user_id == user_id).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"User ID '{user_id}' is already registered.")

    # Self-registration is restricted to student accounts to prevent privilege escalation
    if request.role != "student":
        raise HTTPException(status_code=403, detail="Self-registration is restricted to student accounts.")

    user = User(
        user_id=user_id,
        full_name=full_name,
        role="student",
        email=(request.email.strip() if request.email and request.email.strip() else f"{user_id.lower()}@college.edu"),
        section=(request.section.strip()[:16] if request.section and request.section.strip() else "A"),
        password_hash=_hash_password(password),
        current_xp=0,
        level=1,
        rank="Novice Coder",
        streak_days=1,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = create_access_token(user.user_id, user.role)
    return _user_response(user, token=token)


@router.post("/login")
def login(request: LoginRequest, db: Session = Depends(get_db)):
    user_id = request.user_id.strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID is required.")

    requested_role = request.role if request.role in ["student", "faculty"] else "student"

    # Query user from DB
    user = db.query(User).filter(User.user_id == user_id).first()

    if user:
        # Prevent cross-role login confusion/spoofing
        if user.role in ("student", "faculty") and request.role in ("student", "faculty") and user.role != requested_role:
            raise HTTPException(
                status_code=403,
                detail=f"Account '{user_id}' is registered as '{user.role}', not '{requested_role}'."
            )
        # Enforce password verification on accounts with a stored password hash
        if user.password_hash:
            if not request.password or not _verify_password(request.password, user.password_hash):
                raise HTTPException(status_code=401, detail="Invalid credentials.")
    else:
        # Auto-provision only when password isn't missing for explicit login; preserve smooth demo onboarding
        if requested_role == "faculty":
            raise HTTPException(status_code=401, detail="Unknown faculty ID. Contact administrator.")
        user = User(
            user_id=user_id,
            full_name="Student " + user_id,
            role="student",
            email=f"{user_id.lower()}@college.edu",
            password_hash=_hash_password(request.password) if request.password and len(request.password) >= 6 else None,
            current_xp=0,
            level=1,
            rank="Novice Coder",
            streak_days=1,
            section="A",
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    token = create_access_token(user.user_id, user.role)
    return _user_response(user, token=token)


@router.get("/me")
def get_me(authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token.")
    token = authorization.split(" ", 1)[1].strip()
    payload = verify_access_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired session token.")
    user = db.query(User).filter(User.user_id == payload.get("sub")).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    return _user_response(user)
