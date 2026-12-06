# my-local-agent

**Modular Local MCP Server (Model Context Protocol)** berbasis Python dan `FastMCP` untuk Windows 11 (`stdio` transport). Dirancang untuk menghubungkan **Cloud AI Orchestrator** (Claude, Gemini, Cursor, Antigravity) dengan sistem lokal, database MySQL Laragon, perangkat IoT/Serial, manajemen aset, catatan operasional SQLite, serta **Local Ollama SLM** (`qwen2.5:1.5b` / `qwen3.5:4b`).

---

## Arsitektur Hybrid AI & `stdio` Transport

Seluruh komunikasi antara MCP Client dan `main.py` berjalan melalui JSON-RPC `stdio` (tanpa membuka port jaringan publik dan bebas dari `print()` pada `stdout`). Tugas penalaran kompleks ditangani oleh Cloud Orchestrator, sedangkan tugas lokal cepat, ekstraksi terstruktur, dan data privat diproses secara lokal.

```text
+-------------------------------------------------------------------+
|                   Cloud AI Orchestrator (MCP Client)              |
|              (Antigravity / Claude Desktop / Cursor)              |
+---------------------------------+---------------------------------+
                                  | JSON-RPC over stdio
                                  | (stdin / stdout; logs -> stderr)
                                  v
+-------------------------------------------------------------------+
|                     main.py (FastMCP Hub)                         |
|   - Memuat .env & mendaftarkan 22 tools dari 5 divisi modular     |
+---------------------------------+---------------------------------+
                                  |
         +------------------------+------------------------+
         |                        |                        |
         v                        v                        v
+-----------------+    +--------------------+    +------------------+
| Security Layer  |    |   Local Divisions  |    | Local Ollama SLM |
| (security.py)   |    |  dev_tools, memory |    | localhost:11434  |
| - ALLOWED_DIRS  |    |  assistant, sys_iot|    | - qwen2.5:1.5b   |
| - redact_secrets|    |  media_brain       |    | - qwen3.5:4b     |
| - audit.jsonl   |    +---------+----------+    | - keep_alive=60s |
+-----------------+              |               +------------------+
                                 v
         +-----------------------+-----------------------+
         |                       |                       |
         v                       v                       v
  MySQL (Laragon)        SQLite & JSON            Hardware & Web
  Read-Only / Schema    data/personal.db       COM Serial, psutil,
                        data/dev_notes.json    Pillow, yt-dlp, SSL
```

---

## Mekanisme Keamanan (Guardrails)

Semua tool di seluruh divisi mematuhi kontrak keamanan dan format output standar `{"status": "success" | "error", "data": ..., "hint": "..."}`:

1. **Path Sandbox (`validate_path` & `ALLOWED_DIRS`)**
   - Setiap akses file atau direktori di-resolve melalui `Path.expanduser().resolve()` dan diverifikasi dengan `is_relative_to()` terhadap daftar direktori pada variabel `ALLOWED_DIRS` di `.env`.
   - Mencegah *path traversal* (`..`), karakter NUL, serta akses ke file sistem di luar folder proyek yang diizinkan.
2. **Penyensoran Rahasia Otomatis (`redact_secrets`)**
   - Secara otomatis menyensor nilai sensitif (`PASSWORD`, `DB_PASS`, `APP_KEY`, `API_KEY`, `SECRET`, `TOKEN`, `PRIVATE_KEY`, `DATABASE_URL`, `Bearer ...`, serta pola token seperti `sk-`, `ghp_`, `AIza...`) menjadi `[REDACTED]` sebelum dikembalikan ke LLM atau ditulis ke log.
   - Berlaku pada pembacaan file (`read_project_file`), diff Git (`inspect_git_changes`, `draft_git_commit`), output serial (`read_serial_monitor`), dan argumen/output Ollama.
