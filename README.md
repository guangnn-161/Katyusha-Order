# Katyusha Order

**Katyusha Order** is a local-first quantitative alpha research workstation built with FastAPI, SQLite, and React/TypeScript, serving a unified Bloomberg-style terminal interface at `http://127.0.0.1:8766`.

**Ngôn ngữ / Language:** [Tiếng Việt](#-tiếng-việt) · [English](#-english)

---

## 🇻🇳 Tiếng Việt

### 1. Tổng quan

**Katyusha Order** hợp nhất quy trình khám phá dữ liệu, xây dựng giả thuyết, tìm kiếm alpha, mô phỏng, kiểm định và quản trị danh mục trên cùng một không gian làm việc chạy cục bộ (`127.0.0.1:8766`).

#### Các phân hệ chính
- **Giao diện Terminal hợp nhất**: Hỗ trợ **Bloomberg Dark** (mặc định) và **High-Contrast Light**, hai mức mật độ hiển thị (**Standard / Comfortable**), cùng thanh lệnh nhanh **`Ctrl+K`** (hoặc **`/`**) điều hướng 24 màn hình bằng mã 3 ký tự hoặc tìm kiếm song ngữ Anh–Việt.
- **Khám phá & Xây dựng (`CAT`, `DAT`, `STR`, `PRM`, `TPL`, `LAB`, `AUT`)**: Data Catalog, Data Explorer, Strategy Lab, Prompt Library, Template Studio, Alpha Lab và AutoPilot.
- **Memetic Regular & Tiến hoá (`MEM`, `SIM`, `EVO`, `SUP`)**: Tìm kiếm Memetic Regular (theo số vòng hoặc chạy liên tục với kiểm soát ngân sách/biên nhận), Simulation, Evolution Lab (`TPE + MAP-Elites`), SuperAlpha, Adaptive Search và Heuristic Lab.
- **Phân tích, Kiểm định & Vận hành (`GRF`, `RES`, `PRT`, `OSM`, `SUB`, `QGR`, `RCT`, `OPS`)**: Research Graph, Results & Analytics, Alpha Dossier, Watchlist, Portfolio Lab, Osmosis Allocator, Submission Hub & Genius, Quality Guards & Radar, Rescue & Combo Tuner và Ops Center (Job Center, Overfit & Regime, Knowledge ROI, MCP & Osmosis Safety, Regular Campaigns).
- **Tài khoản & Thiết lập (`OVW`, `MYA`, `OPR`, `TRN`, `SET`)**: System Overview, My Alphas, Operator Atlas, Region/Transfer Atlas và Settings (AI Providers, Telegram, bảo mật phiên).

```text
Trình duyệt (React 18 + TypeScript + Vite)
        │  HTTP /api (nội bộ 127.0.0.1:8766)
        ▼
FastAPI Backend (Python 3.11+ / Uvicorn)
        ├── backend/vendor/  (module cục bộ + thư viện client BRAIN do bạn tự đặt)
        ├── SQLite cục bộ (data/ace_studio_v2.db + Alembic migrations)
        ├── Memetic / Heuristics / Osmosis / Guards / Ops Center
        └── AI Providers & Telegram (tùy chọn)
```

> **Lưu ý:** Công cụ phục vụ nghiên cứu và kiểm định cục bộ; việc vượt các cổng kiểm tra cục bộ không đảm bảo WorldQuant BRAIN sẽ chấp nhận alpha khi nộp.

---

### 2. Yêu cầu môi trường

- **Python 3.11+** (khuyên dùng [`uv`](https://docs.astral.sh/uv/) để cài đặt nhanh, hoặc `python -m venv` + `pip`)
- **Node.js 18+** (khuyên dùng LTS 20/22, đi kèm `npm`)
- **Git**
- **Tài khoản WorldQuant BRAIN** (để sử dụng các tính năng kết nối trực tiếp tới nền tảng BRAIN)

> **Lưu ý về thư viện kết nối WorldQuant BRAIN:** Vì lý do bản quyền, các tệp thư viện client chính thức của WorldQuant BRAIN (`ace_lib.py` và `helpful_functions.py`) không đi kèm trong repository này. Bạn hãy tự tải từ tài khoản WorldQuant BRAIN của mình rồi chép vào `backend/vendor/` (hoặc khai báo đường dẫn thư mục chứa 2 tệp qua biến `BRAIN_CLIENT_DIR` trong `.env`). Cả hai tệp đã được thêm sẵn trong `.gitignore`.

---

### 3. Cài đặt & Khởi chạy nhanh

#### Bước 1: Clone repo và tạo `.env`

```bash
git clone https://github.com/guangnn-161/Katyusha-Order.git
cd Katyusha-Order
```

**Windows (PowerShell):**
```powershell
Copy-Item .env.example .env
```

**macOS / Linux:**
```bash
cp .env.example .env
```

*(Tùy chọn)* Nếu muốn toàn bộ dữ liệu phiên và khóa API nằm gọn trong thư mục dự án, bỏ dấu `#` ở dòng `ACE_SECRETS_DIR=./data/secrets` trong `.env`.

#### Bước 2: Chạy bằng launcher

- **Windows:**
  ```powershell
  .\run.bat
  ```
- **macOS / Linux:**
  ```bash
  chmod +x run.sh
  ./run.sh
  ```

Launcher tự động:
1. Tạo môi trường ảo `.venv` ngay trong thư mục dự án và cài `backend/requirements.txt`.
2. Chạy `alembic upgrade head` để khởi tạo / cập nhật `data/ace_studio_v2.db`.
3. Cài `frontend/node_modules` và build `frontend/dist` nếu chưa có.
4. Khởi động máy chủ tại **`http://127.0.0.1:8766`** và mở trình duyệt.

**Tùy chọn dòng lệnh:**
- `run.bat --rebuild` / `./run.sh --rebuild`: Ép build lại `frontend/dist` trước khi chạy.
- `run.bat --dev` / `./run.sh --dev`: Chạy chế độ phát triển (FastAPI `--reload` ở cổng `8766` + Vite HMR ở cổng `5173`).

---

### 4. Cài đặt thủ công (dành cho lập trình viên)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate

pip install -r backend/requirements.txt
alembic upgrade head

cd frontend && npm install && npm run build && cd ..

python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8766
```

Mở trình duyệt tại `http://127.0.0.1:8766`.

---

### 5. Hướng dẫn sử dụng lần đầu

1. **Đăng nhập**: Mở `http://127.0.0.1:8766` và đăng nhập tài khoản WorldQuant BRAIN (hỗ trợ luồng xác minh Persona/Biometrics; hệ thống không tự đăng nhập ngầm khi khởi động).
2. **Điều hướng nhanh**: Nhấn **`Ctrl+K`** (hoặc **`/`**) để mở Command Bar, gõ mã 3 ký tự (`OVW`, `MEM`, `SIM`, `EVO`, `RES`, `OSM`, `SUB`, `QGR`, `RCT`, `OPS`, `SET`, ...) hoặc gõ tên màn hình tiếng Việt/Anh.
3. **Đổi giao diện & cỡ chữ**: Chọn **Dark / Light** và **Standard / Comfortable** trực tiếp trên thanh đầu trang.
4. **AI Providers & Telegram (tùy chọn)**: Vào **Settings (`SET`)** để cấu hình API key LLM hoặc kết nối bot Telegram.

---

### 6. Biến môi trường (`.env`)

| Biến | Mặc định | Mô tả |
|---|---|---|
| `ACE_HOST` | `127.0.0.1` | Địa chỉ lắng nghe cục bộ |
| `ACE_PORT` | `8766` | Cổng HTTP của máy chủ |
| `BRAIN_CLIENT_DIR` | *(trống)* | Đường dẫn ngoài chứa `ace_lib.py` & `helpful_functions.py` (nếu không chép vào `backend/vendor/`) |
| `ACE_DATA_DIR` | `./data` | Thư mục lưu SQLite DB và cache cục bộ |
| `ACE_SECRETS_DIR` | `~/secrets` | Thư mục lưu phiên & API key (đặt `./data/secrets` để gom gọn trong dự án) |
| `ACE_MEMETIC_DATA_DIR` | `./data/memetic` | Thư mục lưu trạng thái Memetic |
| `ACE_MEMETIC_ENABLED` | `true` | Bật phân hệ Memetic |
| `ACE_TELEGRAM_ENABLED` | `false` | Bật tích hợp Telegram |
| `ACE_EVOLUTION_LIVE_ENABLED` | `false` | Bật chạy live Evolution Lab |
| `ACE_ADAPTIVE_SEARCH_ENABLED` | `false` | Bật chạy live Adaptive Search |
| `ACE_CAMPAIGN_LIVE_ENABLED` | `false` | Bật chạy live Regular Campaigns |

---

### 7. Bảo mật, Kiểm thử & Khắc phục sự cố

- **Bảo mật**: Mặc định chỉ lắng nghe `127.0.0.1`. Toàn bộ `.env`, `/data/`, `secrets/`, `session.pkl`, `*.db`, `*.log` đều nằm trong `.gitignore`.
- **Kiểm thử**:
  ```bash
  # Frontend
  cd frontend
  npm run typecheck
  node --test tests/*.test.mjs
  node scripts/audit-terminal-ui.mjs
  npm run build
  cd ..

  # Backend (offline)
  python -m pytest -q backend/tests/test_ops_center_027.py
  ```
- **Cổng `8766` bị chiếm**: Đổi `ACE_PORT` trong `.env`.
- **Làm mới hoàn toàn dữ liệu cục bộ**: Dừng server, xoá thư mục `data/`, rồi chạy lại `run.bat` / `./run.sh`.

---
---

## 🇬🇧 English

### 1. Overview

**Katyusha Order** unifies data discovery, hypothesis authoring, alpha search, simulation, validation guards, and portfolio operations in a single local-first workstation (`127.0.0.1:8766`).

#### Key Modules
- **Unified Terminal UI**: Matte **Bloomberg Dark** (default) and **High-Contrast Light** themes, **Standard / Comfortable** densities, and **`Ctrl+K`** (or **`/`**) command palette with 3-letter mnemonics and bilingual search across all 24 screens.
- **Discovery & Authoring (`CAT`, `DAT`, `STR`, `PRM`, `TPL`, `LAB`, `AUT`)**: Data Catalog, Data Explorer, Strategy Lab, Prompt Library, Template Studio, Alpha Lab, and AutoPilot.
- **Memetic Regular & Evolution (`MEM`, `SIM`, `EVO`, `SUP`)**: Finite or continuous Memetic Regular search with budget/receipt tracking, Simulation, Evolution Lab (`TPE + MAP-Elites`), SuperAlpha, Adaptive Search, and Heuristic Lab.
- **Analytics, Guards & Operations (`GRF`, `RES`, `PRT`, `OSM`, `SUB`, `QGR`, `RCT`, `OPS`)**: Research Graph, Results & Analytics, Alpha Dossier, Watchlist, Portfolio Lab, Osmosis Allocator, Submission Hub & Genius, Quality Guards & Radar, Rescue & Combo Tuner, and Ops Center (Job Center, Overfit & Regime, Knowledge ROI, MCP & Osmosis Safety, Regular Campaigns).
- **Account & Settings (`OVW`, `MYA`, `OPR`, `TRN`, `SET`)**: System Overview, My Alphas, Operator Atlas, Region/Transfer Atlas, and Settings (LLM providers, Telegram, session controls).

```text
Browser (React 18 + TypeScript + Vite)
        │  Local HTTP /api (127.0.0.1:8766)
        ▼
FastAPI Backend (Python 3.11+ / Uvicorn)
        ├── backend/vendor/  (local utilities + user-provided BRAIN client)
        ├── Local SQLite DB (data/ace_studio_v2.db + Alembic migrations)
        ├── Memetic / Heuristics / Osmosis / Guards / Ops Center
        └── Optional LLM Providers & Telegram
```

> **Disclaimer:** This workspace assists local research and validation; passing local gates does not guarantee WorldQuant BRAIN submission acceptance.

---

### 2. Prerequisites

- **Python 3.11+** ([`uv`](https://docs.astral.sh/uv/) recommended, or standard `python -m venv` + `pip`)
- **Node.js 18+** (LTS 20/22 recommended, with `npm`)
- **Git**
- **WorldQuant BRAIN Account** (required for live BRAIN connectivity)

> **WorldQuant BRAIN Client Note:** Due to copyright/licensing, the official WorldQuant BRAIN client files (`ace_lib.py` and `helpful_functions.py`) are not included in this repository. Download them from your own WorldQuant BRAIN account and place them in `backend/vendor/` (or point `BRAIN_CLIENT_DIR` in `.env` to their directory). Both files are pre-listed in `.gitignore`.

---

### 3. Quick Start

#### Step 1: Clone & create `.env`

```bash
git clone https://github.com/guangnn-161/Katyusha-Order.git
cd Katyusha-Order
```

**Windows (PowerShell):**
```powershell
Copy-Item .env.example .env
```

**macOS / Linux:**
```bash
cp .env.example .env
```

*(Optional)* Uncomment `ACE_SECRETS_DIR=./data/secrets` in `.env` to keep session files and keys inside the project folder.

#### Step 2: Launch

- **Windows:**
  ```powershell
  .\run.bat
  ```
- **macOS / Linux:**
  ```bash
  chmod +x run.sh
  ./run.sh
  ```

The launcher automatically creates a local `.venv`, installs Python dependencies, runs `alembic upgrade head`, builds `frontend/dist` when missing, starts the server on **`http://127.0.0.1:8766`**, and opens your browser.

**Launcher flags:**
- `--rebuild`: Force a fresh build of `frontend/dist`.
- `--dev`: Start FastAPI `--reload` (`8766`) alongside Vite HMR (`5173`).

---

### 4. Manual Developer Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate

pip install -r backend/requirements.txt
alembic upgrade head

cd frontend && npm install && npm run build && cd ..

python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8766
```

Open `http://127.0.0.1:8766`.

---

### 5. First-Run Guide

1. **Sign In**: Open `http://127.0.0.1:8766` and sign in with your WorldQuant BRAIN account (Persona/Biometrics verification links are supported; startup never logs in automatically).
2. **Command Navigation**: Press **`Ctrl+K`** (or **`/`**) and jump to any of the 24 screens by 3-letter code (`OVW`, `MEM`, `SIM`, `EVO`, `RES`, `OSM`, `SUB`, `QGR`, `RCT`, `OPS`, `SET`, etc.) or bilingual search.
3. **Theme & Density**: Toggle **Dark / Light** and **Standard / Comfortable** from the header bar.
4. **LLM Providers & Telegram (Optional)**: Configure provider keys or Telegram controls in **Settings (`SET`)**.

---

### 6. Environment Variables (`.env`)

| Variable | Default | Description |
|---|---|---|
| `ACE_HOST` | `127.0.0.1` | Local bind host |
| `ACE_PORT` | `8766` | HTTP server port |
| `BRAIN_CLIENT_DIR` | *(empty)* | Optional external folder containing `ace_lib.py` & `helpful_functions.py` |
| `ACE_DATA_DIR` | `./data` | Local SQLite DB & cache directory |
| `ACE_SECRETS_DIR` | `~/secrets` | Session & API key directory (set `./data/secrets` for single-folder mode) |
| `ACE_MEMETIC_DATA_DIR` | `./data/memetic` | Memetic state directory |
| `ACE_MEMETIC_ENABLED` | `true` | Enable Memetic subsystem |
| `ACE_TELEGRAM_ENABLED` | `false` | Enable Telegram integration |
| `ACE_EVOLUTION_LIVE_ENABLED` | `false` | Enable live Evolution Lab |
| `ACE_ADAPTIVE_SEARCH_ENABLED` | `false` | Enable live Adaptive Search |
| `ACE_CAMPAIGN_LIVE_ENABLED` | `false` | Enable live Regular Campaigns |

---

### 7. Security, Testing & Troubleshooting

- **Security**: Binds to `127.0.0.1` by default. `.env`, `/data/`, `secrets/`, `session.pkl`, `*.db`, and `*.log` are excluded by `.gitignore`.
- **Testing**:
  ```bash
  # Frontend
  cd frontend
  npm run typecheck
  node --test tests/*.test.mjs
  node scripts/audit-terminal-ui.mjs
  npm run build
  cd ..

  # Backend (offline)
  python -m pytest -q backend/tests/test_ops_center_027.py
  ```
- **Port `8766` in use**: Override `ACE_PORT` in `.env`.
- **Reset local database**: Stop the server, delete `data/`, and rerun `run.bat` / `./run.sh`.

---

### Project Structure / Cấu trúc thư mục

```text
.
├── backend/              # FastAPI app, modules, local vendor helpers & pytest suites
├── frontend/             # React + TypeScript + Vite terminal UI & Node test suites
├── migrations/           # Alembic SQLite migrations
├── docs/                 # Feature & architecture guides
├── tools/                # CLI & verification utilities
├── support-worker/       # Optional Cloudflare Worker template
├── .env.example          # Environment configuration template
├── run.bat               # Windows launcher
└── run.sh                # macOS / Linux launcher
```
