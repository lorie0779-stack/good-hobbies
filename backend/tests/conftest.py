"""測試環境必須在 import app 之前設好，避免吃到開發者機器上的密鑰或正式資料庫。"""

import os
import tempfile
from pathlib import Path

_dir = Path(tempfile.mkdtemp(prefix="good-hobbies-auth-"))
os.environ["DATABASE_PATH"] = str(_dir / "test.db")
os.environ["AUTH_SECRET"] = "unit-test-auth-secret-value-32chars-min"
os.environ["ADMIN_PASSWORD"] = "test-admin-password"
os.environ["PLAYER_PASSWORD"] = "test-player-password"
os.environ.pop("ADMIN_PASSWORD_HASH", None)
os.environ.pop("PLAYER_PASSWORD_HASH", None)
os.environ["AUTH_TOKEN_TTL_SECONDS"] = "3600"
os.environ["AUTH_TOKEN_VERSION"] = "1"
os.environ["AUTH_LOGIN_MAX_FAILURES"] = "8"
os.environ["AUTH_LOGIN_WINDOW_SECONDS"] = "600"
os.environ["CORS_ORIGINS"] = ""

import pytest
from fastapi.testclient import TestClient

from backend import auth as auth_mod
from backend import database
from backend.main import app


@pytest.fixture
def clean_db():
    database.init_db()
    conn = database.connect()
    try:
        conn.execute("DELETE FROM transactions;")
        conn.execute("DELETE FROM task_items;")
        conn.execute("DELETE FROM task_categories;")
        conn.execute("DELETE FROM users;")
        conn.commit()
    finally:
        conn.close()
    database.ensure_users(["kyle", "ryder"])
    database.seed_tasks_if_empty()
    auth_mod.limiter.reset()
    auth_mod.limiter.clock = __import__("time").monotonic
    yield
    auth_mod.limiter.reset()
    auth_mod.limiter.clock = __import__("time").monotonic


@pytest.fixture
def client(clean_db):
    with TestClient(app) as test_client:
        yield test_client