3. **Audit Trail (`audit.jsonl` & `@audit_logged`)**
   - Setiap pemanggilan tool dicatat ke `audit.jsonl` berisi `timestamp` (UTC ISO-8601), nama `tool`, `args` (yang sudah disensor), dan `status` eksekusi.
   - Seluruh diagnostik runtime dikirim ke `sys.stderr` agar stream `stdio` JSON-RPC tetap bersih.

---

## Katalog Lengkap 22 Tools

### 1. Dev Tools (`divisions/dev_tools.py`) — 8 Tools

| Tool | Deskripsi | Guardrails Utama |
| :--- | :--- | :--- |
| `get_project_tree` | Memetakan struktur folder proyek dalam pohon teks (maks 200 baris). | `validate_path`, abaikan `build`, `.dart_tool`, `.venv`, `node_modules`, `.git`, dll. |
| `inspect_git_changes` | Menjalankan `git status --short` dan `git diff` (fallback `--staged`). | `validate_path`, `redact_secrets()`, batas 200 baris. |
| `draft_git_commit` | Menyusun draf Conventional Commits dari `git diff --staged` via Ollama lokal. | `validate_path`, `redact_secrets()`, diff maks 4000 karakter. |
| `verify_web_deploy` | Mengecek status HTTP (timeout 10s), latensi (ms), dan sisa hari SSL URL target. | Peringatan otomatis jika status != 200 atau SSL <= 14 hari. |
| `list_laragon_databases` | Mengambil daftar database aktif di MySQL lokal Laragon. | Koneksi timeout 5s, error hint otomatis jika MySQL mati. |
| `inspect_table_schema` | Menampilkan kolom, tipe data, nullable, dan key tabel MySQL. | Validasi identifier & parameterized query `INFORMATION_SCHEMA`. |
| `run_safe_select` | Menjalankan query `SELECT` read-only pada database MySQL. | Tolak DDL/DML/stacked query/komentar, paksa maksimal `LIMIT 20`. |
| `read_project_file` | Membaca isi file teks proyek hingga 200 baris pertama. | `validate_path`, tolak file biner, `redact_secrets()`. |

### 2. Memory (`divisions/memory.py`) — 2 Tools

| Tool | Deskripsi | Guardrails Utama |
| :--- | :--- | :--- |
| `save_dev_note` | Menyimpan/memperbarui catatan teknis & arsitektur proyek ke `data/dev_notes.json`. | Sanitasi `project_name`, `redact_secrets()`, atomic write. |
| `read_dev_notes` | Membaca seluruh catatan teknis tersimpan untuk proyek tertentu. | Sanitasi `project_name`, `@audit_logged`. |

### 3. Assistant Ops (`divisions/assistant.py`) — 5 Tools

| Tool | Deskripsi | Guardrails Utama |
| :--- | :--- | :--- |
| `add_schedule` | Menambah jadwal ke `data/personal.db` dengan deteksi bentrok jam otomatis. | Validasi `YYYY-MM-DD` & `HH:MM`, parameterized SQLite (`?`). |
| `get_schedules` | Mengambil jadwal pada tanggal tertentu atau rentang `upcoming_days` ke depan. | Parameterized SQLite (`?`), urut waktu paling awal. |
| `record_transaction` | Mencatat transaksi `income` / `expense` ke `data/personal.db`. | Validasi `amount` integer positif, parameterized SQLite (`?`). |
| `get_finance_summary` | Menghitung total pemasukan, pengeluaran, saldo bersih, & 15 transaksi terakhir. | Mendukung periode `today`, `week`, dan `month`. |
| `manage_task` | Mengelola daftar tugas lokal (`add`, `list`, `done`) dengan prioritas. | Validasi aksi/prioritas/ID, parameterized SQLite (`?`). |

### 4. System & IoT (`divisions/sys_iot.py`) — 4 Tools

