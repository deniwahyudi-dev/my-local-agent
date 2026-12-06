"""Standalone Telegram Bot worker (long-polling) bridging Telegram to my-local-agent."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

from dotenv import load_dotenv
import httpx

PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env", override=False)

from divisions.assistant import get_finance_summary, get_schedules  # noqa: E402
from divisions.media_brain import ask_local_ollama, parse_wa_to_ops  # noqa: E402
from divisions.security import log_stderr, redact_secrets  # noqa: E402
from divisions.sys_iot import check_system_and_ports  # noqa: E402

WIB = timezone(timedelta(hours=7))
POLL_TIMEOUT_SEC = 30
HTTP_TIMEOUT_SEC = 40.0
REMINDER_HOUR_WIB = 18
REMINDER_MINUTE_WIB = 0
REMINDER_CHECK_INTERVAL_SEC = 20
DEFAULT_MODEL = "qwen3.5:4b"

HARDWARE_KEYWORDS = (
    "baterai",
    "batrei",
    "batre",
    "batery",
    "battery",
    "daya",
    "charging",
    "cas",
    "ram",
    "cpu",
    "suhu",
    "laptop",
    "status",
    "/status",
)
_SYSTEM_INTENT_RE = re.compile(
    r"(?:^/status\b|\b(?:" + "|".join(re.escape(k) for k in HARDWARE_KEYWORDS if not k.startswith("/")) + r")\b)",
    re.IGNORECASE,
)
_SCHEDULE_INTENT_RE = re.compile(
    r"(?:\b(?:jam|pukul|besok|lusa|nanti\s+(?:malam|sore|siang|pagi)|hari\s+ini|"
    r"senin|selasa|rabu|kamis|jumat|sabtu|minggu|jadwal|agenda|rapat|meeting|"
    r"ketemuan|nongkrong|booking|pijet|pijat|janji|acara|tanggal|tgl)\b|"
    r"\b\d{1,2}[:.]\d{2}\b|\b\d{4}-\d{2}-\d{2}\b)",
    re.IGNORECASE,
)
_FINANCE_INTENT_RE = re.compile(
    r"(?:\brp\.?\s*\d+|\b\d+(?:[.,]\d+)?\s*(?:rb|ribu|k|jt|juta)\b|"
    r"(?:\b(?:bayar|beli|jajan|makan|ngopi|transfer|dp|gaji|pemasukan|pengeluaran|"
    r"income|expense|ongkir|bensin|parkir|tagihan)\b.*\b\d+\b|"
    r"\b\d+\b.*\b(?:bayar|beli|jajan|makan|ngopi|transfer|dp|gaji|pemasukan|pengeluaran)\b))",
    re.IGNORECASE,
)

_CASUAL_CHAT_CONTEXT = (
    "Kamu adalah asisten pribadi Deni yang santai, singkat, dan akrab (pakai Bahasa Indonesia sehari-hari "
    "yang natural, nggak kaku, maksimal 2-3 kalimat). Jangan pakai bahasa formal berlebihan."
)


def _now_wib() -> datetime:
    return datetime.now(WIB)


def _format_rupiah(amount: int) -> str:
    return f"Rp{amount:,}".replace(",", ".")


def _safe_err(exc: Exception, token: str) -> str:
    msg = str(exc)
    if token:
        msg = msg.replace(token, "[REDACTED]")
    return redact_secrets(msg)


def _send_message(client: httpx.Client, api_base: str, chat_id: str, text: str, token: str = "") -> None:
    """Send a plain-text Telegram reply, splitting if longer than 4000 chars."""
    chunks = [text[i : i + 4000] for i in range(0, len(text), 4000)] or ["(kosong)"]
    for chunk in chunks:
        try:
            resp = client.post(
                f"{api_base}/sendMessage",
                json={"chat_id": chat_id, "text": chunk},
                timeout=15.0,
            )
            resp.raise_for_status()
        except Exception as exc:
            log_stderr(f"Gagal mengirim pesan Telegram: {_safe_err(exc, token)}")


def _friendly_date_label(date_str: str) -> str:
    today = _now_wib().date()
    if date_str == today.isoformat():
        return f"hari ini ({date_str})"
    if date_str == (today + timedelta(days=1)).isoformat():
        return f"besok ({date_str})"
    return date_str


def _format_system_reply(res: dict[str, Any]) -> str:
    if res.get("status") != "success":
        return f"Waduh, gagal cek kondisi laptop nih: {res.get('hint', 'coba lagi bentar ya.')}"

    data = res.get("data") or {}
    ram = data.get("ram") or {}
    bat = data.get("battery")
    ports = [p for p in data.get("ports", []) if p.get("in_use")]

    if bat is not None:
        pct = round(float(bat.get("percent", 0)))
        charge_txt = "lagi dicas" if bat.get("power_plugged") else "lagi nggak dicas"
        bat_part = f"Baterai laptop sisa {pct}% ({charge_txt})"
    else:
        bat_part = "Baterai laptop nggak kebaca"

    ram_used = round(float(ram.get("used_gb", 0)), 1)
    ram_total = round(float(ram.get("total_gb", 0)), 1)
    cpu_pct = round(float(data.get("cpu_percent", 0)))

    summary = f"{bat_part}, RAM kepake {ram_used} / {ram_total} GB, CPU {cpu_pct}%."
    if ports:
        port_txt = ", ".join(
            f"{p['port']} ({p['process']})" if p.get("process") else str(p["port"])
            for p in ports
        )
        summary += f" Port aktif: {port_txt}."
    return summary


def _format_schedules_reply(title: str, res: dict[str, Any], evening_only: bool = False) -> str:
    if res.get("status") != "success":
        return f"Gagal ambil jadwal nih: {res.get('hint', 'coba lagi ya.')}"

    schedules: list[dict[str, Any]] = res.get("data", {}).get("schedules", [])
    if evening_only:
        schedules = [s for s in schedules if str(s.get("start_time", "")) >= "18:00"]

    if not schedules:
        return f"{title}\nMasih kosong, santai dulu."

    lines = [title]
    for item in schedules:
        note = f" ({item['notes']})" if item.get("notes") else ""
        lines.append(
            f"- {item.get('start_time', '?')}-{item.get('end_time', '?')} | "
            f"{item.get('title', 'Tanpa judul')}{note}"
        )
    return "\n".join(lines)


def _format_finance_reply(period: str, res: dict[str, Any]) -> str:
    if res.get("status") != "success":
        return f"Gagal ambil data keuangan nih: {res.get('hint', 'coba lagi ya.')}"

    data = res.get("data", {})
    lines = [
        f"Ringkasan keuangan ({period}: {data.get('from')} s/d {data.get('to')}):",
        f"- Pemasukan: {_format_rupiah(int(data.get('total_income', 0)))}",
        f"- Pengeluaran: {_format_rupiah(int(data.get('total_expense', 0)))}",
        f"- Saldo bersih: {_format_rupiah(int(data.get('net_balance', 0)))}",
    ]

    recent = data.get("recent_transactions", [])[:5]
    if recent:
        lines.append("\nTerbaru:")
        for tx in recent:
            sign = "+" if tx.get("tx_type") == "income" else "-"
            desc = f" ({tx['description']})" if tx.get("description") else ""
            lines.append(
                f"- {tx.get('date')} | {sign}{_format_rupiah(int(tx.get('amount', 0)))} "
                f"[{tx.get('category')}]{desc}"
            )
    return "\n".join(lines)


def _format_wa_ops_reply(res: dict[str, Any]) -> str:
    data = res.get("data") or {}
    extracted = data.get("extracted")
    save_results = data.get("save_results") or {}

    if not extracted:
        return f"Waduh, gagal proses pesannya nih: {res.get('hint', 'coba ulang ya.')}"

    parts: list[str] = []
    sched_res = save_results.get("schedule")
    if sched_res:
        if sched_res.get("status") == "success":
            s = sched_res.get("data", {})
            date_lbl = _friendly_date_label(str(s.get("date", "")))
            loc = f" di {s['notes']}" if s.get("notes") else ""
            parts.append(f"{s.get('title')} {date_lbl} jam {s.get('start_time')}{loc}")
        else:
            parts.append(f"(jadwal gagal disimpan: {sched_res.get('hint')})")

    fin_res = save_results.get("finance")
    if fin_res:
        if fin_res.get("status") == "success":
            f = fin_res.get("data", {})
            jenis = "pemasukan" if f.get("tx_type") == "income" else "pengeluaran"
            desc = f" ({f['description']})" if f.get("description") else ""
            parts.append(f"{jenis} {_format_rupiah(int(f.get('amount', 0)))}{desc}")
        else:
            parts.append(f"(keuangan gagal disimpan: {fin_res.get('hint')})")

    if not parts:
        return f"Udah kebaca sih, tapi belum ada yang kesimpan: {res.get('hint', '')}"

    if len(parts) == 1 and not parts[0].startswith("("):
        return f"Oke siap, udah dicatet ya: {parts[0]}."
    return "Oke siap, udah dicatet ya:\n- " + "\n- ".join(parts)


def _handle_text(text: str) -> str:
    stripped = text.strip()
    lower = stripped.lower()

    if lower.startswith("/start") or lower.startswith("/help"):
        return (
            "Halo! Bot asisten lokal udah aktif nih.\n"
            "- Kirim chat jadwal/booking atau pengeluaran -> langsung aku catet otomatis.\n"
            "- /jadwal : cek jadwal hari ini.\n"
            "- /keuangan [today|week|month] : cek ringkasan uang.\n"
            "- /status (atau tanya baterai/RAM/CPU) : cek kondisi laptop.\n"
            "- Ngobrol biasa juga bisa langsung chat aja."
        )

    if lower.startswith("/jadwal"):
        today_str = _now_wib().strftime("%Y-%m-%d")
        res = get_schedules(date=today_str)
        return _format_schedules_reply(f"Jadwal hari ini ({today_str}):", res)

    if lower.startswith("/keuangan"):
        parts = stripped.split()
        period = parts[1].lower() if len(parts) > 1 and parts[1].lower() in ("today", "week", "month") else "month"
        res = get_finance_summary(period=period)
        return _format_finance_reply(period, res)

    if _SYSTEM_INTENT_RE.search(stripped):
        return _format_system_reply(check_system_and_ports())

    if _SCHEDULE_INTENT_RE.search(stripped) or _FINANCE_INTENT_RE.search(stripped):
        res = parse_wa_to_ops(raw_text=stripped, auto_save=True, model=DEFAULT_MODEL)
        return _format_wa_ops_reply(res)

    chat_res = ask_local_ollama(prompt=stripped, context=_CASUAL_CHAT_CONTEXT, model=DEFAULT_MODEL)
    if chat_res.get("status") == "success":
        return str(chat_res.get("data", {}).get("reply") or "Siap, ada yang bisa aku bantu?")
    return f"Lagi agak susah konek ke Ollama nih: {chat_res.get('hint', 'coba bentar lagi ya.')}"


def _evening_reminder_loop(
    api_base: str, allowed_chat_id: str, token: str, stop_event: threading.Event
) -> None:
    """Send daily evening schedule reminder at 18:00 WIB."""
    now_start = _now_wib()
    last_reminded_date = (
        now_start.strftime("%Y-%m-%d")
        if (now_start.hour, now_start.minute) > (REMINDER_HOUR_WIB, REMINDER_MINUTE_WIB + 5)
        else ""
    )

    with httpx.Client(timeout=15.0) as reminder_client:
        while not stop_event.is_set():
            now = _now_wib()
            today_str = now.strftime("%Y-%m-%d")
            if (
                last_reminded_date != today_str
                and (now.hour, now.minute) >= (REMINDER_HOUR_WIB, REMINDER_MINUTE_WIB)
            ):
                last_reminded_date = today_str
                res = get_schedules(date=today_str)
                msg = _format_schedules_reply(
                    f"Pengingat jadwal malam ini ({today_str} - 18:00 WIB):",
                    res,
                    evening_only=True,
                )
                _send_message(reminder_client, api_base, allowed_chat_id, msg, token=token)
                log_stderr(f"Pengingat jadwal malam 18:00 WIB dikirim untuk {today_str}.")

            stop_event.wait(REMINDER_CHECK_INTERVAL_SEC)


def run_worker() -> None:
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    allowed_chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()

    if not token or not allowed_chat_id:
        log_stderr(
            "TELEGRAM_BOT_TOKEN atau TELEGRAM_CHAT_ID belum disetel di .env. "
            "Tambahkan kedua variabel tersebut sebelum menjalankan telegram_worker.py."
        )
        raise SystemExit(1)

    api_base = f"https://api.telegram.org/bot{token}"
    stop_event = threading.Event()
    reminder_thread = threading.Thread(
        target=_evening_reminder_loop,
        args=(api_base, allowed_chat_id, token, stop_event),
        daemon=True,
        name="evening-reminder",
    )
    reminder_thread.start()

    log_stderr(f"telegram_worker.py aktif (model={DEFAULT_MODEL}, long-polling + pengingat 18:00 WIB).")
    offset: int | None = None

    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_SEC) as client:
            while not stop_event.is_set():
                try:
                    params: dict[str, Any] = {
                        "timeout": POLL_TIMEOUT_SEC,
                        "allowed_updates": ["message"],
                    }
                    if offset is not None:
                        params["offset"] = offset

                    resp = client.get(f"{api_base}/getUpdates", params=params)
                    resp.raise_for_status()
                    payload = resp.json()
                    if not payload.get("ok"):
                        log_stderr("Telegram API mengembalikan ok=False.")
                        time.sleep(3)
                        continue

                    for update in payload.get("result", []):
                        update_id = update.get("update_id")
                        if isinstance(update_id, int):
                            offset = update_id + 1

                        message = update.get("message")
                        if not isinstance(message, dict):
                            continue

                        chat_id = str(message.get("chat", {}).get("id", "")).strip()
                        if chat_id != allowed_chat_id:
                            continue

                        text = (message.get("text") or message.get("caption") or "").strip()
                        if not text:
                            continue

                        reply = _handle_text(text)
                        _send_message(client, api_base, allowed_chat_id, reply, token=token)

                except httpx.TimeoutException:
                    continue
                except httpx.HTTPError as exc:
                    log_stderr(f"HTTP error polling Telegram: {_safe_err(exc, token)}")
                    time.sleep(5)
                except Exception as exc:
                    log_stderr(f"Error tak terduga pada loop Telegram: {_safe_err(exc, token)}")
                    time.sleep(5)
    except KeyboardInterrupt:
        log_stderr("telegram_worker.py dihentikan oleh pengguna.")
    finally:
        stop_event.set()


if __name__ == "__main__":
    run_worker()
