"""Media & local LLM division: Ollama local inference, WhatsApp ops parsing, and YouTube metadata/subtitles."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import re
from typing import Any
from urllib.parse import urlparse
import urllib.request

from mcp.server.fastmcp import FastMCP
import ollama
import yt_dlp

from divisions.assistant import add_schedule, record_transaction
from divisions.security import audit_logged, make_response, redact_secrets

DEFAULT_OLLAMA_HOST = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "qwen3.5:4b"
OLLAMA_KEEP_ALIVE = "2m"
MAX_DESC_CHARS = 1500
MAX_TRANSCRIPT_CHARS = 3000
VALID_OPS_TYPES = ("schedule", "finance", "both")
VALID_FINANCE_TYPES = ("income", "expense")
WIB = timezone(timedelta(hours=7))
_HARI_ID = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")

_SYSTEM_INSTRUCTION = (
    "Anda adalah asisten lokal yang ringkas, jelas, dan akurat dalam Bahasa Indonesia. "
    "Jawab langsung ke inti permasalahan. Jika tugas terlalu berat, membutuhkan penalaran mendalam, "
    "atau di luar kemampuan model lokal, awali jawaban Anda tepat dengan '[ESCALATE]' "
    "diikuti alasan singkat."
)


def _get_ollama_client() -> ollama.Client:
    host = os.getenv("OLLAMA_HOST", DEFAULT_OLLAMA_HOST) or DEFAULT_OLLAMA_HOST
    return ollama.Client(host=host, timeout=60.0)


def _ollama_error(exc: Exception, model: str) -> dict[str, Any]:
    return make_response(
        "error",
        {"model": model, "error": redact_secrets(str(exc))},
        (
            "Gagal terhubung atau memanggil Ollama lokal (localhost:11434). "
            f"Pastikan service Ollama aktif dan model '{model}' sudah tersedia ('ollama pull {model}')."
        ),
    )


@audit_logged("ask_local_ollama")
def ask_local_ollama(
    prompt: str,
    context: str = "",
    model: str = DEFAULT_OLLAMA_MODEL,
) -> dict[str, Any]:
    """Mengirim prompt dan context ke Ollama lokal dengan system instruction Bahasa Indonesia yang ringkas."""
    clean_prompt = redact_secrets((prompt or "").strip())
    if not clean_prompt:
        return make_response("error", None, "prompt tidak boleh kosong.")

    clean_context = redact_secrets((context or "").strip())
    clean_model = (model or DEFAULT_OLLAMA_MODEL).strip() or DEFAULT_OLLAMA_MODEL

    user_content = (
        f"Konteks:\n{clean_context}\n\nPertanyaan/Tugas:\n{clean_prompt}"
        if clean_context
        else clean_prompt
    )

    try:
        client = _get_ollama_client()
        chat_kwargs: dict[str, Any] = {
            "model": clean_model,
            "think": False,
            "keep_alive": OLLAMA_KEEP_ALIVE,
            "messages": [
                {"role": "system", "content": _SYSTEM_INSTRUCTION},
                {"role": "user", "content": user_content},
            ],
        }
        try:
            response = client.chat(**chat_kwargs)
        except ollama.ResponseError as exc:
            if "think" in str(exc).lower():
                chat_kwargs.pop("think", None)
                response = client.chat(**chat_kwargs)
            else:
                raise
        raw_reply = response.message.content if hasattr(response, "message") else response["message"]["content"]
    except Exception as exc:
        return _ollama_error(exc, clean_model)

    reply = redact_secrets((raw_reply or "").strip())
    escalated = reply.lstrip().startswith("[ESCALATE]")
    hint = (
        "Model lokal menandai tugas perlu eskalasi ([ESCALATE]). Pertimbangkan delegasi ke model yang lebih besar."
        if escalated
        else "Respons berhasil dihasilkan oleh Ollama lokal."
    )
    return make_response(
        "success",
        {
            "model": clean_model,
            "escalated": escalated,
            "reply": reply,
        },
        hint,
    )


def _extract_date_and_times(datetime_str: str) -> tuple[str, str, str]:
    """Extract (YYYY-MM-DD, start HH:MM, end HH:MM) with sensible fallbacks."""
    now = datetime.now()
    date_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", datetime_str)
    time_match = re.search(r"\b(\d{1,2}):(\d{2})\b", datetime_str)

    date_part = date_match.group(1) if date_match else now.strftime("%Y-%m-%d")
    if time_match:
        hour = max(0, min(23, int(time_match.group(1))))
        minute = max(0, min(59, int(time_match.group(2))))
        start_dt = datetime.strptime(f"{date_part} {hour:02d}:{minute:02d}", "%Y-%m-%d %H:%M")
    else:
        start_dt = datetime.strptime(f"{date_part} 09:00", "%Y-%m-%d %H:%M")

    end_dt = start_dt + timedelta(hours=1)
    if end_dt.date() != start_dt.date():
        end_time = "23:59"
    else:
        end_time = end_dt.strftime("%H:%M")

    return date_part, start_dt.strftime("%H:%M"), end_time


def _summarize_fallback_title(raw_text: str) -> str:
    """Derive a concise activity title directly from user text without static generic labels."""
    cleaned = re.sub(r"^\s*(?:mas\s+deni|deni|tolong|catet|catat|ingetin|ingatkan)[,:\s-]+", "", raw_text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .,!?")
    return (cleaned[:60].strip() if cleaned else raw_text.strip()[:60]) or "Aktivitas"


@audit_logged("parse_wa_to_ops")
def parse_wa_to_ops(
    raw_text: str,
    auto_save: bool = False,
    model: str = DEFAULT_OLLAMA_MODEL,
) -> dict[str, Any]:
    """Mengekstrak teks pesan menjadi JSON jadwal/keuangan via Ollama lokal, opsional simpan ke personal.db."""
    clean_text = redact_secrets((raw_text or "").strip())
    if not clean_text:
        return make_response("error", None, "raw_text tidak boleh kosong.")

    clean_model = (model or DEFAULT_OLLAMA_MODEL).strip() or DEFAULT_OLLAMA_MODEL
    now = datetime.now(WIB)
    tomorrow = now + timedelta(days=1)
    today_label = f"{_HARI_ID[now.weekday()]}, {now.strftime('%Y-%m-%d')}"
    tomorrow_label = f"{_HARI_ID[tomorrow.weekday()]}, {tomorrow.strftime('%Y-%m-%d')}"

    system_prompt = (
        f"Hari ini: {today_label} (jam {now.strftime('%H:%M')} WIB). Besok: {tomorrow_label}. "
        "Anda adalah parser data operasional yang hanya mengeluarkan JSON valid sesuai skema. "
        "Pengguna aplikasi ini adalah Deni. Sapaan 'Mas Deni' bukan nama klien. "
        "Jika pesan berisi pembayaran/DP/pemasukan masuk ke Deni, klasifikasikan finance_type sebagai 'income'; "
        "jika pengeluaran atau belanja, klasifikasikan sebagai 'expense'. "
        "Jika judul tidak disebut eksplisit, rangkum inti aktivitas singkat langsung dari teks user "
        "(misalnya 'Tidur' atau 'Ketemuan teman'), jangan pernah mengarang label generik. "
        "ATURAN TANGGAL WAJIB: Bandingkan jam yang disebut user dengan jam saat ini (WIB). "
        "Jika jam tersebut BELUM terlewati hari ini (contoh: sekarang jam 17:40 WIB dan user menyebut "
        "'malam jam 11' atau '23:00'), WAJIB gunakan tanggal HARI INI, BUKAN besok. "
        "Gunakan tanggal besok hanya jika user eksplisit menyebut 'besok' atau jam tersebut sudah terlewati hari ini."
    )

    schema_prompt = (
        "Ekstrak teks pesan berikut menjadi JSON VALID "
        "tanpa teks tambahan di luar JSON, dengan persis key berikut:\n"
        '{"type": "schedule"|"finance"|"both", "client_or_title": str, '
        '"datetime_str": "YYYY-MM-DD HH:MM", "location_or_note": str, '
        '"amount": int, "finance_type": "income"|"expense"}\n'
        "Aturan: jika tidak ada nominal uang isi amount=0; jika hanya jadwal tanpa nominal isi type='schedule'; "
        "jika hanya transaksi uang tanpa jadwal isi type='finance'; "
        "jika ada nominal pembayaran dan jadwal isi type='both'; "
        "ubah kata relatif seperti 'hari ini', 'nanti malam', atau 'besok' berdasarkan tanggal eksplisit pada system prompt.\n\n"
        f"Teks pesan:\n{clean_text}"
    )

    try:
        client = _get_ollama_client()
        chat_kwargs: dict[str, Any] = {
            "model": clean_model,
            "format": "json",
            "think": False,
            "keep_alive": OLLAMA_KEEP_ALIVE,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": schema_prompt},
            ],
        }
        try:
            response = client.chat(**chat_kwargs)
        except ollama.ResponseError as exc:
            if "think" in str(exc).lower():
                chat_kwargs.pop("think", None)
                response = client.chat(**chat_kwargs)
            else:
                raise
        raw_json = response.message.content if hasattr(response, "message") else response["message"]["content"]
    except Exception as exc:
        return _ollama_error(exc, clean_model)

    try:
        parsed = json.loads(raw_json)
        if not isinstance(parsed, dict):
            raise ValueError("Output JSON bukan objek.")
    except (json.JSONDecodeError, ValueError) as exc:
        return make_response(
            "error",
            {"model": clean_model, "raw_output": redact_secrets(str(raw_json))[:500]},
            f"Gagal mem-parsing output JSON dari Ollama: {exc}",
        )

    op_type = str(parsed.get("type") or "schedule").strip().lower()
    if op_type not in VALID_OPS_TYPES:
        op_type = "schedule"

    fin_type = str(parsed.get("finance_type") or "income").strip().lower()
    if fin_type not in VALID_FINANCE_TYPES:
        fin_type = "income"

    try:
        amount = max(0, int(float(parsed.get("amount") or 0)))
    except (TypeError, ValueError):
        amount = 0

    extracted = {
        "type": op_type,
        "client_or_title": redact_secrets(str(parsed.get("client_or_title") or "").strip()),
        "datetime_str": str(parsed.get("datetime_str") or "").strip(),
        "location_or_note": redact_secrets(str(parsed.get("location_or_note") or "").strip()),
        "amount": amount,
        "finance_type": fin_type,
    }

    if not auto_save:
        return make_response(
            "success",
            {"extracted": extracted, "auto_saved": False},
            "Preview hasil ekstraksi WhatsApp. Jalankan ulang dengan auto_save=True untuk menyimpan ke data/personal.db.",
        )

    save_results: dict[str, Any] = {}
    errors: list[str] = []
    date_part, start_time, end_time = _extract_date_and_times(extracted["datetime_str"])
    title = extracted["client_or_title"] or _summarize_fallback_title(clean_text)

    if op_type in ("schedule", "both"):
        sched_res = add_schedule(
            title=title,
            date=date_part,
            start_time=start_time,
            end_time=end_time,
            category="whatsapp",
            notes=extracted["location_or_note"],
        )
        save_results["schedule"] = sched_res
        if sched_res.get("status") == "error":
            errors.append(f"schedule: {sched_res.get('hint')}")

    if op_type in ("finance", "both") and amount > 0:
        desc = f"{title} - {extracted['location_or_note']}".strip(" -")
        fin_res = record_transaction(
            tx_type=fin_type,
            amount=amount,
            category="whatsapp",
            description=desc,
            date=date_part,
        )
        save_results["finance"] = fin_res
        if fin_res.get("status") == "error":
            errors.append(f"finance: {fin_res.get('hint')}")

    if errors and len(errors) == len(save_results):
        return make_response(
            "error",
            {"extracted": extracted, "auto_saved": True, "save_results": save_results},
            "Gagal menyimpan ke data/personal.db: " + "; ".join(errors),
        )

    hint = (
        "Sebagian data tersimpan dengan catatan: " + "; ".join(errors)
        if errors
        else "Hasil ekstraksi WhatsApp berhasil disimpan ke data/personal.db."
    )
    return make_response(
        "success",
        {"extracted": extracted, "auto_saved": True, "save_results": save_results},
        hint,
    )


def _clean_vtt_or_json3(raw_sub: str, ext: str) -> str:
    """Convert VTT/SRT or JSON3 subtitle payload into clean plain text."""
    if ext == "json3":
        try:
            payload = json.loads(raw_sub)
            chunks: list[str] = []
            for event in payload.get("events", []):
                for seg in event.get("segs", []):
                    utf8 = seg.get("utf8", "")
                    if utf8:
                        chunks.append(utf8)
            return re.sub(r"\s+", " ", "".join(chunks)).strip()
        except (json.JSONDecodeError, TypeError):
            pass

    lines: list[str] = []
    seen: set[str] = set()
    for line in raw_sub.splitlines():
        s = line.strip()
        if not s or s.startswith("WEBVTT") or s.startswith("Kind:") or s.startswith("Language:"):
            continue
        if "-->" in s or s.isdigit():
            continue
        s = re.sub(r"<[^>]+>", "", s).strip()
        if s and s not in seen:
            seen.add(s)
            lines.append(s)
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def _extract_subtitle_text(info: dict[str, Any]) -> tuple[str | None, str]:
    """Fetch id/en subtitle transcript from yt-dlp info dict without writing files."""
    for source_key in ("subtitles", "automatic_captions"):
        tracks = info.get(source_key) or {}
        for lang in ("id", "en"):
            lang_tracks = tracks.get(lang) or []
            if not lang_tracks:
                continue
            preferred = sorted(
                lang_tracks,
                key=lambda t: {"vtt": 0, "json3": 1, "srv1": 2}.get(str(t.get("ext")), 9),
            )
            for track in preferred:
                sub_url = track.get("url")
                ext = str(track.get("ext") or "")
                if not sub_url:
                    continue
                try:
                    with urllib.request.urlopen(sub_url, timeout=10) as resp:
                        raw = resp.read().decode("utf-8", errors="replace")
                    cleaned = _clean_vtt_or_json3(raw, ext)
                    if cleaned:
                        return lang, cleaned[:MAX_TRANSCRIPT_CHARS]
                except Exception:
                    continue
    return None, ""


@audit_logged("fetch_youtube_info")
def fetch_youtube_info(url: str) -> dict[str, Any]:
    """Mengambil judul, channel, durasi, deskripsi (maks 1500 char), dan transkrip id/en (maks 3000 char) tanpa mengunduh video."""
    clean_url = (url or "").strip()
    parsed_url = urlparse(clean_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        return make_response(
            "error",
            {"url": url},
            "URL tidak valid. Berikan URL YouTube lengkap dengan http:// atau https://.",
        )

    ydl_opts: dict[str, Any] = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["id", "en"],
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_url, download=False)
    except Exception as exc:
        return make_response(
            "error",
            {"url": clean_url, "error": redact_secrets(str(exc))},
            "Gagal mengambil informasi video YouTube. Periksa URL dan koneksi internet Anda.",
        )

    if not isinstance(info, dict):
        return make_response("error", {"url": clean_url}, "Metadata video tidak ditemukan.")

    description = redact_secrets(str(info.get("description") or ""))[:MAX_DESC_CHARS]
    transcript_lang, transcript = _extract_subtitle_text(info)
    transcript = redact_secrets(transcript)[:MAX_TRANSCRIPT_CHARS]

    return make_response(
        "success",
        {
            "url": info.get("webpage_url") or clean_url,
            "title": info.get("title") or "",
            "channel": info.get("channel") or info.get("uploader") or "",
            "duration_seconds": info.get("duration"),
            "description": description,
            "transcript_lang": transcript_lang,
            "transcript": transcript,
        },
        (
            f"Metadata dan transkrip ({transcript_lang}) berhasil diambil tanpa mengunduh video."
            if transcript
            else "Metadata berhasil diambil (subtitle id/en tidak tersedia untuk video ini)."
        ),
    )


def register_media_brain_tools(mcp: FastMCP) -> None:
    """Register media & local LLM brain tools onto the FastMCP server instance."""
    mcp.tool()(ask_local_ollama)
    mcp.tool()(parse_wa_to_ops)
    mcp.tool()(fetch_youtube_info)
