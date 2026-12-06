"""Development tools: Laragon MySQL inspection/read-only queries and safe file reading."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import time as time_mod
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
import urllib.request

from mcp.server.fastmcp import FastMCP
import mysql.connector
from mysql.connector import Error as MySQLError
import ollama

from divisions.security import (
    PathAccessDeniedError,
    audit_logged,
    make_response,
    redact_secrets,
    validate_path,
)

MAX_QUERY_LIMIT = 20
MAX_FILE_LINES = 200
MAX_TREE_LINES = 200
MAX_TREE_DEPTH = 10
MAX_GIT_LINES = 200
MAX_COMMIT_DIFF_CHARS = 2000
GIT_TIMEOUT_SECONDS = 20
WEB_CHECK_TIMEOUT = 10
SSL_WARNING_DAYS = 14
IGNORED_TREE_NAMES = frozenset(
    {
        "build",
        ".dart_tool",
        ".venv",
        "__pycache__",
        "node_modules",
        "vendor",
        ".git",
        ".idea",
        ".gradle",
    }
)
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_$]+$")

FORBIDDEN_SQL_PATTERN = re.compile(
    r"\b(?:"
    r"DROP|DELETE|UPDATE|INSERT|ALTER|TRUNCATE|CREATE|REPLACE|"
    r"GRANT|REVOKE|CALL|EXEC|EXECUTE|SET|LOCK|UNLOCK|LOAD|"
    r"HANDLER|RENAME|PREPARE|DEALLOCATE"
    r")\b|\bINTO\s+(?:OUTFILE|DUMPFILE)\b",
    re.IGNORECASE,
)

_TRAILING_LIMIT_OFFSET_COMMA_RE = re.compile(
    r"\bLIMIT\s+(?P<offset>\d+)\s*,\s*(?P<count>\d+)\s*$",
    re.IGNORECASE,
)
_TRAILING_LIMIT_WITH_OFFSET_RE = re.compile(
    r"\bLIMIT\s+(?P<count>\d+)\s+OFFSET\s+(?P<offset>\d+)\s*$",
    re.IGNORECASE,
)
_TRAILING_LIMIT_SIMPLE_RE = re.compile(
    r"\bLIMIT\s+(?P<count>\d+)\s*$",
    re.IGNORECASE,
)


def _get_mysql_connection(database: str | None = None) -> mysql.connector.MySQLConnection:
    """Create a MySQL connection using .env settings (defaults to Laragon localhost/root)."""
    host = os.getenv("DB_HOST", "localhost") or "localhost"
    user = os.getenv("DB_USER", "root") or "root"
    password = os.getenv("DB_PASS", "")
    port_raw = os.getenv("DB_PORT", "3306") or "3306"
    try:
        port = int(port_raw)
    except ValueError:
        port = 3306

    conn_kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "connection_timeout": 5,
        "autocommit": False,
    }
    if database:
        conn_kwargs["database"] = database

    return mysql.connector.connect(**conn_kwargs)


def _format_mysql_error(
    exc: MySQLError,
    database: str | None = None,
    table: str | None = None,
) -> dict[str, Any]:
    """Translate MySQL errors into standardized MCP responses with actionable hints."""
    errno = getattr(exc, "errno", None)
    message = str(exc)

    if errno in (2002, 2003):
        hint = (
            "Tidak dapat terhubung ke MySQL lokal. Pastikan service MySQL di Laragon "
            "sudah dijalankan ('Start All') dan port DB_PORT sesuai."
        )
    elif errno == 1045:
        hint = (
            "Autentikasi MySQL ditolak. Periksa DB_USER dan DB_PASS pada file .env "
            "(default Laragon: user 'root' dengan password kosong)."
        )
    elif errno == 1049:
        hint = (
            f"Database '{database}' tidak ditemukan. Panggil list_laragon_databases() "
            "untuk melihat daftar database yang tersedia."
        )
    elif errno == 1146:
        hint = (
            f"Tabel '{table}' tidak ditemukan pada database '{database}'. "
            "Periksa kembali nama tabel atau jalankan SHOW TABLES via run_safe_select jika perlu."
        )
    else:
        hint = "Terjadi kesalahan MySQL. Periksa kembali parameter koneksi, nama database/tabel, atau sintaks query."

    return make_response(
        "error",
        {"mysql_errno": errno, "error": message},
        hint,
    )


def _serialize_value(value: Any) -> Any:
    """Convert MySQL driver types into JSON-serializable Python primitives."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (bytes, bytearray)):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return f"<bytes len={len(value)}>"
    if isinstance(value, set):
        return sorted(str(item) for item in value)
    return str(value)


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    """Serialize all column values in a result row dictionary."""
    return {str(key): _serialize_value(val) for key, val in row.items()}


