# FX-AI Operator User Manual

**Classification:** Operator & Runbook Guide.
**Canonical Authorities:** [Strategy Authority](STRATEGY_AUTHORITY.md) · [Runtime Policy](RUNTIME_POLICY_CONTRACT.md) · [Strategy Controls](STRATEGY_CONTROLS.md) · [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md) · [Installation](INSTALLATION.md).

Hướng dẫn vận hành chuẩn cho **Owner** trên môi trường Linux production (cài đặt, gắn tài khoản MT5, chuyển đổi tài khoản an toàn, vận hành Owner Command Center, tin tức webhook và xử lý sự cố).

---

## 1. Mô hình An toàn & Kiểm tra trước khi thao tác

1. Đọc [STATUS.md](../STATUS.md) để nắm bối cảnh lịch sử, sau đó kiểm tra trực tiếp trạng thái live trên host qua `/api/release`, `/api/status`, revision cấu hình đang hiệu lực, worker ACK, tài khoản MT5 đang bind và các intent chưa đóng. **Không suy đoán trạng thái live từ file YAML nguồn.**
2. Mặc định khởi tạo an toàn (fail-closed): ứng dụng ở `mode="OBSERVE"`, database mới có `armed=0, kill_switch=1`, và quyền thực thi lệnh thật tách riêng qua công tắc **Entry Execution**.
3. `ARM` là điều kiện cần để xét mở lệnh mới, **không phải** lệnh bỏ qua risk gate. `ARM` yêu cầu UI và backend khớp đúng bản phát hành (`RELEASE_IDENTITY_UNTAGGED` chặn `ARM`). `DISARM` và `KILL` khóa toàn bộ lệnh mở mới nhưng vẫn giữ `EmergencyReduceOnlyAuthority` để đóng vị thế hoặc siết SL.

---

## 2. Vòng đời Strategy Package

