#!/usr/bin/env python3
"""
Uptime Kuma WordPress monitor CLI.

Commands:
- import: add/update monitors from urls.csv or urls.txt
- list-monitors: inspect live Kuma monitors
- list-urls: print URLs that already exist in live Kuma
- extract-clients: build a CSV from client JSON files

For backwards compatibility, invoking the script without a subcommand still
behaves like the old importer workflow.
"""

import argparse
import csv
import inspect
import json
import logging
import os
import sys
import time
from contextlib import contextmanager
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
DEFAULT_KEYWORD = "wp-content"
FALLBACK_KEYWORD = "</body>"
DEFAULT_INTERVAL = 60
DEFAULT_RETRY_INTERVAL = 60
DEFAULT_MAX_RETRIES = 3
DEFAULT_TIMEOUT = 30
MAX_REDIRECTS = 5
API_WAIT_EVENTS = 0.5
API_TIMEOUT = 30
RATE_LIMIT_DELAY = 0.8
DEFAULT_GROUP_NAME = "todd-clients"
KNOWN_COMMANDS = {"import", "list-monitors", "list-urls", "extract-clients"}


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------
def die(message: str, exit_code: int = 1) -> None:
    log.error(message)
    raise SystemExit(exit_code)


def monitor_type_label(monitor: dict) -> str:
    value = str(monitor.get("type", ""))
    return value.removeprefix("MonitorType.")


def is_group_monitor(monitor: dict) -> bool:
    monitor_type = monitor.get("type")
    return monitor_type == MonitorType.GROUP or str(monitor_type) in {
        "group",
        "MonitorType.GROUP",
    }


def normalize_domain_url(raw_domain: str) -> str | None:
    raw_domain = raw_domain.strip()
    if not raw_domain:
        return None
    url = raw_domain if "://" in raw_domain else f"https://{raw_domain}"
    if not validate_url(url):
        return None
    return url.rstrip("/")


