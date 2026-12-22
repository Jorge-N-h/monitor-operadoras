#!/usr/bin/env python3
"""Monitor de cambios en sitios web de operadoras de telecomunicaciones en España.

Sin dependencias externas (solo biblioteca estándar de Python 3.10+).
- Descubre y registra TODAS las URLs de los sitemaps (incluyendo índices y .xml.gz).
- Detecta URLs nuevas y eliminadas de cada operadora.
- Descarga páginas en paralelo usando ETag / Last-Modified para acelerar revisiones.
- Compara texto visible limpio y resalta cambios relevantes (GB, €, roaming, países, TV, fibra, etc.).
- Genera informes HTML/Markdown y envía avisos por correo electrónico (SMTP).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime as dt
import difflib
import gzip
import hashlib
import html
import json
import os
import re
import smtplib
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

# Palabras clave relevantes para priorizar cambios en telecomunicaciones
IMPORTANT_KEYWORDS = re.compile(
    r"\b("
    r"roaming|pa[íi]s(?:es)?|extranjero|zona\s*[1234]|ue|uni[óo]n\s+europea|"
    r"gb|mb|tb|gbps|mbps|gigas?|megas?|ilimitad[oa]s?|"
    r"€|eur|euros?|precio|cuota|mes|iva|gratis|descuento|oferta|promo(?:ci[óo]n)?|"
    r"permanencia|penalizaci[óo]n|alta|instalaci[óo]n|"
    r"fibra|m[óo]vil|tarifa|l[íi]nea|tv|televisi[óo]n|canales|netflix|prime|max|disney|f[úu]tbol|"
    r"llamadas|sms|5g|4g|esim|multi\s?sim"
    r")\b",
    re.IGNORECASE,
)

# Etiquetas cuyo contenido no es texto visible útil
SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe", "canvas", "head"}
BLOCK_TAGS = {
    "p", "div", "li", "ul", "ol", "tr", "td", "th", "table",
    "h1", "h2", "h3", "h4", "h5", "h6", "br", "hr",
    "section", "article", "header", "footer", "main", "aside", "nav",
    "dt", "dd", "blockquote", "pre", "option", "caption", "figcaption",
}

# Detecta respuestas que son pantallas de verificación anti-bot en vez de la web real
BOT_CHECK_PATTERNS = re.compile(
    r"(human verification|gokuprops|x-amzn-waf|cf-challenge|checking your browser|just a moment\.\.\.)",
    re.IGNORECASE,
)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def classify_url(url: str) -> str:
    u = url.lower()
    if "roaming" in u or "extranjero" in u or "internacional" in u:
        return "roaming"
    if any(k in u for k in ("tarifa", "oferta", "promo", "paquete", "combinado", "convergente")):
        return "tarifas"
    if any(k in u for k in ("/tv", "television", "televisión", "canales", "futbol", "cine")):
        return "tv"
    if "fibra" in u or "adsl" in u or "internet" in u:
        return "fibra"
    if "movil" in u or "móvil" in u or "5g" in u or "esim" in u or "prepago" in u or "contrato" in u:
        return "movil"
    if any(k in u for k in ("ayuda", "asistencia", "faq", "soporte", "preguntas-frecuentes")):
        return "ayuda"
    if any(k in u for k in ("municipio", "cobertura/", "fibra-en-", "localidad")):
        return "municipios"
    if any(k in u for k in ("/blog", "/novedades", "/noticias", "/actualidad")):
        return "blog"
    if any(k in u for k in ("legal", "privacidad", "cookies", "condiciones", "aviso-legal")):
        return "legal"
    return "otros"


class VisibleTextExtractor(HTMLParser):
    """Extrae texto visible normalizado línea por línea desde HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []
        self._in_title = False
        self.title_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
        if t in SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and t in BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        if t in SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth == 0 and t in BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> tuple[str, str]:
        raw = "".join(self._chunks)
        lines: list[str] = []
        prev = None
        for line in raw.splitlines():
            clean = re.sub(r"\s+", " ", line).strip()
            if not clean:
                continue
            # Evitar líneas duplicadas consecutivas típicas de carruseles/iconos
            if clean == prev:
                continue
            lines.append(clean)
            prev = clean
        title = re.sub(r"\s+", " ", "".join(self.title_parts)).strip()
        return title, "\n".join(lines)