- **Thêm gói mới:** Đặt package vào đúng `deploy/strategies/<INSTRUMENT>/<TF_Name>/`, ghim SHA-256 trong `deploy/strategy-package-pins.json`. Instance mới mặc định khởi tạo ở `SHADOW`; chỉ Owner bật `TRADE` khi đã đủ điều kiện và runtime hỗ trợ. Không dùng strategy của cặp này cho cặp khác.
- **Sửa tham số:** Original Preset chỉ đọc. Owner điều chỉnh khẩu vị rủi ro qua **Operating Profile** theo [Strategy Authority](STRATEGY_AUTHORITY.md), không chỉnh sửa logic Alpha/Entry/SL/TP của package.
- **Tạm dừng / Gỡ bỏ:** `SHADOW` vẫn tính tín hiệu và mô phỏng độc lập; `Pause`/`Remove` (`DRAINING`) ngừng đánh giá mới nhưng giữ lịch sử; `Retire` khóa `ENTRY` và giữ tombstone. Lệnh `manage_packages remove` từ chối gỡ pin nếu package đang active hoặc còn tham chiếu trong `inactive_instances`/`retired_packages`. Xem [Strategy Protocol §0.2](STRATEGY_PROTOCOL.md#02-strategy-package-lifecycle-policy--owner-approved-direction-2026-11-25).

---

## 3. Cài đặt & Gắn tài khoản MT5 (Account Binding)

- Thực hiện cài mới theo [Installation](INSTALLATION.md) và nâng cấp theo [Update Runbook](UPDATE_RUNBOOK.md).
- **Installer safety lock:** Database mới tạo tự động gán `armed=0, kill_switch=1, reason=INSTALLER_SAFE_DEFAULT`. Để gỡ khóa mặc định này sau khi kiểm tra xong, chạy đúng lệnh kiểm toán offline:
  ```bash
  python scripts/reset_installer_safety_lock.py --confirm RESET-INSTALLER-SAFETY-LOCK
  ```
  *(Lệnh này từ chối nếu đang `ARM`, đang maintenance hoặc `KILL` do Owner đặt thủ công, và không bao giờ tự `ARM`.)*
- **Account Binding:** Chạy `scripts/bind_account.py` để xem trước `login/server/currency` và `fingerprint`, sau đó xác nhận bằng `--confirm --expected-fingerprint <reviewed-fingerprint>` trong đúng Python venv và `HOME` của service. Xem chi tiết tại [Deployment Guide](DEPLOYMENT_GUIDE.md#required-account-binding).

---

## 4. Chuyển đổi Tài khoản MT5 & Reset sạch (Account Switch)

Có thể thực hiện trực tiếp qua **Owner Dashboard** (`05 / SETTINGS → Hạ tầng & vận hành → SWITCH ACCOUNT` hoặc form **Đăng nhập MT5**) hoặc qua CLI chuẩn. Hệ thống bắt buộc đang ở trạng thái **`DISARMED`**, 0 vị thế mở và 0 lệnh chờ.

### Bước 1: Đăng nhập MT5 mới (UI Dashboard hoặc noVNC)
- **Cách 1 (Dashboard):** Trên tab `05 / SETTINGS`, dùng form **Đăng nhập MT5** (`/api/owner/mt5-login`). Nếu hệ thống đang `ARMED`, giao diện sẽ bật hộp thoại **`Yêu cầu DISARM`** nhắc bạn tắt `ARM` trước.
- **Cách 2 (noVNC):** Mở SSH tunnel `ssh -L 8080:127.0.0.1:8080 <operator>@<host-ip>`, truy cập `http://localhost:8080/vnc.html` (lấy mật khẩu từ `~/.config/forex-ai/mt5_ui_password`), vào `File -> Login to Trade Account`, chọn *Save password*, rồi đóng tunnel sau khi xong.

### Bước 2: Thực thi Switch (UI modal hoặc CLI)
- Trên UI, modal **SWITCH ACCOUNT** hiển thị đối chiếu `TÀI KHOẢN CŨ → MỚI`, cho phép chọn chính xác mã broker (ưu tiên hậu tố chuẩn như `XAUUSDm` thay vì mã phụ như `XAUUSD247m`) và gửi kèm `request_id` chống bấm đúp.
- Hoặc chạy script tương đương trên host:
  ```bash
  python scripts/switch_mt5_account.py
  ```
- **Cơ chế an toàn của Switch:**
  1. Dừng các background writer (trừ `dashboard` và `owner-gateway`), đọc lại MT5 xác nhận 0 vị thế mở / 0 lệnh chờ.
  2. Sao lưu và chạy `PRAGMA quick_check` trên DB cũ trước khi tạo DB mới ở `DISARMED` (giữ `KILL`/maintenance cũ), bind fingerprint mới và neo `V0`.
  3. Nếu bất kỳ bước nào lỗi sau khi dừng unit hoặc unlink DB, hệ thống tự động **rollback** đồng bộ DB, `account_fingerprint`, `account-symbol-map.json` và khởi động lại các unit đã dừng.
  4. Sau khi `BIND`/`SWITCH` thành công, hệ thống chỉ **đọc lại** `terminal_info().trade_allowed`; **không tự bật Algo Trading** cho terminal external/native khi chưa có yêu cầu riêng của Owner. Chỉ Docker/Wine (Linux, legacy) còn cố gắng bật và chỉ báo ON khi đọc lại xác nhận:
     - **Docker/Wine (Linux):** container `forex-mt5` (hoặc `FOREX_AI_MT5_CONTAINER_NAME`), chỉ nhắm cửa sổ `terminal64.exe` duy nhất trên `DISPLAY=:0`; không fallback sang cửa sổ khác.
     - **KVM/Windows external (`MT5_ENGINE=external` qua RPyC tin cậy hiện có) hoặc native Windows:** chỉ đổi khi Owner gọi rõ nút/API bật-tắt Algo Trading; điều khiển đúng tiến trình/cửa sổ có class chính xác `MetaQuotes::MetaTrader::5.00` thuộc `terminal64.exe` suy ra từ `terminal_info().path` (thư mục hoặc file exe), kiểm tra lại tài khoản (login/server/currency), trạng thái Algo, focus và bàn phím không bận ngay trước khi gửi `Ctrl+E`, rồi đọc lại trong thời gian giới hạn.
     - Nếu không xác định được đúng cửa sổ/phiên, trạng thái bị chặn (`tradeapi_disabled`), bàn phím bận, có thao tác đồng thời, hoặc không đọc lại được kết quả, thao tác **fail closed**: không gửi toggle mù, không báo ON giả; API trả mã lỗi rõ (`MT5_ALGO_TRADING_TARGET_UNSUPPORTED`, `..._TARGET_UNAVAILABLE`, `..._TARGET_AMBIGUOUS`, `..._SESSION_CHANGED`, `..._API_DISABLED`, `..._FOCUS_FAILED`, `..._KEYBOARD_BUSY`, `..._BUSY`, `..._DRIVER_UNAVAILABLE`, `..._TOGGLE_FAILED`). Khi đó mở đúng terminal MT5 và bật/tắt Algo Trading thủ công (`Ctrl+E`), rồi kiểm tra lại. Các thao tác này **không** tự đổi `ARM`, `Entry Execution`, mode chiến lược hay quyền tài khoản.

### Bước 3: Kiểm tra nghiệm thu sau Switch
```bash
curl -s --unix-socket "$XDG_RUNTIME_DIR/forex-ai-dashboard.sock" -H 'Host: 127.0.0.1:8765' http://localhost/api/status | jq '{account_bound: .account.bound, financial_state: .account.financial_state, balance: .account.financials.balance, control_armed: .control.armed, health: .health.healthy, heartbeat: .heartbeat.health_state, tick_stream: .ticks.stream_state}'
```
Yêu cầu đạt chuẩn: `account_bound: true`, `financial_state: "LIVE"`, `control_armed: false` (trừ khi truyền `--arm` hợp lệ), và `heartbeat.health_state` ổn định.

---

## News ingest runbook

Nguồn tin duy nhất đi vào FX-AI là webhook `POST /api/news/ingest` từ container `fx-news` (hợp đồng chi tiết: [News Ingest](NEWS_INGEST.md)).

- **Rotate API Key (Owner only):**
  1. Tạo key ngẫu nhiên 32 byte hex, lưu vào `$HOME/.config/forex-ai/news.env` (mode `600`). Không echo ra terminal chung.
  2. Khởi động lại gateway: `systemctl --user restart forex-ai-owner-gateway`.
  3. Cập nhật key mới sang `fx-news`. Trong môi trường thử cô lập, đối chiếu `202` và `news_id` trên từng đích. Nếu gateway trả `503 NEWS_INGEST_UNAVAILABLE`, kiểm tra biến môi trường trong `EnvironmentFile`.
- **Theo dõi hàng chờ:** `202` xác nhận đã nhận hoặc gặp bản trùng, không phải điểm AI. Tin `Research only` không có Pass 1. Với tin thường, đối chiếu `news_id` trong `macro_pass1_pending_v2` và `macro_flows_v2`. Worker kiểm tra mỗi 2 giây nhưng mỗi bài chỉ có tối đa 3 lượt trong 2 giờ; xem [quy tắc retry](NEWS_INGEST.md).
- **`409 NEWS_INGEST_CONFLICT`:** Cùng `(source_id, external_id)` nhưng khác nội dung `title`/`text` — không xóa DB, đối chiếu bản đúng phía sender và dùng `external_id` mới nếu sửa nội dung.

---

## 6. Vận hành Owner Command Center (Dashboard UI)

Bảng điều khiển truy cập qua SSH / Owner Gateway ([Owner Tunnel](OWNER_TUNNEL.md)), phân quyền chặt giữa **Owner** (đọc/ghi có xác thực) và **Viewer** (chỉ đọc):

| Khu vực | Chức năng & Nguyên tắc đọc đúng dữ liệu |
|---|---|
| **Account Cards & Equity** | Hiển thị `balance`, `equity`, `PnL` theo đơn vị gốc của broker và nguồn gốc baseline `V0` (2 chữ số thập phân). Giá trị thiếu là `UNKNOWN`, không phải `0`. |
| **Tick Matrix & Signal Wall** | Dữ liệu đo đạc trực tiếp từ tick/nến đã đóng (`/api/signal-wall`). |
| **`04 / NEWS` (Macro Orbital)** | Tin đã xác minh từ `fx-news` kèm badge **`P1 PASS`** / **`P1 REJECT`** từ Macro Pass 1. Pass 2 chạy bất đồng bộ ở vai trò `ADVISORY_ONLY`. |
| **`05 / SETTINGS` (Giao dịch & Thông báo)** | • Các công tắc boolean **tự động lưu ngay** khi gạt (`/api/owner/settings`).<br>• **Entry Execution:** bật/tắt quyền vào lệnh thật (bật yêu cầu đang `DISARMED`).<br>• **AI Decision & Model Providers:** cấu hình 3 vai trò (**Decision**, **Reasoning**, **Vision** × Primary/Fallback 1/Fallback 2) và nút **Test API Provider** thử đúng cặp `(role, slot)` từ bản nháp.<br>• **Telegram Bot API:** cấu hình Chat ID & Bot Token (`0o600` vào `telegram.env`, che thành **`••••••••••••••••`** khi tải lại); **Gửi tin thử** dùng bản nháp không tự lưu.<br>• **MT5 Login & SWITCH ACCOUNT:** nếu đang `ARMED`, thao tác yêu cầu `DISARM` sẽ mở hộp thoại **`Yêu cầu DISARM`**.<br>• **Lưu cấu hình:** `SAVE ACK` (POST đã nhận) **khác** `ĐỌC LẠI` (GET xác nhận). Nếu đọc lại lỗi, nút `SAVE CHANGES` bị khoá để không gửi lại bằng revision cũ — bấm **`TẢI LẠI CẤU HÌNH`** trước. |
| **`05 / SETTINGS` (Service Health)** | • Hiển thị danh sách systemd unit được allowlist (bao gồm `forex-ai-manual-watchdog.service`) và badge **`Algo Trading: ON / OFF`**.<br>• Hỗ trợ `start` / `stop` / `restart` / `run_once` (`ACCEPTED` vs `SUCCESS` read-back) và nút **`Active all`** bật đồng bộ các service/timer cần thiết.<br>• Thao tác `stop`/`restart` lên `dashboard` hoặc `owner-gateway` có cảnh báo ngắt kết nối trình duyệt. |
| **`06 / LOGS`** | Hiển thị gọn 1 dòng (nội dung tiếng Việt + `TYPE` + thời gian bên phải); bấm vào từng hàng để mở rộng chi tiết (`reasons`, `details`, mã lỗi gốc). |
| **`07 / EXECUTION WORKFLOW`** | Đọc riêng `Candidate AI` và `Macro P2`. `AI pending` là đang chờ; `Worker offline` là thiếu heartbeat; `AI unavailable`, `No history` hoặc `Not assessed` không tương đương điểm 0. Theo dõi chuỗi Candidate → Risk → Intent → Send → Reconcile (`EXECUTE` chưa phải fill thật). Các candidate bị chặn bởi `MIN_LOT_EXCEEDS_RISK_CAP` vẫn được **Shadow Simulator** ghi nhận với min-lot fallback (`0.01`) để bảo toàn dữ liệu đánh giá chiến lược. |
| **`09 / OWNER CONTROLS → CONFIG → STRATEGIES`** | Hiển thị `desired`, `saved`, `applied`, `effective` và `readiness` cho từng instance, theo nhóm **instrument × decision timeframe**. Thay đổi mode dùng revision CAS và xác nhận worker (`verify_ack: true`). |
| **`05 / SYSTEM CONFIGURATION & CONTROLS → EQUITY & TRADES`** | **`CLOSE ALL`** nằm dưới **`REFRESH`**, chỉ Owner thấy. Hộp thoại đọc tài khoản đã bind và số vị thế từ broker; xác nhận bằng nút **`CONFIRM CLOSE ALL`**. Áp dụng cho cả vị thế tay và chiến lược trên MT5 Hedging, với quyền Execution hoặc Reduce-only hiện hành. Lệnh chờ, ARM và KILL giữ nguyên. Nếu có vị thế còn mở hoặc bằng chứng chưa đủ, hộp thoại báo riêng từng ticket. |
| **`09 / OWNER CONTROLS`** | **`UNKILL`** xuất hiện khi KILL bật. Xác nhận bằng nút, giữ `DISARMED`; `CLEAR KILL` là token API, không phải chữ cần gõ.<br>• **`SYSTEM DIAGNOSTICS`** đọc từng nguồn độc lập: một nguồn lỗi không xoá các nguồn còn lại.<br>• **`AUTO UPDATE`:** `UPDATE NOW` chỉ nhận receipt sau mốc bắt đầu trong thời hạn theo dõi; receipt cũ chỉ hiện là lịch sử. Hết hạn báo **chưa xác minh**. |

### 6.1 Trạng thái điều khiển & xác nhận thao tác

- **ARM đã lưu ≠ được mở lệnh.** Dòng **ENTRY CONTROL** tách các trạng thái: `ARMED`, `ARMED · EXECUTION OFF` (công tắc Entry Execution tắt), `ARMED · GATES BLOCKED` (thiếu điều kiện gửi lệnh), `ARMED · GATES UNVERIFIED` (chưa đọc được readiness), `DISARMED`, `KILL ACTIVE`, `MAINTENANCE`, `STATUS UNKNOWN`.
- **`STATUS UNKNOWN` không phải `DISARMED`:** khi response thiếu `control.armed`, UI không tự suy ra trạng thái tắt.
- **`maintenance`** lấy từ boolean `control.maintenance` của `/api/status`, không chỉ dựa vào chuỗi `reason` (reason có thể là `OPERATOR_EMERGENCY_STOP`).
- **Xác nhận bằng nút, không bằng phím:** hộp thoại chỉ nhận thao tác qua nút xác nhận; `Esc` đóng đúng hộp thoại trên cùng, `Tab` bị giữ trong hộp thoại, focus trả về nút đã mở.
- **Switch chống mất phản hồi:** `request_id` được lưu theo `fingerprint` tài khoản đích + mapping broker đã chuẩn hoá. Mất phản hồi/đóng hộp thoại/tải lại trang vẫn thấy banner **`KIỂM TRA LẠI YÊU CẦU`** và gửi lại **đúng** `request_id` đó; không tạo lần chuyển mới. Nếu mapping thay đổi, UI chặn và giữ yêu cầu cũ. Yêu cầu chỉ được xoá khi phản hồi có `fingerprint` khớp **và** status bắt đầu bằng `ACCOUNT_SWITCHED`.
- **Không dùng thay đổi cấu hình làm kết quả của lần cập nhật trước:** sau khi bấm `UPDATE NOW`, UI kiểm tra tag đích/receipt có thứ tự thời gian sau mốc bắt đầu; receipt cũ chỉ hiện ở mục lịch sử.

*(Xem thêm chi tiết hợp đồng SHADOW tại [SHADOW Signal Tracking](SHADOW_SIGNAL_TRACKING.md) và dữ liệu tài khoản tại [MT5 Account-Driven Runtime](MT5_ACCOUNT_DRIVEN_RUNTIME.md).)*

---

## 7. Snapshot nến local (Candle Exporter)

Exporter chỉ đọc ghi ra `<data_dir>/runtime/candles_latest.json` cho từng symbol: cửa sổ đầy đủ có 50 nến đã đóng cho mỗi khung `M1/M5/M15/M30/H1/H4`, kèm timestamp UTC, mốc đóng cuối và tuổi dữ liệu. Khi kiểm tra gap qua rollover/cuối tuần, tính khoảng nghỉ từ thời điểm **đóng** nến trước đến lúc mở nến kế tiếp. Chỉ `OK` mới biểu thị cửa sổ đủ và còn mới; không coi `GAPPED_BARS`, `STALE`, `OFF_SESSION`, `INSUFFICIENT_BARS` là dữ liệu đầy đủ. Có thể chạy tay một lần qua `python scripts/export_candles.py` khi timer chưa chạy.

---

## 8. Xử lý sự cố & Ranh giới vận hành

- `MACRO_EVENT_BLACKOUT` chặn entry mới ở cả scan và `fresh_revalidate`. SHADOW và `missed_setups_v1` vẫn chạy; close, reconcile và watchdog không bị chặn.
- `forex-ai-steward-agent.timer` mặc định chạy ở chế độ `SHADOW_ONLY`, mỗi 4 giờ (`00,04,08,12,16,20:15 UTC`). Timer không nằm trong allowlist của Service Health; kiểm tra lịch bằng `systemctl --user list-timers --all forex-ai-steward-agent.timer`.
- Mở **CONFIG → FIRST RUN & SETTINGS → Steward** bằng tài khoản Owner. `DEFAULT` / `NO_CONFIG` nghĩa là chưa lưu cấu hình riêng, không có revision cần scanner xác nhận. ACK của Steward độc lập với ACK cấu hình chiến lược. Xem `Effective` để biết chế độ thực tế; số mẫu real/shadow không tự bật `ACTIVE`.
- Dùng **View Steward history** để xem lịch sử chỉ đọc. Đổi chế độ cần xem trước và xác nhận cùng revision; nếu revision đã đổi, hãy xem trước lại. `ACTIVE` chỉ xếp hạng hoặc hạ ưu tiên về Shadow khi đủ [điều kiện vận hành](RUNTIME_POLICY_CONTRACT.md#steward-agent-v1), không cấp quyền vào lệnh hay sửa mức rủi ro.

- Khi gặp `STALE_TICK`, `GAPPED_BARS`, sai lệch mapping, vị thế thiếu bảo vệ (`EXTERNAL_POSITION_UNPROTECTED`), hoặc intent ở trạng thái `SEND_STARTED`/`UNKNOWN`: **giữ nguyên hàng rào chặn mở mới**, bảo toàn bằng chứng trong journal và đối soát trực tiếp với broker trước mọi thao tác.
- Tuyệt đối không xóa dòng trong journal, không khôi phục DB cũ lên dữ liệu đang chạy, và không tự ý gỡ khóa `KILL` khi chưa xác định nguyên nhân gốc.
- Tham khảo đầy đủ tại [Troubleshooting](TROUBLESHOOTING.md), [Deployment Guide](DEPLOYMENT_GUIDE.md), và [Observation Workers Runbook](../deploy/OBSERVATION_WORKERS_RUNBOOK.md).
