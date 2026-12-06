"""True Agentic Telegram Bot worker (long-polling + native Ollama tool calling + 60s reminder daemon)."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

from dotenv import load_dotenv
import httpx
import ollama

PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env", override=False)

from divisions.assistant import (  # noqa: E402
    add_schedule,
    delete_schedule,
    get_due_unreminded_schedules,
    get_finance_summary,
    get_schedules,
    manage_task,
    mark_schedule_reminded,
    record_transaction,
    update_schedule,
)
from divisions.dev_tools import verify_web_deploy  # noqa: E402
from divisions.memory import read_dev_notes, save_dev_note  # noqa: E402
from divisions.security import log_stderr, redact_secrets  # noqa: E402
from divisions.sys_iot import check_system_and_ports  # noqa: E402

WIB = timezone(timedelta(hours=7))
_HARI_ID = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")

POLL_TIMEOUT_SEC = 30
HTTP_TIMEOUT_SEC = 40.0
REMINDER_CHECK_INTERVAL_SEC = 60
REMINDER_LEAD_MINUTES = 5
MAX_HISTORY_MESSAGES = 10
MAX_TOOL_ROUNDS = 5

DEFAULT_OLLAMA_HOST = "http://localhost:11434"
DEFAULT_MODEL = "qwen3.5:4b"
OLLAMA_KEEP_ALIVE = "2m"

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
    r"(?:^/status\b|\b(?:"
    + "|".join(re.escape(k) for k in HARDWARE_KEYWORDS if not k.startswith("/"))
    + r")\b)",
    re.IGNORECASE,
)

AGENT_TOOLS: list[Callable[..., Any]] = [
    add_schedule,
    get_schedules,
    delete_schedule,
    update_schedule,
    record_transaction,
    get_finance_summary,
    manage_task,
    check_system_and_ports,
    verify_web_deploy,
    save_dev_note,
    read_dev_notes,
]
TOOL_MAP: dict[str, Callable[..., Any]] = {fn.__name__: fn for fn in AGENT_TOOLS}
_CHAT_HISTORY: dict[str, deque[dict[str, Any]]] = {}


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


def _format_schedules_reply(title: str, res: dict[str, Any]) -> str:
    if res.get("status") != "success":
        return f"Gagal ambil jadwal nih: {res.get('hint', 'coba lagi ya.')}"

    schedules: list[dict[str, Any]] = res.get("data", {}).get("schedules", [])
    if not schedules:
        return f"{title}\nMasih kosong, santai dulu."

    lines = [title]
    for item in schedules:
        note = f" ({item['notes']})" if item.get("notes") else ""
        lines.append(
            f"- [#{item.get('id')}] {item.get('start_time', '?')}-{item.get('end_time', '?')} | "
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


def _build_agent_system_prompt() -> str:
    now = _now_wib()
    tomorrow = now + timedelta(days=1)
    today_label = f"{_HARI_ID[now.weekday()]}, {now.strftime('%Y-%m-%d')}"
    tomorrow_label = f"{_HARI_ID[tomorrow.weekday()]}, {tomorrow.strftime('%Y-%m-%d')}"
    return (
        f"Hari ini: {today_label}, jam {now.strftime('%H:%M')} WIB. Besok: {tomorrow_label}.\n"
        "Kamu adalah asisten pribadi Deni di Telegram yang santai, singkat, akrab, dan langsung membantu "
        "(pakai Bahasa Indonesia sehari-hari yang natural).\n"
        "Gunakan tools yang tersedia setiap kali Deni ingin mencatat/melihat/mengubah/menghapus jadwal, "
        "mencatat/cek keuangan, kelola tugas, cek sistem/port, cek status deploy website, atau simpan/baca catatan dev.\n"
        "ATURAN PENTING:\n"
        "1. Bandingkan jam yang disebut user dengan jam saat ini (WIB). Jika jam tersebut BELUM terlewati hari ini "
        "(contoh: sekarang jam 17:40 WIB dan user bilang 'malam jam 11' / '23:00'), WAJIB pakai tanggal HARI INI, BUKAN besok.\n"
        "2. Judul jadwal diisi sesuai inti aktivitas dari pesan user (misal 'Tidur', 'Ketemuan teman'), jangan mengarang label generik.\n"
        "3. Saat user mengoreksi jadwal sebelumnya, cek ID jadwal (atau panggil get_schedules dulu) lalu gunakan update_schedule atau delete_schedule.\n"
        "4. Untuk add_schedule, jika durasi tidak disebut, isi end_time 1 jam setelah start_time (maks 23:59).\n"
        "5. Jawab singkat dan natural (maks 2-4 kalimat) setelah memanggil tool; sertakan ID jadwal jika menambah/mengubah jadwal agar mudah dikoreksi."
    )


def _coerce_tool_args(fn: Callable[..., Any], raw_args: Any) -> dict[str, Any]:
    """Normalize tool arguments returned by Ollama (e.g., stringified JSON or string ints)."""
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except json.JSONDecodeError:
            raw_args = {}
    if not isinstance(raw_args, dict):
        return {}

    sig = inspect.signature(fn)
    coerced: dict[str, Any] = {}
    for key, val in raw_args.items():
        if key not in sig.parameters:
            continue
        ann = str(sig.parameters[key].annotation)
        if val is not None and "int" in ann and isinstance(val, str) and val.strip().lstrip("-").isdigit():
            coerced[key] = int(val.strip())
        else:
            coerced[key] = val
    return coerced


def _run_agent_turn(chat_id: str, user_text: str) -> str:
    """Run native Ollama tool-calling loop with per-chat 10-message sliding history."""
    history = _CHAT_HISTORY.setdefault(chat_id, deque(maxlen=MAX_HISTORY_MESSAGES))
    clean_user = redact_secrets(user_text)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _build_agent_system_prompt()},
        *list(history),
        {"role": "user", "content": clean_user},
    ]

    ollama_host = os.getenv("OLLAMA_HOST", DEFAULT_OLLAMA_HOST) or DEFAULT_OLLAMA_HOST
    client = ollama.Client(host=ollama_host, timeout=60.0)

    final_reply = ""
    try:
        for _ in range(MAX_TOOL_ROUNDS):
            response = client.chat(
                model=DEFAULT_MODEL,
                messages=messages,
                tools=AGENT_TOOLS,
                think=False,
                keep_alive=OLLAMA_KEEP_ALIVE,
            )
            msg = response.message
            tool_calls = getattr(msg, "tool_calls", None) or []

            if not tool_calls:
                final_reply = redact_secrets((msg.content or "").strip())
                break

            assistant_entry: dict[str, Any] = {
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        }
                    }
                    for tc in tool_calls
                ],
            }
            messages.append(assistant_entry)

            for tc in tool_calls:
                fn_name = tc.function.name
                fn = TOOL_MAP.get(fn_name)
                if fn is None:
                    tool_output: Any = {
                        "status": "error",
                        "data": None,
                        "hint": f"Tool '{fn_name}' tidak tersedia.",
                    }
                else:
                    try:
                        args = _coerce_tool_args(fn, tc.function.arguments)
                        tool_output = fn(**args)
                    except Exception as exc:
                        tool_output = {
                            "status": "error",
                            "data": None,
                            "hint": f"Gagal menjalankan {fn_name}: {exc}",
                        }

                messages.append(
                    {
                        "role": "tool",
                        "content": redact_secrets(json.dumps(tool_output, ensure_ascii=False)),
                    }
                )
        else:
            final_reply = "Proses tool kepanjangan nih, coba ulang dengan pesan yang lebih singkat ya."
    except Exception as exc:
        log_stderr(f"Ollama agent error: {redact_secrets(str(exc))}")
        return "Lagi susah konek ke Ollama lokal nih, pastikan Ollama aktif lalu coba lagi ya."

    if not final_reply:
        final_reply = "Siap, sudah diproses ya."

    history.append({"role": "user", "content": clean_user})
    history.append({"role": "assistant", "content": final_reply})
    return final_reply


def _handle_text(text: str, chat_id: str = "default") -> str:
    stripped = text.strip()
    lower = stripped.lower()

    # Fast path 0-detik: slash commands
    if lower.startswith("/start") or lower.startswith("/help"):
        return (
            "Halo! Asisten agentic lokal udah aktif nih.\n"
            "- /jadwal : cek jadwal hari ini.\n"
            "- /keuangan [today|week|month] : cek ringkasan keuangan.\n"
            "- /status (atau tanya baterai/RAM/CPU) : cek kondisi laptop.\n"
            "- Chat bebas untuk tambah/ubah/hapus jadwal, catat uang, kelola tugas, cek web, atau ngobrol."
        )

    if lower.startswith("/jadwal"):
        today_str = _now_wib().strftime("%Y-%m-%d")
        return _format_schedules_reply(f"Jadwal hari ini ({today_str}):", get_schedules(date=today_str))

    if lower.startswith("/keuangan"):
        parts = stripped.split()
        period = parts[1].lower() if len(parts) > 1 and parts[1].lower() in ("today", "week", "month") else "month"
        return _format_finance_reply(period, get_finance_summary(period=period))

    # Fast path 0-detik: pengecekan cepat hardware
    if _SYSTEM_INTENT_RE.search(stripped):
        return _format_system_reply(check_system_and_ports())

    # True Agentic Tool-Calling Loop
    return _run_agent_turn(chat_id, stripped)


def _reminder_daemon_loop(
    api_base: str,
    allowed_chat_id: str,
    token: str,
    stop_event: threading.Event,
) -> None:
    """Check every 60s for today's unreminded schedules due now or within 5 minutes."""
    with httpx.Client(timeout=15.0) as reminder_client:
        while not stop_event.is_set():
            try:
                now = _now_wib()
                due_items = get_due_unreminded_schedules(
                    date_str=now.strftime("%Y-%m-%d"),
                    now_hhmm=now.strftime("%H:%M"),
                    lead_minutes=REMINDER_LEAD_MINUTES,
                )
                for item in due_items:
                    note = f" ({item['notes']})" if item.get("notes") else ""
                    msg = (
                        f"Pengingat jadwal nih! [#{item['id']}] {item['title']} "
                        f"mulai jam {item['start_time']}-{item['end_time']}{note}."
                    )
                    _send_message(reminder_client, api_base, allowed_chat_id, msg, token=token)
                    mark_schedule_reminded(int(item["id"]))
                    log_stderr(f"Pengingat jadwal ID {item['id']} ({item['title']}) terkirim.")
            except Exception as exc:
                log_stderr(f"Error daemon pengingat: {_safe_err(exc, token)}")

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
        target=_reminder_daemon_loop,
        args=(api_base, allowed_chat_id, token, stop_event),
        daemon=True,
        name="schedule-reminder-daemon",
    )
    reminder_thread.start()

    log_stderr(
        f"telegram_worker.py aktif (agentic model={DEFAULT_MODEL}, "
        f"{len(AGENT_TOOLS)} tools, reminder daemon 60s)."
    )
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

                        reply = _handle_text(text, chat_id=chat_id)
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
