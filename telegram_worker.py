"""Standalone Telegram Bot worker (long-polling) bridging Telegram to my-local-agent."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import threading
import time
from typing import Any

from dotenv import load_dotenv
import httpx

PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env", override=False)

from divisions.assistant import get_finance_summary, get_schedules  # noqa: E402
from divisions.media_brain import parse_wa_to_ops  # noqa: E402
from divisions.security import log_stderr, redact_secrets  # noqa: E402

WIB = timezone(timedelta(hours=7))
POLL_TIMEOUT_SEC = 30
HTTP_TIMEOUT_SEC = 40.0
REMINDER_HOUR_WIB = 18
REMINDER_MINUTE_WIB = 0
REMINDER_CHECK_INTERVAL_SEC = 20
DEFAULT_WA_MODEL = "qwen2.5:1.5b"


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


def _format_schedules_reply(title: str, res: dict[str, Any], evening_only: bool = False) -> str:
    if res.get("status") != "success":
        return f"Gagal mengambil jadwal: {res.get('hint', 'Terjadi kesalahan.')}"

    schedules: list[dict[str, Any]] = res.get("data", {}).get("schedules", [])
    if evening_only:
        schedules = [s for s in schedules if str(s.get("start_time", "")) >= "18:00"]

    if not schedules:
        return f"{title}\nBelum ada jadwal."

    lines = [title]
    for item in schedules:
        note = f" ({item['notes']})" if item.get("notes") else ""
        lines.append(
            f"- {item.get('start_time', '?')}-{item.get('end_time', '?')} | "
            f"{item.get('title', 'Tanpa judul')} [{item.get('category', 'umum')}]{note}"
        )
    return "\n".join(lines)


def _format_finance_reply(period: str, res: dict[str, Any]) -> str:
    if res.get("status") != "success":
        return f"Gagal mengambil ringkasan keuangan: {res.get('hint', 'Terjadi kesalahan.')}"

    data = res.get("data", {})
    lines = [
        f"Ringkasan Keuangan ({period}: {data.get('from')} s/d {data.get('to')})",
        f"- Pemasukan : {_format_rupiah(int(data.get('total_income', 0)))}",
        f"- Pengeluaran: {_format_rupiah(int(data.get('total_expense', 0)))}",
        f"- Saldo Bersih: {_format_rupiah(int(data.get('net_balance', 0)))}",
        f"- Jumlah Transaksi: {data.get('transaction_count', 0)}",
    ]

    recent = data.get("recent_transactions", [])[:5]
    if recent:
        lines.append("\nTransaksi Terbaru:")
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
        return f"Gagal memproses pesan: {res.get('hint', 'Terjadi kesalahan.')}"

    lines = [
        "Hasil Ekstraksi & Penyimpanan:",
        f"- Tipe: {extracted.get('type')}",
        f"- Judul/Klien: {extracted.get('client_or_title') or '-'}",
        f"- Waktu: {extracted.get('datetime_str') or '-'}",
        f"- Catatan/Lokasi: {extracted.get('location_or_note') or '-'}",
    ]
    amount = int(extracted.get("amount") or 0)
    if amount > 0:
        lines.append(f"- Nominal: {_format_rupiah(amount)} ({extracted.get('finance_type')})")

    sched_res = save_results.get("schedule")
    if sched_res:
        if sched_res.get("status") == "success":
            s = sched_res.get("data", {})
            lines.append(
                f"\n[Jadwal Tersimpan] ID #{s.get('id')} | {s.get('date')} "
                f"{s.get('start_time')}-{s.get('end_time')} - {s.get('title')}"
            )
        else:
            lines.append(f"\n[Jadwal Gagal] {sched_res.get('hint')}")

    fin_res = save_results.get("finance")
    if fin_res:
        if fin_res.get("status") == "success":
            f = fin_res.get("data", {})
            lines.append(
                f"[Keuangan Tersimpan] ID #{f.get('id')} | {f.get('tx_type')} "
                f"{_format_rupiah(int(f.get('amount', 0)))} ({f.get('date')})"
            )
        else:
            lines.append(f"[Keuangan Gagal] {fin_res.get('hint')}")

    if not save_results:
        lines.append(f"\nInfo: {res.get('hint', 'Tidak ada data yang disimpan.')}")

    return "\n".join(lines)


def _handle_text(text: str) -> str:
    stripped = text.strip()
    lower = stripped.lower()

    if lower.startswith("/start") or lower.startswith("/help"):
        return (
            "my-local-agent Telegram Worker aktif.\n"
            "- Kirim/forward teks chat booking atau pengeluaran untuk diekstrak & disimpan otomatis.\n"
            "- /jadwal : Lihat jadwal hari ini.\n"
            "- /keuangan [today|week|month] : Lihat ringkasan keuangan."
        )

    if lower.startswith("/jadwal"):
        today_str = _now_wib().strftime("%Y-%m-%d")
        res = get_schedules(date=today_str)
        return _format_schedules_reply(f"Jadwal Hari Ini ({today_str}):", res)

    if lower.startswith("/keuangan"):
        parts = stripped.split()
        period = parts[1].lower() if len(parts) > 1 and parts[1].lower() in ("today", "week", "month") else "month"
        res = get_finance_summary(period=period)
        return _format_finance_reply(period, res)

    res = parse_wa_to_ops(raw_text=stripped, auto_save=True, model=DEFAULT_WA_MODEL)
    return _format_wa_ops_reply(res)


def _evening_reminder_loop(
    api_base: str, allowed_chat_id: str, token: str, stop_event: threading.Event
) -> None:
    """Send daily evening schedule reminder at 18:00 WIB."""
    now_start = _now_wib()
    # Avoid firing retroactively if worker is started after 18:05 WIB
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
                    f"Pengingat Jadwal Malam ({today_str} - 18:00 WIB):",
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

    log_stderr("telegram_worker.py aktif (long-polling Telegram + pengingat 18:00 WIB).")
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
                            # Abaikan diam-diam pesan dari chat.id yang tidak diizinkan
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
