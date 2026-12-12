"""Environment-backed settings. Importing this module loads Backend/.env."""
import os
from pathlib import Path

from dotenv import load_dotenv

BACKEND_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(BACKEND_ROOT / ".env")

MIN_JWT_SECRET_CHARS = 32
# Published in this repository's history, so it must never sign a token again.
_LEAKED_JWT_SECRETS = {"codesense_super_secret_development_key"}


def jwt_secret() -> str:
    secret = os.getenv("JWT_SECRET_KEY", "")
    if len(secret) < MIN_JWT_SECRET_CHARS or secret in _LEAKED_JWT_SECRETS:
        raise RuntimeError(
            "JWT_SECRET_KEY must be set in Backend/.env to a random value of at least "
            f"{MIN_JWT_SECRET_CHARS} characters. start_backend.ps1 generates one, or run: "
            'python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    return secret


def _csv(name: str) -> list[str]:
    return [item.strip() for item in os.getenv(name, "").split(",") if item.strip()]


def cors_origins() -> list[str]:
    origins = _csv("FRONTEND_URL") or ["http://localhost:5173"]
    if "*" in origins:
        raise RuntimeError("FRONTEND_URL must list explicit origins; '*' is not allowed.")
    return origins


def is_publisher(user) -> bool:
    """Whether this user may act on GitHub with the server's own GITHUB_TOKEN.

    Anyone can register or start a guest session, so access to the server's
    GitHub identity is limited to accounts the operator lists explicitly.
    """
    if user.is_guest or not user.email:
        return False
    allowed = {email.casefold() for email in _csv("PR_ALLOWED_EMAILS")}
    return user.email.casefold() in allowed
