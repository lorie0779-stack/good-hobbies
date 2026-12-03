"""Server-side sessions for the static GitHub Pages frontend.

GitHub Pages (lorie0779-stack.github.io) and the Fly API (good-hobbies-api.fly.dev)
are different sites. Browsers block or partition third-party cookies, so a session
cookie set by Fly would not reliably come back on fetch() from Pages. Login
therefore returns a short-lived HMAC-signed token. The browser keeps it in
sessionStorage and sends it as Authorization: Bearer. Nothing secret is shipped
in the HTML.

Passwords and the signing key come only from environment variables.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

MSG_UNAUTHORIZED = "未登入或登入已失效"
MSG_BAD_PASSWORD = "密碼錯誤"
MSG_RATE_LIMIT = "嘗試次數過多，請稍後再試"
MSG_MISCONFIGURED = "伺服器尚未完成登入設定"
MSG_ADMIN_REQUIRED = "需要管理員權限"

MIN_ADMIN_PASSWORD_LEN = 8
MIN_PLAYER_PASSWORD_LEN = 4
MAX_PASSWORD_LEN = 128
MIN_SECRET_LEN = 32
MIN_PBKDF2_ITERS = 100_000
MAX_PBKDF2_ITERS = 1_000_000
# 200k keeps login under a few hundred ms on Fly's shared-cpu-1x (one worker).
# Brute force is bounded by the per-IP lockout, not by stretching alone.
DEFAULT_PBKDF2_ITERS = 200_000
PBKDF2_DKLEN = 32

ROLES = ("admin", "player")


class AuthConfigError(Exception):
    """Credential or signing-key configuration cannot be used. Message is safe to log."""


class TokenError(Exception):
    """Presented token is missing, forged, expired, or the wrong version."""


def _env(name: str) -> Optional[str]:
    raw = os.getenv(name)
    if raw is None:
        return None
    raw = raw.strip()
    return raw or None


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(value: str) -> bytes:
    if not value or len(value) > 8192:
        raise AuthConfigError("invalid encoding")
    pad = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + pad)
    except Exception as exc:
        raise AuthConfigError("invalid encoding") from exc


def hash_password(password: str, iterations: int = DEFAULT_PBKDF2_ITERS) -> str:
    """Return a pbkdf2_sha256 verifier. Callers must not put the password on argv."""
    if not isinstance(password, str) or not password:
        raise ValueError("password is required")
    if iterations < MIN_PBKDF2_ITERS or iterations > MAX_PBKDF2_ITERS:
        raise ValueError("iterations out of range")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, dklen=PBKDF2_DKLEN)
    return f"pbkdf2_sha256${iterations}${_b64e(salt)}${_b64e(dk)}"


def _parse_hash(stored: str) -> tuple[int, bytes, bytes]:
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        raise AuthConfigError("invalid password hash")
    try:
        iterations = int(parts[1])
    except ValueError as exc:
        raise AuthConfigError("invalid password hash") from exc
    if iterations < MIN_PBKDF2_ITERS or iterations > MAX_PBKDF2_ITERS:
        raise AuthConfigError("invalid password hash")
    salt = _b64d(parts[2])
    expected = _b64d(parts[3])
    if len(salt) < 16 or len(expected) != PBKDF2_DKLEN:
        raise AuthConfigError("invalid password hash")
    return iterations, salt, expected


def verify_password_hash(password: str, stored: str) -> bool:
    iterations, salt, expected = _parse_hash(stored)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations, dklen=len(expected)
    )
    return hmac.compare_digest(dk, expected)


def _require_secret() -> str:
    secret = _env("AUTH_SECRET")
    if not secret or len(secret) < MIN_SECRET_LEN:
        raise AuthConfigError("AUTH_SECRET missing or shorter than 32 characters")
    return secret


def require_secret() -> str:
    return _require_secret()


def token_ttl() -> int:
    try:
        ttl = int(os.getenv("AUTH_TOKEN_TTL_SECONDS", "43200"))
    except ValueError:
        ttl = 43200
    return max(60, min(ttl, 7 * 24 * 3600))


def token_version() -> str:
    return _env("AUTH_TOKEN_VERSION") or "1"


def _usable_plain(role: str, value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    minimum = MIN_ADMIN_PASSWORD_LEN if role == "admin" else MIN_PLAYER_PASSWORD_LEN
    if len(value) < minimum or len(value) > MAX_PASSWORD_LEN:
        return None
    return value


def _role_env(role: str) -> tuple[str, str]:
    if role == "admin":
        return "ADMIN_PASSWORD_HASH", "ADMIN_PASSWORD"
    if role == "player":
        return "PLAYER_PASSWORD_HASH", "PLAYER_PASSWORD"
    raise ValueError("unknown role")


def _role_configured(role: str) -> bool:
    hash_name, plain_name = _role_env(role)
    stored_hash = _env(hash_name)
    if stored_hash:
        _parse_hash(stored_hash)
        return True
    return _usable_plain(role, _env(plain_name)) is not None


def configuration_problems() -> list[str]:
    """Safe-to-log setup issues. Never includes secret values."""
    problems: list[str] = []
    secret = _env("AUTH_SECRET")
    if not secret or len(secret) < MIN_SECRET_LEN:
        problems.append("AUTH_SECRET missing or shorter than 32 characters")
    for role, hash_name, plain_name, minimum in (
        ("admin", "ADMIN_PASSWORD_HASH", "ADMIN_PASSWORD", MIN_ADMIN_PASSWORD_LEN),
        ("player", "PLAYER_PASSWORD_HASH", "PLAYER_PASSWORD", MIN_PLAYER_PASSWORD_LEN),
    ):
        stored_hash = _env(hash_name)
        plain = _env(plain_name)
        if stored_hash:
            try:
                _parse_hash(stored_hash)
            except AuthConfigError:
                problems.append(f"{hash_name} is invalid")
            if plain:
                problems.append(f"{plain_name} is ignored because {hash_name} is set")
            continue
        if plain is not None and len(plain) < minimum:
            problems.append(f"{plain_name} is shorter than {minimum} characters and will be ignored")
    if not any(item.startswith("ADMIN_") and "ignored" not in item for item in problems):
        try:
            if not _role_configured("admin"):
                problems.append("admin password is not set")
        except AuthConfigError:
            pass
    return problems


def credentials_available() -> bool:
    try:
        _require_secret()
    except AuthConfigError:
        return False
    try:
        admin_ok = _role_configured("admin")
        player_ok = _role_configured("player")
    except AuthConfigError:
        return False
    return admin_ok or player_ok


def _check_role(role: str, password: str) -> bool:
    hash_name, plain_name = _role_env(role)
    stored_hash = _env(hash_name)
    if stored_hash:
        return verify_password_hash(password, stored_hash)
    plain = _usable_plain(role, _env(plain_name))
    if plain is None:
        return False
    return hmac.compare_digest(password.encode("utf-8"), plain.encode("utf-8"))


def authenticate(password: str) -> Optional[str]:
    """Return 'admin' or 'player', or None if the password does not match.

    Raises AuthConfigError when a configured hash is unusable. Admin wins when
    the same password is configured for both roles; use two different secrets.
    """
    if not isinstance(password, str) or not password or len(password) > MAX_PASSWORD_LEN:
        return None
    admin_ok = _check_role("admin", password)
    player_ok = _check_role("player", password)
    if admin_ok:
        return "admin"
    if player_ok:
        return "player"
    return None


def _sign(payload: dict, secret: str) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    header_b = _b64e(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    payload_b = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing_input = f"{header_b}.{payload_b}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b}.{payload_b}.{_b64e(sig)}"


def issue_token(role: str, *, ttl_seconds: Optional[int] = None, now: Optional[int] = None) -> tuple[str, int]:
    if role not in ROLES:
        raise ValueError("role")
    secret = _require_secret()
    ttl = token_ttl() if ttl_seconds is None else int(ttl_seconds)
    issued = int(time.time()) if now is None else int(now)
    exp = issued + ttl
    payload = {
        "sub": role,
        "role": role,
        "iat": issued,
        "exp": exp,
        "ver": token_version(),
        "jti": secrets.token_hex(16),
    }
    return _sign(payload, secret), exp


def decode_token(token: str, *, now: Optional[int] = None) -> dict:
    if not isinstance(token, str) or not token or len(token) > 4096 or token.count(".") != 2:
        raise TokenError("format")
    header_b, payload_b, sig_b = token.split(".")
    try:
        header = json.loads(_b64d(header_b))
    except AuthConfigError as exc:
        raise TokenError("header") from exc
    if not isinstance(header, dict) or header.get("alg") != "HS256" or header.get("typ") != "JWT":
        raise TokenError("alg")
    secret = _require_secret()
    try:
        expected = hmac.new(
            secret.encode("utf-8"),
            f"{header_b}.{payload_b}".encode("ascii"),
            hashlib.sha256,
        ).digest()
        got = _b64d(sig_b)
    except AuthConfigError as exc:
        raise TokenError("sig") from exc
    if not hmac.compare_digest(expected, got):
        raise TokenError("sig")
    try:
        payload = json.loads(_b64d(payload_b))
    except AuthConfigError as exc:
        raise TokenError("payload") from exc
    if not isinstance(payload, dict):
        raise TokenError("payload")
    role = payload.get("role")
    if role not in ROLES or payload.get("sub") != role:
        raise TokenError("role")
    if str(payload.get("ver")) != token_version():
        raise TokenError("ver")
    current = int(time.time()) if now is None else int(now)
    try:
        exp = int(payload["exp"])
        iat = int(payload["iat"])
    except (KeyError, TypeError, ValueError) as exc:
        raise TokenError("time") from exc
    if iat > current + 60:
        raise TokenError("iat")
    if current >= exp:
        raise TokenError("exp")
    return payload


def extract_bearer(authorization: Optional[str]) -> str:
    if not authorization:
        return ""
    value = authorization.strip()
    if len(value) > 5000:
        return ""
    prefix = "bearer "
    if value.lower().startswith(prefix):
        return value[len(prefix) :].strip()
    return ""


def client_ip(request) -> str:
    """Prefer Fly's client IP header. Ignore anything that is not an IP."""
    raw = (request.headers.get("fly-client-ip") or "").strip()
    if raw and _is_ip(raw):
        return raw
    host = request.client.host if request.client else ""
    if host and _is_ip(host):
        return host
    return "unknown"


