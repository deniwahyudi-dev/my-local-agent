"""System/IoT division: system health & ports, serial devices, and non-destructive image batching."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import socket
import time
from typing import Any

from mcp.server.fastmcp import FastMCP
import psutil
import serial
from serial.tools import list_ports

from divisions.security import (
    PathAccessDeniedError,
    audit_logged,
    make_response,
    redact_secrets,
    validate_path,
)

DEFAULT_PORTS = [3306, 8000, 8080, 5173]
MAX_PORTS_TO_CHECK = 50
TOP_PROCESS_COUNT = 5
MAX_SERIAL_DURATION = 10.0
MAX_SERIAL_LINES = 100
MAX_SERIAL_BYTES = 256 * 1024
MIN_BAUDRATE = 300
MAX_BAUDRATE = 4_000_000
MAX_IMAGE_FILES = 100
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VALID_IMAGE_ACTIONS = ("compress", "rename")
GB = 1024**3
MB = 1024**2


def _gb(value: int) -> float:
    return round(value / GB, 2)


def _mb(value: int) -> float:
    return round(value / MB, 3)


@audit_logged("check_system_and_ports")
def check_system_and_ports(ports: list[int] | None = None) -> dict[str, Any]:
    """Cek CPU, RAM, 5 proses RAM terbesar, dan status port TCP lokal (default 3306, 8000, 8080, 5173)."""
    if not ports:
        target_ports = list(DEFAULT_PORTS)
    else:
        if not isinstance(ports, (list, tuple)) or len(ports) > MAX_PORTS_TO_CHECK:
            return make_response("error", None, f"ports harus berupa list maksimal {MAX_PORTS_TO_CHECK} angka.")
        target_ports = []
        for p in ports:
            if isinstance(p, bool) or not isinstance(p, int) or not 1 <= p <= 65535:
                return make_response("error", {"invalid_port": p}, "Setiap port harus bilangan bulat 1-65535.")
            if p not in target_ports:
                target_ports.append(p)

    try:
        cpu_percent = psutil.cpu_percent(interval=0.5)
        mem = psutil.virtual_memory()
        bat_raw = psutil.sensors_battery()
        battery: dict[str, Any] | None = None
        if bat_raw is not None:
            battery = {
                "percent": round(float(bat_raw.percent), 1),
                "power_plugged": bool(bat_raw.power_plugged),
                "status": "charging" if bat_raw.power_plugged else "discharging",
                "secs_left": (
                    int(bat_raw.secsleft)
                    if isinstance(bat_raw.secsleft, int) and bat_raw.secsleft >= 0
                    else None
                ),
            }

        procs: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name", "memory_info"]):
            info = proc.info
            mem_info = info.get("memory_info")
            if mem_info is None:
                continue
            procs.append(
                {
                    "pid": info["pid"],
                    "name": info.get("name") or "?",
                    "ram_mb": round(mem_info.rss / MB, 1),
                }
            )
        procs.sort(key=lambda item: item["ram_mb"], reverse=True)

        listeners: dict[int, int | None] = {}
        permission_note = ""
        try:
            for conn in psutil.net_connections(kind="tcp"):
                if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port in target_ports:
                    listeners.setdefault(conn.laddr.port, conn.pid)
        except (psutil.Error, OSError, RuntimeError):
            # Fallback: tabel koneksi tidak bisa dibaca; probe port lewat koneksi lokal (tanpa PID).
            for port in target_ports:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.3)
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        listeners.setdefault(port, None)
            permission_note = (
                " Tabel koneksi OS tidak dapat dibaca, status port dideteksi via probe lokal "
                "sehingga PID/nama proses mungkin tidak tersedia (coba jalankan client sebagai Administrator)."
            )

        port_status: list[dict[str, Any]] = []
        for port in target_ports:
            if port in listeners:
                pid = listeners[port]
                name = None
                if pid:
                    try:
                        name = psutil.Process(pid).name()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        name = None
                port_status.append({"port": port, "in_use": True, "pid": pid, "process": name})
            else:
                port_status.append({"port": port, "in_use": False, "pid": None, "process": None})
    except (psutil.Error, OSError) as exc:
        return make_response("error", {"error": str(exc)}, "Gagal membaca informasi sistem via psutil.")

    in_use = [p["port"] for p in port_status if p["in_use"]]
    return make_response(
        "success",
        {
            "cpu_percent": cpu_percent,
            "ram": {
                "total_gb": _gb(mem.total),
                "used_gb": _gb(mem.used),
                "available_gb": _gb(mem.available),
                "percent": mem.percent,
            },
            "battery": battery,
            "top_ram_processes": procs[:TOP_PROCESS_COUNT],
            "ports": port_status,
        },
        (f"Port terpakai: {in_use}." if in_use else "Tidak ada port yang dicek sedang dipakai.") + permission_note,
    )


@audit_logged("scan_serial_ports")
def scan_serial_ports() -> dict[str, Any]:
    """Mendeteksi port serial/USB COM (CH340, CP2102, Arduino, ESP32, dll.)."""
    try:
        found = sorted(list_ports.comports(), key=lambda p: p.device)
    except Exception as exc:  # pyserial backends may raise OS-specific errors
        return make_response("error", {"error": str(exc)}, "Gagal memindai port serial. Periksa driver USB-Serial.")

    devices = [
        {
            "port": p.device,
            "description": p.description,
            "hwid": p.hwid,
            "manufacturer": p.manufacturer,
            "vid": f"{p.vid:04X}" if p.vid is not None else None,
            "pid": f"{p.pid:04X}" if p.pid is not None else None,
        }
        for p in found
    ]
    hint = (
        "Gunakan nilai 'port' (mis. COM3) untuk read_serial_monitor."
        if devices
        else "Tidak ada perangkat serial terdeteksi. Pastikan kabel data USB terpasang dan driver (CH340/CP210x) terinstal."
    )
    return make_response("success", {"count": len(devices), "ports": devices}, hint)


@audit_logged("read_serial_monitor")
def read_serial_monitor(port: str, baudrate: int = 115200, duration_sec: float = 3.0) -> dict[str, Any]:
    """Membaca output serial dari port selama duration_sec (maks 10 detik), maks 100 baris, rahasia disensor."""
    clean_port = (port or "").strip() if isinstance(port, str) else ""
    if not clean_port:
        return make_response("error", None, "port wajib diisi, contoh: 'COM3'. Gunakan scan_serial_ports untuk melihat daftar.")

    if isinstance(baudrate, bool) or not isinstance(baudrate, int) or not MIN_BAUDRATE <= baudrate <= MAX_BAUDRATE:
        return make_response("error", {"baudrate": baudrate}, f"baudrate harus bilangan bulat {MIN_BAUDRATE}-{MAX_BAUDRATE}, contoh 9600 atau 115200.")

    try:
        duration = float(duration_sec)
    except (TypeError, ValueError):
        return make_response("error", {"duration_sec": duration_sec}, "duration_sec harus berupa angka.")
    duration = max(0.1, min(duration, MAX_SERIAL_DURATION))

    # Only allow ports the OS actually reports as serial devices.
    try:
        known = {p.device.upper(): p.device for p in list_ports.comports()}
    except Exception as exc:
        return make_response("error", {"error": str(exc)}, "Gagal memindai port serial.")
    device = known.get(clean_port.upper())
    if device is None:
        return make_response(
            "error",
            {"port": clean_port, "available": sorted(known.values())},
            "Port tidak terdeteksi sebagai perangkat serial. Jalankan scan_serial_ports dan pilih port yang tersedia.",
        )

    ser: serial.Serial | None = None
    buffer = bytearray()
    try:
        ser = serial.Serial(device, baudrate=baudrate, timeout=0.2, write_timeout=1)
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline and len(buffer) < MAX_SERIAL_BYTES:
            chunk = ser.read(max(1, ser.in_waiting))
            if chunk:
                buffer.extend(chunk)
    except serial.SerialException as exc:
        return make_response(
            "error",
            {"port": device, "error": str(exc)},
            "Gagal membuka/membaca port. Kemungkinan port sedang dipakai aplikasi lain (Arduino IDE, PuTTY, Serial Monitor) "
            "atau perangkat dicabut. Tutup aplikasi tersebut lalu coba lagi.",
        )
    except (OSError, ValueError) as exc:
        return make_response("error", {"port": device, "error": str(exc)}, "Parameter port/baudrate tidak valid atau perangkat tidak merespons.")
    finally:
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    text = redact_secrets(buffer.decode("utf-8", errors="replace"))
    all_lines = text.splitlines()
    truncated = len(all_lines) > MAX_SERIAL_LINES
    lines = all_lines[:MAX_SERIAL_LINES]

    if not lines:
        hint = (
            "Tidak ada data diterima. Periksa baudrate (harus sama dengan Serial.begin di sketch) "
            "atau pastikan perangkat sedang mengirim data. Membuka port bisa me-reset board Arduino."
        )
    elif truncated:
        hint = f"Output dipotong pada {MAX_SERIAL_LINES} baris. Port sudah ditutup kembali."
    else:
        hint = "Pembacaan selesai dan port sudah ditutup (aman untuk upload sketch)."
    return make_response(
        "success",
        {
            "port": device,
            "baudrate": baudrate,
            "duration_sec": duration,
            "line_count": len(lines),
            "truncated": truncated,
            "output": "\n".join(lines),
        },
        hint,
    )


def _sanitize_prefix(prefix: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", prefix or "")


def _compress_image(src: Path, dest: Path, max_width: int, quality: int) -> None:
    from PIL import Image, ImageOps

    with Image.open(src) as img:
        fmt = (img.format or "").upper()
        img = ImageOps.exif_transpose(img)
        if img.width > max_width:
            new_height = max(1, round(img.height * max_width / img.width))
            img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)
        if fmt == "JPEG":
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            img.save(dest, "JPEG", quality=quality, optimize=True)
        elif fmt == "WEBP":
            img.save(dest, "WEBP", quality=quality, method=4)
        else:
            img.save(dest, "PNG", optimize=True)


@audit_logged("batch_process_images")
def batch_process_images(
    dir_path: str,
    action: str = "compress",
    prefix: str = "asset",
    max_width: int = 1600,
    quality: int = 82,
) -> dict[str, Any]:
    """Kompres/resize atau rename-salin gambar (jpg/png/webp) non-destruktif ke subfolder output."""
    clean_action = (action or "").strip().lower()
    if clean_action not in VALID_IMAGE_ACTIONS:
        return make_response("error", {"action": action}, "action hanya boleh 'compress' atau 'rename'.")

    try:
        root = validate_path(dir_path)
    except PathAccessDeniedError as exc:
        return make_response("error", {"dir_path": dir_path}, f"{exc} Pastikan path berada di dalam ALLOWED_DIRS pada file .env.")
    if not root.is_dir():
        return make_response("error", {"dir_path": str(root)}, "Path tidak ditemukan atau bukan direktori.")

    if clean_action == "compress":
        if isinstance(max_width, bool) or not isinstance(max_width, int) or not 16 <= max_width <= 10000:
            return make_response("error", {"max_width": max_width}, "max_width harus bilangan bulat 16-10000.")
        if isinstance(quality, bool) or not isinstance(quality, int) or not 1 <= quality <= 100:
            return make_response("error", {"quality": quality}, "quality harus bilangan bulat 1-100.")
        out_dir = root / "output_optimized"
    else:
        safe_prefix = _sanitize_prefix(prefix)
        if not safe_prefix:
            return make_response("error", {"prefix": prefix}, "prefix harus berisi minimal satu karakter a-z, A-Z, 0-9, '-' atau '_'.")
        out_dir = root / "output_renamed"

    if out_dir.is_symlink():
        return make_response("error", {"output_dir": str(out_dir)}, "Folder output adalah symlink dan tidak diizinkan.")

    try:
        candidates = sorted(
            (
                Path(e.path)
                for e in os.scandir(root)
                if e.is_file(follow_symlinks=False)
                and not e.is_symlink()
                and Path(e.name).suffix.lower() in IMAGE_EXTENSIONS
            ),
            key=lambda p: p.name.lower(),
        )
    except OSError as exc:
        return make_response("error", {"error": str(exc)}, "Gagal membaca isi folder.")

    if not candidates:
        return make_response(
            "success",
            {"dir_path": str(root), "processed": 0},
            "Tidak ada file .jpg/.jpeg/.png/.webp di folder ini (pencarian tidak rekursif).",
        )

    skipped_over_limit = max(0, len(candidates) - MAX_IMAGE_FILES)
    candidates = candidates[:MAX_IMAGE_FILES]

    try:
        out_dir.mkdir(exist_ok=True)
    except OSError as exc:
        return make_response("error", {"error": str(exc)}, "Gagal membuat folder output.")

    before_total = 0
    after_total = 0
    processed: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    counter = 1

    for src in candidates:
        try:
            src_size = src.stat().st_size
            if clean_action == "compress":
                dest = out_dir / src.name
                _compress_image(src, dest, max_width, quality)
            else:
                while True:
                    dest = out_dir / f"{safe_prefix}_{counter:03d}{src.suffix.lower()}"
                    counter += 1
                    if not dest.exists():
                        break
                shutil.copy2(src, dest)
            dest_size = dest.stat().st_size
            before_total += src_size
            after_total += dest_size
            processed.append({"source": src.name, "output": dest.name, "before_kb": round(src_size / 1024, 1), "after_kb": round(dest_size / 1024, 1)})
        except Exception as exc:  # Pillow raises many format-specific errors
            failed.append({"file": src.name, "error": f"{exc.__class__.__name__}: {exc}"[:200]})

    saved_pct = round((1 - after_total / before_total) * 100, 1) if before_total else 0.0
    hint = f"File asli tidak diubah; hasil ada di '{out_dir.name}/'."
    if skipped_over_limit:
        hint += f" {skipped_over_limit} file dilewati karena batas {MAX_IMAGE_FILES} file per eksekusi; jalankan lagi untuk sisanya."
    if failed:
        hint += f" {len(failed)} file gagal diproses (lihat 'failed')."
    return make_response(
        "success" if processed or not failed else "error",
        {
            "action": clean_action,
            "dir_path": str(root),
            "output_dir": str(out_dir),
            "processed": len(processed),
            "failed_count": len(failed),
            "skipped_over_limit": skipped_over_limit,
            "total_before_mb": _mb(before_total),
            "total_after_mb": _mb(after_total),
            "saved_percent": saved_pct,
            "files": processed,
            "failed": failed,
        },
        hint,
    )


def register_sys_iot_tools(mcp: FastMCP) -> None:
    """Register system/IoT division tools onto the FastMCP server instance."""
    mcp.tool()(check_system_and_ports)
    mcp.tool()(scan_serial_ports)
    mcp.tool()(read_serial_monitor)
    mcp.tool()(batch_process_images)
