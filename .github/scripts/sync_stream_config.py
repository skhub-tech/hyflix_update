#!/usr/bin/env python3
"""Sync MovieBox H5 stream config from morphe-patches and run a live 1080p health check."""

from __future__ import annotations

import json
import os
import re
import socket
import ssl
import sys
import urllib.parse
import urllib.request
from pathlib import Path

CONFIG_PATH = Path("app_config.json")
PUBLISHED_HEADERS_URL = (
    "https://raw.githubusercontent.com/hxreborn/morphe-patches/"
    "moviebox-headers/moviebox-headers.json"
)
UPSTREAM_REFS = ("dev", "main")
FILES_REL = "extensions/moviebox/src/main/java/hx/source/WebsiteFiles.java"
BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
TEST_SUBJECT_ID = "892145080713338392"  # Scene [Hindi]
HEADER_NAME_RE = re.compile(r"^x-[a-z0-9-]{1,40}$")
HEADER_VALUE_RE = re.compile(r"^[\x20-\x7e\xa0]{1,200}$")


def fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "hyflix-config-sync"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read().decode("utf-8")


def fetch_upstream(rel_path: str) -> tuple[str, str]:
    last_err: Exception | None = None
    for ref in UPSTREAM_REFS:
        url = f"https://raw.githubusercontent.com/hxreborn/morphe-patches/{ref}/{rel_path}"
        try:
            return fetch_text(url), ref
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    raise RuntimeError(f"Failed to fetch {rel_path}: {last_err}")


def _extract_java_const(src: str, name: str) -> str | None:
    m = re.search(rf'String\s+{re.escape(name)}\s*=\s*"([^"]+)";', src)
    return m.group(1) if m else None


def fetch_published_headers() -> dict[str, str]:
    data = json.loads(fetch_text(PUBLISHED_HEADERS_URL))
    if not isinstance(data, dict) or not data or len(data) > 10:
        raise ValueError(f"Unexpected moviebox-headers.json payload: {data!r}")
    headers: dict[str, str] = {}
    for k, v in data.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError(f"Non-string header entry: {k!r}={v!r}")
        if not HEADER_NAME_RE.match(k) or not HEADER_VALUE_RE.match(v):
            raise ValueError(f"Disallowed header entry: {k!r}={v!r}")
        headers[k] = v
    return headers


def parse_site_config(files_src: str) -> tuple[str, str]:
    fallback_site = _extract_java_const(files_src, "FALLBACK_SITE")
    fallback_origin = _extract_java_const(files_src, "FALLBACK_PLAY_ORIGIN")
    if not fallback_site or not fallback_origin:
        raise ValueError(
            f"Missing constants: site={bool(fallback_site)} origin={bool(fallback_origin)}"
        )

    site = fallback_site.strip().rstrip("/")
    parsed_site = urllib.parse.urlparse(site)
    if parsed_site.scheme not in ("http", "https") or not parsed_site.netloc:
        raise ValueError(f"Invalid FALLBACK_SITE: {fallback_site!r}")

    origin_clean = fallback_origin.strip()
    parsed_origin = urllib.parse.urlparse(origin_clean)
    play_host = parsed_origin.netloc if parsed_origin.netloc else origin_clean.strip("/")
    if not play_host or "/" in play_host:
        raise ValueError(f"Invalid FALLBACK_PLAY_ORIGIN: {fallback_origin!r}")

    return site, play_host


def compute_detail_url(subject_id: str, site: str) -> str:
    n = int(subject_id)
    chars: list[str] = []
    while n > 0:
        chars.append(BASE62[n % 62])
        n //= 62
    return f"{site}/detail/" + "".join(chars)