def extract_visible_text(raw_html: bytes, content_type: str = "") -> tuple[str, str]:
    charset = "utf-8"
    m = re.search(r"charset=([\w\-]+)", content_type or "", re.IGNORECASE)
    if m:
        charset = m.group(1)
    try:
        decoded = raw_html.decode(charset, errors="replace")
    except LookupError:
        decoded = raw_html.decode("utf-8", errors="replace")
    parser = VisibleTextExtractor()
    parser.feed(decoded)
    parser.close()
    return parser.get_text()


def http_get(
    url: str,
    user_agent: str,
    timeout: int = 20,
    etag: str | None = None,
    last_modified: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.5",
        "Accept-Encoding": "gzip",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            if hdrs.get("content-encoding", "").lower() == "gzip" or data[:2] == b"\x1f\x8b":
                try:
                    data = gzip.decompress(data)
                except OSError:
                    pass
            return resp.status, hdrs, data
    except urllib.error.HTTPError as exc:
        hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        body = b""
        try:
            body = exc.read()
            if hdrs.get("content-encoding", "").lower() == "gzip" or body[:2] == b"\x1f\x8b":
                try:
                    body = gzip.decompress(body)
                except OSError:
                    pass
        except Exception:
            pass
        return exc.code, hdrs, body


def local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def fetch_sitemap_recursive(
    sitemap_url: str,
    user_agent: str,
    timeout: int,
    visited: set[str],
    depth: int = 0,
    max_depth: int = 4,
) -> tuple[dict[str, str | None], list[str], list[str]]:
    """Devuelve (urls_con_lastmod, sub_sitemaps_leidos, errores)."""
    urls: dict[str, str | None] = {}
    sitemaps_ok: list[str] = []
    errors: list[str] = []

    if sitemap_url in visited or depth > max_depth:
        return urls, sitemaps_ok, errors
    visited.add(sitemap_url)

    try:
        status, _, data = http_get(sitemap_url, user_agent=user_agent, timeout=timeout)
    except Exception as exc:
        return urls, sitemaps_ok, [f"{sitemap_url}: {exc}"]

    if status != 200 or not data:
        return urls, sitemaps_ok, [f"{sitemap_url}: HTTP {status}"]

    # Algunos sitemaps vienen como .gz sin cabecera gzip
    if sitemap_url.lower().endswith(".gz") and data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except OSError:
            pass

    sitemaps_ok.append(sitemap_url)

    try:
        root = ET.fromstring(data)
        root_name = local_tag(root.tag)
        if root_name == "sitemapindex":
            child_sitemaps: list[str] = []
            for elem in root:
                if local_tag(elem.tag) == "sitemap":
                    for child in elem:
                        if local_tag(child.tag) == "loc" and child.text:
                            child_sitemaps.append(child.text.strip())
            for child_url in child_sitemaps:
                cu, cs, ce = fetch_sitemap_recursive(
                    child_url, user_agent, timeout, visited, depth + 1, max_depth
                )
                urls.update(cu)
                sitemaps_ok.extend(cs)
                errors.extend(ce)
        elif root_name == "urlset":
            for elem in root:
                if local_tag(elem.tag) == "url":
                    loc = None
                    lastmod = None
                    for child in elem:
                        cn = local_tag(child.tag)
                        if cn == "loc" and child.text:
                            loc = child.text.strip()
                        elif cn == "lastmod" and child.text:
                            lastmod = child.text.strip()
                    if loc and loc.startswith(("http://", "https://")):
                        urls[loc] = lastmod
        else:
            # Fallback regex si el XML tiene cabecera rara
            text = data.decode("utf-8", errors="replace")
            for m in re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", text):
                urls[m.strip()] = None
    except ET.ParseError:
        text = data.decode("utf-8", errors="replace")
        child_links = re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", text)
        if "<sitemapindex" in text.lower():
            for child_url in child_links:
                cu, cs, ce = fetch_sitemap_recursive(
                    child_url, user_agent, timeout, visited, depth + 1, max_depth
                )
                urls.update(cu)
                sitemaps_ok.extend(cs)
                errors.extend(ce)
        else:
            for loc in child_links:
                urls[loc.strip()] = None

    return urls, sitemaps_ok, errors


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS urls (
            url TEXT PRIMARY KEY,
            operator_id TEXT NOT NULL,
            operator_name TEXT NOT NULL,
            category TEXT NOT NULL,
            source_sitemap TEXT,
            sitemap_lastmod TEXT,
            active_in_sitemap INTEGER NOT NULL DEFAULT 1,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            last_checked_at TEXT,
            last_status INTEGER,
            etag TEXT,
            last_modified TEXT,
            title TEXT,
            content_hash TEXT,
            content_gz BLOB,
            error_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_urls_operator ON urls(operator_id);
        CREATE INDEX IF NOT EXISTS idx_urls_category ON urls(category);
        CREATE INDEX IF NOT EXISTS idx_urls_active ON urls(active_in_sitemap);

        CREATE TABLE IF NOT EXISTS changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            detected_at TEXT NOT NULL,
            operator_id TEXT NOT NULL,
            operator_name TEXT NOT NULL,
            url TEXT NOT NULL,
            category TEXT NOT NULL,
            change_type TEXT NOT NULL,
            important INTEGER NOT NULL DEFAULT 0,
            summary TEXT,
            diff_text TEXT
        );

        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            mode TEXT NOT NULL,
            urls_registered INTEGER DEFAULT 0,
            urls_checked INTEGER DEFAULT 0,
            changes_found INTEGER DEFAULT 0,
            errors_count INTEGER DEFAULT 0
        );
        """
    )
    conn.commit()
    return conn


def register_all_sitemaps(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    run_id: str,
    operator_filter: set[str] | None = None,
) -> dict[str, Any]:
    """Descubre y registra TODAS las URLs de los sitemaps configurados."""
    settings = config["settings"]
    ua = settings["user_agent"]
    timeout = settings["timeout_seconds"]
    now = utc_now_iso()

    stats: dict[str, Any] = {
        "operators": {},
        "new_urls": [],
        "removed_urls": [],
        "errors": [],
        "total_active": 0,
    }

    for op in config["operators"]:
        op_id = op["id"]
        op_name = op["name"]
        if operator_filter and op_id not in operator_filter:
            continue

        if not op.get("enabled", True):
            stats["operators"][op_id] = {
                "name": op_name,
                "enabled": False,
                "reason": op.get("disabled_reason", "Deshabilitada"),
                "sitemaps_read": 0,
                "urls_total": 0,
                "new": 0,
                "removed": 0,
            }
            continue

        print(f"[sitemap] Descubriendo URLs de {op_name}...", flush=True)
        discovered: dict[str, tuple[str | None, str]] = {}
        sitemaps_read = 0
        op_errors: list[str] = []

        # Asegurar que las URLs semilla también quedan registradas
        for seed in op.get("seed_urls", []):
            discovered[seed] = (None, "seed")

        visited: set[str] = set()
        for sm_url in op.get("sitemaps", []):
            found, ok_list, errs = fetch_sitemap_recursive(sm_url, ua, timeout, visited)
            sitemaps_read += len(ok_list)
            op_errors.extend(errs)
            for u, lm in found.items():
                if u not in discovered or lm:
                    discovered[u] = (lm, sm_url)

        existing_rows = conn.execute(
            "SELECT url, active_in_sitemap FROM urls WHERE operator_id = ?", (op_id,)
        ).fetchall()
        existing_map = {r["url"]: r["active_in_sitemap"] for r in existing_rows}
        had_previous = len(existing_map) > 0

        new_count = 0
        removed_count = 0

        for u, (lm, src) in discovered.items():
            cat = classify_url(u)
            if u not in existing_map:
                conn.execute(
                    """
                    INSERT INTO urls (
                        url, operator_id, operator_name, category, source_sitemap,
                        sitemap_lastmod, active_in_sitemap, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (u, op_id, op_name, cat, src, lm, now, now),
                )
                new_count += 1
                if had_previous:
                    stats["new_urls"].append((op_id, op_name, u, cat))
                    conn.execute(
                        """
                        INSERT INTO changes (
                            run_id, detected_at, operator_id, operator_name, url,
                            category, change_type, important, summary, diff_text
                        ) VALUES (?, ?, ?, ?, ?, ?, 'new_url', ?, ?, ?)
                        """,
                        (
                            run_id, now, op_id, op_name, u, cat,
                            1 if cat in {"roaming", "tarifas", "tv", "fibra", "movil"} else 0,
                            f"Nueva página detectada en el sitemap ({cat})",
                            f"+ {u}",
                        ),
                    )
            else:
                conn.execute(
                    """
                    UPDATE urls
                    SET active_in_sitemap = 1, last_seen_at = ?,
                        sitemap_lastmod = COALESCE(?, sitemap_lastmod),
                        category = ?
                    WHERE url = ?
                    """,
                    (now, lm, cat, u),
                )

        # Solo marcar eliminadas si el sitemap respondió correctamente (evita falsos positivos por error de red)
        if not op_errors and len(discovered) > len(op.get("seed_urls", [])):
            for old_url, was_active in existing_map.items():
                if was_active and old_url not in discovered:
                    conn.execute(
                        "UPDATE urls SET active_in_sitemap = 0 WHERE url = ?", (old_url,)
                    )
                    removed_count += 1
                    cat = classify_url(old_url)
                    stats["removed_urls"].append((op_id, op_name, old_url, cat))
                    conn.execute(
                        """
                        INSERT INTO changes (
                            run_id, detected_at, operator_id, operator_name, url,
                            category, change_type, important, summary, diff_text
                        ) VALUES (?, ?, ?, ?, ?, ?, 'removed_url', ?, ?, ?)
                        """,
                        (
                            run_id, now, op_id, op_name, old_url, cat,
                            1 if cat in {"roaming", "tarifas", "tv", "fibra", "movil"} else 0,
                            f"Página retirada del sitemap ({cat})",
                            f"- {old_url}",
                        ),
                    )

        conn.commit()
        stats["errors"].extend(op_errors)
        stats["operators"][op_id] = {
            "name": op_name,
            "enabled": True,
            "sitemaps_read": sitemaps_read,
            "urls_total": len(discovered),
            "new": new_count,
            "removed": removed_count,
            "errors": op_errors,
        }
        stats["total_active"] += len(discovered)
        print(
            f"  -> {op_name}: {len(discovered)} URLs registradas "
            f"(sitemaps={sitemaps_read}, nuevas={new_count}, retiradas={removed_count}, errores={len(op_errors)})",
            flush=True,
        )

    export_registered_urls(conn, config)
    return stats


