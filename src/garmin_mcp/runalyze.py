"""
Upload original Garmin FIT files to Runalyze via its Personal API.

Garmin's partner API (used by Runalyze's own Garmin sync) strips Garmin's
proprietary FIT content such as the per-activity VO2max estimate (message 140,
field 7). Sending the device's original FIT file from Connect's download
service keeps it.

Personal API reference: https://github.com/Runalyze/personal-api
(bash/upload-activities.sh): POST multipart field "file" to
https://runalyze.com/api/v1/activities/uploads with header "token: <key>".
Uploads are queued on Runalyze's side, so the response only acknowledges
receipt.

Config (environment variables, all optional):
  RUNALYZE_API_KEY_FILE  key file (default ~/.config/runalyze/api.key, chmod 600)
  RUNALYZE_STATE_FILE    uploaded-ID state (default
                         $XDG_STATE_HOME/garmin_mcp/runalyze_uploads.json)
  RUNALYZE_UPLOAD_URL    endpoint override (default: the Personal API URL)

The API key is never logged, returned, or included in error messages.
"""
import contextlib
import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Union

import requests

from garmin_mcp.activity_analysis import _download_original_fit

try:  # POSIX only; on Windows state writes are simply not locked.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

garmin_client = None

DEFAULT_UPLOAD_URL = "https://runalyze.com/api/v1/activities/uploads"
DEFAULT_KEY_FILE = "~/.config/runalyze/api.key"
UPLOAD_TIMEOUT_S = 60
_MAX_BODY_CHARS = 2000


def configure(client):
    """Configure the module with the Garmin client instance"""
    global garmin_client
    garmin_client = client


class RunalyzeError(Exception):
    """A Runalyze config/upload failure whose message is safe to show."""


# ---------------------------------------------------------------------------
# API key
# ---------------------------------------------------------------------------

def key_file_path() -> str:
    return os.path.expanduser(os.getenv("RUNALYZE_API_KEY_FILE") or DEFAULT_KEY_FILE)


def read_api_key() -> str:
    """Read the Personal API key. Raises RunalyzeError (without the key)."""
    path = key_file_path()
    try:
        st = os.stat(path)
    except FileNotFoundError:
        raise RunalyzeError(
            f"Runalyze API key file not found: {path}. Create a token at "
            "https://runalyze.com/settings/personal-api, save it there and "
            f"run: chmod 600 {path}"
        ) from None
    if os.name == "posix" and st.st_mode & 0o077:
        raise RunalyzeError(
            f"Runalyze API key file {path} is readable by other users "
            f"(mode {oct(st.st_mode & 0o777)}). Run: chmod 600 {path}"
        )
    with open(path, "r", encoding="utf-8") as f:
        key = f.read().strip()
    if not key:
        raise RunalyzeError(f"Runalyze API key file {path} is empty.")
    return key


# ---------------------------------------------------------------------------
# Upload state (shared by the MCP tool and the sync script)
# ---------------------------------------------------------------------------

def state_file_path() -> str:
    env = os.getenv("RUNALYZE_STATE_FILE")
    if env:
        return os.path.expanduser(env)
    base = os.getenv("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state"
    )
    return os.path.join(base, "garmin_mcp", "runalyze_uploads.json")


def _empty_state() -> Dict[str, Any]:
    return {"last_run": None, "uploaded": {}}