def health_check(stream_cfg: dict[str, object]) -> tuple[str, str]:
    site = str(stream_cfg["website_domain"])
    host = str(stream_cfg["website_play_host"])
    headers = dict(stream_cfg["website_headers"])  # type: ignore[arg-type]
    referer = compute_detail_url(TEST_SUBJECT_ID, site)
    path = f"/wefeed-h5api-bff/subject/play?subjectId={TEST_SUBJECT_ID}&se=0&ep=0"

    lines = [
        f"GET {path} HTTP/1.0",
        f"Host: {host}",
        "Accept: application/json",
        f"Referer: {referer}",
    ]
    for k, v in headers.items():
        lines.append(f"{k}: {v}")
    payload = ("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1")

    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=10) as raw_sock:
            with ctx.wrap_socket(raw_sock, server_hostname=host) as ss:
                ss.settimeout(10)
                ss.sendall(payload)
                buf = bytearray()
                while True:
                    chunk = ss.recv(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > 256 * 1024:
                        break
    except Exception as exc:  # noqa: BLE001
        return "GEO_BLOCKED", f"Network/TLS error from runner ({host}): {exc}"

    raw_text = bytes(buf).decode("iso-8859-1", errors="replace")
    head, sep, body_raw = raw_text.partition("\r\n\r\n")
    if not sep:
        return "GEO_BLOCKED", f"Empty/non-HTTP answer from {host}"

    status_line = head.splitlines()[0] if head else ""
    if " 403 " in status_line or " 451 " in status_line:
        return "GEO_BLOCKED", f"Runner received {status_line} (likely region block)"
    if " 200 " not in status_line:
        return "DEGRADED", f"Unexpected HTTP status from {host}: {status_line}"

    try:
        data = json.loads(body_raw.encode("iso-8859-1").decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return "DEGRADED", f"Invalid JSON from {host}: {exc}"

    streams = (data.get("data") or {}).get("streams") or []
    if not streams:
        return "DEGRADED", f"HTTP 200 with 0 streams for subjectId={TEST_SUBJECT_ID} ({data.get('message')})"

    full_hd = [
        s for s in streams
        if int(s.get("resolutions") or 0) >= 1080
        and int(s.get("duration") or 0) > 900
        and "/preview/" not in str(s.get("url") or "")
    ]
    summary = [f"{s.get('resolutions')}p/{s.get('duration')}s" for s in streams]
    if full_hd:
        return "OK", f"Full-length 1080p+ verified: {', '.join(summary)}"
    return "DEGRADED", f"No full-length 1080p+ stream found: {', '.join(summary)}"


def write_output(name: str, value: str) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if out_file:
        with open(out_file, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def main() -> int:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    current_stream = dict(cfg.get("stream_config") or {})
    default_viewers = current_stream.get("viewer_addresses") or [
        "0.0.0.0:443",
        "145.112.0.10:443",
        "53.128.0.10:443",
        "83.48.0.10:443",
    ]

    try:
        headers = fetch_published_headers()
        files_src, files_ref = fetch_upstream(FILES_REL)
        site, play_host = parse_site_config(files_src)
    except Exception as exc:  # noqa: BLE001
        print(f"PARSE_ERROR: {exc}")
        write_output("changed", "false")
        write_output("health_status", "PARSE_ERROR")
        write_output("health_detail", str(exc).replace("\n", " ")[:400])
        return 0

    new_stream = {
        "website_domain": site,
        "website_play_host": play_host,
        "website_headers": headers,
        "viewer_addresses": default_viewers,
    }

    changed = new_stream != current_stream
    print(f"Upstream: moviebox-headers.json + WebsiteFiles({files_ref})")
    print(f"Config changed: {changed}")

    health_status, health_detail = health_check(new_stream)
    print(f"Health check [{health_status}]: {health_detail}")

    # Only auto-write when config changed AND health check did not prove the new config broken.
    if changed and health_status != "DEGRADED":
        cfg["stream_config"] = new_stream
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        print("Updated app_config.json")
    elif changed:
        print("Skipped writing app_config.json because new config returned DEGRADED")

    write_output("changed", "true" if (changed and health_status != "DEGRADED") else "false")
    write_output("health_status", health_status)
    write_output("health_detail", health_detail.replace("\n", " ")[:400])
    return 0


if __name__ == "__main__":
    sys.exit(main())
