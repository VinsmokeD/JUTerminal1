from datetime import datetime, timedelta, timezone
from typing import Any
import hashlib
import re
import uuid

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from src.config import settings
from src.db.database import get_db, User, Session, CommandLog, Note, SiemEvent
from src.activity.service import record_activity
from src.cache.redis import cache_get, cache_set

router = APIRouter()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")
PASSWORD_HASH_PREFIX = "bcrypt_sha256$"
LEGACY_PASSWORD_HASH_PREFIXES = ("bcrypt-sha256$",)
PASSWORD_MAX_LENGTH = 128
# Usernames are shown to instructors in dashboards and exported to grade CSVs, so
# keep them to a plain, printable charset (no spaces, markup, or spreadsheet formulas).
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{2,63}$")


def validate_username(value: str) -> str:
    """Return the trimmed username or raise ValueError if it breaks the policy."""
    value = value.strip()
    if not USERNAME_PATTERN.fullmatch(value):
        raise ValueError(
            "Username must be 3-64 characters: letters, digits, and _ . @ - "
            "(starting with a letter or digit)"
        )
    return value


class UserCreate(BaseModel):
    username: str
    password: str

    @field_validator("username")
    @classmethod
    def _enforce_username_policy(cls, value: str) -> str:
        return validate_username(value)

    @field_validator("password")
    @classmethod
    def _enforce_password_policy(cls, value: str) -> str:
        """Reject weak passwords at registration (NIST-style composition policy)."""
        if len(value) < settings.PASSWORD_MIN_LENGTH:
            raise ValueError(
                f"Password must be at least {settings.PASSWORD_MIN_LENGTH} characters long"
            )
        if len(value) > PASSWORD_MAX_LENGTH:
            raise ValueError(f"Password must be at most {PASSWORD_MAX_LENGTH} characters long")
        if not re.search(r"[a-z]", value):
            raise ValueError("Password must contain a lowercase letter")
        if not re.search(r"[A-Z]", value):
            raise ValueError("Password must contain an uppercase letter")
        if not re.search(r"\d", value):
            raise ValueError("Password must contain a digit")
        return value


class Token(BaseModel):
    access_token: str
    token_type: str
    username: str


def hash_password(password: str) -> str:
    digest = hashlib.sha256(password.encode("utf-8")).hexdigest().encode("ascii")
    hashed = bcrypt.hashpw(digest, bcrypt.gensalt(rounds=12)).decode("ascii")
    return f"{PASSWORD_HASH_PREFIX}{hashed}"


def verify_password(plain: str, hashed: str) -> bool:
    stored_hash = hashed
    if hashed.startswith(PASSWORD_HASH_PREFIX):
        stored_hash = hashed.removeprefix(PASSWORD_HASH_PREFIX)
        password = hashlib.sha256(plain.encode("utf-8")).hexdigest().encode("ascii")
    elif any(hashed.startswith(prefix) for prefix in LEGACY_PASSWORD_HASH_PREFIXES):
        for prefix in LEGACY_PASSWORD_HASH_PREFIXES:
            if hashed.startswith(prefix):
                stored_hash = hashed.removeprefix(prefix)
                break
        password = hashlib.sha256(plain.encode("utf-8")).hexdigest().encode("ascii")
    else:
        password = plain.encode("utf-8")

    try:
        return bcrypt.checkpw(password, stored_hash.encode("ascii"))
    except ValueError:
        return False


# Hash checked when the username does not exist, so a failed login takes the same
# time either way and response timing does not reveal which usernames are real.
_DUMMY_PASSWORD_HASH = hash_password("parallax-timing-equaliser")


def create_token(user_id: str, username: str) -> str:
    now = datetime.now(timezone.utc)
    expire = now + timedelta(hours=settings.JWT_EXPIRY_HOURS)
    return jwt.encode(
        {
            "sub": user_id,
            "username": username,
            "iat": now,
            "jti": uuid.uuid4().hex,  # unique token id -> enables server-side revocation
            "exp": expire,
        },
        settings.JWT_SECRET,
        algorithm=settings.JWT_ALGORITHM,
    )


def _revocation_key(jti: str) -> str:
    return f"auth:revoked:{jti}"


async def is_token_revoked(jti: str | None) -> bool:
    """Check the Redis JWT blocklist. Fails OPEN: a cache outage must never lock
    out otherwise-valid users (the token's own 8h expiry remains the backstop)."""
    if not jti:
        return False
    try:
        return bool(await cache_get(_revocation_key(jti)))
    except Exception:
        return False


async def revoke_token(jti: str | None, exp: int | None) -> bool:
    """Add a token's jti to the blocklist until its natural expiry (TTL-bounded so
    revoked entries self-clean and Redis can't grow unbounded)."""
    if not jti or not exp:
        return False
    ttl = int(exp - datetime.now(timezone.utc).timestamp())
    if ttl <= 0:
        return False  # already expired; nothing to revoke
    await cache_set(_revocation_key(jti), "1", ttl=ttl)
    return True


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
        user_id: str = payload.get("sub")
    except JWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    if await is_token_revoked(payload.get("jti")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token has been revoked"
        )
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return user


async def enforce_rate_limit(key: str, limit: int, window: int):
    """Enforce a rate limit using Redis. key should uniquely identify the user/ip/session."""
    try:
        from src.cache.redis import _get as get_redis

        redis = get_redis()
        current = await redis.get(key)
        if current is not None and int(current) >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please try again later.",
            )
        async with redis.pipeline(transaction=True) as pipe:
            await pipe.incr(key)
            await pipe.expire(key, window)
            await pipe.execute()
    except HTTPException:
        raise
    except Exception:
        # Limiter backend (Redis) is unavailable.
        if settings.RATE_LIMIT_FAIL_CLOSED:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Rate limiter unavailable; request rejected (fail-closed).",
            )
        # Default: fail-open so a transient cache blip can't lock users out.
        return


