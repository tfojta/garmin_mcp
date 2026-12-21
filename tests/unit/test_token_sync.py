"""Two processes sharing one token store must not strand each other (401s)."""
import base64
import json
import time

import pytest
from garminconnect import Garmin

from garmin_mcp import token_sync

pytestmark = pytest.mark.unit


def _jwt(exp: float) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b64({'alg': 'none'})}.{b64({'exp': int(exp), 'client_id': 'cid'})}.sig"


class FakeGarminAuth:
    """Garmin's DI token endpoint: each refresh rotates the refresh token."""

    def __init__(self):
        self.valid_refresh = "r0"
        self.n = 0
        self.calls = 0

    def refresh(self, client):
        self.calls += 1
        if client.di_refresh_token != self.valid_refresh:
            raise Exception("DI token refresh failed: 400 invalid_grant")
        self.n += 1
        self.valid_refresh = f"r{self.n}"
        client.di_token = _jwt(time.time() + 26 * 3600)
        client.di_refresh_token = self.valid_refresh


def _process(tmp_path, auth, monkeypatch):
    """A Garmin client as the server or the sync timer builds it."""
    g = Garmin()
    token_sync.install(g)
    monkeypatch.setattr(g.client, "_refresh_di_token", lambda: auth.refresh(g.client))
    g.client.load(str(tmp_path))
    return g


@pytest.fixture
def store(tmp_path):
    (tmp_path / "garmin_tokens.json").write_text(json.dumps(
        {"di_token": _jwt(time.time() + 60), "di_refresh_token": "r0", "di_client_id": "cid"}
    ))
    return tmp_path


def test_server_adopts_tokens_refreshed_by_timer(store, monkeypatch):
    auth = FakeGarminAuth()
    server = _process(store, auth, monkeypatch)
    timer = _process(store, auth, monkeypatch)

    timer.client._refresh_session()  # timer refreshes first, rotating r0 -> r1
    assert auth.valid_refresh == "r1"

    server.client._refresh_session()  # server's r0 is dead; must pick up r1 from disk
    assert server.client.di_refresh_token == "r1"
    assert auth.calls == 1  # adopted, no second refresh needed
    assert not server.client._token_expires_soon()


def test_without_sync_the_server_is_stranded(store, monkeypatch):
    """Documents the original bug: plain garminconnect keeps the dead token."""
    auth = FakeGarminAuth()
    server = Garmin()
    monkeypatch.setattr(server.client, "_refresh_di_token", lambda: auth.refresh(server.client))
    server.client.load(str(store))
    timer = _process(store, auth, monkeypatch)

    timer.client._refresh_session()
    server.client._refresh_session()  # fails silently
    assert server.client.di_refresh_token == "r0"
    assert server.client._token_expires_soon()


def test_refreshes_itself_when_disk_is_not_newer(store, monkeypatch):
    auth = FakeGarminAuth()
    server = _process(store, auth, monkeypatch)

    server.client._refresh_session()

    assert auth.calls == 1
    saved = json.loads((store / "garmin_tokens.json").read_text())
    assert saved["di_refresh_token"] == "r1"


def test_adopted_but_expiring_tokens_are_refreshed(store, monkeypatch):
    auth = FakeGarminAuth()
    server = _process(store, auth, monkeypatch)
    # Someone (e.g. garmin-mcp-auth) wrote different, but already expiring, tokens.
    auth.valid_refresh = "fresh"
    (store / "garmin_tokens.json").write_text(json.dumps(
        {"di_token": _jwt(time.time() + 60), "di_refresh_token": "fresh", "di_client_id": "cid"}
    ))

    server.client._refresh_session()

    assert auth.calls == 1
    assert server.client.di_refresh_token == "r1"


def test_unreadable_store_keeps_memory_tokens(store, monkeypatch):
    auth = FakeGarminAuth()
    server = _process(store, auth, monkeypatch)
    (store / "garmin_tokens.json").write_text("{not json")

    server.client._refresh_session()

    assert auth.calls == 1
    assert server.client.di_refresh_token == "r1"
    assert json.loads((store / "garmin_tokens.json").read_text())["di_refresh_token"] == "r1"


def test_install_is_idempotent():
    g = Garmin()
    token_sync.install(g)
    wrapped = g.client._refresh_session
    token_sync.install(g)
    assert g.client._refresh_session is wrapped