def _strip_sql_literals(sql: str) -> str:
    """Replace quoted string literals with empty literals to avoid false positives."""
    out: list[str] = []
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch in ("'", '"'):
            quote = ch
            out.append("''")
            i += 1
            while i < length:
                cur = sql[i]
                if cur == "\\":
                    i += 2
                    continue
                if cur == quote:
                    if i + 1 < length and sql[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _validate_and_limit_select(query: str) -> str:
    """Validate that a query is a single read-only SELECT and enforce LIMIT <= 20."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Query tidak boleh kosong.")

    cleaned = query.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()

    if not cleaned:
        raise ValueError("Query tidak boleh kosong.")

    stripped = _strip_sql_literals(cleaned)

    if ";" in stripped:
        raise ValueError("Stacked query dengan ';' tidak diizinkan. Kirim hanya satu query SELECT.")

    if "--" in stripped or "/*" in stripped or "*/" in stripped or "#" in stripped:
        raise ValueError("Komentar SQL (--, /* */, #) tidak diizinkan demi keamanan.")

    if not re.match(r"^\s*SELECT\b", stripped, re.IGNORECASE):
        raise ValueError("Hanya query yang diawali kata kunci SELECT yang diizinkan.")

    forbidden_match = FORBIDDEN_SQL_PATTERN.search(stripped)
    if forbidden_match:
        keyword = forbidden_match.group(0).upper()
        raise ValueError(f"Kata kunci '{keyword}' dilarang. Hanya operasi baca (SELECT) yang diizinkan.")

    match = _TRAILING_LIMIT_OFFSET_COMMA_RE.search(cleaned)
    if match:
        offset = int(match.group("offset"))
        capped = min(int(match.group("count")), MAX_QUERY_LIMIT)
        return _TRAILING_LIMIT_OFFSET_COMMA_RE.sub(f"LIMIT {offset}, {capped}", cleaned)

    match = _TRAILING_LIMIT_WITH_OFFSET_RE.search(cleaned)
    if match:
        capped = min(int(match.group("count")), MAX_QUERY_LIMIT)
        offset = int(match.group("offset"))
        return _TRAILING_LIMIT_WITH_OFFSET_RE.sub(f"LIMIT {capped} OFFSET {offset}", cleaned)

    match = _TRAILING_LIMIT_SIMPLE_RE.search(cleaned)
    if match:
        capped = min(int(match.group("count")), MAX_QUERY_LIMIT)
        return _TRAILING_LIMIT_SIMPLE_RE.sub(f"LIMIT {capped}", cleaned)

    return f"{cleaned} LIMIT {MAX_QUERY_LIMIT}"


@audit_logged("list_laragon_databases")
def list_laragon_databases() -> dict[str, Any]:
    """Mengambil daftar database yang tersedia di server MySQL lokal Laragon."""
    conn: mysql.connector.MySQLConnection | None = None
    cursor = None
    try:
        conn = _get_mysql_connection()
        cursor = conn.cursor()
        cursor.execute("SHOW DATABASES")
        databases = sorted(str(row[0]) for row in cursor.fetchall())
        return make_response(
            "success",
            {"databases": databases, "count": len(databases)},
            "Gunakan nama database dari daftar ini untuk memanggil inspect_table_schema atau run_safe_select.",
        )
    except MySQLError as exc:
        return _format_mysql_error(exc)
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None and conn.is_connected():
            conn.close()


@audit_logged("inspect_table_schema")
def inspect_table_schema(database: str, table: str) -> dict[str, Any]:
    """Menampilkan struktur kolom, tipe data, nullable, dan key dari suatu tabel MySQL."""
    if not IDENTIFIER_PATTERN.fullmatch(database or ""):
        return make_response(
            "error",
            None,
            "Nama database tidak valid. Gunakan hanya huruf, angka, underscore (_), atau '$'.",
        )
    if not IDENTIFIER_PATTERN.fullmatch(table or ""):
        return make_response(
            "error",
            None,
            "Nama tabel tidak valid. Gunakan hanya huruf, angka, underscore (_), atau '$'.",
        )

    conn: mysql.connector.MySQLConnection | None = None
    cursor = None
    try:
        conn = _get_mysql_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT
                COLUMN_NAME AS column_name,
                COLUMN_TYPE AS data_type,
                IS_NULLABLE AS is_nullable,
                COLUMN_KEY AS column_key,
                COLUMN_DEFAULT AS column_default,
                EXTRA AS extra,
                COLUMN_COMMENT AS comment
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            ORDER BY ORDINAL_POSITION ASC
            """,
            (database, table),
        )
        rows = cursor.fetchall()
        if not rows:
            return make_response(
                "error",
                {"database": database, "table": table, "columns": []},
                (
                    f"Tabel '{table}' tidak ditemukan di database '{database}', "
                    "atau database tidak ada. Periksa dengan list_laragon_databases()."
                ),
            )

        columns = [_serialize_row(row) for row in rows]
        return make_response(
            "success",
            {
                "database": database,
                "table": table,
                "column_count": len(columns),
                "columns": columns,
            },
            "Struktur kolom berhasil diambil.",
        )
    except MySQLError as exc:
        return _format_mysql_error(exc, database=database, table=table)
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None and conn.is_connected():
            conn.close()