def export_registered_urls(conn: sqlite3.Connection, config: dict[str, Any]) -> None:
    settings = config["settings"]
    rows = conn.execute(
        """
        SELECT operator_id, operator_name, category, url, sitemap_lastmod, active_in_sitemap,
               first_seen_at, last_seen_at, last_status, last_checked_at
        FROM urls
        WHERE active_in_sitemap = 1
        ORDER BY operator_name, category, url
        """
    ).fetchall()

    by_operator: dict[str, dict[str, Any]] = {}
    for r in rows:
        op_id = r["operator_id"]
        entry = by_operator.setdefault(
            op_id,
            {
                "operator_id": op_id,
                "operator_name": r["operator_name"],
                "total_urls": 0,
                "by_category": {},
                "urls": [],
            },
        )
        entry["total_urls"] += 1
        cat = r["category"]
        entry["by_category"][cat] = entry["by_category"].get(cat, 0) + 1
        entry["urls"].append(
            {
                "url": r["url"],
                "category": cat,
                "sitemap_lastmod": r["sitemap_lastmod"],
                "last_status": r["last_status"],
            }
        )

    json_path = Path(settings["urls_export_json"])
    json_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": utc_now_iso(),
        "total_urls": len(rows),
        "disabled_operators": [
            {"id": op["id"], "name": op["name"], "reason": op.get("disabled_reason", "")}
            for op in config["operators"]
            if not op.get("enabled", True)
        ],
        "operators": by_operator,
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    csv_path = Path(settings["urls_export_csv"])
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "operadora", "categoria", "url", "sitemap_lastmod",
            "ultimo_estado_http", "ultima_revision", "primera_vez_vista",
        ])
        for r in rows:
            writer.writerow([
                r["operator_name"], r["category"], r["url"], r["sitemap_lastmod"] or "",
                r["last_status"] or "", r["last_checked_at"] or "", r["first_seen_at"],
            ])


