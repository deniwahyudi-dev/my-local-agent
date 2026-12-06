"""Memory division: persistent per-project developer notes in data/dev_notes.json."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
from typing import Any

from mcp.server.fastmcp import FastMCP

from divisions.security import PROJECT_ROOT, audit_logged, make_response, redact_secrets

DATA_DIR = PROJECT_ROOT / "data"
NOTES_FILE = DATA_DIR / "dev_notes.json"
MAX_TITLE_LENGTH = 120
MAX_CONTENT_LENGTH = 5000
_NOTES_LOCK = threading.Lock()


def _sanitize_project_name(name: str) -> str:
    """Lowercase and keep only a-z, 0-9, dash, underscore."""
    return re.sub(r"[^a-z0-9_-]", "", (name or "").strip().lower())


def _load_notes() -> dict[str, list[dict[str, Any]]]:
    if not NOTES_FILE.exists():
        return {}
    raw = NOTES_FILE.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _save_notes(notes: dict[str, list[dict[str, Any]]]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_file = NOTES_FILE.with_suffix(".json.tmp")
    tmp_file.write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_file, NOTES_FILE)


@audit_logged("save_dev_note")
def save_dev_note(project_name: str, title: str, content: str) -> dict[str, Any]:
    """Menyimpan catatan teknis/arsitektur proyek. Judul yang sama akan diperbarui."""
    project = _sanitize_project_name(project_name)
    if not project:
        return make_response(
            "error",
            None,
            "project_name tidak valid. Gunakan huruf, angka, dash (-), atau underscore (_).",
        )
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if not clean_title or not clean_content:
        return make_response("error", None, "title dan content tidak boleh kosong.")
    if len(clean_title) > MAX_TITLE_LENGTH:
        return make_response("error", None, f"title melebihi {MAX_TITLE_LENGTH} karakter.")
    if len(clean_content) > MAX_CONTENT_LENGTH:
        return make_response("error", None, f"content melebihi {MAX_CONTENT_LENGTH} karakter. Ringkas catatan Anda.")

    entry = {
        "title": clean_title,
        "content": redact_secrets(clean_content),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        with _NOTES_LOCK:
            notes = _load_notes()
            project_notes = notes.setdefault(project, [])
            updated = False
            for index, existing in enumerate(project_notes):
                if str(existing.get("title", "")).lower() == clean_title.lower():
                    project_notes[index] = entry
                    updated = True
                    break
            if not updated:
                project_notes.append(entry)
            _save_notes(notes)
    except (OSError, json.JSONDecodeError) as exc:
        return make_response(
            "error",
            None,
            f"Gagal menyimpan catatan ({exc}). Periksa file data/dev_notes.json (mungkin rusak atau terkunci).",
        )

    return make_response(
        "success",
        {"project": project, "title": clean_title, "action": "updated" if updated else "created", "total_notes": len(project_notes)},
        "Catatan tersimpan. Gunakan read_dev_notes untuk membacanya kembali.",
    )


@audit_logged("read_dev_notes")
def read_dev_notes(project_name: str) -> dict[str, Any]:
    """Membaca semua catatan teknis/arsitektur yang tersimpan untuk sebuah proyek."""
    project = _sanitize_project_name(project_name)
    if not project:
        return make_response(
            "error",
            None,
            "project_name tidak valid. Gunakan huruf, angka, dash (-), atau underscore (_).",
        )
    try:
        with _NOTES_LOCK:
            notes = _load_notes()
    except (OSError, json.JSONDecodeError) as exc:
        return make_response(
            "error",
            None,
            f"Gagal membaca catatan ({exc}). File data/dev_notes.json mungkin rusak.",
        )

    project_notes = notes.get(project, [])
    if not project_notes:
        return make_response(
            "success",
            {"project": project, "count": 0, "notes": []},
            f"Belum ada catatan untuk proyek '{project}'. Gunakan save_dev_note untuk menambahkan.",
        )
    return make_response(
        "success",
        {"project": project, "count": len(project_notes), "notes": project_notes},
        "Catatan proyek berhasil dibaca. Patuhi aturan teknis ini saat menulis kode.",
    )


def register_memory_tools(mcp: FastMCP) -> None:
    """Register memory division tools onto the FastMCP server instance."""
    mcp.tool()(save_dev_note)
    mcp.tool()(read_dev_notes)
