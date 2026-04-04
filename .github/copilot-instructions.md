# Copilot Instructions

## Commands

```bash
python3 -m pip install -r requirements.txt
cp .env.example .env
python3 add_wp_monitors.py --dry-run
python3 add_wp_monitors.py path/to/urls.csv --dry-run
python3 add_wp_monitors.py
python3 add_wp_monitors.py path/to/urls.csv
```

There is no repo-configured test suite, lint command, or build step at the moment. The safe validation path is `--dry-run`, which exercises input resolution, CSV/TXT parsing, and URL validation without touching Uptime Kuma.

## High-level architecture

- This repository is a single-purpose Python CLI. All application logic lives in `add_wp_monitors.py`; the other tracked files are configuration/examples (`.env.example`, `urls.csv`) and dependency metadata (`requirements.txt`).
- `main()` follows a strict pipeline: resolve the input file (`urls.csv` first, then `urls.txt`) -> parse entries into `{url, name, keyword}` records -> filter invalid URLs -> stop early for `--dry-run` -> load Uptime Kuma credentials from the project-local `.env` -> open an `UptimeKumaApi` session -> optionally fetch existing monitors for duplicate detection -> add monitors sequentially with retry/backoff and rate limiting -> print a final summary.
- The script uses the v1.x-style `uptime-kuma-api` client but now includes a compatibility add path for Uptime Kuma 2.2.x, where monitor creation requires a non-null `conditions` field.
- Exit behavior is part of the contract: normal success exits 0, config/input failures exit 1, and partial import failures exit 2 so cron/CI can detect incomplete runs.

## Key conventions

- Prefer `urls.csv` over `urls.txt`. CSV header names are normalized to lowercase, but the `url` column is mandatory.
- Missing CSV `name` values fall back to `derive_name(url)`, which strips `www.` from the host. Missing `keyword` values fall back to `wp-content`.
- `wp-content` is the default "site rendered correctly" keyword for WordPress sites. `</body>` is the documented aggressive fallback when a site needs a full-page-render check instead.
- `--dry-run` is intentionally safe before `.env` loading or any network traffic. Use it first when changing parsing or validation behavior.
- Duplicate detection is enabled by default. URLs are normalized with `rstrip("/").lower()` both when indexing existing monitors and when tracking additions inside the current run.
- Do not simplify the monitor payload without checking `uptime-kuma-api` requirements: `headers` must be passed as `json.dumps(...)`, `accepted_statuscodes` stays a list of strings (`["200-299"]`), and the cache-busting headers plus browser-like user agent are deliberate to avoid stale pages and anti-bot blocks.
- `API_WAIT_EVENTS = 0.5`, `API_TIMEOUT = 30`, and `RATE_LIMIT_DELAY = 0.8` are operational guardrails for slower Socket.IO-backed Uptime Kuma instances. Treat them as compatibility settings, not cosmetic constants.
- The real `.env` must stay project-local and uncommitted. `.env.example` is the contract for required variables, and `.gitignore` already excludes `.env`.
- `KUMA_SSL_VERIFY` is an optional compatibility flag for self-signed/internal Kuma instances. It defaults to true; set it to `false` only when the server certificate is not publicly trusted.
- `KUMA_GROUP_NAME` defaults to `todd-clients`; the importer should assign imported sites to that group and create the group if it does not exist.