def build_clean_diff(old_text: str, new_text: str, max_lines: int = 25) -> tuple[str, int, int, bool]:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.unified_diff(old_lines, new_lines, lineterm="", n=1)
    changed_lines: list[str] = []
    added = 0
    removed = 0
    important = False

    for line in matcher:
        if line.startswith(("---", "+++", "@@")):
            continue
        if line.startswith("+"):
            added += 1
            changed_lines.append(line)
            if IMPORTANT_KEYWORDS.search(line):
                important = True
        elif line.startswith("-"):
            removed += 1
            changed_lines.append(line)
            if IMPORTANT_KEYWORDS.search(line):
                important = True

    if len(changed_lines) > max_lines:
        extra = len(changed_lines) - max_lines
        changed_lines = changed_lines[:max_lines] + [f"... ({extra} líneas más modificadas)"]

    return "\n".join(changed_lines), added, removed, important


def check_registered_urls(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    run_id: str,
    operator_filter: set[str] | None = None,
    category_filter: set[str] | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    settings = config["settings"]
    ua = settings["user_agent"]
    timeout = settings["timeout_seconds"]
    max_workers = settings["max_workers"]
    delay = settings.get("request_delay_seconds", 0.0)
    max_diff = settings.get("max_diff_lines_per_page", 25)

    query = "SELECT * FROM urls WHERE active_in_sitemap = 1"
    params: list[Any] = []
    if operator_filter:
        placeholders = ",".join("?" for _ in operator_filter)
        query += f" AND operator_id IN ({placeholders})"
        params.extend(sorted(operator_filter))
    if category_filter:
        placeholders = ",".join("?" for _ in category_filter)
        query += f" AND category IN ({placeholders})"
        params.extend(sorted(category_filter))
    # Priorizar roaming, tarifas, TV, fibra y móvil antes que el resto
    query += """
        ORDER BY CASE category
            WHEN 'roaming' THEN 1
            WHEN 'tarifas' THEN 2
            WHEN 'movil' THEN 3
            WHEN 'fibra' THEN 4
            WHEN 'tv' THEN 5
            WHEN 'ayuda' THEN 6
            ELSE 7
        END, url
    """
    if limit:
        query += f" LIMIT {int(limit)}"

    rows = conn.execute(query, params).fetchall()
    total = len(rows)
    print(f"[check] Revisando {total} URLs con {max_workers} hilos...", flush=True)

    lock = threading.Lock()
    stats = {
        "checked": 0,
        "unchanged_304": 0,
        "unchanged_hash": 0,
        "baseline_saved": 0,
        "modified": 0,
        "errors": 0,
        "bot_blocked": 0,
        "changes": [],
    }

    def fetch_one(row: sqlite3.Row) -> dict[str, Any]:
        if delay:
            time.sleep(delay)
        url = row["url"]
        try:
            status, hdrs, body = http_get(
                url,
                user_agent=ua,
                timeout=timeout,
                etag=row["etag"],
                last_modified=row["last_modified"],
            )
            return {"row": row, "status": status, "hdrs": hdrs, "body": body, "error": None}
        except Exception as exc:
            return {"row": row, "status": None, "hdrs": {}, "body": b"", "error": str(exc)}

    now = utc_now_iso()
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(fetch_one, row) for row in rows]
        for fut in concurrent.futures.as_completed(futures):
            res = fut.result()
            row = res["row"]
            url = row["url"]
            status = res["status"]
            hdrs = res["hdrs"]
            body = res["body"]
            err = res["error"]

            with lock:
                done += 1
                stats["checked"] += 1
                if done % 100 == 0 or done == total:
                    print(f"  progreso: {done}/{total} (cambios={stats['modified']}, errores={stats['errors']})", flush=True)

                if err is not None:
                    stats["errors"] += 1
                    conn.execute(
                        "UPDATE urls SET last_checked_at=?, error_count=error_count+1, last_error=? WHERE url=?",
                        (now, err[:500], url),
                    )
                    continue

                if status == 304:
                    stats["unchanged_304"] += 1
                    conn.execute(
                        "UPDATE urls SET last_checked_at=?, last_status=304, last_error=NULL WHERE url=?",
                        (now, url),
                    )
                    continue

                if status != 200 or not body:
                    snippet = body[:500].decode("utf-8", errors="replace") if body else ""
                    if status in (403, 405, 429) and (
                        "x-amzn-waf-action" in hdrs or BOT_CHECK_PATTERNS.search(snippet)
                    ):
                        stats["bot_blocked"] += 1
                        conn.execute(
                            "UPDATE urls SET last_checked_at=?, last_status=?, error_count=error_count+1, last_error=? WHERE url=?",
                            (now, status, f"HTTP {status} - Verificación anti-bot/CAPTCHA", url),
                        )
                    else:
                        stats["errors"] += 1
                        conn.execute(
                            "UPDATE urls SET last_checked_at=?, last_status=?, error_count=error_count+1, last_error=? WHERE url=?",
                            (now, status, f"HTTP {status}", url),
                        )
                    continue

                ctype = hdrs.get("content-type", "")
                if "html" not in ctype.lower() and ctype != "":
                    # Ignorar binarios/PDFs en este extractor de texto
                    conn.execute(
                        "UPDATE urls SET last_checked_at=?, last_status=200, last_error=NULL WHERE url=?",
                        (now, url),
                    )
                    continue

                # Comprobar que no es una página de CAPTCHA con HTTP 200
                preview = body[:2000].decode("utf-8", errors="replace")
                if BOT_CHECK_PATTERNS.search(preview):
                    stats["bot_blocked"] += 1
                    conn.execute(
                        "UPDATE urls SET last_checked_at=?, last_status=200, last_error=? WHERE url=?",
                        (now, "Página de verificación humana / CAPTCHA", url),
                    )
                    continue

                title, text = extract_visible_text(body, ctype)
                new_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
                new_gz = gzip.compress(text.encode("utf-8"), compresslevel=6)
                etag = hdrs.get("etag")
                last_mod = hdrs.get("last-modified")

                old_hash = row["content_hash"]
                if not old_hash:
                    stats["baseline_saved"] += 1
                    conn.execute(
                        """
                        UPDATE urls
                        SET last_checked_at=?, last_status=200, etag=?, last_modified=?,
                            title=?, content_hash=?, content_gz=?, error_count=0, last_error=NULL
                        WHERE url=?
                        """,
                        (now, etag, last_mod, title[:300], new_hash, new_gz, url),
                    )
                    continue

                if old_hash == new_hash:
                    stats["unchanged_hash"] += 1
                    conn.execute(
                        """
                        UPDATE urls
                        SET last_checked_at=?, last_status=200, etag=?, last_modified=?,
                            error_count=0, last_error=NULL
                        WHERE url=?
                        """,
                        (now, etag, last_mod, url),
                    )
                    continue

                # Hay cambios reales
                old_text = gzip.decompress(row["content_gz"]).decode("utf-8", errors="replace") if row["content_gz"] else ""
                diff_text, added, removed, important = build_clean_diff(old_text, text, max_lines=max_diff)
                if added == 0 and removed == 0:
                    stats["unchanged_hash"] += 1
                    conn.execute(
                        "UPDATE urls SET last_checked_at=?, last_status=200, content_hash=?, content_gz=?, last_error=NULL WHERE url=?",
                        (now, new_hash, new_gz, url),
                    )
                    continue

                if row["category"] in {"roaming", "tarifas", "movil", "fibra", "tv"}:
                    important = True

                summary = f"+{added} / -{removed} líneas modificadas"
                stats["modified"] += 1
                change_obj = {
                    "operator_id": row["operator_id"],
                    "operator_name": row["operator_name"],
                    "url": url,
                    "title": title,
                    "category": row["category"],
                    "change_type": "modified",
                    "important": important,
                    "summary": summary,
                    "diff_text": diff_text,
                }
                stats["changes"].append(change_obj)
                conn.execute(
                    """
                    INSERT INTO changes (
                        run_id, detected_at, operator_id, operator_name, url,
                        category, change_type, important, summary, diff_text
                    ) VALUES (?, ?, ?, ?, ?, ?, 'modified', ?, ?, ?)
                    """,
                    (
                        run_id, now, row["operator_id"], row["operator_name"], url,
                        row["category"], 1 if important else 0, summary, diff_text,
                    ),
                )
                conn.execute(
                    """
                    UPDATE urls
                    SET last_checked_at=?, last_status=200, etag=?, last_modified=?,
                        title=?, content_hash=?, content_gz=?, error_count=0, last_error=NULL
                    WHERE url=?
                    """,
                    (now, etag, last_mod, title[:300], new_hash, new_gz, url),
                )

            if done % 50 == 0:
                conn.commit()

    conn.commit()
    return stats