@audit_logged("run_safe_select")
def run_safe_select(database: str, query: str) -> dict[str, Any]:
    """Menjalankan query SELECT read-only pada database tertentu dengan batas maksimal LIMIT 20."""
    if not IDENTIFIER_PATTERN.fullmatch(database or ""):
        return make_response(
            "error",
            None,
            "Nama database tidak valid. Gunakan hanya huruf, angka, underscore (_), atau '$'.",
        )

    try:
        safe_query = _validate_and_limit_select(query)
    except ValueError as exc:
        return make_response(
            "error",
            {"original_query": query},
            str(exc),
        )

    conn: mysql.connector.MySQLConnection | None = None
    cursor = None
    try:
        conn = _get_mysql_connection(database=database)
        cursor = conn.cursor(dictionary=True)
        cursor.execute(safe_query)
        raw_rows = cursor.fetchmany(MAX_QUERY_LIMIT)
        rows = [_serialize_row(row) for row in raw_rows]
        return make_response(
            "success",
            {
                "database": database,
                "executed_query": safe_query,
                "row_count": len(rows),
                "max_limit": MAX_QUERY_LIMIT,
                "rows": rows,
            },
            "Query SELECT berhasil dieksekusi dengan batas maksimal 20 baris.",
        )
    except MySQLError as exc:
        return _format_mysql_error(exc, database=database)
    finally:
        if cursor is not None:
            cursor.close()
        if conn is not None and conn.is_connected():
            try:
                conn.rollback()
            except MySQLError:
                pass
            conn.close()


