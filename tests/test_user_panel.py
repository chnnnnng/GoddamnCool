"""用户面板 API 测试：改密码、Add-on 令牌轮换。"""
import os

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")
os.environ.setdefault("ADMIN_TOKEN", "test-admin-token")
os.environ.setdefault("DB_PATH", "/tmp/quark_stremio_test.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.config as config  # noqa: E402
from app import db  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)
INVITE = "test-admin-token"


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    path = str(tmp_path / "t.db")
    db.init(path)
    monkeypatch.setattr(config, "DB_PATH", path)
    return path


def register(email="u@test.io"):
    r = client.post("/api/auth/register",
                    json={"email": email, "password": "password123",
                          "invite": INVITE})
    assert r.status_code == 200
    return r.json()


def H(token):
    return {"X-Session-Token": token}


@pytest.fixture()
def user(tmp_db):
    return register()


def test_me_shape(user):
    """me 只回显账号、播放/搜索配额与 Add-on 地址。"""
    data = client.get("/api/auth/me", headers=H(user["token"])).json()
    assert data["email"] == "u@test.io"
    assert set(data["quota"]) == {"play", "stremio_search"}
    assert "cookie_bound" not in data and "save_dir" not in data
    assert data["addon_url"].endswith("/manifest.json")


def test_change_password(user):
    auth = H(user["token"])
    assert client.post("/api/me/password", headers=auth,
                       json={"old_password": "wrong", "new_password": "newpassword1"}
                       ).status_code == 400
    assert client.post("/api/me/password", headers=auth,
                       json={"old_password": "password123", "new_password": "short"}
                       ).status_code == 400
    r = client.post("/api/me/password", headers=auth,
                    json={"old_password": "password123",
                          "new_password": "newpassword1"})
    assert r.status_code == 200
    assert client.post("/api/auth/login",
                       json={"email": "u@test.io",
                             "password": "newpassword1"}).status_code == 200


def test_rotate_token(user):
    old_url = client.get("/api/auth/me", headers=H(user["token"])).json()["addon_url"]
    old_token = old_url.split("/s/")[1].split("/")[0]
    r = client.post("/api/me/token/rotate", headers=H(user["token"]))
    assert r.status_code == 200 and r.json()["addon_url"] != old_url
    new_token = r.json()["addon_url"].split("/s/")[1].split("/")[0]
    assert client.get(f"/s/{old_token}/manifest.json").status_code == 404
    assert client.get(f"/s/{new_token}/manifest.json").status_code == 200


def test_unknown_addon_token_404(tmp_db):
    assert client.get("/s/deadbeef/manifest.json").status_code == 404


def test_panel_apis_require_login():
    assert client.post("/api/me/password", json={}).status_code == 401
    assert client.post("/api/me/token/rotate").status_code == 401
