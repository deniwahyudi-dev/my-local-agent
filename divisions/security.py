"""Security guardrails: path sandboxing, secret redaction, and JSONL audit logging."""

from __future__ import annotations

from datetime import datetime, timezone
import functools
import inspect
import json
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Callable, Literal, TypeVar

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"
AUDIT_LOG_FILE = PROJECT_ROOT / "audit.jsonl"

load_dotenv(dotenv_path=ENV_FILE, override=False)

DEFAULT_ALLOWED_DIRS: list[str] = [r"D:\Projects", r"C:\laragon\www"]
MAX_AUDIT_ARG_LENGTH = 500
_AUDIT_LOCK = threading.Lock()

_F = TypeVar("_F", bound=Callable[..., Any])

_SENSITIVE_KEY_TOKENS = (
    "PASSWORD",
    "PASSWD",
    "DB_PASS",
    "APP_KEY",
    "API_KEY",
    "APIKEY",
    "SECRET",
    "TOKEN",
    "PRIVATE_KEY",
    "ACCESS_KEY",
    "CREDENTIAL",
    "AUTH_KEY",
    "CLIENT_SECRET",
    "ENCRYPTION_KEY",
    "SIGNING_KEY",
    "DATABASE_URL",
    "DSN",
)
_SENSITIVE_KEY_PATTERN = "|".join(_SENSITIVE_KEY_TOKENS)

# .env-style lines: KEY=VALUE or export KEY=VALUE
_ENV_LINE_RE = re.compile(
    rf"^(?P<prefix>[+\- \t]?[ \t]*(?:export[ \t]+)?[A-Za-z0-9_]*(?:{_SENSITIVE_KEY_PATTERN})[A-Za-z0-9_]*[ \t]*=[ \t]*)(?P<value>.*)$",
    re.IGNORECASE | re.MULTILINE,
)

# JSON / YAML style: "api_key": "value" or api_key: "value"
_STRUCTURED_KV_RE = re.compile(
    rf'(?P<prefix>(?:"|\')?[A-Za-z0-9_.-]*(?:{_SENSITIVE_KEY_PATTERN})[A-Za-z0-9_.-]*(?:"|\')?\s*:\s*)(?P<quote>"|\')(?P<value>[^"\'\r\n]+)(?P=quote)',
    re.IGNORECASE,
)

# PHP array style: 'password' => 'value'
_PHP_ARRAY_KV_RE = re.compile(
    rf'(?P<prefix>(?:"|\')[A-Za-z0-9_.-]*(?:{_SENSITIVE_KEY_PATTERN})[A-Za-z0-9_.-]*(?:"|\')\s*=>\s*)(?P<quote>"|\')(?P<value>[^"\'\r\n]+)(?P=quote)',
    re.IGNORECASE,
)

# Bearer tokens and common API key prefixes
_BEARER_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-~+/]+=*", re.IGNORECASE)
_COMMON_SECRET_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,})\b"
)


class PathAccessDeniedError(PermissionError):
    """Raised when a target path falls outside ALLOWED_DIRS."""


def log_stderr(message: str) -> None:
    """Write a timestamped diagnostic message to stderr (never stdout)."""
    timestamp = datetime.now(timezone.utc).isoformat()
    sys.stderr.write(f"[{timestamp}] {message}\n")
    sys.stderr.flush()


def make_response(
    status: Literal["success", "error"],
    data: Any = None,
    hint: str = "",
) -> dict[str, Any]:
    """Build the standardized MCP tool response dictionary."""
    return {
        "status": status,
        "data": data,
        "hint": hint,
    }


def get_allowed_dirs() -> list[Path]:
    """Return resolved allowed root directories from ALLOWED_DIRS or defaults."""
    raw = os.getenv("ALLOWED_DIRS", "").strip()
    entries = [
        item.strip().strip('"').strip("'")
        for item in re.split(r"[,;]", raw)
        if item.strip()
    ]
    if not entries:
        entries = list(DEFAULT_ALLOWED_DIRS)

    resolved_dirs: list[Path] = []
    for entry in entries:
        try:
            resolved_dirs.append(Path(entry).expanduser().resolve(strict=False))
        except OSError as exc:
            log_stderr(f"Invalid ALLOWED_DIRS entry '{entry}': {exc}")

    if not resolved_dirs:
        return [Path(p).resolve(strict=False) for p in DEFAULT_ALLOWED_DIRS]
    return resolved_dirs