def extract_monitor_id(response: dict) -> int | None:
    monitor_id = response.get("monitorID")
    if monitor_id is None:
        monitor_id = response.get("monitorId")
    return monitor_id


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
        die(
            "Missing required environment variables: "
            + ", ".join(missing)
            + f". Create {SCRIPT_DIR / '.env'} with KUMA_URL, KUMA_USERNAME, KUMA_PASSWORD"
        )
    config["KUMA_URL"] = config["KUMA_URL"].rstrip("/")
    config["KUMA_SSL_VERIFY"] = os.environ.get("KUMA_SSL_VERIFY", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    config["KUMA_GROUP_NAME"] = os.environ.get(
        "KUMA_GROUP_NAME", DEFAULT_GROUP_NAME
    ).strip()
    return config


def connect_api(config: dict) -> UptimeKumaApi:
    log.info("Connecting to Uptime Kuma at %s …", config["KUMA_URL"])
    try:
        return UptimeKumaApi(
            config["KUMA_URL"],
            timeout=API_TIMEOUT,
            wait_events=API_WAIT_EVENTS,
            ssl_verify=config["KUMA_SSL_VERIFY"],
        )
    except Exception as exc:
        die(f"Connection failed: {exc}")


@contextmanager
def logged_in_api(config: dict):
    api = connect_api(config)
    with api:
        try:
            api.login(config["KUMA_USERNAME"], config["KUMA_PASSWORD"])
            log.info("Authenticated successfully.")
        except Exception as exc:
            die(f"Login failed: {exc}")
        yield api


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
        die(f"Input file not found: {path}")

    entries: list[dict] = []
    suffix = p.suffix.lower()

    if suffix == ".csv":
        with p.open(newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            reader.fieldnames = [
                (h or "").strip().lower()
                for h in (reader.fieldnames or [])
                if (h or "").strip()
            ]
            if "url" not in reader.fieldnames:
                die(
                    "CSV must have a 'url' column. "
                    f"Found: {reader.fieldnames}. "
                    "Hint: first row should be headers like url,name,keyword"
                )
            for row in reader:
                row = {k: (v or "") for k, v in row.items()}
                url = row.get("url", "").strip()
                if not url:
                    continue
                entries.append(
                    {
                        "url": url,
                        "name": row.get("name", "").strip() or derive_name(url),
                        "keyword": row.get("keyword", "").strip() or DEFAULT_KEYWORD,
                    }
                )
    else:
        with p.open(encoding="utf-8-sig") as f:
            for line in f:
                url = line.strip()
                if not url or url.startswith("#"):
                    continue
                entries.append(
                    {
                        "url": url,
                        "name": derive_name(url),
                        "keyword": DEFAULT_KEYWORD,
                    }
                )

    if not entries:
        die(f"No valid URLs found in {path}")

    log.info("Loaded %d URL(s) from %s", len(entries), path)
    return entries


def derive_name(url: str) -> str:
    """Derive a clean display name from a URL."""
    try:
        parsed = urlparse(url)
        host = parsed.netloc or parsed.path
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

    die(
        f"No default input file found. Expected {SCRIPT_DIR / 'urls.csv'} "
        f"or {SCRIPT_DIR / 'urls.txt'}"
    )


def split_valid_entries(entries: list[dict]) -> tuple[list[dict], list[str]]:
    valid_entries: list[dict] = []
    invalid: list[str] = []
    for entry in entries:
        if validate_url(entry["url"]):
            valid_entries.append(entry)
        else:
            invalid.append(entry["url"])
    return valid_entries, invalid


# ---------------------------------------------------------------------------
# Client JSON extraction
# ---------------------------------------------------------------------------
def extract_client_entries(
    input_dir: str,
    default_keyword: str = DEFAULT_KEYWORD,
    include_staging: bool = True,
    include_non_wp: bool = False,
) -> list[dict]:
    path = Path(input_dir).expanduser()
    if not path.exists() or not path.is_dir():
        die(f"Client input directory not found: {input_dir}")

    entries: list[dict] = []
    seen: set[str] = set()

    for client_file in sorted(path.glob("*.json")):
        data = json.loads(client_file.read_text(encoding="utf-8"))
        client_name = (data.get("client_name") or client_file.stem).strip() or client_file.stem
        for app in data.get("applications") or []:
            flags = app.get("environment_flags") or {}
            if not include_non_wp and flags.get("wp_cli_installed") is False:
                continue
            is_staging = bool(flags.get("is_staging"))
            if not include_staging and is_staging:
                continue

            url = normalize_domain_url((app.get("website_domain") or "").strip())
            if not url:
                continue

            normalized = normalize_url(url)
            if normalized in seen:
                continue
            seen.add(normalized)

            host = (urlparse(url).netloc or urlparse(url).path).removeprefix("www.")
            staging_suffix = " (staging)" if is_staging else ""
            entries.append(
                {
                    "url": url,
                    "name": f"{client_name} - {host}{staging_suffix}",
                    "keyword": default_keyword,
                }
            )

    if not entries:
        die(f"No client URLs extracted from {input_dir}")

    return entries


def write_csv_entries(output_path: str, entries: list[dict]) -> None:
    if output_path == "-":
        writer = csv.DictWriter(sys.stdout, fieldnames=["url", "name", "keyword"])
        writer.writeheader()
        writer.writerows(entries)
        return

    path = Path(output_path).expanduser()
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["url", "name", "keyword"])
        writer.writeheader()
        writer.writerows(entries)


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


def find_group_monitor(monitors: list[dict], group_name: str) -> dict | None:
    for monitor in monitors:
        if monitor.get("name") == group_name and is_group_monitor(monitor):
            return monitor
    return None


def filter_monitors_by_group(monitors: list[dict], group_name: str | None) -> list[dict]:
    if not group_name:
        return monitors

    group_monitor = find_group_monitor(monitors, group_name)
    if not group_monitor:
        die(f"Monitor group not found: {group_name}")

    group_id = group_monitor["id"]
    return [monitor for monitor in monitors if monitor.get("parent") == group_id]


def build_monitor_payload(entry: dict, parent_id: int | None = None) -> dict:
    """
    Build the add_monitor kwargs for a WordPress keyword monitor.

    Keep the payload close to Kuma defaults: only send CSV-derived values, the
    requested parent group, and the two expiry alert flags.
    """
    keyword = entry["keyword"].strip() or DEFAULT_KEYWORD

    return {
        "type": MonitorType.KEYWORD,
        "name": entry["name"],
        "parent": parent_id,
        "url": entry["url"],
        "keyword": keyword,
        "expiryNotification": True,
        "domainExpiryNotification": True,
    }


def add_monitor_compat(api: UptimeKumaApi, payload: dict) -> dict:
    """
    Add a monitor while filling server-side defaults missing from uptime-kuma-api.
    """
    supported_fields = set(inspect.signature(api._build_monitor_data).parameters)
    build_payload = {
        field: value for field, value in payload.items() if field in supported_fields
    }
    data = api._build_monitor_data(**build_payload)
    _convert_monitor_input(data)
    _check_arguments_monitor(data)

    # uptime-kuma-api does not yet expose every monitor flag in _build_monitor_data.
    # Preserve explicitly requested fields after helper validation so the raw socket
    # payload matches what the server expects.
    for extra_field, value in payload.items():
        if extra_field not in build_payload:
            data[extra_field] = value

    if parse_version(api.version) >= parse_version("2.2.0"):
        data.setdefault("conditions", [])

    with api.wait_for_event(Event.MONITOR_LIST):
        return api._call("add", data)


def add_monitor_with_retry(api: UptimeKumaApi, payload: dict, retries: int = 3) -> dict:
    """
    Call add_monitor with exponential back-off on transient failures.
    """
    last_exc: Exception = RuntimeError("Monitor creation failed without an exception")
    for attempt in range(1, retries + 1):
        try:
            return add_monitor_compat(api, payload)
        except UptimeKumaException as exc:
            last_exc = exc
            msg = str(exc).lower()
            if "already exist" in msg or "duplicate" in msg:
                raise
            wait = 2 ** attempt
            log.warning(
                "Attempt %d/%d failed for '%s': %s — retrying in %ds",
                attempt,
                retries,
                payload["name"],
                exc,
                wait,
            )
            time.sleep(wait)
        except Exception as exc:
            last_exc = exc
            wait = 2 ** attempt
            log.warning(
                "Unexpected error attempt %d/%d for '%s': %s — retrying in %ds",
                attempt,
                retries,
                payload["name"],
                exc,
                wait,
            )
            time.sleep(wait)
    raise last_exc


def ensure_monitor_group(api: UptimeKumaApi, group_name: str, monitors: list[dict]) -> int:
    """Return the id of the named monitor group, creating it if needed."""
    existing = find_group_monitor(monitors, group_name)
    if existing:
        return existing["id"]

    log.info("Creating monitor group '%s' …", group_name)
    response = add_monitor_with_retry(
        api,
        {
            "type": MonitorType.GROUP,
            "name": group_name,
            "interval": DEFAULT_INTERVAL,
            "retryInterval": DEFAULT_RETRY_INTERVAL,
            "maxretries": DEFAULT_MAX_RETRIES,
        },
    )
    group_id = extract_monitor_id(response)
    if group_id is None:
        raise RuntimeError(f"Could not determine id for monitor group '{group_name}'")
    return group_id


def monitor_field_matches(monitor: dict, field: str, expected) -> bool:
    current = monitor.get(field)
    if field == "type":
        current_type = str(current).removeprefix("MonitorType.").lower()
        expected_type = str(expected).removeprefix("MonitorType.").lower()
        return current_type == expected_type
    if field in {"expiryNotification", "domainExpiryNotification"}:
        return bool(current) == bool(expected)
    return current == expected


def sync_existing_monitor(api: UptimeKumaApi, monitor: dict, payload: dict) -> bool:
    """Update an existing monitor to match the importer-managed settings."""
    updates = {
        field: value
        for field, value in payload.items()
        if not monitor_field_matches(monitor, field, value)
    }
    if not updates:
        return False
    api.edit_monitor(monitor["id"], **updates)
    monitor.update(updates)
    return True


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------
def command_import(args: argparse.Namespace) -> int:
    input_file = resolve_input_file(args.input_file)
    entries = parse_input_file(str(input_file))
    valid_entries, invalid = split_valid_entries(entries)

    if invalid:
        log.warning("Skipping %d invalid URL(s):", len(invalid))
        for url in invalid:
            log.warning("  ✗  %s", url)

    if not valid_entries:
        die("No valid URLs to process.")

    if args.dry_run:
        log.info("── DRY RUN — no changes will be made ──")
        for entry in valid_entries:
            log.info("  Would add: %-40s  keyword='%s'", entry["url"], entry["keyword"])
        return 0

    config = load_config()
    if args.group_name is not None:
        config["KUMA_GROUP_NAME"] = args.group_name.strip()
    if args.no_group:
        config["KUMA_GROUP_NAME"] = ""

    with logged_in_api(config) as api:
        monitors, existing_by_url = get_monitor_inventory(api)
        group_name = config["KUMA_GROUP_NAME"]
        group_id = None
        if group_name:
            group_id = ensure_monitor_group(api, group_name, monitors)
            log.info("Using monitor group '%s' (id=%s).", group_name, group_id)
        if args.skip_dupes:
            log.info("Found %d existing URL monitor(s) in Uptime Kuma.", len(existing_by_url))

        results = {"added": [], "updated": [], "unchanged": [], "failed": []}

        for i, entry in enumerate(valid_entries, start=1):
            url_norm = normalize_url(entry["url"])
            log.info("[%d/%d] %s", i, len(valid_entries), entry["url"])
            payload = build_monitor_payload(entry, parent_id=group_id)

            existing_monitor = existing_by_url.get(url_norm)
            if args.skip_dupes and existing_monitor:
                try:
                    changed = sync_existing_monitor(api, existing_monitor, payload)
                except Exception as exc:
                    log.error("  ❌ FAILED: %s", exc)
                    results["failed"].append({"url": entry["url"], "error": str(exc)})
                    continue
                if changed:
                    log.info("  ⤷ UPDATED existing monitor id=%s", existing_monitor["id"])
                    results["updated"].append(entry["url"])
                else:
                    log.info("  ⤷ UNCHANGED (already matches)")
                    results["unchanged"].append(entry["url"])
                continue

            try:
                response = add_monitor_with_retry(api, payload)
                monitor_id = extract_monitor_id(response)
                log.info("  ✅ ADDED  id=%s  keyword='%s'", monitor_id, entry["keyword"])
                results["added"].append({"url": entry["url"], "id": monitor_id})
                existing_by_url[url_norm] = {
                    "id": monitor_id,
                    "parent": group_id,
                    "url": entry["url"],
                }
            except Exception as exc:
                log.error("  ❌ FAILED: %s", exc)
                results["failed"].append({"url": entry["url"], "error": str(exc)})

            if i < len(valid_entries):
                time.sleep(RATE_LIMIT_DELAY)

    print("\n" + "─" * 52)
    print(f"  ✅ Added:   {len(results['added'])}")
    print(f"  ↻ Updated: {len(results['updated'])}")
    print(f"  ↳ Unchanged: {len(results['unchanged'])}")
    print(f"  ❌ Failed:  {len(results['failed'])}")
    print("─" * 52)

    if results["failed"]:
        print("\nFailed URLs:")
        for failure in results["failed"]:
            print(f"  {failure['url']}\n    → {failure['error']}")
        return 2
    return 0


def command_list_monitors(args: argparse.Namespace) -> int:
    config = load_config()
    with logged_in_api(config) as api:
        monitors, _ = get_monitor_inventory(api)
        selected = filter_monitors_by_group(monitors, args.group_name)

    if args.json:
        print(json.dumps(selected, indent=2, default=str))
        return 0

    print("id\ttype\tparent\tname\turl")
    for monitor in sorted(
        selected,
        key=lambda item: (
            str(item.get("parent", "")),
            item.get("name") or "",
            item.get("url") or "",
        ),
    ):
        print(
            f"{monitor.get('id', '')}\t"
            f"{monitor_type_label(monitor)}\t"
            f"{monitor.get('parent', '')}\t"
            f"{monitor.get('name', '')}\t"
            f"{monitor.get('url', '')}"
        )
    return 0


def command_list_urls(args: argparse.Namespace) -> int:
    config = load_config()
    with logged_in_api(config) as api:
        monitors, _ = get_monitor_inventory(api)
        selected = filter_monitors_by_group(monitors, args.group_name)

    urls = sorted({monitor["url"] for monitor in selected if monitor.get("url")})
    if args.json:
        print(json.dumps(urls, indent=2))
    else:
        for url in urls:
            print(url)
    return 0


def command_extract_clients(args: argparse.Namespace) -> int:
    entries = extract_client_entries(
        input_dir=args.input_dir,
        default_keyword=args.default_keyword,
        include_staging=not args.skip_staging,
        include_non_wp=args.include_non_wp,
    )
    write_csv_entries(args.output, entries)
    if args.output == "-":
        log.info("Wrote %d client URL row(s) to stdout.", len(entries))
    else:
        log.info("Wrote %d client URL row(s) to %s.", len(entries), args.output)
    return 0


# ---------------------------------------------------------------------------
# CLI parser
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CLI for importing and inspecting WordPress monitors in Uptime Kuma."
    )
    subparsers = parser.add_subparsers(dest="command")

    import_parser = subparsers.add_parser(
        "import",
        help="Import monitors from urls.csv or urls.txt.",
    )
    import_parser.add_argument(
        "input_file",
        nargs="?",
        default=None,
        help="Path to urls.csv or urls.txt (defaults to project-local urls.csv, then urls.txt).",
    )
    import_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse input and validate but do NOT write to Uptime Kuma.",
    )
    import_parser.add_argument(
        "--skip-dupes",
        action="store_true",
        default=True,
        help="Skip URLs already monitored (default: True).",
    )
    import_parser.add_argument(
        "--no-skip-dupes",
        dest="skip_dupes",
        action="store_false",
        help="Disable duplicate detection.",
    )
    import_parser.add_argument(
        "--group-name",
        default=None,
        help="Override KUMA_GROUP_NAME for this run.",
    )
    import_parser.add_argument(
        "--no-group",
        action="store_true",
        help="Do not assign imported monitors to a group for this run.",
    )
    import_parser.set_defaults(handler=command_import)

    list_monitors_parser = subparsers.add_parser(
        "list-monitors",
        help="Inspect live Kuma monitors.",
    )
    list_monitors_parser.add_argument(
        "--group-name",
        default=None,
        help="Limit results to children of the named monitor group.",
    )
    list_monitors_parser.add_argument(
        "--json",
        action="store_true",
        help="Print full monitor records as JSON.",
    )
    list_monitors_parser.set_defaults(handler=command_list_monitors)

    list_urls_parser = subparsers.add_parser(
        "list-urls",
        help="Print URLs that already exist in live Kuma.",
    )
    list_urls_parser.add_argument(
        "--group-name",
        default=None,
        help="Limit results to children of the named monitor group.",
    )
    list_urls_parser.add_argument(
        "--json",
        action="store_true",
        help="Print URLs as JSON.",
    )
    list_urls_parser.set_defaults(handler=command_list_urls)

    extract_clients_parser = subparsers.add_parser(
        "extract-clients",
        help="Generate a CSV from client JSON files.",
    )
    extract_clients_parser.add_argument(
        "--input-dir",
        default="clients",
        help="Directory containing client JSON files (default: clients).",
    )
    extract_clients_parser.add_argument(
        "--output",
        default="urls.csv",
        help="Output CSV path, or '-' for stdout (default: urls.csv).",
    )
    extract_clients_parser.add_argument(
        "--default-keyword",
        default=DEFAULT_KEYWORD,
        help=f"Keyword to write into generated rows (default: {DEFAULT_KEYWORD}).",
    )
    extract_clients_parser.add_argument(
        "--skip-staging",
        action="store_true",
        help="Exclude client apps marked as staging.",
    )
    extract_clients_parser.add_argument(
        "--include-non-wp",
        action="store_true",
        help="Include apps even when wp_cli_installed is false.",
    )
    extract_clients_parser.set_defaults(handler=command_extract_clients)

    return parser


def normalize_cli_argv(argv: list[str]) -> list[str]:
    """
    Preserve the legacy importer workflow by defaulting to `import`.
    """
    if not argv:
        return ["import"]
    if argv[0] in KNOWN_COMMANDS or argv[0] in {"-h", "--help"}:
        return argv
    return ["import", *argv]


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    normalized_argv = normalize_cli_argv(argv or sys.argv[1:])
    args = parser.parse_args(normalized_argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 1
    return handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
