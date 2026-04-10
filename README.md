# Uptime Kuma – WordPress Bulk Monitor Importer

Bulk-adds WordPress sites to a self-hosted Uptime Kuma instance using
**keyword monitoring** to detect blank/WSOD pages that still return HTTP 200.

## Requirements

- Python 3.10 or higher
- A reachable Uptime Kuma instance with valid credentials in `.env`

## Quick Start

```bash
python3 -m pip install -r requirements.txt
cp .env.example .env
# Edit .env with your Uptime Kuma URL + credentials

# Create your working URL list from the sample
cp urls.example.csv urls.csv

# Edit your URLs
nano urls.csv

# Dry run first — no changes made
python3 add_wp_monitors.py import --dry-run

# Run for real
python3 add_wp_monitors.py import
```

The legacy shorthand still works:

```bash
python3 add_wp_monitors.py --dry-run
python3 add_wp_monitors.py urls.csv
```

## Input Formats

### CSV (recommended) — `urls.csv`

Start from the committed sample file:

```bash
cp urls.example.csv urls.csv
```

```
url,name,keyword
https://example.com,Example WP,wp-content
https://another.com,Another Site,</body>
```
| Column    | Required | Description                                           |
|-----------|----------|-------------------------------------------------------|
| `url`     | ✅        | Full URL including https://                           |
| `name`    | optional | Friendly name shown in Kuma dashboard                 |
| `keyword` | optional | Keyword to search for; defaults to `wp-content`       |

### Plain Text — `urls.txt`
One URL per line. Lines starting with `#` are ignored.

```
# My client sites
https://example.com
https://another.com
```

## CLI Commands

| Command | What it does |
|---|---|
| `import` | Import monitors from `urls.csv` or `urls.txt` into Uptime Kuma |
| `list-monitors` | Inspect live Kuma monitors and print id/type/parent/name/url |
| `list-urls` | Print URLs that already exist in live Kuma |
| `extract-clients` | Generate `url,name,keyword` CSV rows from `clients/*.json` |

### Import examples

```bash
python3 add_wp_monitors.py import --dry-run
python3 add_wp_monitors.py import urls.csv
python3 add_wp_monitors.py import urls.csv --no-group
python3 add_wp_monitors.py import urls.csv --group-name todd-clients
```

### Live Kuma inspection examples

```bash
python3 add_wp_monitors.py list-urls
python3 add_wp_monitors.py list-urls --group-name todd-clients
python3 add_wp_monitors.py list-monitors --group-name todd-clients
python3 add_wp_monitors.py list-monitors --json
```

### Client JSON extraction examples

```bash
python3 add_wp_monitors.py extract-clients --input-dir clients --output urls.csv
python3 add_wp_monitors.py extract-clients --input-dir clients --output - --skip-staging
```

## Monitor Configuration

Each WordPress monitor is created with:
- **Type**: HTTP(s) – Keyword (catches WSOD / blank pages returning 200)
- **Keyword**: `wp-content` (present in all standard WP themes)
- **Certificate expiry alerts**: enabled
- **Domain expiry alerts**: enabled
- **Other monitor settings**: left to Uptime Kuma defaults unless supplied by the CSV
- **Duplicate handling**: updates matching URLs in place instead of creating duplicates

## Choosing a Keyword

| Keyword              | Catches                                           |
|----------------------|---------------------------------------------------|
| `wp-content`         | WP theme not loading / PHP fatal (recommended)    |
| `</body>`            | Incomplete page render (aggressive fallback)      |
| Custom footer string | Site-specific branding element (most precise)     |

## Notes

- Verified against **Uptime Kuma 2.2.1** and compatible with the v1.x Python API
  workflow. Newer Kuma servers require a non-null `conditions` field when
  creating monitors, and this script now sets it explicitly.
- Set `KUMA_SSL_VERIFY=false` in `.env` if your Kuma instance uses a self-signed
  or privately issued TLS certificate.
- Imported monitors are placed into the `todd-clients` monitor group by default.
  Override that with `KUMA_GROUP_NAME`, or set it blank to stop assigning a group.
- Credentials are loaded from `.env` — never commit that file to git.
- Rate-limited to ~0.8s between API calls to avoid hammering Socket.IO.