def render_reports(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    run_id: str,
    reg_stats: dict[str, Any] | None,
    check_stats: dict[str, Any] | None,
) -> tuple[str, str, int]:
    """Genera el resumen en Markdown y HTML para informes y correo electrónico."""
    settings = config["settings"]
    max_changes = settings.get("max_changes_in_email", 50)
    changes = conn.execute(
        """
        SELECT operator_name, url, category, change_type, important, summary, diff_text
        FROM changes
        WHERE run_id = ?
        ORDER BY important DESC, operator_name, category, url
        """,
        (run_id,),
    ).fetchall()

    now_human = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    total_changes = len(changes)
    shown = changes[:max_changes]

    # Markdown
    md_lines = [
        f"# Informe Monitor de Operadoras ({now_human})",
        "",
        f"- **Cambios detectados en esta ejecución:** {total_changes}",
    ]
    if reg_stats:
        md_lines.append(f"- **Total URLs activas registradas:** {reg_stats['total_active']}")
    if check_stats:
        md_lines.append(
            f"- **URLs revisadas:** {check_stats['checked']} "
            f"(sin cambios: {check_stats['unchanged_304'] + check_stats['unchanged_hash']}, "
            f"primera foto guardada: {check_stats['baseline_saved']}, "
            f"modificadas: {check_stats['modified']}, "
            f"bloqueadas anti-bot: {check_stats['bot_blocked']}, "
            f"errores: {check_stats['errors']})"
        )
    md_lines.append("")

    if not changes:
        md_lines.append("No se han detectado cambios en esta revisión.")
    else:
        for ch in shown:
            star = "⭐ " if ch["important"] else ""
            md_lines.append(f"## {star}[{ch['operator_name']}] ({ch['category']}) — {ch['summary']}")
            md_lines.append(f"- URL: {ch['url']}")
            if ch["diff_text"]:
                md_lines.append("```diff")
                md_lines.append(ch["diff_text"])
                md_lines.append("```")
            md_lines.append("")
        if total_changes > max_changes:
            md_lines.append(f"_... y {total_changes - max_changes} cambios más guardados en el informe completo._")

    md_content = "\n".join(md_lines)
    md_path = Path(settings["report_md_path"])
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(md_content, encoding="utf-8")

    # HTML
    parts = [
        "<!doctype html><html lang='es'><head><meta charset='utf-8'>",
        "<title>Cambios en operadoras</title>",
        "<style>",
        "body{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#f5f7fa;color:#1f2937;padding:20px;margin:0}",
        ".wrap{max-width:860px;margin:0 auto;background:#fff;border-radius:10px;padding:24px;box-shadow:0 1px 4px rgba(0,0,0,.08)}",
        "h1{margin-top:0;font-size:22px;color:#0f172a}",
        ".stats{background:#f1f5f9;padding:12px 16px;border-radius:8px;font-size:14px;margin-bottom:20px}",
        ".card{border:1px solid #e2e8f0;border-radius:8px;padding:14px;margin-bottom:14px}",
        ".card.imp{border-left:4px solid #f59e0b}",
        ".badge{display:inline-block;font-size:11px;font-weight:600;padding:2px 8px;border-radius:99px;background:#e0f2fe;color:#0369a1;margin-right:6px}",
        ".diff{background:#0f172a;color:#e2e8f0;padding:10px;border-radius:6px;font-family:ui-monospace,monospace;font-size:12px;overflow-x:auto;white-space:pre-wrap;margin-top:8px}",
        ".add{color:#4ade80}.rem{color:#f87171}",
        "</style></head><body><div class='wrap'>",
        f"<h1>📡 Monitor de Operadoras — {html.escape(now_human)}</h1>",
        f"<div class='stats'><b>Cambios detectados:</b> {total_changes}",
    ]
    if reg_stats:
        parts.append(f" &nbsp;|&nbsp; <b>URLs registradas:</b> {reg_stats['total_active']}")
    if check_stats:
        parts.append(
            f" &nbsp;|&nbsp; <b>Revisadas:</b> {check_stats['checked']} "
            f"&nbsp;|&nbsp; <b>Nuevas fotos base:</b> {check_stats['baseline_saved']} "
            f"&nbsp;|&nbsp; <b>Errores:</b> {check_stats['errors']}"
        )
    parts.append("</div>")

    if not changes:
        parts.append("<p>No se han detectado cambios en esta revisión.</p>")
    else:
        for ch in shown:
            cls = "card imp" if ch["important"] else "card"
            star = "⭐ " if ch["important"] else ""
            parts.append(f"<div class='{cls}'>")
            parts.append(
                f"<div><span class='badge'>{html.escape(ch['operator_name'])}</span>"
                f"<span class='badge'>{html.escape(ch['category'])}</span>"
                f"{star}<b>{html.escape(ch['summary'] or ch['change_type'])}</b></div>"
            )
            url_esc = html.escape(ch["url"])
            parts.append(f"<div style='font-size:13px;margin-top:4px'><a href='{url_esc}'>{url_esc}</a></div>")
            if ch["diff_text"]:
                diff_html_lines = []
                for dl in ch["diff_text"].splitlines():
                    esc = html.escape(dl)
                    if dl.startswith("+"):
                        diff_html_lines.append(f"<span class='add'>{esc}</span>")
                    elif dl.startswith("-"):
                        diff_html_lines.append(f"<span class='rem'>{esc}</span>")
                    else:
                        diff_html_lines.append(esc)
                parts.append("<div class='diff'>" + "\n".join(diff_html_lines) + "</div>")
            parts.append("</div>")

    parts.append(
        "<p style='font-size:12px;color:#64748b;margin-top:20px'>"
        "Nota: O2 (o2online.es) está excluida automáticamente porque protege su web con verificación humana (CAPTCHA de AWS WAF)."
        "</p></div></body></html>"
    )
    html_content = "\n".join(parts)
    html_path = Path(settings["report_html_path"])
    html_path.write_text(html_content, encoding="utf-8")

    return md_content, html_content, total_changes


