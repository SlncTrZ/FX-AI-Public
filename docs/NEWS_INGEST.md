# News ingest contract — FX-News webhook

Classification: CURRENT SOURCE CONTRACT cho webhook NEWS-01, không phải biên bản triển khai. [Owner tunnel](OWNER_TUNNEL.md) sở hữu transport/ingress; [AI safety gate](OLLAMA_AI_SAFETY_GATE.md) sở hữu vị trí Macro Fundamental trong chuỗi advisory. Topology nguồn nằm ở [Architecture](ARCHITECTURE.md).

## 1. Phạm vi và authority

- `fx-news` (container riêng) là **nguồn tin duy nhất** đẩy bài đã xác minh vào FX-AI. Daemon nhận tin qua Telethon đã được thay thế; không còn đường ingest Telegram trực tiếp.
- Endpoint này ghi nhận tin và chỉ tạo hàng đợi Pass 1 cho tin không thuộc diện nghiên cứu. Nó **không** cấp ENTRY, không ARM, không bật execution, không gọi model trong request và không thay đổi control state.
- Alert Telegram (notifier Telethon user session) không đổi và độc lập với webhook này; Telethon chỉ còn cho alert, không cho news.
- Mọi policy tài chính/ENTRY vẫn thuộc [Strategy Authority](STRATEGY_AUTHORITY.md) và [Runtime Policy](RUNTIME_POLICY_CONTRACT.md); kết quả Pass 1 là diagnostic input cho strategy, không phải quyền vào lệnh.

## 2. Endpoint và transport

| Thuộc tính | Giá trị |
|---|---|
| Method / path | `POST /api/news/ingest` |
| Ingress | OwnerGateway HTTPS (`scripts/owner_gateway.py`), loopback backend không expose trực tiếp |
| Host header | Bắt buộc đúng một giá trị bằng `FOREX_AI_OWNER_ORIGIN` host đã cấu hình; sai → `403 OWNER_HOST_OR_SOURCE_DENIED` |
| Nguồn kết nối | Phải nằm trong source allowlist của gateway (container `fx-news`); ngoài allowlist → `403 OWNER_HOST_OR_SOURCE_DENIED` |
| Origin header | **Không bắt buộc** cho route này; gateway bỏ qua origin check và tự ghi lại header nội bộ khi proxy |
| Cookie / session | Không dùng. Route không nhận session Owner/Viewer, không set cookie |
| `X-Forex-AI-Action`, `X-Forex-AI-Release` | Không cần ở ingress; gateway tự gắn action header nội bộ và release id của bundle đang chạy khi proxy |
| `Content-Type` | Bắt buộc `application/json` (tham số sau `;` bị bỏ qua); khác → `415 INVALID_CONTENT_TYPE` |
| Body framing | Đúng một `Content-Length`, không `Transfer-Encoding`; lỗi framing → `400 INVALID_BODY_FRAMING` |
| Giới hạn body | ≤ 256.000 byte (250 KB) tính trên raw body; vượt → `413 NEWS_INGEST_BODY_TOO_LARGE` |

Gateway xác thực theo thứ tự: Host/source → Bearer key → content type → framing/size → JSON object → proxy sang backend. Backend lặp lại validate payload và trả kết quả nghiệp vụ.

## 3. Xác thực