def load_state() -> Dict[str, Any]:
    try:
        with open(state_file_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return _empty_state()
    if not isinstance(data, dict) or not isinstance(data.get("uploaded"), dict):
        raise RunalyzeError(
            f"State file {state_file_path()} is not in the expected format; "
            "refusing to continue so nothing gets uploaded twice."
        )
    data.setdefault("last_run", None)
    return data


def save_state(state: Dict[str, Any]) -> None:
    """Atomically write the state file (temp file + rename)."""
    path = state_file_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".runalyze_state.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def state_lock():
    """Exclusive lock so the timer job and the MCP tool don't race."""
    path = state_file_path() + ".lock"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


def is_uploaded(activity_id: Union[int, str]) -> bool:
    return str(activity_id) in load_state()["uploaded"]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record_upload(activity_id: Union[int, str], info: Dict[str, Any]) -> None:
    """Mark an activity as uploaded. Caller should hold state_lock()."""
    state = load_state()
    state["uploaded"][str(activity_id)] = {"uploaded_at": _now_iso(), **info}
    save_state(state)


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------

def post_fit(fit_bytes: bytes, filename: str, api_key: str) -> Dict[str, Any]:
    """POST a FIT file to Runalyze. Returns {"ok", "status_code", "response"}.

    Raises RunalyzeError for network errors and a rejected token. The key is
    only ever placed in the request header.
    """
    url = os.getenv("RUNALYZE_UPLOAD_URL") or DEFAULT_UPLOAD_URL
    try:
        resp = requests.post(
            url,
            headers={"token": api_key},
            files={"file": (filename, fit_bytes, "application/octet-stream")},
            timeout=UPLOAD_TIMEOUT_S,
        )
    except requests.RequestException as exc:
        # Exception text carries the URL, never request headers.
        raise RunalyzeError(f"Network error uploading to Runalyze: {type(exc).__name__}: {exc}") from None

    text = resp.text or ""
    if "No valid token" in text:
        raise RunalyzeError(
            f"Runalyze rejected the API token in {key_file_path()} (HTTP {resp.status_code})."
        )
    try:
        body: Any = resp.json()
    except ValueError:
        body = text[:_MAX_BODY_CHARS]
    return {"ok": 200 <= resp.status_code < 300, "status_code": resp.status_code, "response": body}


def upload_activity(
    client, activity_id: Union[int, str], *, force: bool = False,
    extra_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Download an activity's original FIT and upload it to Runalyze.

    Skips (status "skipped") activities already recorded in the state file
    unless force=True. Records the upload only when Runalyze answers 2xx.
    """
    activity_id = int(activity_id)
    api_key = read_api_key()  # fail fast before touching Garmin

    with state_lock():
        if not force and is_uploaded(activity_id):
            prev = load_state()["uploaded"][str(activity_id)]
            return {
                "activity_id": activity_id,
                "status": "skipped",
                "reason": "already uploaded (pass force=true to send again)",
                "previous_upload": prev,
            }

        fit_bytes = _download_original_fit(client, activity_id)
        filename = f"{activity_id}.fit"
        result = post_fit(fit_bytes, filename, api_key)

        out = {
            "activity_id": activity_id,
            "status": "uploaded" if result["ok"] else "failed",
            "fit_size_bytes": len(fit_bytes),
            "runalyze_status_code": result["status_code"],
            "runalyze_response": result["response"],
        }
        if result["ok"]:
            out["note"] = "Runalyze queues uploads; the activity appears once processed."
            record_upload(activity_id, {
                "status_code": result["status_code"],
                **(extra_state or {}),
            })
        return out


def register_tools(app):
    """Register Runalyze tools with the MCP server app"""

    @app.tool()
    async def upload_to_runalyze(activity_id: Union[int, str], force: bool = False) -> str:
        """Upload an activity's original Garmin FIT file to Runalyze.

        Downloads the original FIT from Garmin Connect's download service
        (unzipped, so Garmin's proprietary fields such as the per-activity
        VO2max in message 140 are kept) and POSTs it to the Runalyze Personal
        API. Runalyze queues uploads, so this returns its acknowledgement, not
        the processed activity.

        The API key is read on the server host from RUNALYZE_API_KEY_FILE
        (default ~/.config/runalyze/api.key, must be chmod 600). Uploaded IDs
        are recorded in a state file shared with the runalyze-sync timer, so
        an activity is not sent twice unless force=true.

        Args:
            activity_id: Garmin activity ID
            force: Upload even if this activity was already uploaded
        """
        try:
            result = upload_activity(garmin_client, activity_id, force=force,
                                     extra_state={"source": "mcp_tool"})
            return json.dumps(result, indent=2)
        except RunalyzeError as e:
            return json.dumps({"activity_id": str(activity_id), "status": "error", "error": str(e)}, indent=2)
        except Exception as e:
            return f"Error uploading activity {activity_id} to Runalyze: {str(e)}"

    return app