| Tool | Deskripsi | Guardrails Utama |
| :--- | :--- | :--- |
| `check_system_and_ports` | Memantau CPU, RAM (GB/%), 5 proses RAM terbesar, & status port TCP lokal. | Fallback socket probe jika tabel koneksi OS dibatasi. |
| `scan_serial_ports` | Memindai port serial/USB COM (CH340, CP210x, Arduino, ESP32). | Read-only OS device enumeration. |
| `read_serial_monitor` | Membaca output serial pada baudrate tertentu tanpa mengunci port. | Durasi maks 10s, `try...finally` wajib `ser.close()`, `redact_secrets()`. |
| `batch_process_images` | Kompres/resize (`output_optimized/`) atau rename (`output_renamed/`) gambar. | `validate_path`, non-destruktif, abaikan symlink, maks 100 file. |

### 5. Media & Brain (`divisions/media_brain.py`) — 3 Tools

| Tool | Deskripsi | Guardrails Utama |
| :--- | :--- | :--- |
| `ask_local_ollama` | Mengirim prompt & konteks ke Ollama lokal dengan penanda `[ESCALATE]`. | `redact_secrets()`, `keep_alive="60s"`, timeout 60s. |
| `parse_wa_to_ops` | Mengekstrak teks WA menjadi JSON jadwal/keuangan (opsional `auto_save`). | Injeksi waktu dinamis, persona context, `format="json"`, `keep_alive="60s"`. |
| `fetch_youtube_info` | Mengambil judul, channel, durasi, deskripsi, & subtitle `id`/`en` via `yt-dlp`. | `skip_download=True`, batas deskripsi 1500 & transkrip 3000 karakter. |

---

## Struktur Proyek

```text
my-local-agent/
├── .env                  # Konfigurasi ALLOWED_DIRS, DB_HOST, DB_USER, DB_PASS
├── .gitignore            # Pengecualian .venv, .env, data/*.db, audit.jsonl, __pycache__
├── main.py               # Entry point FastMCP Hub (stdio)
├── pyproject.toml        # Definisi proyek & dependensi uv
├── audit.jsonl           # Log audit otomatis (diabaikan Git)
├── data/
│   ├── dev_notes.json    # Memori catatan proyek per-project
│   └── personal.db       # Database SQLite jadwal, keuangan, & tugas (diabaikan Git)
└── divisions/
    ├── __init__.py
    ├── security.py       # validate_path, redact_secrets, log_audit, make_response
    ├── dev_tools.py      # Proyek, Git, Web SSL, MySQL Laragon, & File Reader
    ├── memory.py         # Catatan arsitektur proyek
    ├── assistant.py      # Jadwal, Keuangan, & To-Do SQLite
    ├── sys_iot.py        # Sistem/Port, Serial Monitor, & Batch Image
    └── media_brain.py    # Ollama SLM & YouTube Metadata/Subtitle
```

---

## Instalasi & Menjalankan (`uv`)

Pastikan `uv` dan Python 3.11+ sudah terpasang di Windows 11, lalu jalankan di PowerShell:

```powershell
cd C:\Project\my-agent\my-local-agent
uv sync
```

Atau jika menginstal dependensi secara manual dari awal:

```powershell
uv init --bare
uv add "mcp[cli]" mysql-connector-python python-dotenv psutil pyserial Pillow ollama yt-dlp
```

Verifikasi seluruh 22 tool termuat tanpa error:

```powershell
uv run python -c "import main; print(len(main.mcp._tool_manager.list_tools()))"
```

---

## Konfigurasi `mcp_config.json`

Tambahkan entri berikut ke file konfigurasi MCP Client Anda (misalnya `C:\Users\<User>\.gemini\config\mcp_config.json` atau `claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "my-local-agent": {
      "command": "C:\\Project\\my-agent\\my-local-agent\\.venv\\Scripts\\python.exe",
      "args": [
        "C:\\Project\\my-agent\\my-local-agent\\main.py"
      ]
    }
  }
}
```

Atau menggunakan `uv` secara langsung:

```json
{
  "mcpServers": {
    "my-local-agent": {
      "command": "uv",
      "args": [
        "--directory",
        "C:\\Project\\my-agent\\my-local-agent",
        "run",
        "python",
        "main.py"
      ]
    }
  }
}
```
