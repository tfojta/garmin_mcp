"""
Tests for the Runalyze upload tool and the garmin-runalyze-sync script.
"""
import io
import json
import os
import zipfile
from unittest.mock import Mock

import pytest
import requests
from mcp.server.fastmcp import FastMCP

from garmin_mcp import runalyze, runalyze_sync

ACTIVITY_ID = 25310496480
API_KEY = "s3cr3t-runalyze-key"
FIT_BYTES = b"\x0e\x10FITDATA-with-msg-140"


def _zip(fit: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{ACTIVITY_ID}_ACTIVITY.fit", fit)
    return buf.getvalue()


@pytest.fixture
def env(monkeypatch, tmp_path):
    key = tmp_path / "api.key"
    key.write_text(API_KEY + "\n")
    key.chmod(0o600)
    monkeypatch.setenv("RUNALYZE_API_KEY_FILE", str(key))
    monkeypatch.setenv("RUNALYZE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.delenv("RUNALYZE_UPLOAD_URL", raising=False)
    return tmp_path


@pytest.fixture
def post(monkeypatch):
    resp = Mock(status_code=200, text='{"status":"queued"}')
    resp.json.return_value = {"status": "queued"}
    m = Mock(return_value=resp)
    monkeypatch.setattr(runalyze.requests, "post", m)
    return m


@pytest.fixture
def app(mock_garmin_client):
    mock_garmin_client.download_activity.return_value = _zip(FIT_BYTES)
    runalyze.configure(mock_garmin_client)
    return runalyze.register_tools(FastMCP("Test Runalyze"))


async def _call(app, **kw):
    result = await app.call_tool("upload_to_runalyze", kw)
    return result[0][0].text


@pytest.mark.asyncio
async def test_upload_sends_unzipped_original_fit(app, env, post, mock_garmin_client):
    from garminconnect import Garmin

    data = json.loads(await _call(app, activity_id=ACTIVITY_ID))

    assert data["status"] == "uploaded"
    assert data["runalyze_status_code"] == 200
    assert data["runalyze_response"] == {"status": "queued"}
    mock_garmin_client.download_activity.assert_called_once_with(
        ACTIVITY_ID, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL
    )
    (url,), kwargs = post.call_args
    assert url == "https://runalyze.com/api/v1/activities/uploads"
    assert kwargs["headers"] == {"token": API_KEY}
    name, content, _ = kwargs["files"]["file"]
    assert (name, content) == (f"{ACTIVITY_ID}.fit", FIT_BYTES)
    state = json.loads((env / "state.json").read_text())
    assert str(ACTIVITY_ID) in state["uploaded"]


@pytest.mark.asyncio
async def test_second_upload_is_skipped_unless_forced(app, env, post):
    await _call(app, activity_id=ACTIVITY_ID)
    again = json.loads(await _call(app, activity_id=ACTIVITY_ID))
    assert again["status"] == "skipped"
    assert post.call_count == 1

    forced = json.loads(await _call(app, activity_id=ACTIVITY_ID, force=True))
    assert forced["status"] == "uploaded"
    assert post.call_count == 2


@pytest.mark.asyncio
async def test_http_error_is_not_recorded(app, env, post):
    post.return_value = Mock(status_code=500, text="boom")
    post.return_value.json.side_effect = ValueError
    data = json.loads(await _call(app, activity_id=ACTIVITY_ID))
    assert data["status"] == "failed"
    assert data["runalyze_response"] == "boom"
    assert not (env / "state.json").exists()


@pytest.mark.asyncio
async def test_invalid_token_message_never_contains_key(app, env, post):
    post.return_value = Mock(status_code=401, text="No valid token")
    data = await _call(app, activity_id=ACTIVITY_ID)
    assert "rejected the API token" in data
    assert API_KEY not in data


@pytest.mark.asyncio
async def test_network_error_never_contains_key(app, env, post):
    post.side_effect = requests.ConnectionError("connection refused")
    data = await _call(app, activity_id=ACTIVITY_ID)
    assert "Network error" in data
    assert API_KEY not in data


@pytest.mark.asyncio
async def test_missing_key_file(app, env, post, monkeypatch, mock_garmin_client):
    monkeypatch.setenv("RUNALYZE_API_KEY_FILE", str(env / "nope.key"))
    data = json.loads(await _call(app, activity_id=ACTIVITY_ID))
    assert "not found" in data["error"]
    post.assert_not_called()
    mock_garmin_client.download_activity.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
async def test_world_readable_key_is_refused(app, env, post):
    (env / "api.key").chmod(0o644)
    data = json.loads(await _call(app, activity_id=ACTIVITY_ID))
    assert "chmod 600" in data["error"]
    assert API_KEY not in json.dumps(data)
    post.assert_not_called()


def test_corrupt_state_file_refuses(env):
    (env / "state.json").write_text("[]")
    with pytest.raises(runalyze.RunalyzeError):
        runalyze.load_state()


# ---------------------------------------------------------------------------
# garmin-runalyze-sync
# ---------------------------------------------------------------------------

def _act(aid, type_key="running", parent=1, start="2026-12-06 07:00:00"):
    return {
        "activityId": aid,
        "activityName": f"act {aid}",
        "startTimeLocal": start,
        "startTimeGMT": start,
        "activityType": {"typeKey": type_key, "parentTypeId": parent},
    }


@pytest.fixture
def sync_client(monkeypatch):
    client = Mock()
    client.download_activity.return_value = _zip(FIT_BYTES)
    client.get_activities_by_date.return_value = [
        _act(1), _act(2, "trail_running", 1), _act(3, "cycling", 2),
    ]
    monkeypatch.setattr(runalyze_sync, "_login", lambda: client)
    monkeypatch.setattr(runalyze_sync.time, "sleep", lambda s: None)
    monkeypatch.setattr(runalyze_sync, "load_dotenv", lambda: None)
    return client


def test_sync_uploads_running_only_and_records_state(env, post, sync_client):
    assert runalyze_sync.run([]) == 0

    args = sync_client.get_activities_by_date.call_args[0]
    assert args[2] == "running"
    assert post.call_count == 2
    state = json.loads((env / "state.json").read_text())
    assert set(state["uploaded"]) == {"1", "2"}
    assert state["last_run"]

    # Second run: nothing new, nothing sent again.
    assert runalyze_sync.run([]) == 0
    assert post.call_count == 2


def test_sync_all_types(env, post, sync_client):
    assert runalyze_sync.run(["--all-types"]) == 0
    assert sync_client.get_activities_by_date.call_args[0][2] is None
    assert post.call_count == 3


def test_sync_dry_run_uploads_nothing(env, post, sync_client):
    assert runalyze_sync.run(["--dry-run"]) == 0
    post.assert_not_called()
    assert not (env / "state.json").exists()


def test_sync_failure_keeps_last_run_and_retries(env, post, sync_client):
    bad = Mock(status_code=503, text="busy")
    bad.json.side_effect = ValueError
    post.return_value = bad
    assert runalyze_sync.run([]) == 1
    assert not (env / "state.json").exists() or not json.loads(
        (env / "state.json").read_text()
    )["last_run"]


def test_sync_bad_token_stops(env, post, sync_client):
    post.return_value = Mock(status_code=401, text="No valid token")
    assert runalyze_sync.run([]) == 2
    assert post.call_count == 1


def test_sync_window_starts_day_before_last_run(env, post, sync_client):
    runalyze.save_state({"last_run": "2026-12-01T10:00:00+00:00", "uploaded": {}})
    runalyze_sync.run(["--dry-run"])
    start = sync_client.get_activities_by_date.call_args[0][0]
    assert start in ("2026-11-30", "2026-12-01")  # local-tz dependent