def send_email(subject: str, md_body: str, html_body: str) -> bool:
    host = (os.environ.get("SMTP_HOST", "").strip() or "smtp.gmail.com")
    port = int((os.environ.get("SMTP_PORT", "").strip() or "587"))
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    to_addr = os.environ.get("EMAIL_TO", "").strip()
    from_addr = os.environ.get("EMAIL_FROM", user).strip()

    if not (user and password and to_addr):
        print("[email] SMTP no configurado (faltan SMTP_USER, SMTP_PASS o EMAIL_TO). No se envió correo.")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(md_body)
    msg.add_alternative(html_body, subtype="html")

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()
            smtp.login(user, password)
            smtp.send_message(msg)

    print(f"[email] Correo enviado correctamente a {to_addr}.")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor de cambios de operadoras en España")
    parser.add_argument("--config", default="config.json", help="Ruta al archivo config.json")
    parser.add_argument(
        "--mode",
        choices=["register", "check", "full"],
        default="full",
        help="register: solo registra URLs del sitemap; check: revisa contenido; full: ambos",
    )
    parser.add_argument("--operator", action="append", help="Filtrar por ID de operadora (repetible)")
    parser.add_argument("--category", action="append", help="Filtrar por categoría (roaming, tarifas, etc.)")
    parser.add_argument("--limit", type=int, help="Límite máximo de URLs a revisar en --mode check/full")
    parser.add_argument("--send-email", action="store_true", help="Enviar aviso por email si hay cambios")
    parser.add_argument("--always-email", action="store_true", help="Enviar email aunque no haya cambios")
    parser.add_argument("--test-email", action="store_true", help="Enviar un correo de prueba y salir")
    args = parser.parse_args()

    if args.test_email:
        ok = send_email(
            "Prueba: Monitor de operadoras configurado",
            "El envío de correos funciona correctamente.",
            "<h2>✅ El monitor de operadoras puede enviarte correos correctamente.</h2>",
        )
        return 0 if ok else 1

    config_path = Path(args.config)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    db_path = Path(config["settings"]["state_db_path"])
    conn = init_db(db_path)

    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    started = utc_now_iso()
    conn.execute(
        "INSERT INTO runs (run_id, started_at, mode) VALUES (?, ?, ?)",
        (run_id, started, args.mode),
    )
    conn.commit()

    op_filter = set(args.operator) if args.operator else None
    cat_filter = set(args.category) if args.category else None

    reg_stats = None
    check_stats = None

    if args.mode in ("register", "full"):
        reg_stats = register_all_sitemaps(conn, config, run_id, op_filter)

    if args.mode in ("check", "full"):
        check_stats = check_registered_urls(
            conn, config, run_id, op_filter, cat_filter, limit=args.limit
        )

    md_body, html_body, total_changes = render_reports(conn, config, run_id, reg_stats, check_stats)

    conn.execute(
        """
        UPDATE runs
        SET finished_at=?, urls_registered=?, urls_checked=?, changes_found=?, errors_count=?
        WHERE run_id=?
        """,
        (
            utc_now_iso(),
            reg_stats["total_active"] if reg_stats else 0,
            check_stats["checked"] if check_stats else 0,
            total_changes,
            (len(reg_stats["errors"]) if reg_stats else 0) + (check_stats["errors"] if check_stats else 0),
            run_id,
        ),
    )
    conn.commit()

    print(
        f"[resumen] Ejecución {run_id} terminada. Cambios: {total_changes}. "
        f"Informes: {config['settings']['report_html_path']} y {config['settings']['report_md_path']}"
    )

    if (args.send_email and total_changes > 0) or args.always_email:
        subject = f"🔔 Monitor Operadoras: {total_changes} cambio(s) detectado(s)"
        send_email(subject, md_body, html_body)

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