def validate_path(target_path: str) -> Path:
    """Validate that target_path resolves inside one of ALLOWED_DIRS."""
    if not isinstance(target_path, str) or not target_path.strip():
        raise PathAccessDeniedError("Path target kosong atau tidak valid.")
    if "\x00" in target_path:
        raise PathAccessDeniedError("Path target mengandung karakter NUL yang tidak diizinkan.")

    try:
        resolved_target = Path(target_path.strip()).expanduser().resolve(strict=False)
    except OSError as exc:
        raise PathAccessDeniedError(f"Path target tidak dapat di-resolve: {exc}") from exc

    allowed_dirs = get_allowed_dirs()
    for allowed_dir in allowed_dirs:
        if resolved_target.is_relative_to(allowed_dir):
            return resolved_target

    allowed_display = ", ".join(str(d) for d in allowed_dirs)
    raise PathAccessDeniedError(
        f"Akses ditolak: '{resolved_target}' berada di luar folder yang diizinkan ({allowed_display})."
    )


def _replace_env_secret(match: re.Match[str]) -> str:
    """Redact non-empty .env assignment values while preserving empty defaults."""
    prefix = match.group("prefix")
    raw_value = match.group("value").strip()
    if not raw_value or raw_value in ('""', "''"):
        return match.group(0)
    if raw_value.startswith("#"):
        return match.group(0)
    return f"{prefix}[REDACTED]"


def _replace_kv_secret(match: re.Match[str]) -> str:
    """Redact quoted values in structured key-value pairs."""
    quote = match.group("quote")
    return f"{match.group('prefix')}{quote}[REDACTED]{quote}"


def redact_secrets(text: str) -> str:
    """Mask sensitive .env values, structured credentials, and known token patterns."""
    if not text:
        return text

    redacted = _ENV_LINE_RE.sub(_replace_env_secret, text)
    redacted = _STRUCTURED_KV_RE.sub(_replace_kv_secret, redacted)
    redacted = _PHP_ARRAY_KV_RE.sub(_replace_kv_secret, redacted)
    redacted = _BEARER_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _COMMON_SECRET_PREFIX_RE.sub("[REDACTED]", redacted)
    return redacted


def _sanitize_audit_value(value: Any) -> Any:
    """Recursively sanitize tool arguments before writing to audit.jsonl."""
    if isinstance(value, str):
        cleaned = redact_secrets(value)
        if len(cleaned) > MAX_AUDIT_ARG_LENGTH:
            return cleaned[:MAX_AUDIT_ARG_LENGTH] + "...[truncated]"
        return cleaned
    if isinstance(value, dict):
        return {str(k): _sanitize_audit_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_audit_value(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_secrets(str(value))


def log_audit(
    tool_name: str,
    args: dict[str, Any] | None,
    status: str,
    detail: str | None = None,
) -> None:
    """Append an execution record to audit.jsonl safely."""
    entry: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tool": tool_name,
        "args": _sanitize_audit_value(args or {}),
        "status": status,
    }
    if detail:
        entry["detail"] = redact_secrets(detail)

    try:
        line = json.dumps(entry, ensure_ascii=False)
        with _AUDIT_LOCK:
            AUDIT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with AUDIT_LOG_FILE.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError as exc:
        log_stderr(f"Gagal menulis ke audit.jsonl: {exc}")


def audit_logged(tool_name: str | None = None) -> Callable[[_F], _F]:
    """Decorator that records every tool call and catches unexpected exceptions."""

    def decorator(func: _F) -> _F:
        sig = inspect.signature(func)
        resolved_name = tool_name or func.__name__

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                bound = sig.bind_partial(*args, **kwargs)
                bound.apply_defaults()
                captured_args = dict(bound.arguments)
            except Exception:
                captured_args = {"args": list(args), "kwargs": dict(kwargs)}

            try:
                result = func(*args, **kwargs)
            except Exception as exc:
                log_audit(resolved_name, captured_args, "error", detail=str(exc))
                log_stderr(f"Unhandled error in tool '{resolved_name}': {exc}")
                return make_response(
                    "error",
                    None,
                    f"Terjadi kesalahan tak terduga pada tool '{resolved_name}': {exc}",
                )

            status = (
                str(result.get("status", "success"))
                if isinstance(result, dict)
                else "success"
            )
            detail = (
                str(result.get("hint", ""))
                if isinstance(result, dict) and status == "error"
                else None
            )
            log_audit(resolved_name, captured_args, status, detail=detail)
            return result

        return wrapper  # type: ignore[return-value]

    return decorator
