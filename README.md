# FX-AI

**FX-AI** là hệ thống quản lý chiến lược giao dịch định lượng, quan sát thị trường thời gian thực và thực thi có kiểm soát (guarded execution) trên nền **MetaTrader 5** dành cho môi trường Linux production.

Hệ thống tách bạch rõ ràng quyền hạn: **Strategy Package** sở hữu logic Alpha và hình học thoát lệnh (Entry / SL / TP), trong khi **FX-AI** nắm toàn quyền kiểm soát rủi ro tài chính, xác thực danh tính tài khoản, khóa an toàn thực thi và giám sát vòng đời lệnh theo chỉ đạo của **Owner**.

---

## Bản phân phối

| Bản | Kho GitHub | Cập nhật |
|---|---|---|
| **Public Edition** | [`SlncTrZ/FX-AI-Public`](https://github.com/SlncTrZ/FX-AI-Public) | Bản công khai gồm 3 gói chiến lược starter; tải GitHub Release không cần token. |
| **Private Full** | `SlncTrZ/FX-AI` (private) | Kho nguồn và kênh phát hành dành cho người được cấp quyền; updater dùng token đọc repo. |

Public Edition nhận bản đã lọc một chiều từ repo nguồn và có lịch sử Git riêng. Xem [hướng dẫn cập nhật](docs/UPDATE_RUNBOOK.md#scheduled-pull-from-github-linux-demo-opt-in) để bật **AUTO UPDATE** hoặc chạy **UPDATE NOW**.

### Máy đã cài gói M30/H1 bị loại khỏi bản mới

Chạy từ môi trường Python có mã FX-AI mới, trên **bản sao ngoại tuyến nhất quán** của hai thư mục release đã niêm phong và cấu hình đã cài. Giữ `strategy.last-good.yaml` cạnh `strategy.yaml` nếu máy có file này; không dùng cấu hình mẫu thay thế.

```bash
python -B -m forex_ai.strategy.archive_preflight \
  --prior-root /snapshot/prior --target-root /snapshot/target \
  --active /snapshot/config/strategy.yaml
```

- Exit `2`: `ARCHIVE_REQUIRED` liệt kê mọi pin mất, kể cả gói không còn instance. So sánh `active` và `last_good` theo từng ID: `retired` là trạng thái gói, `instances` là trạng thái từng instance, `null` là thiếu bản dự phòng. `changed_pins` cần nâng cấp riêng (`UPGRADE_REQUIRED` nếu chỉ đổi pin). Exit `1`: snapshot không hợp lệ. Exit `0` chỉ xác nhận không mất/đổi pin.
- Công cụ chỉ đọc, không xác nhận ACK hay drain. Khi thiếu pin, dừng nâng cấp; không xóa tham chiếu, chép mặc định, dùng tùy chọn nâng pin để bỏ qua chặn hoặc khôi phục last-good cũ có thể mở lại ENTRY.
- Trên đúng bản tiền nhiệm và đúng pin, quy trình do Owner duyệt phải retire, xác nhận **cả hai worker** nhận cùng revision và chứng minh đúng tài khoản đã hết phơi nhiễm từ broker và journal (kể cả lệnh chờ, UNKNOWN, claim và reservation). Duy trì bảo vệ và đối soát. Lưu bản gốc, cấu hình, lịch sử và bằng chứng; chỉ chuyển phiên bản khi có quy trình archive và rollback đã nghiệm thu không hồi sinh ENTRY. Xem [vòng đời gói](docs/STRATEGY_PROTOCOL.md).

**Diễn tập cô lập:** `python -B -m pytest -q tests/test_archive_preflight.py -k isolated_roundtrip` dùng release và journal giả lập. Hàm `rehearse_archive` chỉ tạo cặp YAML trong bộ nhớ khi registry tiền nhiệm đã nạp, hai bản cấu hình giống hệt nhau và đã retire đúng pin, cả hai ACK còn hạn khớp revision, journal và broker đã drain. Test ghi vào thư mục tạm, kiểm tra theo catalog đích rồi khôi phục đúng byte gốc nếu cả hai bản staging chưa bị sửa. Đây không phải lệnh cài đặt hay rollback trên máy đang chạy.

## Kiến trúc & Năng lực cốt lõi

- **Lịch kinh tế:** `scan_candidates.py` và `fresh_revalidate` trong `execute_pending.py` chặn ENTRY bằng quy tắc `MACRO_EVENT_BLACKOUT`, mặc định 5 phút trước và 5 phút sau sự kiện (`FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES` / `FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES`). Lịch nằm ngoài journal tài khoản và được kiểm tra mỗi 15 phút. Lịch thiếu, quá hạn hoặc chưa xác minh đủ phạm vi sẽ chặn ENTRY; SHADOW, `missed_setups_v1`, đóng lệnh, đối soát và watchdog không bị ảnh hưởng.
- **Steward Agent v1:** `forex-ai-steward-agent.timer` chạy mỗi 4 giờ. `FOREX_AI_STEWARD_MODE=SHADOW_ONLY` mặc định chỉ ghi nhận đề xuất; `RANKING_ACTIVE` là opt-in để áp dụng khi xếp hạng.
- **Xuất nến:** `candles_latest.json` chứa 50 nến đã đóng cho mỗi khung M1, M5, M15, M30, H1 và H4; khoảng trống rollover/cuối tuần được kiểm tra từ thời điểm đóng của nến trước.
- **Multi-Instance Strategy Packages (Schema 4):** Chỉ gói có trong `deploy/strategy-package-pins.json` và khớp SHA-256 mới đủ điều kiện nạp. Thư mục có sẵn không đồng nghĩa với instance đã cấu hình. Đối chiếu [danh mục](docs/STRATEGY_CATALOG.md), chế độ `shadow`/`trade` và xác nhận của cả hai worker trước khi kết luận về runtime.
- **Broker-Authoritative Risk & Execution Fences:** Neo vốn gốc `V0` một lần từ equity thực tế, tính lot/margin/lỗ thực tế theo hợp đồng broker, giữ chỗ rủi ro bền vững (`BEGIN IMMEDIATE`) và đối soát dương tính sau khớp lệnh (`broker readback`), bảo vệ xuyên tiến trình bằng file lock (`fcntl.flock`).
- **News Ingest & Macro Pass 1/2:** Webhook [NEWS-01](docs/NEWS_INGEST.md) trả `202` khi đã ghi nhận hoặc phát hiện bản trùng. Tin nghiên cứu không vào hàng đợi Pass 1. Với tin đủ điều kiện, worker phân loại riêng; điểm AI không cấp quyền mở lệnh.
- **H1 Market Intelligence & AI Cross-Check:** Kết hợp phân tích H1 định lượng với `H1_VISION_D3_REVIEW` (đọc nến OHLC H1 qua OpenAI-compatible reasoning/vision endpoint ở vai trò `ADVISORY_ONLY`), tự động nhận diện đóng phiên cuối tuần FX/Metals và cửa sổ bảo trì Chủ Nhật crypto.
- **Manual Protective Watchdog:** `forex-ai-manual-watchdog.service` (opt-in) giám sát vị thế thủ công thiếu SL/TP: sau grace 100 ms ưu tiên gắn phần bảo vệ còn thiếu (giữ phần đã có; SL theo volume thực không vượt 50% giới hạn risk/trade của tài khoản, TP 2R), chỉ dùng đóng fallback sau kiểm tra lại nếu không bảo vệ được; vị thế đã có đủ SL/TP (BTC/XAU) có thể siết SL trailing 0.15R gốc từ 0.8R, giữ nguyên TP và không nới SL. Khi phát hiện vị thế không an toàn vẫn kích hoạt hàng rào khóa mở lệnh mới.
- **Owner Command Center UI (React + Vite):** Bảng điều khiển thời gian thực qua SSH / Owner Gateway với xác thực `Owner` vs `Viewer` (chỉ đọc), hỗ trợ `ARM` / `DISARM` / `KILL` / `UNKILL`, cấu hình Model/Fallback & Telegram Bot, quản lý `SERVICE HEALTH`, và chuyển đổi tài khoản MT5 an toàn.

---

## Luồng xử lý tổng quan

```text
MT5 Terminal (RPyC) ──► Resync & Contract Fingerprint ──► Market Snapshots + H1 Bias
                                                               │
fx-news Webhook ──────► News Ingest (202) ──► Macro Pass 1 ────┼──► Strategy Evaluators
                                                               │
                                                               ▼
Broker Readback ◄── Guarded Dispatch (CAS + Lock) ◄── Risk & Portfolio Arbiter
      │                                                        │
      └──► Reconcile & Manual Watchdog                         └──► Shadow Simulator (isolated)
```

---

## Mô hình An toàn & Quyền hạn

| Nguyên tắc | Cơ chế thực thi |
|---|---|
| **Fail-closed mặc định** | Database mới khởi tạo ở `armed=0, kill_switch=1`; thực thi lệnh thật tách riêng qua công tắc `Entry Execution`. |
| **Cách ly SHADOW vs TRADE** | `SHADOW` mô phỏng độc lập trên tick thật để đánh giá năng lực chiến lược, không chạm tài khoản thật. |
| **Khóa bảo vệ khẩn cấp** | `DISARM` và `KILL` chặn mở mới ngay lập tức nhưng vẫn giữ quyền `EmergencyReduceOnlyAuthority` để đóng/siết SL. |
| **Toàn vẹn bản phát hành** | Backend và UI phải khớp tag/SHA phát hành (`RELEASE_IDENTITY_UNTAGGED` từ chối `ARM`); Linux là nền tảng production, Windows dùng cho sandbox. |
| **Sẵn sàng MT5 có bằng chứng** | Cổng RPyC mở chỉ là reachability. Từ `v0.3.20`, `bootstrap`/`verify` probe `initialize`/`version`/`terminal_info`/account trong runtime venv; `MT5_READY` không thay thế bind tài khoản hay quyền giao dịch. |
| **Tách DEMO và LIVE** | Mỗi môi trường một home/config/journal/volume Wine/unit set riêng; nghiệm thu DEMO trước, chuyển LIVE cần Owner duyệt riêng. Cài đặt/nâng cấp không đổi `ARM`/`DISARM`/`KILL`. |

---

## Điều hướng tài liệu (SSOT)

Tài liệu dự án được quản lý tập trung theo bản đồ chuẩn hóa tại **[Documentation INDEX — SSOT](docs/INDEX.md)**.

| Mục đích | Tài liệu chuẩn |
|---|---|
| Cài đặt lần đầu trên Linux | [Installation Runbook](docs/INSTALLATION.md) |
| Vận hành Owner Dashboard & CLI | [Operator User Manual](docs/OPERATOR_USER_MANUAL.md) |
| Kiến trúc hệ thống & luồng dữ liệu | [System Architecture](docs/ARCHITECTURE.md) |
| Nâng cấp & Rollback bản phát hành | [Update & Rollback Runbook](docs/UPDATE_RUNBOOK.md) |
| Chẩn đoán sự cố & mã lỗi | [Troubleshooting Guide](docs/TROUBLESHOOTING.md) |
| Hợp đồng Webhook Tin tức | [News Ingest Contract](docs/NEWS_INGEST.md) |
| Hợp đồng AI Advisory & H1 Vision | [AI Decision Advisory](docs/OLLAMA_AI_SAFETY_GATE.md) |
| Quy trình phát triển Frontend UI | [Command Center UI README](dashboard/ui/README.md) |
| Vận hành Daemon & Timer | [Observation Workers Runbook](deploy/OBSERVATION_WORKERS_RUNBOOK.md) |

---

## Cấu trúc thư mục chính

```text
src/forex_ai/          # Core engine (strategy, risk, execution, journal, dashboard, market, mt5)
dashboard/ui/          # Owner Command Center frontend (React / TypeScript / Vite)
deploy/                # Systemd units, strategy package pins & reviewed strategy packages
scripts/               # CLI vận hành, installer, release bundler, worker entrypoints & SSOT gate
config/                # Cấu hình runtime chuẩn (market-closures.yaml, market-context.yaml, sizing-policy.json)
docs/                  # Canonical contracts, kiến trúc, hướng dẫn cài đặt & vận hành (SSOT)
tests/                 # Bộ kiểm thử hồi quy Python, sandbox & contract tests
```
