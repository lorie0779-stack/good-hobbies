"""登入、角色邊界、CORS，以及前端不得再內嵌密鑰。"""

import logging
import re
import time
from pathlib import Path

import pytest

from backend import auth as auth_mod
from backend.main import _cors_origins

ROOT = Path(__file__).resolve().parents[2]
ADMIN_PASSWORD = "test-admin-password"
PLAYER_PASSWORD = "test-player-password"


def _login(client, password):
    response = client.post("/api/auth/login", json={"password": password})
    assert response.status_code == 200, response.text
    return response


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_health_is_public(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/status"),
        ("GET", "/api/tasks"),
        ("GET", "/api/transactions/kyle"),
        ("POST", "/api/transactions"),
        ("PUT", "/api/admin/tasks"),
        ("POST", "/api/admin/tasks/restore-defaults"),
        ("GET", "/api/auth/me"),
        ("POST", "/api/auth/logout"),
    ],
)
def test_data_and_admin_routes_require_a_session(client, method, path):
    response = client.request(
        method,
        path,
        json={"user_name": "kyle", "delta": 1, "reason": "earn:t:x", "kyle": [], "ryder": [], "common": []},
    )
    assert response.status_code == 401
    assert response.json()["detail"] == auth_mod.MSG_UNAUTHORIZED
    assert response.headers.get("www-authenticate") == "Bearer"


def test_legacy_static_bearer_is_rejected(client):
    response = client.get("/api/status", headers=_bearer("local-dev-token"))
    assert response.status_code == 401


def test_token_in_query_string_is_not_accepted(client):
    token = _login(client, ADMIN_PASSWORD).json()["token"]
    response = client.get("/api/status", params={"access_token": token})
    assert response.status_code == 401


def test_admin_login_issues_bearer_token_not_a_cookie(client):
    response = _login(client, ADMIN_PASSWORD)
    body = response.json()
    assert body["role"] == "admin"
    assert body["token_type"] == "bearer"
    assert body["expires_in"] > 0
    assert body["expires_at"] > int(time.time())
    assert "password" not in body
    assert "set-cookie" not in {key.lower() for key in response.headers}
    assert response.headers["cache-control"] == "no-store"
    me = client.get("/api/auth/me", headers=_bearer(body["token"]))
    assert me.status_code == 200
    assert me.json()["role"] == "admin"


def test_two_logins_get_different_tokens(client):
    first = _login(client, ADMIN_PASSWORD).json()["token"]
    second = _login(client, ADMIN_PASSWORD).json()["token"]
    assert first != second


def test_wrong_empty_and_long_passwords_look_the_same(client):
    wrong = client.post("/api/auth/login", json={"password": "not-the-password"})
    empty = client.post("/api/auth/login", json={"password": ""})
    huge = client.post("/api/auth/login", json={"password": "x" * 129})
    assert wrong.status_code == empty.status_code == huge.status_code == 401
    assert wrong.json()["detail"] == empty.json()["detail"] == huge.json()["detail"] == auth_mod.MSG_BAD_PASSWORD
    assert "not-the-password" not in wrong.text


def test_login_logs_do_not_contain_the_password_or_token(client, caplog):
    caplog.set_level(logging.INFO, logger="good-hobbies")
    secret = "attempted-password"
    client.post("/api/auth/login", json={"password": secret})
    ok = _login(client, ADMIN_PASSWORD)
    assert secret not in caplog.text
    assert ok.json()["token"] not in caplog.text
    assert ADMIN_PASSWORD not in caplog.text


def test_player_can_use_the_coin_page_but_not_admin_routes(client):
    token = _login(client, PLAYER_PASSWORD).json()["token"]
    headers = _bearer(token)
    assert client.get("/api/auth/me", headers=headers).json()["role"] == "player"
    assert client.get("/api/status", headers=headers).status_code == 200
    assert client.get("/api/tasks", headers=headers).status_code == 200
    created = client.post(
        "/api/transactions",
        headers=headers,
        json={"user_name": "kyle", "delta": 5, "reason": "earn:test:測試"},
    )
    assert created.status_code == 200
    assert created.json()["current_coins"] == 5
    history = client.get("/api/transactions/kyle", headers=headers)
    assert history.status_code == 200
    assert history.json()[0]["point_change"] == 5

    forbidden = client.put(
        "/api/admin/tasks",
        headers=headers,
        json={"kyle": [], "ryder": [], "common": []},
    )
    assert forbidden.status_code == 403
    restore = client.post("/api/admin/tasks/restore-defaults", headers=headers)
    assert restore.status_code == 403
    # 玩家的拒絕不能改到任務
    assert "kyle" in client.get("/api/tasks", headers=headers).json()


