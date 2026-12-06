#!/usr/bin/env python3
"""
BiomAPI CLI - Zero-dependency client for BiomAPI biometry extraction.

Processes biometry PDFs/images through the BiomAPI service and retrieves
results via BiomPIN secure sharing codes. Also works through Claude Code and
Codex plugin marketplaces.

Usage:
    biomapi.py configure [--key <key>] [--openrouter-key <key>] [--url <url>] [--escrs-url <url>] [--show] [--clear]
    biomapi.py process <file_path> [<file_path2> ...] [--no-pin] [--key <key>] [--openrouter-key <key>] [--escrs-url <url>]
    biomapi.py retrieve <biompin_code_or_url>
    biomapi.py export <file.json> [<file2.json> ...] [--output <dir>]
    biomapi.py usage
    biomapi.py status
    biomapi.py --help

Stdout (process/retrieve):
    One JSON object per file, in input order:
      {"patient_id": ..., "patient_name": ..., "device": ..., "biompin": ..., "biomapi_url": ..., "escrs_url": ..., "saved_json": "/abs/path.json"}
    biompin is extracted from the API response at biompin.pin.
    The full raw API response is always saved to disk at saved_json.
    On error: {"error": true, "detail": "...", ...}

Stdout (export):
    {"export": "/abs/path/biomapi_export.zip"}

Environment:
    BIOMAPI_KEY      - Optional API key for higher rate limits
    OPENROUTER_API_KEY   - Optional: your own OpenRouter key (BYOK, uses biomai_byok limits)
    ESCRS_IOL_CALCULATOR_URL - Optional: calculator base URL for generated links

Config file (~/.config/biomapi/config):
    Simple KEY=VALUE format. Keys: BIOMAPI_KEY, OPENROUTER_API_KEY, BIOMAPI_URL, ESCRS_IOL_CALCULATOR_URL
    Priority: CLI flags > environment variables > config file
    Run `biomapi.py configure` to set up the config file interactively.
"""

import base64
import binascii
import getpass
import json
import math
import os
import re
import sys
import tempfile
import time
import uuid
import warnings
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date
from typing import NoReturn
from urllib.error import HTTPError, URLError
from urllib.parse import (
    parse_qs,
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urlsplit,
    urlunsplit,
)
from urllib.request import Request, urlopen

MIN_PYTHON = (3, 11)
if sys.version_info < MIN_PYTHON:
    current = ".".join(str(part) for part in sys.version_info[:3])
    required = ".".join(str(part) for part in MIN_PYTHON)
    print(
        f"BiomAPI CLI requires Python {required} or newer; found Python {current}.",
        file=sys.stderr,
    )
    raise SystemExit(1)


MAX_CONCURRENT_FILES = 4
MAX_ADMISSION_WAIT_SECONDS = 300
DEFAULT_ADMISSION_RETRY_SECONDS = 5
SUPPORTED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".json"}


def _config_path() -> str:
    """Return path to ~/.config/biomapi/config (cross-platform)."""
    return os.path.join(os.path.expanduser("~"), ".config", "biomapi", "config")


