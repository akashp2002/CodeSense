import re
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from codesense.config import jwt_secret
from codesense.database import User, get_db_session

SECRET_KEY = jwt_secret()
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 1 day
GUEST_TOKEN_EXPIRE_MINUTES = 60  # 1 hour
MIN_PASSWORD_CHARS = 8
MAX_PASSWORD_BYTES = 72  # bcrypt ignores everything past this

_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}")

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login", auto_error=False)


def normalize_email(email: str) -> str:
    return email.strip().lower()


def validate_registration(email: str, password: str) -> None:
    if len(email) > 254 or not _EMAIL.fullmatch(email):
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    if len(password) < MIN_PASSWORD_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"Passwords must contain at least {MIN_PASSWORD_CHARS} characters.",
        )
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise HTTPException(
            status_code=422, detail=f"Passwords cannot exceed {MAX_PASSWORD_BYTES} bytes."
        )


def get_password_hash(password: str) -> str:
    password_bytes = password.encode("utf-8")[:MAX_PASSWORD_BYTES]
    return bcrypt.hashpw(password_bytes, bcrypt.gensalt()).decode("utf-8")


# Checked when an account does not exist, so response time does not reveal that.
_UNKNOWN_USER_HASH = get_password_hash("unknown-user-placeholder")


def verify_password(plain_password: str, hashed_password: str | None) -> bool:
    password_bytes = plain_password.encode("utf-8")[:MAX_PASSWORD_BYTES]
    try:
        matches = bcrypt.checkpw(
            password_bytes, (hashed_password or _UNKNOWN_USER_HASH).encode("utf-8")
        )
    except ValueError:
        return False
    return matches and hashed_password is not None


def create_access_token(user: User) -> str:
    minutes = GUEST_TOKEN_EXPIRE_MINUTES if user.is_guest else ACCESS_TOKEN_EXPIRE_MINUTES
    return jwt.encode(
        {
            "sub": str(user.id),
            "role": "guest" if user.is_guest else "authenticated",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=minutes),
        },
        SECRET_KEY,
        algorithm=ALGORITHM,
    )


def user_from_token(token: str | None, db: Session) -> User | None:
    """Resolve a bearer token to an existing user, or None if it is not valid."""
    if not isinstance(token, str) or not token:
        return None
    try:
        payload = jwt.decode(
            token, SECRET_KEY, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]}
        )
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, ValueError):
        return None
    return db.query(User).filter(User.id == user_id).first()


def get_current_user(
    token: str | None = Depends(oauth2_scheme), db: Session = Depends(get_db_session)
) -> User:
    user = user_from_token(token, db)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user
