# Mushroom Script — ESP32-WEB Gantry & gRPC Scan Orchestrator

Microservice điều khiển giàn CNC 2 trục (`ESP32-WEB` / MKS DLC32) để quét tự động giàn nấm theo lộ trình ziczac `3×5` và gọi gRPC sang `CaptureService` (bên repo `mushroom_AI`) để chụp ảnh từ camera Tapo C222 và đẩy thẳng lên MinIO/SILO.

## 1. Kiến trúc MVC & Microservice

```text
mushroom_script/
├── app/
│   ├── main.py                 # FastAPI entry point + lifespan + middleware + exception handlers
│   ├── dependencies.py         # Service DI (get_scan_service)
│   ├── core/                   # Settings (.env), AppError, X-API-Key, logging
│   ├── models/                 # ScanSession, ScanStep, ScanStatus
│   ├── schemas/                # Pydantic DTOs (ScanStartRequest, ScanJobRead, Esp32SettingsRead, ...)
│   ├── repositories/           # ScanRepository (session state + manifest.json + optional local fallback)
│   ├── services/               # ScanService (serpentine 3x5, $H, G53 $27, retry, continue/stop)
│   ├── routers/                # HTTP Controllers: /api/v1/health, /api/v1/scans/*
│   ├── hardware/               # Esp32WebGantryClient (HTTP + ws:81), Camera fallback
│   ├── grpc/                   # gRPC package: generated/ (stubs), client/ (CaptureService), server/ (future)
│   └── utils/                  # Pagination helper
├── proto/capture.proto         # gRPC contract với CaptureService
├── scripts/
│   ├── setup.ps1               # Tạo .venv + cài requirements + tạo .env
│   ├── run.ps1                 # Khởi chạy FastAPI ở port 8001
│   ├── run_scan.py             # CLI chạy kịch bản quét trực tiếp
│   └── compile_proto.py        # Biên dịch proto/capture.proto -> app/grpc/generated/
└── tests/                      # pytest unit + controller + gRPC mock tests
```

## 2. Cài đặt & chạy trên Windows (PowerShell)

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

Cập nhật `.env` (mẫu tại `.env.example`):

```env
ESP32_BASE_URL=http://mks_grbl.local
SCAN_STEP_X_CM=16.5
SCAN_STEP_Y_CM=17.0
SCAN_SETTLE_SECONDS=1.0
SCAN_CAPTURE_MODE=grpc
CAPTURE_GRPC_TARGET=127.0.0.1:50051
SCAN_CAPTURE_MAX_RETRIES=2
SCAN_ON_CAPTURE_ERROR=continue
MINIO_BUCKET=mushroom-images
```

### Chạy bằng CLI

```powershell
# Mô phỏng không cần phần cứng:
.\.venv\Scripts\python.exe scripts\run_scan.py --dry-run --settle 0.1

# Chạy thật (đảm bảo MinIO + capture_service ở mushroom_AI đang bật):
.\.venv\Scripts\python.exe scripts\run_scan.py
```

### Chạy dưới dạng HTTP Microservice (port `8001`)

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\run.ps1
```

Truy cập Swagger UI tại <http://127.0.0.1:8001/docs>:
- `GET /api/v1/scans/esp32-settings` — đọc cấu hình `$110/$111/$130/$131/$27` từ mạch ESP32-WEB
- `GET /api/v1/scans/capture-health` — kiểm tra gRPC Capture Service + Camera + MinIO
- `POST /api/v1/scans/start` — chạy kịch bản quét (hỗ trợ override toàn bộ tham số)
- `GET /api/v1/scans/current` / `GET /api/v1/scans/{scan_id}` — xem tiến độ & object keys trên MinIO
- `POST /api/v1/scans/{scan_id}/cancel` — dừng an toàn và đưa trục về tọa độ `$27`

## 3. Kiểm thử & Lint

```powershell
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m ruff check app scripts tests
```
