import hmac
import os
import time
from typing import Optional
import jwt
from jwt import PyJWTError as JWTError

_DEV_SECRET = "devsecret"  # nosec B105  # pragma: allowlist secret


def get_a2a_jwt_secret() -> str:
    """Return the service-token signing secret; in production, refuse an unset or default one.

    Resolved on every sign/verify rather than at import, so every entry point
    that issues or verifies service tokens is gated, not only the FastAPI
    lifespan (#233; same pattern as JWT_SECRET_KEY in #279).
    """
    key = os.getenv("A2A_JWT_SECRET")
    if os.getenv("ENVIRONMENT", "development") == "production" and (not key or key == _DEV_SECRET):
        raise RuntimeError("A2A_JWT_SECRET must be set to a non-default value in production.")
    return key or _DEV_SECRET


def _clients() -> dict[str, str]:
    """Configured service clients from A2A_CLIENTS: comma-separated `client_id:client_secret`.

    A secret may contain `:`. If an id is listed twice, the last entry wins.
    """
    pairs = (p.split(":", 1) for p in os.getenv("A2A_CLIENTS", "").split(",") if ":" in p)
    return {cid.strip(): secret.strip() for cid, secret in pairs if cid.strip() and secret.strip()}


def _validate_client(client_id: str, client_secret: str) -> bool:
    expected = _clients().get(client_id)
    return bool(expected) and hmac.compare_digest(expected.encode(), client_secret.encode())


def issue_token(client_id: str, client_secret: str) -> str | None:
    secret = get_a2a_jwt_secret()
    if not _validate_client(client_id, client_secret):
        return None
    now = int(time.time())
    payload = {"sub": client_id, "iat": now, "exp": now + 3600}
    return jwt.encode(payload, secret, algorithm="HS256")


def verify_service_token(token: str) -> Optional[str]:
    """Verify a service token issued by issue_token. Returns sub (client_id) or None."""
    secret = get_a2a_jwt_secret()
    if not token:
        return None
    try:
        payload = jwt.decode(token, secret, algorithms=["HS256"], options={"require_exp": True})
    except (JWTError, TypeError, ValueError):  # jose raises TypeError on a null exp, nbf or iat
        return None
    sub = payload.get("sub")
    return sub if isinstance(sub, str) and sub.strip() else None