@audit_logged("read_project_file")
def read_project_file(file_path: str) -> dict[str, Any]:
    """Membaca isi file proyek dalam ALLOWED_DIRS (maks 200 baris) dengan redaksi rahasia otomatis."""
    try:
        resolved_path = validate_path(file_path)
    except PathAccessDeniedError as exc:
        return make_response(
            "error",
            {"file_path": file_path},
            f"{exc} Pastikan path berada di dalam ALLOWED_DIRS pada file .env.",
        )

    if not resolved_path.exists():
        return make_response(
            "error",
            {"file_path": str(resolved_path)},
            "File tidak ditemukan. Periksa kembali path file yang diminta.",
        )

    if not resolved_path.is_file():
        return make_response(
            "error",
            {"file_path": str(resolved_path)},
            "Path target adalah direktori, bukan file. Berikan path lengkap ke file.",
        )

    try:
        with resolved_path.open("rb") as bin_fh:
            sample = bin_fh.read(1024)
        if b"\x00" in sample:
            return make_response(
                "error",
                {"file_path": str(resolved_path)},
                "File terdeteksi sebagai file biner dan tidak dapat dibaca sebagai teks.",
            )

        lines: list[str] = []
        truncated = False
        with resolved_path.open("r", encoding="utf-8", errors="replace") as txt_fh:
            for idx, line in enumerate(txt_fh, start=1):
                if idx > MAX_FILE_LINES:
                    truncated = True
                    break
                lines.append(line)
    except OSError as exc:
        return make_response(
            "error",
            {"file_path": str(resolved_path)},
            f"Gagal membaca file: {exc}",
        )

    redacted_content = redact_secrets("".join(lines))
    hint = (
        f"Menampilkan {len(lines)} baris pertama (file dipotong pada batas {MAX_FILE_LINES} baris)."
        if truncated
        else "Seluruh isi file berhasil dibaca dengan redaksi rahasia aktif."
    )
    return make_response(
        "success",
        {
            "file_path": str(resolved_path),
            "lines_returned": len(lines),
            "max_lines": MAX_FILE_LINES,
            "truncated": truncated,
            "content": redacted_content,
        },
        hint,
    )


@audit_logged("get_project_tree")
def get_project_tree(dir_path: str, max_depth: int = 3) -> dict[str, Any]:
    """Memetakan struktur folder proyek sebagai pohon teks (maks 200 baris, folder sampah dilewati)."""
    try:
        root = validate_path(dir_path)
    except PathAccessDeniedError as exc:
        return make_response(
            "error",
            {"dir_path": dir_path},
            f"{exc} Pastikan path berada di dalam ALLOWED_DIRS pada file .env.",
        )

    if not root.is_dir():
        return make_response(
            "error",
            {"dir_path": str(root)},
            "Path tidak ditemukan atau bukan direktori. Berikan path folder yang valid.",
        )

    try:
        depth_limit = max(1, min(int(max_depth), MAX_TREE_DEPTH))
    except (TypeError, ValueError):
        depth_limit = 3

    lines: list[str] = [f"{root.name or str(root)}/"]
    truncated = False

    def walk(directory: Path, prefix: str, depth: int) -> None:
        nonlocal truncated
        if truncated:
            return
        try:
            entries = [e for e in os.scandir(directory) if e.name not in IGNORED_TREE_NAMES]
        except OSError as exc:
            lines.append(f"{prefix}[tidak dapat dibaca: {exc.__class__.__name__}]")
            return

        def is_real_dir(entry: os.DirEntry[str]) -> bool:
            try:
                return entry.is_dir(follow_symlinks=False)
            except OSError:
                return False

        entries.sort(key=lambda e: (not is_real_dir(e), e.name.lower()))
        for index, entry in enumerate(entries):
            if len(lines) >= MAX_TREE_LINES:
                truncated = True
                return
            last = index == len(entries) - 1
            connector = "└── " if last else "├── "
            is_dir = is_real_dir(entry)
            lines.append(f"{prefix}{connector}{entry.name}{'/' if is_dir else ''}")
            if is_dir and depth < depth_limit:
                walk(Path(entry.path), prefix + ("    " if last else "│   "), depth + 1)
                if truncated:
                    return

    walk(root, "", 1)

    hint = (
        f"Output dipotong pada {MAX_TREE_LINES} baris. Kecilkan max_depth atau tunjuk sub-folder tertentu."
        if truncated
        else f"Pohon folder (kedalaman maks {depth_limit}) berhasil dibuat."
    )
    return make_response(
        "success",
        {
            "dir_path": str(root),
            "max_depth": depth_limit,
            "line_count": len(lines),
            "truncated": truncated,
            "tree": "\n".join(lines),
        },
        hint,
    )


