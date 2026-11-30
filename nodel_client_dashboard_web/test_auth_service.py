"""账号被占用（409）的文案必须是可读的中文，不能只丢「状态已变化」。"""
from email.message import Message
from io import BytesIO

import pytest
from urllib.error import HTTPError

import auth_service
from auth_service import DashboardAPI, DashboardAuthError


def _http_error(status: int, body: bytes) -> HTTPError:
    return HTTPError("http://127.0.0.1:9527/api/node-dashboard/enrollments",
                     status, "error", Message(), BytesIO(body))


def test_occupied_account_409_is_explained_in_chinese(monkeypatch):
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
