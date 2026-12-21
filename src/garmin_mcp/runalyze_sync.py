"""
garmin-runalyze-sync: upload new Garmin activities' original FIT files to Runalyze.

Meant to run unattended from a systemd timer / cron (see
deploy/systemd/garmin-runalyze-sync.{service,timer}). Each run:

  1. lists activities from (last successful run - 1 day) to today
     (first run: --lookback-days, default 1), running only unless --all-types;
  2. uploads each activity not yet in the state file (see garmin_mcp.runalyze);
  3. records uploaded IDs, and advances last_run only if nothing failed, so a
     failed upload is retried next time and nothing is sent twice.

Garmin auth uses the existing token store (GARMINTOKENS, default
~/.garminconnect); run `garmin-mcp-auth` first. It never prompts.
Exit status: 0 ok, 1 some uploads failed, 2 config/auth error.
"""
import argparse
import logging
import sys
import time
from datetime import date, datetime, timedelta, timezone

from dotenv import load_dotenv

from garmin_mcp import runalyze, token_sync, token_utils

log = logging.getLogger("garmin-runalyze-sync")


def _is_running(activity: dict) -> bool:
    atype = activity.get("activityType") or {}
    key = str(atype.get("typeKey") or "").lower()
    return atype.get("parentTypeId") == 1 or "running" in key or key.endswith("_run")


def _login():
    import io
    import os
    from garminconnect import Garmin

    tokenstore = token_utils.get_token_path()
    is_cn = os.getenv("GARMIN_IS_CN", "false").lower() in ("true", "1", "yes")
    garmin = Garmin(is_cn=is_cn)
    token_sync.install(garmin)
    # garminconnect can be chatty on stderr during token load.
    old_stderr, sys.stderr = sys.stderr, io.StringIO()
    try:
        garmin.login(tokenstore)
    finally:
        sys.stderr = old_stderr
    return garmin


def _start_date(state: dict, since: str, lookback_days: int) -> date:
    if since:
        return date.fromisoformat(since)
    if state.get("last_run"):
        last = datetime.fromisoformat(state["last_run"]).astimezone().date()
        return last - timedelta(days=1)
    return date.today() - timedelta(days=lookback_days)


def run(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--all-types", action="store_true",
                   help="upload every activity type, not only running")
    p.add_argument("--since", metavar="YYYY-MM-DD",
                   help="override the start date (ignores last_run)")
    p.add_argument("--lookback-days", type=int, default=1,
                   help="first-run window when there is no state yet (default 1)")
    p.add_argument("--dry-run", action="store_true",
                   help="list what would be uploaded, upload nothing")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )
    # Keep third-party debug logging (which could include request headers) off.
    for noisy in ("urllib3", "requests", "garminconnect", "garth"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    load_dotenv()
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")

    try:
        if not args.dry_run:
            runalyze.read_api_key()  # validate early; value is not kept
        state = runalyze.load_state()
        client = _login()
    except runalyze.RunalyzeError as e:
        log.error("%s", e)
        return 2
    except Exception as e:
        log.error("Garmin login failed (%s: %s). Run garmin-mcp-auth.", type(e).__name__, e)
        return 2

    start = _start_date(state, args.since, args.lookback_days)
    end = date.today()
    log.info("Listing %s activities %s .. %s",
             "all" if args.all_types else "running", start, end)
    activities = client.get_activities_by_date(
        start.isoformat(), end.isoformat(),
        None if args.all_types else "running",
    ) or []
    if not args.all_types:
        activities = [a for a in activities if _is_running(a)]

    uploaded = state["uploaded"]
    todo = [a for a in activities if str(a.get("activityId")) not in uploaded]
    log.info("%d activities found, %d new", len(activities), len(todo))

    failures = 0
    for i, act in enumerate(sorted(todo, key=lambda a: a.get("startTimeGMT") or "")):
        aid = act["activityId"]
        desc = f"{aid} ({act.get('startTimeLocal')}, {act.get('activityName')!r})"
        if args.dry_run:
            log.info("would upload %s", desc)
            continue
        if i:
            time.sleep(2)  # be gentle with both APIs
        try:
            res = runalyze.upload_activity(client, aid, extra_state={
                "source": "sync",
                "start_time_local": act.get("startTimeLocal"),
                "activity_type": (act.get("activityType") or {}).get("typeKey"),
            })
        except runalyze.RunalyzeError as e:
            log.error("%s: %s", desc, e)
            return 2  # bad/missing token: stop, don't hammer the API
        except Exception as e:
            failures += 1
            log.error("%s: %s: %s", desc, type(e).__name__, e)
            continue
        if res["status"] == "uploaded":
            log.info("uploaded %s -> HTTP %s %s", desc,
                     res["runalyze_status_code"], res["runalyze_response"])
        elif res["status"] == "skipped":
            log.info("skipped %s (already uploaded)", desc)
        else:
            failures += 1
            log.error("failed %s -> HTTP %s %s", desc,
                      res["runalyze_status_code"], res["runalyze_response"])

    if not args.dry_run and failures == 0:
        with runalyze.state_lock():
            st = runalyze.load_state()
            st["last_run"] = started
            runalyze.save_state(st)
    return 1 if failures else 0


def main():
    sys.exit(run())


if __name__ == "__main__":
    main()