def test_admin_can_replace_and_restore_tasks(client):
    token = _login(client, ADMIN_PASSWORD).json()["token"]
    headers = _bearer(token)
    replaced = client.put(
        "/api/admin/tasks",
        headers=headers,
        json={
            "kyle": [{
                "id": "only",
                "title": "只剩這類",
                "theme": "theme-good",
                "isActive": True,
                "defaultOpen": True,
                "tasks": [{
                    "id": "one",
                    "name": "一項",
                    "type": "earn",
                    "points": 1,
                    "btnClass": "btn-question",
                    "btnText": "?",
                }],
            }],
            "ryder": [],
            "common": [],
        },
    )
    assert replaced.status_code == 200
    tasks = client.get("/api/tasks", headers=headers).json()
    assert tasks["kyle"][0]["title"] == "只剩這類"
    restored = client.post("/api/admin/tasks/restore-defaults", headers=headers)
    assert restored.status_code == 200
    again = client.get("/api/tasks", headers=headers).json()
    assert again["kyle"][0]["title"] != "只剩這類"


def test_same_password_for_both_roles_is_admin(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "shared-password-123")
    monkeypatch.setenv("PLAYER_PASSWORD", "shared-password-123")
    assert _login(client, "shared-password-123").json()["role"] == "admin"


def test_password_hash_overrides_plaintext(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", auth_mod.hash_password("hashed-admin-password", iterations=100_000))
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN_PASSWORD)
    rejected = client.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
    assert rejected.status_code == 401
    accepted = _login(client, "hashed-admin-password")
    assert accepted.json()["role"] == "admin"


