"""登录失败与会话失效的文案必须分开。"""
from email.message import Message
from io import BytesIO

import pytest
from urllib.error import HTTPError

import auth_service
from auth_service import DashboardAPI, DashboardAuthError


def _http_error(status: int, body: bytes) -> HTTPError:
    return HTTPError("http://127.0.0.1:9527/api/login", status, "error", Message(), BytesIO(body))


def test_login_401_is_bad_credentials_not_expired_session(monkeypatch):
    def reject(*_args, **_kwargs):
        raise _http_error(401, b'{"detail":"invalid credentials"}')

    monkeypatch.setattr(auth_service, "urlopen", reject)
    with pytest.raises(DashboardAuthError, match="账号或密码错误") as exc:
        DashboardAPI("http://127.0.0.1:9527").login("admin", "wrong")
    assert exc.value.status == 401


def test_expired_token_stays_session_message(monkeypatch):
    def reject(*_args, **_kwargs):
        raise _http_error(401, b'{"detail":"invalid or expired token"}')

    monkeypatch.setattr(auth_service, "urlopen", reject)
    with pytest.raises(DashboardAuthError, match="登录已失效，请重新登录"):
        DashboardAPI("http://127.0.0.1:9527").me("synthetic-token")


def test_occupied_account_409_is_explained_in_chinese(monkeypatch):
    """账号被占用要说清原因，不能只丢一句「状态已变化」。"""
    def reject(*_args, **_kwargs):
        raise _http_error(409, b'{"detail":"MT5 account already registered; contact administrator"}')

    monkeypatch.setattr(auth_service, "urlopen", reject)
    with pytest.raises(DashboardAuthError, match="已被占用") as exc:
        DashboardAPI("http://127.0.0.1:9527").enroll("synthetic-token", 8801, "")
    assert exc.value.status == 409


def test_occupied_account_409_shows_owner_to_admin(monkeypatch):
    """管理员看到的文案要带归属用户名。"""
    def reject(*_args, **_kwargs):
        raise _http_error(409, b'{"detail":"MT5 account already registered; owner: alice"}')

    monkeypatch.setattr(auth_service, "urlopen", reject)
    with pytest.raises(DashboardAuthError, match="alice"):
        DashboardAPI("http://127.0.0.1:9527").enroll("synthetic-token", 8801, "")
