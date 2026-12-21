# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

An MCP (Model Context Protocol) server that exposes Garmin Connect fitness/health data and write
operations (workouts, body composition, nutrition, etc.) as 110+ tools for Claude and other
MCP clients. It wraps the [python-garminconnect](https://github.com/cyberjunky/python-garminconnect)
library. This is a fork of `Taxuspt/garmin_mcp` (`origin` remote).

## Commands

```bash
# Install dependencies into .venv
uv sync

# Run the mocked test suite (what CI runs)
uv run pytest tests/integration tests/unit -v --tb=short

# Run a single test file / test
uv run pytest tests/integration/test_health_wellness_tools.py -v
uv run pytest tests/integration/test_health_wellness_tools.py::test_get_sleep_data -v

# Run end-to-end tests against the real Garmin API (needs valid ~/.garminconnect tokens)
uv run pytest tests/e2e/ -m e2e -v

# Check the lock file is in sync with pyproject.toml (also run in CI)
uv lock --check

# Run the server locally
uv run garmin-mcp

# One-time Garmin auth (writes OAuth tokens to ~/.garminconnect)
uv run garmin-mcp-auth
uv run garmin-mcp-auth --verify
uv run garmin-mcp-auth --force-reauth

# Inspect tools interactively via MCP Inspector
npx @modelcontextprotocol/inspector uv run garmin-mcp

# Build the Claude Desktop .dxt extension
bash scripts/build_dxt.sh

# Upload new running activities' original FIT files to Runalyze (what the timer runs)
uv run garmin-runalyze-sync --dry-run      # list what would be uploaded
uv run garmin-runalyze-sync [--all-types]  # upload and record in the state file
```

Test markers: `unit`, `integration`, `e2e` (real credentials, skipped by default —
`pytest.ini` doesn't auto-deselect `e2e`, so always pass `-m e2e` to run it or
`tests/integration tests/unit` paths to avoid it), `slow`. `pytest.ini` sets
`pythonpath = src`, so tests import `garmin_mcp` directly without installing the package.

## Architecture

### Module pattern

Every domain area (`activity_management.py`, `health_wellness.py`, `training.py`, `workouts.py`,
`nutrition.py`, `courses.py`, `devices.py`, `gear_management.py`, `weight_management.py`,
`challenges.py`, `womens_health.py`, `user_profile.py`, `data_management.py`,
`workout_builders.py`, `activity_analysis.py`, `calendar_events.py`, `runalyze.py`) follows the same two-function
contract:

```python
garmin_client = None          # module-level, set by configure()

def configure(client):
    global garmin_client
    garmin_client = client

def register_tools(app):
    @app.tool()
    async def some_tool(...) -> str:
        try:
            result = garmin_client.some_underlying_call(...)
            return json.dumps(result, indent=2)
        except Exception as e:
            return f"Error ...: {str(e)}"
    return app
```

`src/garmin_mcp/__init__.py::main()` is the composition root: it builds the Garmin client, calls
`configure()` then `register_tools()` for every module in a fixed order, and finally
`workout_templates.register_resources(app)` (MCP *resources*, not tools — read-only JSON workout
templates for clients to use as upload examples). Tools generally catch exceptions internally and
return an error string rather than raising, so a single bad call doesn't take down the MCP session.

When adding a new tool, follow this pattern in the relevant existing module (or create a new module
and wire it into `main()` the same way) rather than introducing a different registration style.

Checklist for a new tool:
- Check the method exists in python-garminconnect first: its
  [example.py](https://github.com/cyberjunky/python-garminconnect/blob/master/example.py),
  [demo.py](https://github.com/cyberjunky/python-garminconnect/blob/master/demo.py) and
  `garminconnect/__init__.py` (pinned version in `pyproject.toml`) are the source of truth for
  method names, signatures and response shapes. Not every Connect endpoint has a wrapper.
- Add the tool name to exactly one set in `tool_annotations.py` (`READ_ONLY_TOOLS`,
  `ADDITIVE_TOOLS` or `DESTRUCTIVE_TOOLS`, plus `IDEMPOTENT_TOOLS` / `LOCAL_ONLY_TOOLS` where
  true). `tests/unit/test_tool_annotations.py` fails for any registered tool missing from it.
- Add it to the matching `GARMIN_TOOL_PROFILE` subset(s) in `tool_profiles.py`.
- Tools that write to Garmin should report failures through `write_errors.WriteTracker`, which
  records whether the write may already have landed (`write_committed`) instead of a bare string.

### Startup sequence (`__init__.py`)

- **Non-blocking login**: `_PendingGarminClient` runs Garmin login on a background daemon thread so
  `app.run()` can answer the MCP handshake immediately (issue #255) instead of blocking on Garmin's
  API. Attribute access on it blocks (up to a timeout) only when a tool call actually needs the
  client.
- **`_GarminProxy`**: wraps the (pending) client to (1) bound every call with a per-call timeout
  (`GARMIN_MCP_CALL_TIMEOUT`, default 90s, `0` disables) run on a daemon thread, since a Garmin
  request occasionally stalls forever (issue #248), and (2) translate known
  `garminconnect` exceptions (auth failure, rate limit, connection error) into messages with an
  actionable hint, while preserving the original error text.
- **`_ThreadFilteredStream`**: installed as `sys.stdout` so only the main thread's writes reach the
  real stream — the background login thread may emit stray output that would otherwise corrupt the
  stdio JSON-RPC framing.
- **`_ToolFilter`**: wraps the FastMCP app so `GARMIN_ENABLED_TOOLS` (allowlist) /
  `GARMIN_DISABLED_TOOLS` (denylist) env vars can skip registering specific tools without touching
  the modules themselves. Case-insensitive; unmatched names are reported as likely typos on stderr.

### Transport

Default transport is `stdio` (what Claude Desktop / MCP Inspector expect). `GARMIN_MCP_TRANSPORT`
can select `streamable-http` or `sse` instead, in which case `GARMIN_MCP_HOST` /
`GARMIN_MCP_PORT` control the bind address (default `127.0.0.1:8000`) and `GET /healthz` /
`GET /readyz` endpoints are added for probes. Setting `GARMIN_MCP_HTTP_TOKEN` makes every other
request require `Authorization: Bearer <token>` (`http_auth.py`); without it the HTTP transport is
unauthenticated and the server only prints a warning when bound to a non-loopback address.

### Auth & multi-account

`token_utils.py` resolves/validates/removes OAuth token directories (`GARMINTOKENS`, default
`~/.garminconnect`); `auth_cli.py` is the separate `garmin-mcp-auth` entry point for interactive
pre-authentication (handles MFA, which the MCP server process itself cannot prompt for). Each
server process is bound to one Garmin account; running multiple accounts means running multiple
server instances, each with its own `GARMINTOKENS` directory (see README's "Using more than one
Garmin account"). Token directories/files are always chmod'd owner-only after being written.

Garmin's DI OAuth **rotates the refresh token on every refresh** (access token lives ~26 h), and
garminconnect only writes the token file, never re-reads it. Any process that shares a token
store with another (the server and `garmin-runalyze-sync` do) must call `token_sync.install(garmin)`
before `garmin.login(tokenstore)`: it wraps the refresh so it runs under an `flock` and first adopts
tokens another process already wrote. Without it, whichever process refreshes second is left with
a dead refresh token and gets 401 on every call until restarted.

### Raw workout JSON quirks

`workout_builders.py` provides high-level builders (`create_walk_run_workout`,
`create_z2_walk_workout`, `create_strength_workout`, `schedule_week`) that generate correct Garmin
workout JSON without the caller needing to know Garmin's raw schema. When touching `workouts.py`'s
raw `upload_workout`/`upload_workouts` path directly, note that Garmin treats numeric
`conditionTypeId` / `workoutTargetTypeId` as authoritative over the paired string key, and silently
drops/reshapes conflicting or misnested target values (see README sections "Raw `upload_workout`
end conditions" and "target types" for the verified ID mappings and payload shapes) — get this
wrong and Garmin accepts the request but silently stores something different from what was sent.

### Activity file downloads

`download_activity_file` writes on the host running the server, which is usually not the client's
machine: the server runs here as an HTTP service (systemd user unit `garmin-mcp.service`) while
clients may be on Windows. `_normalize_dir` in `activity_analysis.py` therefore rejects Windows
paths (`C:\...`, UNC) on non-Windows hosts instead of letting `abspath` turn them into a relative
folder named `C:\Users\...` inside the repo, and puts relative paths under the default
`$XDG_DATA_HOME/garmin_mcp/activities`. Clients that need the bytes themselves should pass
`return_content=true` (base64, nothing written). `_download_original_fit` returns the unzipped
original FIT and is shared with the Runalyze upload.

### Runalyze upload

Why it exists: Garmin's partner API, which Runalyze's own Garmin sync uses, strips Garmin's
proprietary FIT content such as the per-activity VO2max (message 140, field 7). Sending the
device's original FIT from Connect's download service keeps it.

- `runalyze.py`: the `upload_to_runalyze(activity_id, force=false)` tool plus the shared helpers.
  It POSTs the FIT as multipart field `file` to `https://runalyze.com/api/v1/activities/uploads`
  with header `token: <key>` (Runalyze Personal API). Runalyze queues uploads and answers 201
  with a `queue_id`; `activity_id` is null until processed.
- API key: `RUNALYZE_API_KEY_FILE` (default `~/.config/runalyze/api.key`). Refused unless it is
  owner-only (`chmod 600`). Never log it, return it, or put it in error messages; tests assert this.
- State: `RUNALYZE_STATE_FILE` (default `~/.local/state/garmin_mcp/runalyze_uploads.json`) holds
  `last_run` and the uploaded activity IDs. The tool and the sync script share it under an `flock`,
  so an activity is never sent twice unless `force=true`. Only 2xx responses are recorded. A state
  file in an unexpected format stops the upload rather than being reset.
- `runalyze_sync.py` (`garmin-runalyze-sync`): lists activities from one day before `last_run`
  (first run: `--lookback-days`, default 1) to today, running only unless `--all-types`, and
  uploads the new ones. `last_run` advances only when nothing failed, so failures are retried; an
  invalid token stops the run. Exit codes: 0 ok, 1 some uploads failed, 2 config/auth error. It
  logs in from the token store only and never prompts.
- Scheduling: `deploy/systemd/garmin-runalyze-sync.{service,timer}` are installed as systemd
  *user* units (copied to `~/.config/systemd/user/`, timer every 30 min). After editing them, copy
  them again and run `systemctl --user daemon-reload`. Logs: `journalctl --user -u
  garmin-runalyze-sync`. Both the server and the timer run from this checkout, so the branch that
  is checked out is what they use.

### Testing conventions

- `tests/integration/test_*_tools.py`: register a real module's tools onto a real `FastMCP` app
  (via `tests/conftest.py`'s `app_factory`/`create_test_app`) against a `Mock()` Garmin client —
  this is the primary test style for tool behavior and is what CI runs.
- `tests/unit/`: narrower tests of specific mechanisms (`_ToolFilter`, `_GarminProxy`, token utils,
  transport config parsing, the login gate, the DXT manifest, `pyproject.toml`/lock consistency).
- `tests/e2e/`: hit the real Garmin API with real credentials; marked `e2e` and excluded from the
  default run.
- `tests/fixtures/garmin_responses.py` and `tests/fixtures/captured/` hold realistic sample Garmin
  API payloads (including a captured FIT-derived fixture) for tests to assert against.

### CI

`.github/workflows/ci.yml` runs `tests/integration tests/unit` across Python 3.10–3.13.
`pr-validation.yml` adds install verification and `pyproject.toml` checks. `security.yml` checks
`uv.lock` is in sync (`uv lock --check`) and does dependency/syntax checks. E2E tests never run in
CI. See `.github/WORKFLOWS.md` for details.
