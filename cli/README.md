# BiomAPI CLI

Use this Python client for [BiomAPI](https://biomapi.com) from a terminal. It uses only the standard library. You need Python 3.11 or later.

The client sends optical biometry reports (PDF, images, or JSON) to BiomAPI. It saves structured results as JSON files. PDF and image extraction also sends the report through OpenRouter to an eligible Gemini provider. No AI assistant required.

## Requirements

- Python 3.11 or newer
- Internet access to `biomapi.com` (or a self-hosted BiomAPI instance)
- No external packages — only Python standard library

## Installation

Download `biomapi.py` and place it wherever you like. Run it via Python on any OS:

```
python biomapi.py status
```

On macOS/Linux you can also make it executable and invoke it directly:

```bash
chmod +x biomapi.py
./biomapi.py status
```

## Configuration

### Quick setup (recommended, all platforms)

Keys are optional: public PDF/image processing uses one BiomAI credit per extraction. The default allowance is 25 credits per IP in a rolling 24-hour window. Run `usage` for your current allowance. If you have an assigned BiomAPI quota or want to use your own OpenRouter credits, run this in your own terminal:

```
python biomapi.py configure
```

Key entry is hidden. Press Enter to keep a saved key or skip an optional key. The same settings work in Codex, Claude Code, and the standalone CLI under the same user account on the same machine, and survive plugin updates. Website and remote settings are separate.

Prefer interactive configuration or environment variables so secrets do not appear in shell history. To set keys non-interactively in a controlled script:

```
python biomapi.py configure --key biom_your_key_here
python biomapi.py configure --openrouter-key sk-or-v1-your_key_here
python biomapi.py configure --escrs-url https://iolcalculator.escrs.org
```

Check which keys are configured and their source without displaying their values:

```
python biomapi.py configure --show
```

Remove keys:

```
python biomapi.py configure --clear-key         # remove BIOMAPI_KEY
python biomapi.py configure --clear-openrouter-key  # remove OPENROUTER_API_KEY
python biomapi.py configure --clear             # remove config file entirely
```

Check `biomapi.py --help` before migrating. If it lists `--gemini-key` in place of `--openrouter-key`, update the client before sending a report with BYOK.

The updated CLI stops before making a request if `GEMINI_API_KEY` is set in the environment or saved configuration, even when an OpenRouter key is also present. Unset the environment variable where you launch the CLI and run `configure --clear-gemini-key` to remove a saved copy. Then configure an OpenRouter key for BYOK, or leave BYOK unset to use managed processing.

### Access tiers

| `BIOMAPI_KEY` | `OPENROUTER_API_KEY` | PDF/image allowance | `retrieve` limit |
|---|---|---|---|
| — | — | Public `biomai` quota | Public `retrieve` quota |
| ✓ | — | Custom quota (per user) | Custom quota (per user) |
| — | ✓ | `biomai_byok` bucket (your OpenRouter credits) | Public `retrieve` quota |
| ✓ | ✓ | `biomai_byok` bucket (your OpenRouter credits) | Custom quota (per user) |

### Alternative: environment variables

Keys and link targets can also be set via environment variables (or passed per-call with `--key`/`--openrouter-key`/`--escrs-url` flags).

**Linux / macOS** (bash/zsh — add to `~/.bashrc` or `~/.zshrc` to persist):
```bash
export BIOMAPI_KEY=biom_your_key_here
export OPENROUTER_API_KEY=sk-or-v1-your_key_here
export ESCRS_IOL_CALCULATOR_URL=https://iolcalculator.escrs.org
```

**Windows PowerShell** (add to `$PROFILE` to persist):
```powershell
$env:BIOMAPI_KEY = "biom_your_key_here"
$env:OPENROUTER_API_KEY = "sk-or-v1-your_key_here"
$env:ESCRS_IOL_CALCULATOR_URL = "https://iolcalculator.escrs.org"
```

**Windows CMD** (use `setx` for persistence across sessions):
```cmd
setx BIOMAPI_KEY biom_your_key_here
setx OPENROUTER_API_KEY sk-or-v1-your_key_here
setx ESCRS_IOL_CALCULATOR_URL https://iolcalculator.escrs.org
```

### Config file location

The `configure` command saves keys to a plain-text file:

- **Linux / macOS**: `~/.config/biomapi/config`
- **Windows**: `C:\Users\<username>\.config\biomapi\config`

On POSIX systems, the CLI writes the configuration directory with mode `0700` and the file with mode `0600`. On Windows, access follows the user profile's ACLs.

Priority: CLI flags > environment variables > config file.

---

## Commands

### `configure` — Set up API keys

```
biomapi.py configure [--key <key>] [--openrouter-key <key>] [--url <url>] [--escrs-url <url>] [--show] [--clear] [--clear-key] [--clear-openrouter-key] [--clear-gemini-key]
```

Saves API keys to `~/.config/biomapi/config`. The command is available on Windows, macOS, and Linux, with platform-appropriate local file permissions.

```bash
python biomapi.py configure                           # interactive
python biomapi.py configure --key biom_abc123         # set BIOMAPI_KEY
python biomapi.py configure --openrouter-key sk-or-v1-xxx     # set OPENROUTER_API_KEY
python biomapi.py configure --escrs-url https://iolcalculator.escrs.org
python biomapi.py configure --show                    # view current config
python biomapi.py configure --clear                   # remove config file
python biomapi.py configure --clear-key               # remove only BIOMAPI_KEY
```

---

### `process` — Extract biometry from a file

```
biomapi.py process <file> [<file2> ...] [--no-pin] [--key <key>] [--openrouter-key <key>]
```

- Accepts PDF, PNG, JPG, JPEG, and JSON. The server enforces its configured per-file upload limit
- Multiple files use at most four concurrent workers; stdout remains in input order
- Uncharged `429` responses with code `biomai_queue_full` keep files pending, share a `Retry-After` cooldown, and reduce PDF/image concurrency for the rest of the command. JSON files can continue during the cooldown. Each rejected file has up to five minutes to obtain admission after its first rejection
- Progress and waiting messages go to stderr. Daily quota, provider, connection, and timeout failures are not automatically resubmitted
- BiomPIN is generated **by default** — use `--no-pin` to skip

**Results are always saved as JSON files** next to the source file, named `biomapi-{patient_id}-{device}.json`. If a filename already exists, the CLI adds `-2`, `-3`, and later numeric suffixes instead of replacing it.

**Stdout** prints a compact summary line per file (useful for scripting):

```json
{"patient_id": "12345", "patient_name": "JD", "device": "IOLMaster 700", "biompin": "lunar-rocket-731904", "biomapi_url": "https://biomapi.com/pin/lunar-rocket-731904#biomctx=...", "escrs_url": "https://iolcalculator.escrs.org?biompin=lunar-rocket-731904#biomctx=...", "saved_json": "/abs/path/biomapi-12345-iolmaster700.json"}
```

**Examples:**

```bash
# Single file
python biomapi.py process patient_report.pdf

# Multiple files, skip BiomPIN
python biomapi.py process *.pdf --no-pin

# With BiomAPI key (higher limits)
BIOMAPI_KEY=biom_abc123 python biomapi.py process scan.pdf

# Or via CLI flag
python biomapi.py process scan.pdf --key biom_abc123

# With your own OpenRouter key (BYOK — separate biomai_byok bucket, uses your OpenRouter credits)
OPENROUTER_API_KEY=sk-or-v1-xxx python biomapi.py process scan.pdf
```

**Sample saved JSON structure** (abbreviated):

```json
{
  "success": true,
  "data": {
    "biometer": { "device_name": "IOLMaster 700", "manufacturer": "Zeiss" },
    "exam_date": "2026-04-21",
    "patient": { "id": "12345", "name": "JD", "date_of_birth": "1960-01-15", "gender": "Male" },
    "right_eye": {
      "AL": 23.45,
      "ACD": 3.12,
      "K1_magnitude": 43.50, "K1_axis": 90,
      "K2_magnitude": 44.25, "K2_axis": 180,
      "WTW": 11.8, "LT": 4.2, "CCT": 545,
      "lens_status": "Phakic",
      "post_refractive": "None",
      "keratometric_index": 1.3375
    },
    "left_eye": { "..." : "..." }
  },
  "extra_data": {
    "posterior_keratometry": {
      "pk_device_name": "IOLMaster 700",
      "right_eye": { "PK1_magnitude": 6.15, "PK1_axis": 87, "PK2_magnitude": 6.32, "PK2_axis": 177 },
      "left_eye": { "PK1_magnitude": 6.20, "PK1_axis": 92, "PK2_magnitude": 6.38, "PK2_axis": 182 }
    }
  },
  "metadata": {
    "extraction_method": "BiomAI",
    "extraction": {
      "model": "google/gemini-3.8-flash",
      "processing_time_ms": 3821
    }
  },
  "biompin": {
    "pin": "lunar-rocket-731904",
    "expires_at": "2026-04-21T12:00:00Z"
  }
}
```

**Exit codes:**
- `0` — all files processed successfully
- `1` — one or more files failed (error details in stdout JSON)

---

### `retrieve` — Retrieve results using a BiomPIN

```
biomapi.py retrieve <biompin_code_or_url>
```

Fetches previously extracted data using a BiomPIN sharing code. You can also pass a full BiomAPI or ESCRS URL containing `#biomctx=...`. When present, the CLI restores patient name/ID into the saved JSON and generated links. The fragment is decodable, not encrypted, so treat the complete URL as patient-identifying data. Plain BiomPIN retrieval may return empty patient identifiers because BiomPIN storage intentionally redacts them.

```bash
python biomapi.py retrieve lunar-rocket-731904
python biomapi.py retrieve 'https://biomapi.com/pin/lunar-rocket-731904#biomctx=...'
```

**Stdout:**
```json
{"patient_id": null, "patient_name": null, "device": "IOLMaster 700", "biompin": "lunar-rocket-731904", "biomapi_url": "https://biomapi.com/pin/lunar-rocket-731904", "escrs_url": "https://iolcalculator.escrs.org?biompin=lunar-rocket-731904", "saved_json": "/abs/path/biomapi-YYYY-MM-DD-iolmaster700.json"}
```

BiomPINs expire after 31 days (744 hours) by default (configurable per instance).

---

### `export` — Export JSON results to CSV, XLSX, and JSON

```
biomapi.py export <file.json> [<file2.json> ...] [--output <dir>]
```

Sends one or more saved BiomAPI JSON files to the API for server-side export generation. The ZIP contains combined by-eye CSV and XLSX files plus one JSON file per report. Each report contributes two spreadsheet rows (right eye, left eye). Requires network access.

```bash
# Export a single file
python biomapi.py export biomapi-12345-iolmaster700.json

# Export multiple files to a specific folder
python biomapi.py export *.json --output ./exports
```

**Output:** `biomapi_export.zip` in the current directory (or `--output` dir).

**Stdout:**
```json
{"export": "/abs/path/biomapi_export.zip"}
```

**CSV columns:**

| Column | Description |
|--------|-------------|
| `filename` | Source JSON filename |
| `exam_date` | Biometry examination date (ISO format) |
| `right_eye` | `1` = right eye, `0` = left eye |
| `biometer_device_name` | Device model (e.g. IOLMaster 700) |
| `biometer_manufacturer` | Manufacturer (e.g. Zeiss) |
| `patient_name` | Patient name / acronym |
| `patient_id` | Patient ID |
| `patient_dob` | Date of birth (ISO format) |
| `patient_gender` | Gender (`Male`/`Female`/`Other`/`Unknown`) |
| `al` | Axial length (mm) |
| `acd` | Anterior chamber depth (mm) |
| `k1` | Flattest keratometry (D) |
| `k1_axis` | K1 axis (°) |
| `k2` | Steepest keratometry (D) |
| `k2_axis` | K2 axis (°) |
| `wtw` | White-to-white corneal diameter (mm) |
| `lt` | Lens thickness (mm) |
| `cct` | Central corneal thickness (μm) |
| `lens_status` | `Phakic`, `Pseudophakic`, `Aphakic`, or `Phakic IOL` |
| `post_refractive` | `None`, `LASIK`, `PRK`, `RK`, or `Other` |
| `keratometric_index` | Keratometric index used (e.g. 1.3375) |
| `pk1` | Posterior K1 power (D), if available |
| `pk1_axis` | Posterior K1 axis (°), if available |
| `pk2` | Posterior K2 power (D), if available |
| `pk2_axis` | Posterior K2 axis (°), if available |
| `pk_device_name` | Device used for posterior keratometry |
| `extraction_timestamp` | ISO timestamp of extraction |
| `biompin` | BiomPIN code (if generated) |
| `biompin_expires_at` | BiomPIN expiry timestamp (if generated) |

---

### `usage` — Check rate limit usage

```
biomapi.py usage
```

Returns current rate limit usage for the authenticated key or public IP:

```bash
python biomapi.py usage
```

---

### `status` — Check API status

```
biomapi.py status
```

Basic API status and deployment metadata:

```bash
python biomapi.py status
```

**Stdout:**
```json
{"status": "ok", "db_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890", "openrouter_model": "google/gemini-3.8-flash", "environment": "production", "app_version": "0.9.8.1", "schema_version": "1.0.0"}
```

For active OpenRouter/database health checks, call `GET /api/v1/health`.

---

## Scripting Examples

### Linux / macOS (bash)

```bash
# Process all PDFs in a directory
for f in /path/to/reports/*.pdf; do
    python biomapi.py process "$f"
done

# Batch process and collect summaries
python biomapi.py process /path/to/reports/*.pdf > results.jsonl

# Process then export to CSV, XLSX, and JSON
DIR=/path/to/reports
python biomapi.py process "$DIR"/*.pdf
python biomapi.py export "$DIR"/biomapi-*.json --output "$DIR/exports"

# Exit code 1 if any file fails
python biomapi.py process *.pdf || echo "One or more files failed"

# Extract BiomPIN with jq (if installed)
python biomapi.py process report.pdf | jq -r '.biompin'
```

### Windows (PowerShell)

```powershell
# Process all PDFs in a directory
Get-ChildItem -Path C:\reports -Filter *.pdf | ForEach-Object {
    python biomapi.py process $_.FullName
}

# Batch process and collect summaries
python biomapi.py process C:\reports\*.pdf > results.jsonl

# Process then export to CSV, XLSX, and JSON
python biomapi.py process C:\reports\*.pdf
python biomapi.py export C:\reports\biomapi-*.json --output C:\reports\exports

# Check for errors
python biomapi.py process *.pdf
if ($LASTEXITCODE -ne 0) { Write-Host "One or more files failed" }
```

---

## Error Handling

Invalid command-line options and retired credentials stop the entire command before upload. The CLI writes the diagnostic to stderr. Once processing begins, file and API errors are returned as JSON on stdout with `"error": true`.

Processing errors identify the source `file`. API errors also retain `code`, `request_id`, and the `retry_after` header value when available. A queue rejection that still cannot obtain admission after five minutes is returned as a final error; that file has not been processed or charged.

```json
{"error": true, "status": 429, "detail": "Rate limit exceeded. Try again later or set BIOMAPI_KEY for higher limits."}
{"error": true, "file": "/path/to/file.pdf", "detail": "File not found: /path/to/file.pdf"}
{"error": true, "detail": "Connection failed: <urlopen error [Errno -2] Name or service not known>"}
```

**Common errors:**

| Status | Cause | Fix |
|--------|-------|-----|
| 429, `biomai_queue_full` | Processing capacity is busy; no credit charged | CLI waits automatically for up to five minutes per rejected file; try later if it stops waiting |
| 429, other codes | Daily quota or provider limit | Check `usage` and the error details; the CLI does not resubmit |
| 400 | Invalid file format | Ensure file is PDF/PNG/JPG/JPEG/JSON |
| 413 | File too large | Use the maximum reported by the server |
| 503 | API temporarily unavailable | Check the error details before manually retrying; processing may already have started |
| Connection failed | Cannot reach biomapi.com | Check internet access / firewall |

---

## Supported Devices

| Device | Manufacturer | Posterior Keratometry |
|--------|-------------|----------------------|
| Aladdin | Topcon | — |
| Anterion | Heidelberg | Yes |
| Argos | Alcon | — |
| EyeStar ES900 | Haag-Streit | Yes |
| IOLMaster 700 | Zeiss | Yes |
| Lenstar LS 900 | Haag-Streit | — |
| MS-39 | CSO | Yes |
| OA-2000 | Tomey | — |
| Pentacam AXL | Oculus | Yes |
| Other | — | — |

Posterior keratometry (PK1/PK2) is extracted when available and stored under `extra_data.posterior_keratometry` in the JSON output.

---

## Re-uploading Edited JSON

BiomAPI supports a round-trip workflow:

1. Process a PDF → JSON saved to disk
2. Open the JSON, manually correct any field
3. Re-upload the edited JSON via `process` — BiomJSON engine validates it and keeps original metadata

```bash
# Re-upload an edited JSON (treated as direct/BiomDIRECT extraction)
python biomapi.py process biomapi-12345-iolmaster700-edited.json
```

---

## License

MIT — see [LICENSE](https://github.com/mglraimundo/biomapi-cli/blob/main/LICENSE).