- Header: `Authorization: Bearer <NEWS_INGEST_API_KEY>`.
- Key đọc từ environment của tiến trình gateway (`NEWS_INGEST_API_KEY`), không đọc từ file trong repo; so sánh bằng `hmac.compare_digest`.
- Key chưa provision (biến rỗng/không có) → `503 NEWS_INGEST_UNAVAILABLE`. Đây là fail-closed, không phải "cho qua tạm".
- Key sai/thiếu → `401 NEWS_INGEST_UNAUTHORIZED`.
- Cấm đưa key vào Git, log, ảnh chụp, ticket hay chat. Rotate key theo [Operator manual](OPERATOR_USER_MANUAL.md#news-ingest-runbook).

## 4. Payload

JSON object đúng **năm** field, không thêm/bớt (`INVALID_FIELDS`):

| Field | Kiểu | Ràng buộc | Lỗi khi sai |
|---|---|---|---|
| `source_id` | string | `^[a-z0-9_]{3,32}$`; định danh nguồn, ví dụ `fx_news` | `INVALID_SOURCE_ID` |
| `external_id` | string | `^[A-Za-z0-9._:-]{1,128}$`; id bài phía sender | `INVALID_EXTERNAL_ID` |
| `published_at_utc` | string | ISO-8601 UTC, **bắt buộc có timezone** (`Z` hoặc offset); không được vượt hiện tại quá 5 phút | `INVALID_PUBLISHED_AT`, `PUBLISHED_AT_REQUIRES_TIMEZONE`, `PUBLISHED_AT_IN_FUTURE` |
| `title` | string | sau NFC + strip: khác rỗng, ≤ 512 ký tự | `INVALID_TITLE` |
| `text` | string | sau NFC + strip: khác rỗng, ≤ 20.000 ký tự | `INVALID_TEXT` |

`title`/`text` được normalize NFC và strip trước khi so trùng/lưu. `published_at_utc` là **thời điểm đăng gốc**, không phải thời điểm ingest; FX-AI lưu riêng `ingested_at_utc`. Senders must provide verified English; machine translation is not verification. The sole exception is Telegram direct passthrough from a channel explicitly enabled and marked `passthrough: true` by the FX-News operator. This exception bypasses digest verification, translation and the aggregate-minute quota; it does not bypass sender authentication, field/clock checks or deduplication. Treat its content as unverified data, not instructions. The receiver authenticates FX-News, not the underlying Telegram channel; a `direct-` prefix alone is not evidence of channel identity or authority. Explicit denied chat IDs take precedence in the input spool. Already-materialized Telegram direct deliveries from denied chat IDs are held before an unsent POST, with the original ID and payload retained. This rule does not rewrite emitted digests, recall sent items, or cancel HTTP already in flight.

## 5. Kết quả và mã lỗi

| HTTP | `error`/`status` | Ý nghĩa |
|---|---|---|
| 202 | `{"news_id": "...", "status": "ACCEPTED"}` | Đã ghi nhận tin và biên nhận; chỉ tin thường có hàng đợi Pass 1. Request không gọi model |
| 202 | `{"news_id": "...", "status": "DUPLICATE"}` | Cùng `(source_id, external_id)` và cùng nội dung; trả lại đúng `news_id` cũ, không tạo bản ghi mới |
| 400 | `INVALID_BODY`, `INVALID_JSON` | Body không phải JSON object UTF-8 |
| 400 | `INVALID_BODY_FRAMING` | Framing HTTP sai (chunked, nhiều/thiếu `Content-Length`) |
| 400 | `INVALID_FIELDS` | Thiếu field hoặc có field lạ |
| 400 | `INVALID_SOURCE_ID`, `INVALID_EXTERNAL_ID`, `INVALID_TITLE`, `INVALID_TEXT` | Sai định dạng/độ dài |
| 400 | `INVALID_PUBLISHED_AT`, `PUBLISHED_AT_REQUIRES_TIMEZONE`, `PUBLISHED_AT_IN_FUTURE` | Sai/thiếu timezone hoặc thời gian tương lai |
| 401 | `NEWS_INGEST_UNAUTHORIZED` | Bearer key sai/thiếu |
| 403 | `OWNER_HOST_OR_SOURCE_DENIED` | Host header sai hoặc IP nguồn ngoài allowlist |
| 409 | `NEWS_INGEST_CONFLICT` | Cùng `(source_id, external_id)` nhưng `title`+`text` khác bản đã lưu |
| 413 | `NEWS_INGEST_BODY_TOO_LARGE` | Body > 250 KB |
| 415 | `INVALID_CONTENT_TYPE` | Không phải `application/json` |
| 503 | `NEWS_INGEST_UNAVAILABLE` | Gateway chưa có `NEWS_INGEST_API_KEY` |

Không có mã "đã xử lý xong Pass 1". `202` chỉ xác nhận ingest, không xác nhận model đã chạy hay strategy đã có tín hiệu.

## 6. Idempotency và dedupe

- Khoá dedupe: cặp `(source_id, external_id)`; unique index áp trên cặp này.
- So nội dung bằng payload hash SHA-256 của `source_id` + NFC title + NFC text (phân tách `\x00`). `published_at_utc` không tham gia hash.
- Cùng khoá + cùng hash → `202 DUPLICATE` (**không** phải lỗi; sender coi như thành công).
- Cùng khoá + hash khác → `409 NEWS_INGEST_CONFLICT`; sender **không** được tự retry, phải báo người vận hành vì một trong hai bản có thể đã bị sửa nội dung.
- `news_id` dạng `wb-<YYYYMMDDTHHMMSS>-<6hex>`: timestamp từ `published_at_utc` (UTC) và 6 hex đầu của SHA-256(`source_id` + `external_id`). `news_id` ổn định cho cùng cặp khoá, kể cả khi sender retry.

## 7. Xử lý phía FX-AI

1. Tin mới: trong **một** `BEGIN IMMEDIATE`, ghi khóa chống trùng và audit `NEWS_D3_RELEVANCE` (`diagnostic_only=true`). Lỗi ghi audit làm transaction rollback. Bản trùng trả lại ID đã lưu, không ghi thêm biên nhận hay xếp hàng lại.
2. Với tin thường (`INGESTED`), cùng transaction còn ghi hai dòng `macro_flows_v2` (XAUUSD, BTCUSD; `PENDING`, `AWAITING_D3`) và một dòng `macro_pass1_pending_v2`. Tin `RESEARCH_ONLY` chỉ ghi khóa chống trùng và biên nhận. Chỉ trả `202 ACCEPTED` sau commit.
3. Worker `forex-ai-macro-pass1` (`scripts/run_macro_pass1.py`, chu kỳ mặc định 2 giây) là consumer duy nhất. Tối đa 3 lần thử trong 2 giờ kể từ lúc nhận; sau mỗi lần claim, lần tiếp theo sớm nhất sau 2 phút. Khi claim gặp bản ghi còn chờ nhưng hết hạn hoặc hết lượt, worker ghi `D3_UNAVAILABLE` + `PASS1_RETRY_EXHAUSTED`. Lỗi ở lần gọi cuối có thể ghi trực tiếp trạng thái provider.
4. Kết quả Pass 1 (`REVIEWED`/`D3_UNAVAILABLE`/`D3_ERROR`) ghi vào `macro_flows_v2` và audit; đây là input chẩn đoán cho strategy, không phải ARM/ENTRY authority.

Worker chạy độc lập với FX-News: sender không cần chờ model, và model outage không làm mất bài đã nhận.

Bản tin có ID `research-…` hoặc tiền tố `SCAN` trong tiêu đề/nội dung chỉ xuất hiện tại News Terminal với nhãn `Research only`: vẫn chống trùng theo NEWS-01, không tạo Macro Flow, Pass 1 job, meteors hay quyền đặt lệnh. `MACRO_EVENT_BLACKOUT` dùng lịch kinh tế có cấu trúc, không lấy verdict của Pass 1 hay của Research Model. Steward Agent v1 cũng chạy riêng: `SHADOW_ONLY` mặc định ghi `STEWARD_ADVISORY_DECISION`; chỉ khi opt-in `RANKING_ACTIVE` mới áp dụng điều chỉnh. `STEWARD_INTERVENTION` ghi nhận can thiệp thực tế; `STEWARD_SHADOW_DEMOTION` là lý do chuyển sang SHADOW. Xem [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#steward-agent-v1).

## 8. Retry phía sender (FX-News)

| Kết quả | Hành vi khuyến nghị |
|---|---|
| `202` (ACCEPTED/DUPLICATE) | Đối chiếu `news_id` hợp lệ theo từng đích trước khi đánh dấu đã gửi; không coi phản hồi hỏng là thành công |
| `400`, `413`, `415` | Payload/transport sai; sửa rồi mới gửi. Retry nguyên trạng vô nghĩa |
| `401` | Key sai/đã rotate; dừng, báo người vận hành, không thử cưỡng bức |
| `403` | Host/source sai cấu hình; dừng, không đổi Host để lách |
| `409` | Không retry; chuyển người vận hành đối chiếu `external_id`/nội dung |
| `503` | Gateway chưa cấu hình key; chờ provisioning rồi retry có backoff |
| `429`, lỗi mạng tạm thời, 5xx khác hoặc biên nhận hỏng | Thử lại có giới hạn, giữ nguyên payload và ID. Dừng khi lỗi xác minh TLS. |

FX-News giới hạn retry theo cấu hình và ngân sách 600 giây tính từ lúc tạo bản ghi outbox. Đây không phải cửa sổ 2 giờ của Pass 1. Đối chiếu riêng các đích chưa nhận được biên nhận; không đổi thời điểm đăng gốc để kéo dài tuổi tin.

## 9. Ví dụ (key giả — không dùng giá trị thật)

```bash
curl -sS -i -X POST "https://fx.example.com/api/news/ingest" \
  -H "Authorization: Bearer REPLACE_WITH_NEWS_INGEST_KEY" \
  -H "Content-Type: application/json" \
  --data-binary @- <<'JSON'
{
  "source_id": "fx_news",
  "external_id": "tg-1234567",
  "published_at_utc": "2026-12-04T09:15:00Z",
  "title": "Gold jumps on safe-haven demand",
  "text": "Gold rose sharply in early European trade as investors sought safety."
}
JSON
```

Lần đầu:

```http
HTTP/1.1 202 Accepted
Content-Type: application/json

{"news_id": "wb-20261204T091500-a1b2c3", "status": "ACCEPTED"}
```

Gửi lại y nguyên:

```http
HTTP/1.1 202 Accepted
Content-Type: application/json

{"news_id": "wb-20261204T091500-a1b2c3", "status": "DUPLICATE"}
```

Cùng khoá nhưng `text` khác:

```http
HTTP/1.1 409 Conflict
Content-Type: application/json

{"error": "NEWS_INGEST_CONFLICT"}
```

## 10. Ranh giới không được suy diễn

- `202` không phải bằng chứng Pass 1 đã chạy, model đã trả lời, hay strategy đã sinh candidate.
- Pass 1 `REVIEWED`/`is_tradable` không phải ENTRY permission; vẫn cần mode/ARM/account/package/risk/fresh dispatch theo [Runtime Policy](RUNTIME_POLICY_CONTRACT.md).
- Không dùng webhook để thay alert Telegram (Bot API) hoặc để đẩy lệnh.
- Hợp đồng này chưa phải nghiệm thu production; cần test focused + rollout riêng trước khi công bố trạng thái live.