def _load_config() -> dict:
    """Read ~/.config/biomapi/config if it exists. Simple KEY=VALUE format."""
    config = {}
    try:
        with open(_config_path()) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    config[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return config


def _save_config(config: dict) -> str:
    """Atomically write the config with private POSIX permissions."""
    path = _config_path()
    config_dir = os.path.dirname(path)
    os.makedirs(config_dir, mode=0o700, exist_ok=True)
    if os.name == "posix":
        os.chmod(config_dir, 0o700)

    fd, temporary_path = tempfile.mkstemp(prefix=".config-", dir=config_dir, text=True)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            for key, value in config.items():
                f.write(f"{key}={value}\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary_path, path)
        if os.name == "posix":
            os.chmod(path, 0o600)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.remove(temporary_path)
        except FileNotFoundError:
            pass
    return path


try:
    _config = _load_config()
except OSError as e:
    print(json.dumps({"error": True, "detail": f"Could not read config file: {e}"}))
    raise SystemExit(1) from None
API_KEY = os.environ.get("BIOMAPI_KEY") or _config.get("BIOMAPI_KEY", "")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY") or _config.get("OPENROUTER_API_KEY", "")
BASE_URL = os.environ.get("BIOMAPI_URL") or _config.get("BIOMAPI_URL", "https://biomapi.com")
ESCRS_IOL_CALCULATOR_URL = (
    os.environ.get("ESCRS_IOL_CALCULATOR_URL")
    or _config.get("ESCRS_IOL_CALCULATOR_URL", "https://iolcalculator.escrs.org")
)


def _identity_context(patient_name: str | None, patient_id: str | None) -> dict | None:
    """Return the BiomPIN browser SDK v1 identity context payload."""
    if not patient_name and not patient_id:
        return None

    return {
        "v": 1,
        "patient_name": patient_name or None,
        "patient_id": patient_id or None,
    }


def _encode_identity_context(patient_name: str | None, patient_id: str | None) -> str | None:
    """Encode patient identifiers for the reversible #biomctx URL fragment."""
    context = _identity_context(patient_name, patient_id)
    if not context:
        return None

    raw = json.dumps(context, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_identity_context(encoded: str | None) -> dict | None:
    """Decode a #biomctx value into patient identifiers."""
    if not encoded:
        return None

    try:
        padded = encoded + ("=" * (-len(encoded) % 4))
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        parsed = json.loads(raw)
    except (binascii.Error, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None

    if not isinstance(parsed, dict):
        return None

    if parsed.get("v") not in (None, 1):
        return None

    patient_name = parsed.get("patient_name") or None
    patient_id = parsed.get("patient_id") or None
    if not patient_name and not patient_id:
        return None

    return {"patient_name": patient_name, "patient_id": patient_id}


def _append_identity_fragment(url: str, patient_name: str | None, patient_id: str | None) -> str:
    """Append #biomctx to a URL when identifiers are available."""
    encoded = _encode_identity_context(patient_name, patient_id)
    if not encoded:
        return url

    split = urlsplit(url)
    url_without_fragment = urlunsplit((split.scheme, split.netloc, split.path, split.query, ""))
    return f"{url_without_fragment}#biomctx={encoded}"


def _build_biomapi_url(pin: str, patient_name: str | None = None, patient_id: str | None = None) -> str:
    """Build a BiomAPI direct access URL, including private context when available."""
    url = f"{BASE_URL.rstrip('/')}/pin/{quote(pin)}"
    return _append_identity_fragment(url, patient_name, patient_id)


def _build_escrs_url(pin: str, patient_name: str | None = None, patient_id: str | None = None) -> str:
    """Build an ESCRS calculator URL with BiomPIN and optional private context."""
    split = urlsplit(ESCRS_IOL_CALCULATOR_URL)
    query = [(key, value) for key, value in parse_qsl(split.query, keep_blank_values=True) if key != "biompin"]
    query.append(("biompin", pin))
    url = urlunsplit((split.scheme, split.netloc, split.path, urlencode(query), ""))
    return _append_identity_fragment(url, patient_name, patient_id)


def _decode_identity_context_from_fragment(fragment: str) -> dict | None:
    """Extract and decode biomctx from a URL fragment."""
    params = parse_qs(fragment or "", keep_blank_values=True)
    values = params.get("biomctx")
    return _decode_identity_context(values[0]) if values else None


def _parse_biompin_input(value: str) -> tuple[str, dict | None]:
    """Accept either a raw BiomPIN or a BiomAPI/ESCRS URL containing one."""
    raw = value.strip()
    split = urlsplit(raw)
    context = _decode_identity_context_from_fragment(split.fragment)

    query_pin = parse_qs(split.query).get("biompin")
    if query_pin:
        return query_pin[0], context

    path_parts = [unquote(part) for part in split.path.split("/") if part]
    if "pin" in path_parts:
        pin_index = path_parts.index("pin") + 1
        if pin_index < len(path_parts):
            return path_parts[pin_index], context

    return raw.split("#", 1)[0], context


def _merge_identity_context(result: dict, context: dict | None) -> None:
    """Restore identifiers into a retrieved response when supplied in #biomctx."""
    if not context:
        return

    patient = (result.get("data") or {}).get("patient")
    if not isinstance(patient, dict):
        return

    patient["name"] = patient.get("name") or context.get("patient_name")
    patient["id"] = patient.get("id") or context.get("patient_id")


def _compact_summary(result: dict, saved_path: str, biompin_fallback: str | None = None) -> dict:
    """Return the compact stdout summary for process/retrieve commands."""
    patient = (result.get("data") or {}).get("patient") or {}
    if not isinstance(patient, dict):
        patient = {}
    biompin_info = result.get("biompin") or {}
    biompin = biompin_info.get("pin") if isinstance(biompin_info, dict) else None
    biompin = biompin or biompin_fallback
    patient_name = patient.get("name")
    patient_id = patient.get("id")

    summary = {
        "patient_id": patient_id,
        "patient_name": patient_name,
        "device": (result.get("data") or {}).get("biometer", {}).get("device_name"),
        "biompin": biompin,
    }
    if biompin:
        summary["biomapi_url"] = _build_biomapi_url(biompin, patient_name, patient_id)
        summary["escrs_url"] = _build_escrs_url(biompin, patient_name, patient_id)
    summary["saved_json"] = saved_path
    return summary


def _build_multipart(file_path: str, generate_pin: bool) -> tuple[bytes, str]:
    """Build a multipart/form-data body using only stdlib."""
    boundary = f"----BiomAPI{uuid.uuid4().hex}"
    filename = os.path.basename(file_path)

    with open(file_path, "rb") as f:
        file_data = f.read()

    # Determine content type from extension
    ext = os.path.splitext(filename)[1].lower()
    content_types = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".json": "application/json",
    }
    content_type = content_types.get(ext, "application/octet-stream")

    file_header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode()
    biompin_part = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="biompin"\r\n\r\n'
        f"{'true' if generate_pin else 'false'}\r\n"
    ).encode()
    closing_boundary = f"--{boundary}--\r\n".encode()

    return (
        b"".join((file_header, file_data, b"\r\n", biompin_part, closing_boundary)),
        f"multipart/form-data; boundary={boundary}",
    )


def _request(
    method: str,
    url: str,
    body: bytes | None = None,
    content_type: str | None = None,
    binary: bool = False,
    timeout_seconds: float | None = 120,
) -> dict | bytes:
    """Make an HTTP request. Returns parsed JSON or raw bytes for binary downloads."""
    headers = {"X-BiomAPI-Integrator-ID": "biomapi.cli"}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    if OPENROUTER_API_KEY:
        headers["X-OpenRouter-API-Key"] = OPENROUTER_API_KEY
    if content_type:
        headers["Content-Type"] = content_type

    req = Request(url, data=body, headers=headers, method=method)

    try:
        with urlopen(req, timeout=timeout_seconds) as resp:
            response_body = resp.read()
            if binary:
                return response_body
            response_text = response_body.decode("utf-8")
            parsed = json.loads(response_text)
            if not isinstance(parsed, dict):
                return {"error": True, "detail": "Invalid response from BiomAPI: expected a JSON object."}
            return parsed
    except HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")
        diagnostics = {}
        try:
            error_json = json.loads(error_body)
            error = error_json.get("error")
            if isinstance(error, dict):
                detail = error.get("message") or error_json.get("detail", error_body)
                for field in ("code", "request_id"):
                    if isinstance(error.get(field), str):
                        diagnostics[field] = error[field]
            elif isinstance(error, str):
                detail = error
            else:
                detail = error_json.get("detail", error_body)
            if not isinstance(detail, str):
                detail = json.dumps(detail, separators=(",", ":"))
        except (json.JSONDecodeError, AttributeError):
            detail = error_body
        if retry_after := e.headers.get("Retry-After"):
            diagnostics["retry_after"] = retry_after
        return {"error": True, "status": e.code, "detail": detail, **diagnostics}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"error": True, "detail": "Invalid response from BiomAPI: expected a UTF-8 JSON object."}
    except URLError as e:
        return {"error": True, "detail": f"Connection failed: {e.reason}"}
    except TimeoutError:
        return {"error": True, "detail": "Connection failed: request timed out."}
    except OSError as e:
        return {"error": True, "detail": f"Connection failed: {e}"}


def _generate_filename(result: dict) -> str:
    """Mirror generateSmartFilename from downloadManager.js.

    Format: biomapi-{patient_id}-{device}.json
    - patient_id: lowercase, [^a-z0-9-] → '-', collapse runs, max 50 chars
    - device: lowercase, only [a-z0-9], max 30 chars
    - Fallbacks: YYYY-MM-DD for missing patient_id, 'unknown' for missing device
    """
    patient_id = (result.get("data") or {}).get("patient", {}).get("id")
    device_name = (result.get("data") or {}).get("biometer", {}).get("device_name")

    if patient_id:
        id_part = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", str(patient_id).lower()))[:50]
    else:
        id_part = date.today().isoformat()

    if device_name:
        device_part = re.sub(r"[^a-z0-9]", "", str(device_name).lower())[:30]
    else:
        device_part = "unknown"

    return f"biomapi-{id_part}-{device_part}.json"


def _write_unique_json(result: dict, save_dir: str, filename: str) -> str:
    """Write JSON without replacing an existing file."""
    stem, extension = os.path.splitext(filename)
    suffix = 1
    while True:
        candidate = filename if suffix == 1 else f"{stem}-{suffix}{extension}"
        save_path = os.path.join(save_dir, candidate)
        try:
            with open(save_path, "x", encoding="utf-8") as f:
                json.dump(result, f, indent=2, ensure_ascii=False)
            return os.path.abspath(save_path)
        except FileExistsError:
            suffix += 1


def _save_result(result: dict, source_path: str) -> str:
    """Save the full response beside the source, falling back to the current directory."""
    filename = _generate_filename(result)
    preferred_dir = os.path.dirname(source_path) or os.getcwd()
    save_dirs = [preferred_dir]
    current_dir = os.getcwd()
    if os.path.abspath(preferred_dir) != os.path.abspath(current_dir):
        save_dirs.append(current_dir)

    errors = []
    for save_dir in save_dirs:
        try:
            os.makedirs(save_dir, exist_ok=True)
            return _write_unique_json(result, save_dir, filename)
        except OSError as e:
            errors.append(f"{save_dir}: {e}")

    raise OSError("Could not save result JSON (" + "; ".join(errors) + ")")


def _process_one(file_path: str, generate_pin: bool) -> dict:
    """Validate and upload a single biometry file.

    Returns a compact summary dict (not the full API response) so the LLM
    context stays small. The full raw response is always saved to disk first.
    """
    file_path = os.path.abspath(file_path)

    if not os.path.isfile(file_path):
        return {"error": True, "file": file_path, "detail": f"File not found: {file_path}"}

    ext = os.path.splitext(file_path)[1].lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return {
            "error": True,
            "file": file_path,
            "detail": f"Unsupported file type '{ext}'. Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}",
        }

    try:
        body, content_type = _build_multipart(file_path, generate_pin)
    except OSError as e:
        return {"error": True, "file": file_path, "detail": f"Could not read file: {e}"}
    result = _request(
        "POST",
        f"{BASE_URL.rstrip('/')}/api/v1/biom/process",
        body=body,
        content_type=content_type,
        timeout_seconds=120,
    )

    if result.get("error"):
        return {**result, "file": file_path}

    # Save full response to disk before returning — metadata is preserved here
    try:
        saved_path = _save_result(result, file_path)
    except OSError as e:
        return {"error": True, "file": file_path, "detail": str(e)}

    return _compact_summary(result, saved_path)


_GEMINI_MIGRATION = (
    "GEMINI_API_KEY is retired. Unset it in the environment and use "
    "'configure --clear-gemini-key' to remove a saved copy. "
    "Set an OpenRouter key for BYOK or leave BYOK unset to use managed processing."
)

_SETTINGS_OPTIONS = {
    "--key": "BIOMAPI_KEY",
    "--openrouter-key": "OPENROUTER_API_KEY",
    "--escrs-url": "ESCRS_IOL_CALCULATOR_URL",
    "--url": "BIOMAPI_URL",
}
_CLEAR_OPTIONS = {
    "--clear-key": "BIOMAPI_KEY",
    "--clear-openrouter-key": "OPENROUTER_API_KEY",
    "--clear-gemini-key": "GEMINI_API_KEY",
}


def _cli_error(message: str) -> NoReturn:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def _validate_key(value: str) -> None:
    if value.strip().startswith("AIza"):
        _cli_error("Google API keys are retired. Use the appropriate BiomAPI or OpenRouter key.")
    if value and (not value.isascii() or not value.isprintable() or " " in value):
        _cli_error("The API key contains invalid characters. Check the configured value.")


def cmd_configure(options: dict[str, str]) -> None:
    """Set up API keys in the config file. Works on Windows, macOS, and Linux."""
    path = _config_path()

    if "--show" in options:
        cfg = _load_config()
        print(f"Config file: {path}", file=sys.stderr)
        print(f"File exists: {'yes' if os.path.isfile(path) else 'no'}", file=sys.stderr)
        print(file=sys.stderr)
        for name, default in [
            ("BIOMAPI_KEY", None),
            ("OPENROUTER_API_KEY", None),
            ("BIOMAPI_URL", "https://biomapi.com"),
            ("ESCRS_IOL_CALCULATOR_URL", "https://iolcalculator.escrs.org"),
        ]:
            env_val = os.environ.get(name)
            cfg_val = cfg.get(name)
            is_key = name in {"BIOMAPI_KEY", "OPENROUTER_API_KEY"}
            if env_val:
                display = "(configured)" if is_key else env_val
                print(f"  {name} = {display} (from environment)", file=sys.stderr)
            elif cfg_val:
                display = "(configured)" if is_key else cfg_val
                print(f"  {name} = {display} (from config file)", file=sys.stderr)
            elif default:
                print(f"  {name} = {default} (default)", file=sys.stderr)
            else:
                print(f"  {name} = (not set)", file=sys.stderr)
        if os.environ.get("GEMINI_API_KEY") or cfg.get("GEMINI_API_KEY"):
            print(_GEMINI_MIGRATION, file=sys.stderr)
        return

    if "--clear" in options:
        try:
            os.remove(path)
            print(f"Removed {path}", file=sys.stderr)
        except FileNotFoundError:
            print(f"No config file to remove ({path})", file=sys.stderr)
        except OSError as e:
            print(json.dumps({"error": True, "detail": f"Could not remove config file: {e}"}))
            sys.exit(1)
        return

    if options.keys() & _CLEAR_OPTIONS.keys():
        cfg = _load_config()
        removed = []
        for option, name in _CLEAR_OPTIONS.items():
            if option in options and name in cfg:
                del cfg[name]
                removed.append(name)
        if removed:
            if cfg:
                try:
                    _save_config(cfg)
                except OSError as e:
                    print(json.dumps({"error": True, "detail": f"Could not save config file: {e}"}))
                    sys.exit(1)
            else:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    print(json.dumps({"error": True, "detail": f"Could not remove config file: {e}"}))
                    sys.exit(1)
            print(f"Removed: {', '.join(removed)}", file=sys.stderr)
        else:
            print("Nothing to remove.", file=sys.stderr)
        return

    if options:
        cfg = _load_config()
        for option, value in options.items():
            cfg[_SETTINGS_OPTIONS[option]] = value
        try:
            saved = _save_config(cfg)
        except OSError as e:
            print(json.dumps({"error": True, "detail": f"Could not save config file: {e}"}))
            sys.exit(1)
        print(f"Saved to {saved}", file=sys.stderr)
        return

    # Interactive mode
    if not sys.stdin.isatty():
        print(json.dumps({
            "error": True,
            "detail": "Run configure in your own terminal to enter keys privately. "
            "Use configure --show to check existing settings without revealing keys.",
        }))
        sys.exit(1)

    print("BiomAPI key setup", file=sys.stderr)
    print(f"Config file: {path}", file=sys.stderr)
    print("Keys are optional. Press Enter to keep a saved key or skip an empty one.", file=sys.stderr)
    print("Input is hidden. These settings are shared by the CLI, Codex, and Claude Code", file=sys.stderr)
    print("when running under this user account on this machine.", file=sys.stderr)
    print(file=sys.stderr)

    cfg = _load_config()

    for name, label in [
        ("BIOMAPI_KEY", "BiomAPI key (higher service limits)"),
        ("OPENROUTER_API_KEY", "OpenRouter key (use your own OpenRouter credits)"),
    ]:
        current = cfg.get(name, "")
        if current:
            prompt = f"  {label} [saved]: "
        else:
            prompt = f"  {label} [optional]: "
        if os.environ.get(name):
            print(f"  {name} is set in the environment and overrides the saved key.", file=sys.stderr)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                val = getpass.getpass(prompt, stream=sys.stderr).strip()
        except getpass.GetPassWarning:
            print("\nHidden input is unavailable. Use a terminal that supports hidden input.", file=sys.stderr)
            sys.exit(1)
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled. Saved settings were not changed.", file=sys.stderr)
            return
        if val:
            _validate_key(val)
            cfg[name] = val

    if not cfg.get("BIOMAPI_KEY") and not cfg.get("OPENROUTER_API_KEY"):
        print("\nNo keys configured. Skipping save.", file=sys.stderr)
        return

    try:
        saved = _save_config(cfg)
    except OSError as e:
        print(json.dumps({"error": True, "detail": f"Could not save config file: {e}"}))
        sys.exit(1)
    print(f"\nSaved to {saved}", file=sys.stderr)


def cmd_process(
    file_paths: list[str],
    generate_pin: bool = True,
) -> None:
    """Coordinate uploads, retrying only explicit, uncharged admission rejections."""
    if not file_paths:
        return

    results = [None] * len(file_paths)
    pending = list(range(len(file_paths)))
    is_json = [os.path.splitext(path)[1].lower() == ".json" for path in file_paths]
    admission = {}
    resume_at = 0.0
    ai_limit = MAX_CONCURRENT_FILES

    def finish(index, result):
        results[index] = result
        admission.pop(index, None)
        completed = sum(result is not None for result in results)
        print(f"Completed {completed}/{len(file_paths)} files.", file=sys.stderr)

    with ThreadPoolExecutor(max_workers=min(len(file_paths), MAX_CONCURRENT_FILES)) as executor:
        running = {}
        while pending or running:
            now = time.monotonic()
            for index in pending.copy():
                if index in admission and now >= admission[index][0]:
                    _, rejected = admission[index]
                    finish(index, {**rejected, "detail": (
                        f"Stopped waiting for processing capacity after {MAX_ADMISSION_WAIT_SECONDS} seconds. "
                        "This file was not processed or charged; try again later."
                    )})
                    pending.remove(index)

            ai_running = sum(not is_json[index] for index in running.values())
            for index in pending.copy():
                if len(running) >= MAX_CONCURRENT_FILES:
                    break
                if not is_json[index] and (now < resume_at or ai_running >= ai_limit):
                    continue
                running[executor.submit(_process_one, file_paths[index], generate_pin)] = index
                pending.remove(index)
                ai_running += not is_json[index]

            wake_at = [admission[index][0] for index in pending if index in admission]
            if (any(not is_json[index] for index in pending)
                    and ai_running < ai_limit and now < resume_at):
                wake_at.append(resume_at)
            timeout = max(0, min(wake_at) - time.monotonic()) if wake_at else None
            if not running:
                if pending:
                    time.sleep(timeout)
                continue
            done, _ = wait(running, timeout=timeout, return_when=FIRST_COMPLETED)
            for future in done:
                index = running.pop(future)
                try:
                    result = future.result()
                except Exception as e:
                    result = {
                        "error": True,
                        "file": os.path.abspath(file_paths[index]),
                        "detail": f"Processing failed locally: {e}",
                    }
                if (result.get("error") and result.get("status") == 429
                        and result.get("code") == "biomai_queue_full" and not is_json[index]):
                    now = time.monotonic()
                    deadline = admission.get(index, (now + MAX_ADMISSION_WAIT_SECONDS,))[0]
                    admission[index] = (deadline, result)
                    try:
                        delay = float(result.get("retry_after", ""))
                    except (ValueError, TypeError):
                        delay = DEFAULT_ADMISSION_RETRY_SECONDS
                    if not math.isfinite(delay) or delay <= 0:
                        delay = DEFAULT_ADMISSION_RETRY_SECONDS
                    resume_at = max(resume_at, now + delay)
                    ai_limit = max(1, ai_limit // 2)
                    pending.insert(0, index)
                    print(
                        f"Processing is busy; retrying pending uploads in {math.ceil(resume_at - now)}s "
                        f"with at most {ai_limit} concurrent PDF/image uploads.",
                        file=sys.stderr,
                    )
                else:
                    finish(index, result)

    for result in results:
        print(json.dumps(result))

    if any(r.get("error") for r in results if r):
        sys.exit(1)


def cmd_retrieve(biompin_input: str) -> None:
    """Retrieve biometry data using a BiomPIN code."""
    biompin_code, identity_context = _parse_biompin_input(biompin_input)
    url = f"{BASE_URL.rstrip('/')}/api/v1/biom/retrieve?biom_pin={quote(biompin_code)}"
    result = _request("GET", url)

    if result.get("error"):
        print(json.dumps(result))
        sys.exit(1)

    _merge_identity_context(result, identity_context)
    try:
        saved_path = _save_result(result, os.path.join(os.getcwd(), "_retrieve"))
    except OSError as e:
        print(json.dumps({"error": True, "detail": str(e)}))
        sys.exit(1)
    print(json.dumps(_compact_summary(result, saved_path, biompin_fallback=biompin_code)))


def cmd_export(json_paths: list[str], output_dir: str) -> None:
    """Generate a CSV/XLSX/JSON ZIP by sending saved responses to /biom/export."""
    try:
        os.makedirs(output_dir, exist_ok=True)
    except OSError as e:
        print(json.dumps({"error": True, "detail": f"Could not create output directory: {e}"}))
        sys.exit(1)

    responses = []
    for p in json_paths:
        p = os.path.abspath(p)
        try:
            with open(p, encoding="utf-8") as f:
                responses.append({"json_data": json.load(f), "filename": os.path.basename(p)})
        except Exception as e:
            print(json.dumps({"error": True, "detail": f"Could not read {p}: {e}"}))
            sys.exit(1)

    payload = json.dumps({
        "responses": responses,
        "formats": ["csv", "xlsx", "json"],
    }).encode("utf-8")
    result = _request(
        "POST",
        f"{BASE_URL.rstrip('/')}/api/v1/biom/export",
        body=payload,
        content_type="application/json",
        binary=True,
    )

    if isinstance(result, dict) and result.get("error"):
        print(json.dumps(result))
        sys.exit(1)

    out_path = os.path.join(output_dir, "biomapi_export.zip")
    try:
        with open(out_path, "wb") as f:
            f.write(result)
    except OSError as e:
        print(json.dumps({"error": True, "detail": f"Could not save export: {e}"}))
        sys.exit(1)

    print(json.dumps({"export": os.path.abspath(out_path)}))


def cmd_usage() -> None:
    """Check current rate limit usage for the authenticated key or public IP."""
    result = _request("GET", f"{BASE_URL.rstrip('/')}/api/v1/biom/usage")
    print(json.dumps(result))
    if isinstance(result, dict) and result.get("error"):
        sys.exit(1)


def cmd_status() -> None:
    """Check lightweight API status."""
    result = _request("GET", f"{BASE_URL.rstrip('/')}/api/v1/status")
    print(json.dumps(result))
    if result.get("error"):
        sys.exit(1)


_HELP = """\
BiomAPI CLI: process biometry reports with Python. No external packages needed.

Usage:
  biomapi.py configure                     [--key <key>] [--openrouter-key <key>] [--url <url>] [--escrs-url <url>] [--show] [--clear]
  biomapi.py process <file> [<file2> ...]  [--no-pin] [--key <key>] [--openrouter-key <key>] [--escrs-url <url>]
  biomapi.py retrieve <biompin_or_url>     [--key <key>] [--escrs-url <url>]
  biomapi.py export <file.json> [<file2.json> ...] [--output <dir>]
  biomapi.py usage                         [--key <key>]
  biomapi.py status
  biomapi.py --help

Commands:
  configure    Save API keys to the config file (works on Windows, macOS, Linux).
               Run with no flags in your terminal for hidden key entry.
               Press Enter to keep a saved key or skip an optional key.
               Flags for controlled automation:
                 --key <key>         Set BIOMAPI_KEY
                 --openrouter-key <key>  Set OPENROUTER_API_KEY
                 --url <url>         Set BIOMAPI_URL (for self-hosted instances)
                 --escrs-url <url>   Set ESCRS_IOL_CALCULATOR_URL
                 --show              Show configuration sources without key values
                 --clear             Remove the config file
                 --clear-key         Remove only BIOMAPI_KEY from config
                 --clear-openrouter-key  Remove only OPENROUTER_API_KEY from config
                 --clear-gemini-key  Remove the retired GEMINI_API_KEY from config

  process      Extract biometry from PDF/PNG/JPG/JPEG/JSON.
               Each file must fit the server upload limit.
               Saves full JSON response next to each source file.
               Creates a BiomPIN by default. Use --no-pin to skip sharing.

  retrieve     Retrieve a saved result with a BiomPIN code.
               Saves full JSON to the current directory.

  export       Export saved JSON results to CSV, XLSX, and JSON files via the API.
               Requires network access. Output: biomapi_export.zip.

  usage        Show current rate-limit usage for your key or public IP.

  status       Show basic API status, deployment metadata, and db_id.

Options:
  --no-pin          Skip BiomPIN generation on process (default: generate)
  --key <key>       Override BIOMAPI_KEY (higher daily limits)
  --openrouter-key <k>  Override OPENROUTER_API_KEY (BYOK — separate biomai_byok bucket)
  --escrs-url <url> Override ESCRS_IOL_CALCULATOR_URL for generated links
  -h, --help        Show this help message

Environment variables:
  BIOMAPI_KEY      BiomAPI key for higher rate limits on all endpoints
  OPENROUTER_API_KEY   Your own OpenRouter API key (BYOK — separate biomai_byok bucket)
  BIOMAPI_URL      API base URL (default: https://biomapi.com)
  ESCRS_IOL_CALCULATOR_URL
                  ESCRS calculator base URL (default: https://iolcalculator.escrs.org)

Config file (~/.config/biomapi/config):
  Simple KEY=VALUE pairs. Same keys as environment variables.
  Run `python biomapi.py configure` to create/update it automatically.
  Prefer interactive configuration or environment variables so secrets do not
  appear in shell history. POSIX config files are restricted to the current user.
  Priority: CLI flags > env vars > config file

Access tiers:
  No key             Deployment-configured public quotas (per IP)
  BIOMAPI_KEY        Custom quota per user
  OPENROUTER_API_KEY     biomai_byok bucket (uses your OpenRouter credits)

Examples:
  python biomapi.py configure                     # interactive setup
  python biomapi.py configure --key biom_abc123   # set key directly
  python biomapi.py configure --show              # view current config
  python biomapi.py process report.pdf
  python biomapi.py process *.pdf --no-pin
  python biomapi.py retrieve lunar-rocket-731904
  python biomapi.py export biomapi-*.json --output ./exports
  python biomapi.py usage
  python biomapi.py status
"""


def _parse_args(args: list[str]) -> tuple[str, dict[str, str], list[str]]:
    shared = {"--key", "--openrouter-key", "--escrs-url"}
    allowed = {
        "configure": set(_SETTINGS_OPTIONS) | set(_CLEAR_OPTIONS) | {"--clear", "--show"},
        "process": shared | {"--no-pin"},
        "retrieve": shared,
        "export": shared | {"--output"},
        "usage": shared,
        "status": shared,
    }
    options = {}
    command = ""
    operands = []
    tokens = iter(args)
    for token in tokens:
        if token.startswith("-"):
            option, equals, value = token.partition("=")
            if option == "--gemini-key":
                _cli_error("--gemini-key is retired. Use --openrouter-key with an OpenRouter key.")
            if option == "--service-tier":
                _cli_error("--service-tier is retired. Each extraction costs one credit.")
            if option not in (allowed[command] if command else shared):
                # An unknown token can contain a key, including after an equals sign.
                _cli_error("Unknown or misplaced option. See biomapi.py --help.")
            if option in _SETTINGS_OPTIONS or option == "--output":
                if not equals:
                    value = next(tokens, "")
                if not value.strip() or value.startswith("-"):
                    _cli_error(f"{option} requires a value.")
                if option in {"--key", "--openrouter-key"}:
                    _validate_key(value)
                options[option] = value
            elif equals:
                _cli_error(f"{option} does not take a value.")
            else:
                options[option] = ""
        elif not command:
            if token not in allowed:
                _cli_error("Unknown command. See biomapi.py --help.")
            command = token
        else:
            if re.fullmatch(r"AIza[A-Za-z0-9_-]+", token):
                _cli_error("Unexpected Google API key. Use an OpenRouter key for BYOK.")
            operands.append(token)

    if not command:
        _cli_error("A command is required. See biomapi.py --help.")
    if command in {"process", "export"} and not operands:
        _cli_error(f"{command} requires at least one file.")
    if command == "retrieve" and len(operands) != 1:
        _cli_error("retrieve requires exactly one BiomPIN or URL.")
    if command in {"configure", "usage", "status"} and operands:
        _cli_error(f"Unexpected argument for {command}. See biomapi.py --help.")
    if command == "configure":
        actions = options.keys() - _SETTINGS_OPTIONS.keys()
        if (actions and actions != options.keys()) or (len(actions) > 1 and actions & {"--show", "--clear"}):
            _cli_error("Run configure separately to show, clear or save settings.")
    return command, options, operands


def main() -> None:
    global API_KEY, OPENROUTER_API_KEY, ESCRS_IOL_CALCULATOR_URL
    args = sys.argv[1:]
    if not args or args in (["-h"], ["--help"], ["help"]):
        print(_HELP)
        return

    command, options, operands = _parse_args(args)
    if command == "configure":
        cmd_configure(options)
        return

    if os.environ.get("GEMINI_API_KEY") or _config.get("GEMINI_API_KEY"):
        _cli_error(_GEMINI_MIGRATION)
    API_KEY = options.get("--key", API_KEY)
    OPENROUTER_API_KEY = options.get("--openrouter-key", OPENROUTER_API_KEY)
    ESCRS_IOL_CALCULATOR_URL = options.get("--escrs-url", ESCRS_IOL_CALCULATOR_URL)
    _validate_key(API_KEY)
    _validate_key(OPENROUTER_API_KEY)

    if command == "process":
        cmd_process(operands, "--no-pin" not in options)
    elif command == "retrieve":
        cmd_retrieve(operands[0])
    elif command == "export":
        cmd_export(operands, options.get("--output", os.getcwd()))
    elif command == "usage":
        cmd_usage()
    elif command == "status":
        cmd_status()


if __name__ == "__main__":
    main()
