"""Keep several processes that share one Garmin token store in step.

Garmin's DI OAuth rotates the refresh token on every refresh: the old one
stops working as soon as a new one is issued. The MCP server and the
garmin-runalyze-sync timer both log in from the same ``garmin_tokens.json``
and both refresh when the ~26 h access token nears expiry. garminconnect
keeps tokens in memory and only *writes* the file after a refresh, it never
re-reads it. So when the timer refreshed first, the long-running server was
left holding a dead refresh token: its own refresh failed (logged only at
debug level) and every call returned 401 until the service was restarted.

``install(garmin)`` wraps the client's refresh so that, under an exclusive
``flock`` on the token directory, it first adopts tokens another process has
written to disk and only refreshes itself when those are expiring too. The
same path also picks up tokens rewritten by ``garmin-mcp-auth`` without a
restart. The refresh and the library's write of the new tokens both happen
inside the lock, so a reader holding it never sees a half-written file.
"""
import contextlib
import logging
import os
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: no cross-process lock, adoption still works
    fcntl = None

log = logging.getLogger(__name__)

LOCK_FILE_NAME = ".garmin_tokens.lock"


def _token_file(path) -> Path:
    p = Path(path).expanduser()
    if p.is_dir() or not p.name.endswith(".json"):
        p = p / "garmin_tokens.json"
    return p


@contextlib.contextmanager
def _locked(token_file: Path):
    token_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(token_file.parent / LOCK_FILE_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def _adopt_from_disk(client, token_file: Path) -> bool:
    """Load the token file into ``client`` if it holds different tokens.

    Returns True when tokens were adopted. A missing or unreadable file is
    ignored: the in-memory tokens are then the best there is.
    """
    current = (client.di_token, client.di_refresh_token, client.di_client_id)
    try:
        client.loads(token_file.read_text())
        if (client.di_token, client.di_refresh_token, client.di_client_id) == current:
            return False
        log.info("Adopted Garmin tokens refreshed by another process")
        return True
    except Exception as e:  # noqa: BLE001 - keep what we have
        client.di_token, client.di_refresh_token, client.di_client_id = current
        log.debug("Could not read token store %s: %s", token_file, e)
        return False


def install(garmin) -> None:
    """Make ``garmin``'s token refresh safe to share with other processes.

    Call before ``garmin.login(tokenstore)``: the token path is read when a
    refresh happens (``client.load`` sets it), so the proactive refresh inside
    ``login()`` is covered too. Idempotent.
    """
    client = getattr(garmin, "client", None)
    if client is None or getattr(client, "_token_sync_installed", False):
        return
    orig_refresh = client._refresh_session

    def refresh_session():
        path = getattr(client, "_tokenstore_path", None)
        if not path or not client.di_token:
            return orig_refresh()
        token_file = _token_file(path)
        with _locked(token_file):
            if _adopt_from_disk(client, token_file) and not client._token_expires_soon():
                return
            orig_refresh()  # refreshes and, on success, dump()s inside the lock

    client._refresh_session = refresh_session
    client._token_sync_installed = True