def _is_ip(value: str) -> bool:
    if len(value) > 64:
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


class LoginRateLimiter:
    """In-memory per-IP failure window. One uvicorn worker (see Dockerfile) is assumed."""

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self.clock = time.monotonic

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()

    def _limits(self) -> tuple[int, float]:
        try:
            max_failures = int(os.getenv("AUTH_LOGIN_MAX_FAILURES", "8"))
        except ValueError:
            max_failures = 8
        try:
            window = float(os.getenv("AUTH_LOGIN_WINDOW_SECONDS", "600"))
        except ValueError:
            window = 600.0
        return max(1, min(max_failures, 100)), max(1.0, min(window, 86400.0))

    def retry_after(self, key: str) -> Optional[int]:
        max_failures, window = self._limits()
        now = self.clock()
        with self._lock:
            stamps = [stamp for stamp in self._failures.get(key, []) if now - stamp < window]
            if stamps:
                self._failures[key] = stamps
            elif key in self._failures:
                self._failures.pop(key, None)
            if len(stamps) < max_failures:
                return None
            wait = window - (now - min(stamps))
            return max(1, int(wait) + 1)

    def record_failure(self, key: str) -> None:
        _max_failures, window = self._limits()
        now = self.clock()
        with self._lock:
            if len(self._failures) >= 10000 and key not in self._failures:
                self._failures.pop(next(iter(self._failures)))
            stamps = [stamp for stamp in self._failures.get(key, []) if now - stamp < window]
            stamps.append(now)
            self._failures[key] = stamps

    def record_success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


limiter = LoginRateLimiter()


def _cli() -> None:
    import getpass
    import sys

    cmd = sys.argv[1] if len(sys.argv) == 2 else ""
    if cmd == "secret":
        print(secrets.token_urlsafe(48))
        return
    if cmd == "hash":
        first = getpass.getpass("Password: ")
        second = getpass.getpass("Repeat: ")
        if not hmac.compare_digest(first.encode("utf-8"), second.encode("utf-8")):
            sys.exit("passwords do not match")
        if len(first) < MIN_ADMIN_PASSWORD_LEN:
            sys.exit(f"password must be at least {MIN_ADMIN_PASSWORD_LEN} characters")
        if len(first) > MAX_PASSWORD_LEN:
            sys.exit(f"password must be at most {MAX_PASSWORD_LEN} characters")
        print(hash_password(first))
        return
    sys.exit("usage: python -m backend.auth secret|hash")


if __name__ == "__main__":
    _cli()