def _run_git(repo: Path, *git_args: str) -> subprocess.CompletedProcess[str]:
    """Run a read-only git command inside repo."""
    return subprocess.run(
        ["git", "--no-pager", "-c", "core.quotepath=off", *git_args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )


def _limit_lines(text: str, limit: int) -> tuple[str, bool]:
    all_lines = text.splitlines()
    if len(all_lines) > limit:
        return "\n".join(all_lines[:limit]), True
    return text.rstrip("\n"), False


@audit_logged("inspect_git_changes")
def inspect_git_changes(repo_path: str) -> dict[str, Any]:
    """Menampilkan git status --short dan git diff (fallback --staged), disensor dan maks 200 baris."""
    try:
        repo = validate_path(repo_path)
    except PathAccessDeniedError as exc:
        return make_response(
            "error",
            {"repo_path": repo_path},
            f"{exc} Pastikan path berada di dalam ALLOWED_DIRS pada file .env.",
        )

    if not repo.is_dir():
        return make_response(
            "error",
            {"repo_path": str(repo)},
            "Path tidak ditemukan atau bukan direktori.",
        )

    try:
        status_proc = _run_git(repo, "status", "--short")
        if status_proc.returncode != 0:
            return make_response(
                "error",
                {"repo_path": str(repo), "error": redact_secrets(status_proc.stderr.strip())},
                "Folder ini bukan repository Git atau git gagal dijalankan. Jalankan 'git init' atau pilih root repo yang benar.",
            )

        diff_source = "unstaged"
        diff_proc = _run_git(repo, "diff")
        if diff_proc.returncode == 0 and not diff_proc.stdout.strip():
            diff_source = "staged"
            diff_proc = _run_git(repo, "diff", "--staged")
        if diff_proc.returncode != 0:
            return make_response(
                "error",
                {"repo_path": str(repo), "error": redact_secrets(diff_proc.stderr.strip())},
                "Gagal menjalankan git diff.",
            )
    except FileNotFoundError:
        return make_response(
            "error",
            None,
            "Perintah 'git' tidak ditemukan di PATH. Instal Git for Windows dan pastikan ada di PATH client MCP.",
        )
    except subprocess.TimeoutExpired:
        return make_response(
            "error",
            {"repo_path": str(repo)},
            f"Git melebihi batas waktu {GIT_TIMEOUT_SECONDS} detik. Repo mungkin terlalu besar.",
        )

    status_text, status_truncated = _limit_lines(redact_secrets(status_proc.stdout), MAX_GIT_LINES)
    diff_text, diff_truncated = _limit_lines(redact_secrets(diff_proc.stdout), MAX_GIT_LINES)
    clean = not status_text.strip() and not diff_text.strip()

    hint = "Working tree bersih, tidak ada perubahan." if clean else (
        f"Diff bersumber dari perubahan {diff_source}."
        + (f" Output dipotong pada {MAX_GIT_LINES} baris." if (status_truncated or diff_truncated) else "")
    )
    return make_response(
        "success",
        {
            "repo_path": str(repo),
            "status": status_text,
            "diff_source": diff_source,
            "diff": diff_text,
            "status_truncated": status_truncated,
            "diff_truncated": diff_truncated,
        },
        hint,
    )


@audit_logged("draft_git_commit")
def draft_git_commit(project_path: str, model: str = "qwen2.5:1.5b") -> dict[str, Any]:
    """Menyusun draf Conventional Commit (judul + 2-3 poin deskripsi) dari git diff --staged via Ollama lokal."""
    try:
        repo = validate_path(project_path)
    except PathAccessDeniedError as exc:
        return make_response(
            "error",
            {"project_path": project_path},
            f"{exc} Pastikan path berada di dalam ALLOWED_DIRS pada file .env.",
        )

    if not repo.is_dir():
        return make_response(
            "error",
            {"project_path": str(repo)},
            "Path tidak ditemukan atau bukan direktori.",
        )

    try:
        diff_proc = _run_git(repo, "diff", "--staged", "--", ".", ":(exclude)uv.lock")
    except FileNotFoundError:
        return make_response(
            "error",
            None,
            "Perintah 'git' tidak ditemukan di PATH. Instal Git for Windows terlebih dahulu.",
        )
    except subprocess.TimeoutExpired:
        return make_response(
            "error",
            {"project_path": str(repo)},
            f"Git melebihi batas waktu {GIT_TIMEOUT_SECONDS} detik.",
        )

    if diff_proc.returncode != 0:
        return make_response(
            "error",
            {"project_path": str(repo), "error": redact_secrets(diff_proc.stderr.strip())},
            "Folder ini bukan repository Git atau gagal menjalankan git diff --staged.",
        )

    raw_diff = diff_proc.stdout.strip()
    if not raw_diff:
        return make_response(
            "error",
            {"project_path": str(repo)},
            "Tidak ada perubahan staged. Jalankan 'git add <file>' terlebih dahulu sebelum membuat draf commit.",
        )

    redacted_diff = redact_secrets(raw_diff)
    truncated = len(redacted_diff) > MAX_COMMIT_DIFF_CHARS
    diff_snippet = redacted_diff[:MAX_COMMIT_DIFF_CHARS]

    clean_model = (model or "qwen2.5:1.5b").strip() or "qwen2.5:1.5b"
    ollama_host = os.getenv("OLLAMA_HOST", "http://localhost:11434") or "http://localhost:11434"
    prompt = (
        "Buat 1 draf pesan Git commit berstandar Conventional Commits "
        "(pilih salah satu prefix: feat:, fix:, refactor:, chore:, docs:, test:) "
        "dengan format:\n"
        "<prefix>: <judul singkat>\n\n"
        "- <poin deskripsi 1>\n"
        "- <poin deskripsi 2>\n"
        "(maksimal 3 poin singkat dalam Bahasa Indonesia, tanpa markdown code block).\n\n"
        f"Git diff --staged:\n{diff_snippet}"
    )

    try:
        client = ollama.Client(host=ollama_host, timeout=45.0)
        chat_kwargs: dict[str, Any] = {
            "model": clean_model,
            "keep_alive": "60s",
            "messages": [
                {
                    "role": "system",
                    "content": "Anda adalah asisten developer yang menulis pesan Conventional Commits yang ringkas dan akurat.",
                },
                {"role": "user", "content": prompt},
            ],
        }
        if "qwen3" in clean_model.lower() or "r1" in clean_model.lower():
            chat_kwargs["think"] = False
        response = client.chat(**chat_kwargs)
        raw_draft = response.message.content if hasattr(response, "message") else response["message"]["content"]
    except Exception as exc:
        return make_response(
            "error",
            {"project_path": str(repo), "model": clean_model, "error": redact_secrets(str(exc))},
            f"Gagal menghubungi Ollama lokal ({ollama_host}). Pastikan service Ollama aktif dan model '{clean_model}' tersedia.",
        )

    draft = redact_secrets((raw_draft or "").strip())
    return make_response(
        "success",
        {
            "project_path": str(repo),
            "model": clean_model,
            "diff_chars_sent": len(diff_snippet),
            "diff_truncated": truncated,
            "draft_commit": draft,
        },
        "Draf pesan commit berhasil dibuat. Periksa kembali sebelum menjalankan git commit.",
    )


def _check_ssl_certificate(hostname: str, port: int) -> tuple[bool | None, str | None, int | None, str | None]:
    """Inspect TLS certificate expiry for hostname:port. Returns (valid, expires_iso, days_left, error)."""
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((hostname, port), timeout=WEB_CHECK_TIMEOUT) as sock:
            with ctx.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert()
        not_after = cert.get("notAfter") if cert else None
        if not not_after:
            return False, None, None, "Sertifikat SSL tidak memiliki field notAfter."
        expiry_dt = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        days_left = (expiry_dt - datetime.now(timezone.utc)).days
        return True, expiry_dt.isoformat(), days_left, None
    except Exception as exc:
        return False, None, None, str(exc)


@audit_logged("verify_web_deploy")
def verify_web_deploy(url: str) -> dict[str, Any]:
    """Memeriksa status HTTP (timeout 10 detik), waktu respons (ms), dan sisa masa berlaku SSL URL target."""
    clean_url = (url or "").strip()
    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return make_response(
            "error",
            {"url": url},
            "URL tidak valid. Gunakan URL lengkap dengan skema http:// atau https://.",
        )

    warnings: list[str] = []
    http_status: int | None = None
    start_ts = time_mod.perf_counter()
    req = urllib.request.Request(clean_url, method="GET", headers={"User-Agent": "my-local-agent/1.0"})

    try:
        with urllib.request.urlopen(req, timeout=WEB_CHECK_TIMEOUT) as resp:
            http_status = int(resp.status)
    except HTTPError as exc:
        http_status = int(exc.code)
    except (URLError, OSError, TimeoutError) as exc:
        elapsed_ms = round((time_mod.perf_counter() - start_ts) * 1000, 1)
        return make_response(
            "error",
            {"url": clean_url, "response_time_ms": elapsed_ms, "error": redact_secrets(str(exc))},
            "Gagal terhubung ke URL target dalam batas waktu 10 detik. Periksa koneksi internet, DNS, atau status server.",
        )

    elapsed_ms = round((time_mod.perf_counter() - start_ts) * 1000, 1)
    if http_status != 200:
        warnings.append(f"HTTP status bukan 200 (diterima: {http_status}).")

    ssl_valid: bool | None = None
    ssl_expires_at: str | None = None
    ssl_days_remaining: int | None = None

    if parsed.scheme == "https":
        port = parsed.port or 443
        ssl_valid, ssl_expires_at, ssl_days_remaining, ssl_err = _check_ssl_certificate(parsed.hostname, port)
        if ssl_err:
            warnings.append(f"Pemeriksaan SSL gagal: {ssl_err}")
        elif ssl_days_remaining is not None and ssl_days_remaining <= SSL_WARNING_DAYS:
            warnings.append(f"Sertifikat SSL akan habis dalam {ssl_days_remaining} hari ({ssl_expires_at}).")
    else:
        warnings.append("URL menggunakan HTTP tanpa enkripsi SSL/TLS.")

    hint = (
        "Peringatan terdeteksi: " + " ".join(warnings)
        if warnings
        else "Deploy web sehat (HTTP 200 dan sertifikat SSL aktif > 14 hari)."
    )
    return make_response(
        "success",
        {
            "url": clean_url,
            "http_status": http_status,
            "response_time_ms": elapsed_ms,
            "ssl_valid": ssl_valid,
            "ssl_expires_at": ssl_expires_at,
            "ssl_days_remaining": ssl_days_remaining,
            "warnings": warnings,
        },
        hint,
    )


def register_dev_tools(mcp: FastMCP) -> None:
    """Register all development division tools onto the FastMCP server instance."""
    mcp.tool()(get_project_tree)
    mcp.tool()(inspect_git_changes)
    mcp.tool()(draft_git_commit)
    mcp.tool()(verify_web_deploy)
    mcp.tool()(list_laragon_databases)
    mcp.tool()(inspect_table_schema)
    mcp.tool()(run_safe_select)
    mcp.tool()(read_project_file)
