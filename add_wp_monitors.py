#!/usr/bin/env python3
"""
add_wp_monitors.py
Bulk-adds WordPress website monitors to a self-hosted Uptime Kuma instance.
Uses keyword monitoring to detect blank/white-screen-of-death states.

Input:  urls.csv  (columns: url, name[optional], keyword[optional])
        OR urls.txt  (one URL per line)
Config: .env file or environment variables

Author: generated for Cloudron / Uptime Kuma v1.x
"""

import os
import sys
import csv
import json
import time
import logging
import argparse
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from dotenv import load_dotenv
from packaging.version import parse as parse_version
from uptime_kuma_api import Event, MonitorType, UptimeKumaApi, UptimeKumaException
from uptime_kuma_api.api import _check_arguments_monitor, _convert_monitor_input

SCRIPT_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants / defaults
# ---------------------------------------------------------------------------
DEFAULT_KEYWORD        = "wp-content"   # Present in every standard WP page
FALLBACK_KEYWORD       = "</body>"      # Fallback: full page rendered
USER_AGENT             = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36"
)
DEFAULT_INTERVAL       = 60            # seconds between checks
DEFAULT_RETRY_INTERVAL = 60            # seconds between retries
DEFAULT_MAX_RETRIES    = 3             # retries before marking DOWN
DEFAULT_TIMEOUT        = 30            # HTTP request timeout (seconds)
MAX_REDIRECTS          = 5
API_WAIT_EVENTS        = 0.5           # seconds; default 0.2 causes race conditions
API_TIMEOUT            = 30            # Socket.IO call timeout; bump for slow Cloudron instances
RATE_LIMIT_DELAY       = 0.8          # seconds between API calls to avoid hammering Socket.IO
DEFAULT_GROUP_NAME     = "todd-clients"


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------
def load_config() -> dict:
    """Load config from the project .env file, then environment variables."""
    load_dotenv(dotenv_path=SCRIPT_DIR / ".env")
    required = ("KUMA_URL", "KUMA_USERNAME", "KUMA_PASSWORD")
    config = {k: os.environ.get(k, "").strip() for k in required}
    missing = [k for k, v in config.items() if not v]
    if missing:
        log.error("Missing required environment variables: %s", ", ".join(missing))
        log.error(
            "Create %s with KUMA_URL, KUMA_USERNAME, KUMA_PASSWORD",
            SCRIPT_DIR / ".env",
        )
        sys.exit(1)
    # Strip trailing slash from URL
    config["KUMA_URL"] = config["KUMA_URL"].rstrip("/")
    config["KUMA_SSL_VERIFY"] = os.environ.get("KUMA_SSL_VERIFY", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    config["KUMA_GROUP_NAME"] = os.environ.get("KUMA_GROUP_NAME", DEFAULT_GROUP_NAME).strip()
    return config


# ---------------------------------------------------------------------------
# URL input parsing
# ---------------------------------------------------------------------------
def parse_input_file(path: str) -> list[dict]:
    """
    Parse a .csv or .txt file into a list of monitor dicts.

    CSV format (with header):
        url, name (optional), keyword (optional)

    TXT format:
        one URL per line
    """
    p = Path(path).expanduser()
    if not p.exists():
        log.error("Input file not found: %s", path)
        sys.exit(1)

    entries = []
    suffix = p.suffix.lower()

    if suffix == ".csv":
        with p.open(newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            # Normalise header names to lowercase
            reader.fieldnames = [
                (h or "").strip().lower()
                for h in (reader.fieldnames or [])
                if (h or "").strip()
            ]
            if "url" not in reader.fieldnames:
                log.error(
                    "CSV must have a 'url' column. Found: %s. "
                    "Hint: first row should be headers like url,name,keyword",
                    reader.fieldnames,
                )
                sys.exit(1)
            for row in reader:
                row = {k: (v or "") for k, v in row.items()}
                url = row.get("url", "").strip()
                if not url:
                    continue
                entries.append({
                    "url":     url,
                    "name":    row.get("name", "").strip() or derive_name(url),
                    "keyword": row.get("keyword", "").strip() or DEFAULT_KEYWORD,
                })
    else:
        # Plain text: one URL per line; ignore comments (#) and blanks
        with p.open(encoding="utf-8-sig") as f:
            for line in f:
                url = line.strip()
                if not url or url.startswith("#"):
                    continue
                entries.append({
                    "url":     url,
                    "name":    derive_name(url),
                    "keyword": DEFAULT_KEYWORD,
                })

    if not entries:
        log.error("No valid URLs found in %s", path)
        sys.exit(1)

    log.info("Loaded %d URL(s) from %s", len(entries), path)
    return entries


def derive_name(url: str) -> str:
    """Derive a clean display name from a URL."""
    try:
        parsed = urlparse(url)
        host = parsed.netloc or parsed.path
        # Strip www. prefix
        return host.removeprefix("www.") or url or "Unknown"
    except Exception:
        return url or "Unknown"


def validate_url(url: str) -> bool:
    """Basic URL sanity check."""
    try:
        result = urlparse(url)
        return result.scheme in ("http", "https") and bool(result.netloc)
    except Exception:
        return False


def normalize_url(url: str) -> str:
    """Normalize a URL for duplicate comparison."""
    parsed = urlparse(url)
    netloc = parsed.netloc.lower()

    if parsed.scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    elif parsed.scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]

    normalized = parsed._replace(scheme=parsed.scheme.lower(), netloc=netloc)
    return urlunparse(normalized).rstrip("/").lower()


def resolve_input_file(input_arg: str | None) -> Path:
    """Resolve the input file path, defaulting to project-local sample files."""
    if input_arg:
        return Path(input_arg).expanduser()

    for candidate in (SCRIPT_DIR / "urls.csv", SCRIPT_DIR / "urls.txt"):
        if candidate.exists():
            return candidate

    log.error(
        "No default input file found. Expected %s or %s",
        SCRIPT_DIR / "urls.csv",
        SCRIPT_DIR / "urls.txt",
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
# Uptime Kuma helpers
# ---------------------------------------------------------------------------
def get_monitor_inventory(api: UptimeKumaApi) -> tuple[list[dict], dict[str, dict]]:
    """
    Return all monitors plus a URL-normalised lookup for duplicate handling.
    """
    try:
        monitors = api.get_monitors()
        by_url = {normalize_url(m["url"]): m for m in monitors if m.get("url")}
        return monitors, by_url
    except Exception as exc:
        log.warning("Could not fetch existing monitors (skipping dupe check): %s", exc)
        return [], {}


def build_monitor_payload(entry: dict, parent_id: int | None = None) -> dict:
    """
    Build the add_monitor kwargs for a WordPress keyword monitor.

    Key decisions:
    - MonitorType.KEYWORD: fetches full HTML and checks for keyword presence.
      This catches WSOD / blank pages that still return HTTP 200.
    - headers must be a JSON *string* (not dict) — uptime-kuma-api requirement.
    - accepted_statuscodes as list of strings.
    - expiryNotification=True to surface SSL cert issues for WP sites.
    """
    custom_headers = {
        "Cache-Control": "no-cache, no-store",
        "Pragma":        "no-cache",
        "User-Agent":    USER_AGENT,
    }
    keyword = entry["keyword"].strip() or DEFAULT_KEYWORD

    return {
        "type":                 MonitorType.KEYWORD,
        "name":                 entry["name"],
        "parent":               parent_id,
        "url":                  entry["url"],
        "keyword":              keyword,
        "invertKeyword":        False,
        "interval":             DEFAULT_INTERVAL,
        "retryInterval":        DEFAULT_RETRY_INTERVAL,
        "maxretries":           DEFAULT_MAX_RETRIES,
        "timeout":              DEFAULT_TIMEOUT,
        "maxredirects":         MAX_REDIRECTS,
        "method":               "GET",
        "headers":              json.dumps(custom_headers),
        "accepted_statuscodes": ["200-299"],
        "expiryNotification":   True,   # alert on SSL cert expiry
        "ignoreTls":            False,
        "upsideDown":           False,
    }


def add_monitor_compat(api: UptimeKumaApi, payload: dict) -> dict:
    """
    Add a monitor while filling server-side defaults missing from uptime-kuma-api.

    Uptime Kuma 2.2.x requires `conditions` to be present and non-null for new
    monitors, but uptime-kuma-api 1.2.1 does not populate it.
    """
    data = api._build_monitor_data(**payload)
    _convert_monitor_input(data)
    _check_arguments_monitor(data)

    if parse_version(api.version) >= parse_version("2.2.0"):
        data.setdefault("conditions", [])

    with api.wait_for_event(Event.MONITOR_LIST):
        return api._call("add", data)


def ensure_monitor_group(api: UptimeKumaApi, group_name: str, monitors: list[dict]) -> int:
    """Return the id of the named monitor group, creating it if needed."""
    for monitor in monitors:
        monitor_type = monitor.get("type")
        if (
            monitor.get("name") == group_name
            and (
                monitor_type == MonitorType.GROUP
                or str(monitor_type) in {"group", "MonitorType.GROUP"}
            )
        ):
            return monitor["id"]

    log.info("Creating monitor group '%s' …", group_name)
    resp = add_monitor_with_retry(
        api,
        {
            "type": MonitorType.GROUP,
            "name": group_name,
            "interval": DEFAULT_INTERVAL,
            "retryInterval": DEFAULT_RETRY_INTERVAL,
            "maxretries": DEFAULT_MAX_RETRIES,
        },
    )
    group_id = resp.get("monitorID")
    if group_id is None:
        group_id = resp.get("monitorId")
    if group_id is None:
        raise RuntimeError(f"Could not determine id for monitor group '{group_name}'")
    return group_id


def ensure_monitor_parent(api: UptimeKumaApi, monitor: dict, parent_id: int) -> bool:
    """Move an existing monitor into the requested parent group if needed."""
    if monitor.get("parent") == parent_id:
        return False
    api.edit_monitor(monitor["id"], parent=parent_id)
    return True


def add_monitor_with_retry(api: UptimeKumaApi, payload: dict, retries: int = 3) -> dict:
    """
    Call api.add_monitor with exponential back-off on transient failures.
    """
    last_exc: Exception = RuntimeError("Monitor creation failed without an exception")
    for attempt in range(1, retries + 1):
        try:
            return add_monitor_compat(api, payload)
        except UptimeKumaException as exc:
            last_exc = exc
            msg = str(exc).lower()
            # Non-retryable errors — surface immediately
            if "already exist" in msg or "duplicate" in msg:
                raise
            wait = 2 ** attempt
            log.warning(
                "Attempt %d/%d failed for '%s': %s — retrying in %ds",
                attempt, retries, payload["name"], exc, wait,
            )
            time.sleep(wait)
        except Exception as exc:
            last_exc = exc
            wait = 2 ** attempt
            log.warning(
                "Unexpected error attempt %d/%d for '%s': %s — retrying in %ds",
                attempt, retries, payload["name"], exc, wait,
            )
            time.sleep(wait)
    raise last_exc


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Bulk-add WordPress URLs to Uptime Kuma as keyword monitors."
    )
    parser.add_argument(
        "input_file",
        nargs="?",
        default=None,
        help="Path to urls.csv or urls.txt (defaults to project-local urls.csv, then urls.txt)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse input and validate but do NOT write to Uptime Kuma.",
    )
    parser.add_argument(
        "--skip-dupes",
        action="store_true",
        default=True,
        help="Skip URLs already monitored (default: True).",
    )
    parser.add_argument(
        "--no-skip-dupes",
        dest="skip_dupes",
        action="store_false",
        help="Disable duplicate detection.",
    )
    args = parser.parse_args()

    input_file = resolve_input_file(args.input_file)
    entries = parse_input_file(str(input_file))

    # ── Validate URLs ────────────────────────────────────────────────────────
    valid_entries, invalid = [], []
    for e in entries:
        if validate_url(e["url"]):
            valid_entries.append(e)
        else:
            invalid.append(e["url"])

    if invalid:
        log.warning("Skipping %d invalid URL(s):", len(invalid))
        for u in invalid:
            log.warning("  ✗  %s", u)

    if not valid_entries:
        log.error("No valid URLs to process.")
        sys.exit(1)

    if args.dry_run:
        log.info("── DRY RUN — no changes will be made ──")
        for e in valid_entries:
            log.info("  Would add: %-40s  keyword='%s'", e["url"], e["keyword"])
        return

    # ── Config ──────────────────────────────────────────────────────────────
    config = load_config()

    # ── Connect ──────────────────────────────────────────────────────────────
    log.info("Connecting to Uptime Kuma at %s …", config["KUMA_URL"])
    try:
        api = UptimeKumaApi(
            config["KUMA_URL"],
            timeout=API_TIMEOUT,
            wait_events=API_WAIT_EVENTS,
            ssl_verify=config["KUMA_SSL_VERIFY"],
        )
    except Exception as exc:
        log.error("Connection failed: %s", exc)
        sys.exit(1)

    with api:
        # ── Authenticate ─────────────────────────────────────────────────────
        try:
            api.login(config["KUMA_USERNAME"], config["KUMA_PASSWORD"])
            log.info("Authenticated successfully.")
        except Exception as exc:
            log.error("Login failed: %s", exc)
            sys.exit(1)

        # ── Fetch existing monitors for dupe detection ───────────────────────
        monitors, existing_by_url = get_monitor_inventory(api)
        group_name = config["KUMA_GROUP_NAME"]
        group_id = None
        if group_name:
            group_id = ensure_monitor_group(api, group_name, monitors)
            log.info("Using monitor group '%s' (id=%s).", group_name, group_id)
        if args.skip_dupes:
            log.info("Found %d existing URL monitor(s) in Uptime Kuma.", len(existing_by_url))

        # ── Bulk add ─────────────────────────────────────────────────────────
        results = {"added": [], "grouped": [], "skipped": [], "failed": []}

        for i, entry in enumerate(valid_entries, start=1):
            url_norm = normalize_url(entry["url"])

            log.info("[%d/%d] %s", i, len(valid_entries), entry["url"])

            # Duplicate check
            existing_monitor = existing_by_url.get(url_norm)
            if args.skip_dupes and existing_monitor:
                moved = False
                if group_id is not None:
                    moved = ensure_monitor_parent(api, existing_monitor, group_id)
                if moved:
                    log.info("  ⤷ SKIPPED (already monitored, moved into group)")
                    results["grouped"].append(entry["url"])
                else:
                    log.info("  ⤷ SKIPPED (already monitored)")
                results["skipped"].append(entry["url"])
                continue

            payload = build_monitor_payload(entry, parent_id=group_id)

            try:
                resp = add_monitor_with_retry(api, payload)
                monitor_id = resp.get("monitorID")
                if monitor_id is None:
                    monitor_id = resp.get("monitorId")
                log.info("  ✅ ADDED  id=%s  keyword='%s'", monitor_id, entry["keyword"])
                results["added"].append({"url": entry["url"], "id": monitor_id})
                existing_by_url[url_norm] = {"id": monitor_id, "parent": group_id, "url": entry["url"]}
            except Exception as exc:
                log.error("  ❌ FAILED: %s", exc)
                results["failed"].append({"url": entry["url"], "error": str(exc)})

            # Rate-limit to avoid overwhelming Socket.IO
            if i < len(valid_entries):
                time.sleep(RATE_LIMIT_DELAY)

    # ── Summary ───────────────────────────────────────────────────────────────
    print("\n" + "─" * 52)
    print(f"  ✅ Added:   {len(results['added'])}")
    print(f"  ↳ Grouped:  {len(results['grouped'])}")
    print(f"  ⤷ Skipped: {len(results['skipped'])}")
    print(f"  ❌ Failed:  {len(results['failed'])}")
    print("─" * 52)

    if results["failed"]:
        print("\nFailed URLs:")
        for f in results["failed"]:
            print(f"  {f['url']}\n    → {f['error']}")
        sys.exit(2)   # non-zero exit so CI/cron can detect partial failures


if __name__ == "__main__":
    main()