@router.post("/register", response_model=Token)
async def register(body: UserCreate, request: Request, db: AsyncSession = Depends(get_db)):
    ip = request.client.host if request.client else "unknown"
    await enforce_rate_limit(f"rate_limit:register:{ip}", limit=20, window=3600)

    result = await db.execute(select(User).where(User.username == body.username))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Username already taken")
    user = User(username=body.username, password_hash=hash_password(body.password))
    db.add(user)
    await db.flush()
    await record_activity(db, user.id, "register", None, {"username": user.username})
    await db.commit()
    await db.refresh(user)
    return Token(
        access_token=create_token(user.id, user.username),
        token_type="bearer",
        username=user.username,
    )


@router.post("/login", response_model=Token)
async def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
):
    ip = request.client.host if request.client else "unknown"
    # Keyed by IP *and* username: behind nginx every student shares the proxy's IP,
    # so an IP-only bucket let ~30 logins lock out a whole classroom for 5 minutes.
    # Per-account buckets still cap password guessing against any one account.
    login_key = form.username.strip().lower()[:64]
    await enforce_rate_limit(f"rate_limit:login:{ip}:{login_key}", limit=30, window=300)

    result = await db.execute(select(User).where(User.username == form.username))
    user = result.scalar_one_or_none()
    if not user:
        verify_password(form.password, _DUMMY_PASSWORD_HASH)
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not verify_password(form.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    await record_activity(db, user.id, "login", None, {"username": user.username})
    await db.commit()

    return Token(
        access_token=create_token(user.id, user.username),
        token_type="bearer",
        username=user.username,
    )


@router.post("/logout")
async def logout(
    token: str = Depends(oauth2_scheme),
    user: User = Depends(get_current_user),
):
    """Revoke the caller's current token via the server-side JWT blocklist.

    Stateless JWTs can't be 'deleted', so logout records the token's jti in a
    TTL-bounded Redis blocklist; get_current_user rejects it on the next request.
    """
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    revoked = await revoke_token(payload.get("jti"), payload.get("exp"))
    return {"detail": "Logged out", "revoked": revoked}


async def require_instructor(user: User = Depends(get_current_user)) -> User:
    if user.role != "instructor":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Instructor access required"
        )
    return user


class ProfileUpdate(BaseModel):
    skill_level: str | None = None
    onboarding_completed: bool | None = None


@router.get("/me")
async def me(user: User = Depends(get_current_user)):
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "skill_level": user.skill_level,
        "onboarding_completed": user.onboarding_completed,
    }


@router.put("/profile")
async def update_profile(
    body: ProfileUpdate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    changes: dict[str, Any] = {}
    if body.skill_level and body.skill_level in ("beginner", "intermediate", "experienced"):
        user.skill_level = body.skill_level
        changes["skill_level"] = body.skill_level
    if body.onboarding_completed is not None:
        user.onboarding_completed = body.onboarding_completed
        changes["onboarding_completed"] = body.onboarding_completed
    db.add(user)
    await record_activity(db, user.id, "profile_update", None, changes)
    await db.commit()
    await db.refresh(user)
    return {
        "id": user.id,
        "skill_level": user.skill_level,
        "onboarding_completed": user.onboarding_completed,
    }


@router.get("/stats")
async def get_user_stats(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    # 1. Basic counts
    sess_res = await db.execute(select(func.count(Session.id)).where(Session.user_id == user.id))
    total_missions = sess_res.scalar() or 0

    comp_res = await db.execute(
        select(func.count(Session.id)).where(
            Session.user_id == user.id, Session.completed_at != None
        )
    )
    completed_missions = comp_res.scalar() or 0

    # 2. Score analytics
    score_res = await db.execute(
        select(func.avg(Session.score)).where(
            Session.user_id == user.id, Session.completed_at != None
        )
    )
    avg_score = round(float(score_res.scalar() or 0.0), 1)

    # 3. Activity volume
    cmd_res = await db.execute(
        select(func.count(CommandLog.id)).join(Session).where(Session.user_id == user.id)
    )
    total_commands = cmd_res.scalar() or 0

    note_res = await db.execute(
        select(func.count(Note.id)).join(Session).where(Session.user_id == user.id)
    )
    total_notes = note_res.scalar() or 0

    # 4. Role distribution
    red_res = await db.execute(
        select(func.count(Session.id)).where(Session.user_id == user.id, Session.role == "red")
    )
    red_count = red_res.scalar() or 0

    blue_res = await db.execute(
        select(func.count(Session.id)).where(Session.user_id == user.id, Session.role == "blue")
    )
    blue_count = blue_res.scalar() or 0

    # 5. Recent History
    history_res = await db.execute(
        select(Session)
        .where(Session.user_id == user.id)
        .order_by(Session.started_at.desc())
        .limit(10)
    )
    history = [
        {
            "id": s.id,
            "scenario_id": s.scenario_id,
            "role": s.role,
            "score": s.score,
            "started_at": s.started_at.isoformat(),
            "completed_at": s.completed_at.isoformat() if s.completed_at else None,
        }
        for s in history_res.scalars()
    ]

    return {
        "username": user.username,
        "skill_level": user.skill_level,
        "joined_at": user.created_at.isoformat(),
        "summary": {
            "total_missions": total_missions,
            "completed_missions": completed_missions,
            "avg_score": avg_score,
            "total_commands": total_commands,
            "total_notes": total_notes,
            "red_count": red_count,
            "blue_count": blue_count,
        },
        "history": history,
    }