def test_invalid_hash_fails_closed_without_echoing_it(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", "pbkdf2_sha256$1$aa$bb")
    response = client.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
    assert response.status_code == 503
    assert response.json()["detail"] == auth_mod.MSG_MISCONFIGURED
    assert "pbkdf2" not in response.text


def test_short_admin_password_is_not_usable(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "short")
    monkeypatch.delenv("PLAYER_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD_HASH", raising=False)
    monkeypatch.delenv("PLAYER_PASSWORD_HASH", raising=False)
    response = client.post("/api/auth/login", json={"password": "short"})
    assert response.status_code == 503


def test_missing_secret_rejects_login_and_data_but_health_stays_up(client, monkeypatch):
    monkeypatch.delenv("AUTH_SECRET", raising=False)
    assert client.get("/api/health").status_code == 200
    login = client.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
    assert login.status_code == 503
    status = client.get("/api/status")
    assert status.status_code == 503
    assert ADMIN_PASSWORD not in login.text
    assert ADMIN_PASSWORD not in status.text


def test_logout_requires_a_real_session_and_does_not_keep_the_token_alive(client):
    token = _login(client, PLAYER_PASSWORD).json()["token"]
    assert client.post("/api/auth/logout").status_code == 401
    assert client.post("/api/auth/logout", headers=_bearer(token)).json() == {"ok": True}
    # stateless：登出不會把尚未過期的 token 作廢，輪替靠 AUTH_SECRET / AUTH_TOKEN_VERSION
    assert client.get("/api/status", headers=_bearer(token)).status_code == 200


def test_tampered_expired_future_and_none_alg_tokens_are_rejected(client):
    token = _login(client, ADMIN_PASSWORD).json()["token"]
    header, payload, signature = token.split(".")
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    tampered = client.get("/api/status", headers=_bearer(f"{header}.{payload}.{flipped}"))
    assert tampered.status_code == 401

    expired, _ = auth_mod.issue_token("admin", ttl_seconds=30, now=int(time.time()) - 120)
    assert client.get("/api/status", headers=_bearer(expired)).status_code == 401

    future, _ = auth_mod.issue_token("admin", now=int(time.time()) + 300)
    assert client.get("/api/status", headers=_bearer(future)).status_code == 401

    none_token = _none_alg_token()
    assert client.get("/api/status", headers=_bearer(none_token)).status_code == 401


def test_rotating_secret_or_version_kills_existing_tokens(client, monkeypatch):
    token = _login(client, ADMIN_PASSWORD).json()["token"]
    monkeypatch.setenv("AUTH_TOKEN_VERSION", "2")
    assert client.get("/api/status", headers=_bearer(token)).status_code == 401
    monkeypatch.setenv("AUTH_TOKEN_VERSION", "1")
    monkeypatch.setenv("AUTH_SECRET", "rotated-secret-value-must-be-32-characters")
    assert client.get("/api/status", headers=_bearer(token)).status_code == 401


def test_login_lockout_is_per_ip_and_expires(client, monkeypatch):
    monkeypatch.setenv("AUTH_LOGIN_MAX_FAILURES", "3")
    auth_mod.limiter.reset()
    now = {"t": 1_000_000.0}
    auth_mod.limiter.clock = lambda: now["t"]

    for _ in range(3):
        failed = client.post(
            "/api/auth/login",
            json={"password": "nope"},
            headers={"Fly-Client-IP": "203.0.113.10"},
        )
        assert failed.status_code == 401
    locked = client.post(
        "/api/auth/login",
        json={"password": ADMIN_PASSWORD},
        headers={"Fly-Client-IP": "203.0.113.10"},
    )
    assert locked.status_code == 429
    assert locked.json()["detail"] == auth_mod.MSG_RATE_LIMIT
    assert int(locked.headers["retry-after"]) >= 1

    other = client.post(
        "/api/auth/login",
        json={"password": ADMIN_PASSWORD},
        headers={"Fly-Client-IP": "203.0.113.11"},
    )
    assert other.status_code == 200

    now["t"] += 601
    again = client.post(
        "/api/auth/login",
        json={"password": ADMIN_PASSWORD},
        headers={"Fly-Client-IP": "203.0.113.10"},
    )
    assert again.status_code == 200


def test_non_ip_fly_header_is_ignored(client):
    response = client.get("/api/health", headers={"Fly-Client-IP": "not an ip\r\nX-Injected: yes"})
    assert response.status_code == 200


def test_cors_allows_pages_and_localhost_and_rejects_other_sites(client):
    preflight = client.options(
        "/api/auth/login",
        headers={
            "Origin": "https://lorie0779-stack.github.io",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "https://lorie0779-stack.github.io"
    assert "content-type" in preflight.headers["access-control-allow-headers"].lower()
    assert preflight.headers.get("access-control-allow-credentials") in (None, "false")

    local = client.get("/api/health", headers={"Origin": "http://127.0.0.1:5500"})
    assert local.headers["access-control-allow-origin"] == "http://127.0.0.1:5500"

    file_origin = client.get("/api/health", headers={"Origin": "null"})
    assert file_origin.headers["access-control-allow-origin"] == "null"

    evil = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert evil.headers.get("access-control-allow-origin") != "https://evil.example"
    other_pages = client.get("/api/health", headers={"Origin": "https://evil.github.io"})
    assert other_pages.headers.get("access-control-allow-origin") != "https://evil.github.io"


def test_cors_origins_helper_drops_wildcard(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "*, https://example.com/")
    origins = _cors_origins()
    assert "*" not in origins
    assert "https://example.com" in origins
    assert "https://lorie0779-stack.github.io" in origins


def test_transaction_limit_is_bounded(client):
    token = _login(client, PLAYER_PASSWORD).json()["token"]
    response = client.get("/api/transactions/kyle?limit=5001", headers=_bearer(token))
    assert response.status_code == 400


def test_hash_roundtrip_and_policy():
    stored = auth_mod.hash_password("correct horse", iterations=100_000)
    assert auth_mod.verify_password_hash("correct horse", stored) is True
    assert auth_mod.verify_password_hash("wrong horse", stored) is False
    with pytest.raises(ValueError):
        auth_mod.hash_password("x", iterations=1000)
    with pytest.raises(auth_mod.AuthConfigError):
        auth_mod.verify_password_hash("x", "pbkdf2_sha256$1000$aaaa$bbbb")


def test_configuration_problems_do_not_include_secret_values(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET", "unit-test-auth-secret-value-32chars-min")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")
    text = "\n".join(auth_mod.configuration_problems())
    assert "unit-test-auth-secret-value-32chars-min" not in text
    assert "test-admin-password" not in text


def test_frontend_has_no_embedded_secrets():
    frontend = ROOT / "frontend"
    html_files = list(frontend.glob("*.html"))
    assert {path.name for path in html_files} >= {"index.html", "admin-tasks.html", "insights.html"}
    assignment = re.compile(
        r"""(?:API_TOKEN|ADMIN_PWD)\s*=\s*['"][^'"]+['"]"""
    )
    for path in html_files:
        text = path.read_text(encoding="utf-8")
        assert assignment.search(text) is None, path.name
        assert "API_TOKEN" not in text
        assert "ADMIN_PWD" not in text
        assert "gh_authed" not in text
        assert "local-dev-token" not in text
        assert 'src="auth.js' in text
        assert "GHAuth" in text
    auth_js = (frontend / "auth.js").read_text(encoding="utf-8")
    assert "requestLogin" in auth_js
    assert "sessionStorage" in auth_js
    assert assignment.search(auth_js) is None
    assert "removeItem('gh_authed')" in auth_js


def test_deploy_script_blocks_embedded_secrets():
    text = (ROOT / "deploy-frontend.sh").read_text(encoding="utf-8")
    assert "API_TOKEN" in text
    assert "ADMIN_PWD" in text
    assert "auth.js" in text
    assert "exit 1" in text


def _none_alg_token() -> str:
    import base64
    import json

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header = b64(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    payload = b64(json.dumps({
        "sub": "admin",
        "role": "admin",
        "iat": 0,
        "exp": 9_999_999_999,
        "ver": "1",
    }).encode())
    return f"{header}.{payload}."
