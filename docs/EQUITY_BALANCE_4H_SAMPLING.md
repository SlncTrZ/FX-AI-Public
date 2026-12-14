# Equity & Trades — 4H backend sampling (historical UI contract)

**Current Owner decision, 2026-11-23:** Dashboard **không còn hiển thị bất kỳ đường, tab, mốc hay tooltip 4H/raw Equity**. Phần Equity & Trades chỉ hiển thị **Tăng trưởng theo lệnh đóng**, dựng từ `minute_trade_points` của `GET /api/equity-history`: X = số exit deals cộng dồn từ lúc bind, Y = balance lúc bind + realized net PnL cộng dồn. Live Equity/Balance **cards vẫn cập nhật độc lập**. Backend vẫn lưu và trả `sampled_points` để tương thích/audit, nhưng không được dùng làm biểu đồ Dashboard. Không xóa dữ liệu lịch sử.

**Lưu ý:** Các phần 1–4, 6–7 bên dưới là lịch sử thiết kế/tài liệu nghiệm thu 4H *trước* quyết định này; không dùng chúng để phục hồi UI 4H. Điều khoản UI hiện hành nằm ở §5.

**Status:** IMPLEMENTED; INSTALLED IN THE v0.2.4 RELEASE ON THE LINUX PRODUCTION HOST (2026-11-18); **not separately production accepted**
**Baseline inspected:** FX-AI Git `2d3fb676`, 2026-11-13  
**Scope:** Historic 4H broker snapshot persistence/API only. Current UI uses closed-deal growth and retains detailed deals, PnL, win/loss and live-account cards independently.

## 1. User requirement — exact interpretation

**Every four hours, obtain actual broker-account Equity and Balance values, persist one timestamped sample for that interval, and plot the chart against real time. This is independent of trade-close events.** A closed trade must NOT itself insert an extra chart point, refresh the sample cadence, or stretch the X axis.

All time-bucket boundaries are UTC: **00:00, 04:00, 08:00, 12:00, 16:00, 20:00**. Render labels in a clearly stated timezone; UTC is the deterministic storage and bucketing standard. Do not convert timezone using current offset or shift the bucket across DST.

The chart has two distinct economics:
- **Balance:** realized account balance. A horizontal segment when there is no realized cash flow is **correct**; there must be no fake fluctuation introduced by interpolation.
- **Equity:** actual account equity including floating PnL at observed sample time. If there are positions moving in price but no closed trades, the new 4-hour observations **must still reflect changes**. A flat equity line caused solely by waiting for a closed deal is wrong.

Do **not** present interpolated, guessed, last-known, or synthetic timestamps as measured broker equity.

## 2. Pre-change baseline — source reviewed at HEAD 2d3fb676 (historical)

| Source | Current behavior | Gap relative to 4h requirement |
| --- | --- | --- |
| `src/forex_ai/runtime/observer.py:90-112` | Observer periodically fetches account state and persists `raw_account` during valid broker sync | Existing snapshots depend on observer health, not an explicit 4-hour durable chart sampling contract |
| `src/forex_ai/journal/repository.py:9-33` | `insert_account` persists real broker `balance/equity` with `timestamp`, login and server | No unique 4-hour sample index/receipt |
| `src/forex_ai/dashboard/server.py:740-790` | `read_equity_history()` fetches the latest N raw account snapshots, then orders them oldest-first | No UTC bucket selection, no gap reporting, default `limit_points=500` is snapshot-count not a fixed time range |
| `dashboard/ui/src/EquityCurveAndTrades.tsx:109-144` | Appends a synthetic `NOW` chart point whenever live numbers change; may prepend fake timestamp `BASE V0` | Makes the series update outside 4-hour cadence and contaminates its time axis |
| `dashboard/ui/src/EquityCurveAndTrades.tsx:219-227` | X = point ordinal / total points | Unequal real time gaps are rendered as equal width |
| `dashboard/ui/src/EquityCurveAndTrades.tsx:527-595` | Lists individual closed deals in separate table | **Keep this detailed list exactly as a separate feature** |
| `tests/test_operator_dashboard.py:298-310` | Verifies the endpoint returns `points`/`trades` arrays | Does not verify time sampling, closed-deal independence or account gaps |

**Baseline explanation:** Account snapshots were never necessarily tied to closed trades. The distortion came from irregular raw points, per-index X positions and a synthetic live point. The implementation below addresses those issues.

## 3. Capture / materialization

Implement one **read-only broker-account sampling path**, building on existing observer/account journal rather than adding a second unguarded MT5 connection. Sampling cannot call `order_send`, cancel, close, ARM or strategy execution.

1. UTC monotonic bucket schedule is anchored to 4h boundaries. Target one sample at or immediately after each boundary, with a bounded allowed capture delay (proposed `0–5 minutes`). Store **both** `bucket_start_utc` and the **actual** `captured_at_utc`; never claim sample occurred exactly on boundary if it did not.
2. Capture `equity` and `balance` **together from the same broker account readback**, including `currency`, bound account identity/fingerprint, capture source and evidence health. Reject NaN/infinity and untrusted cross-account state. Do not silently cast missing values to zero.
3. Persist no more than one accepted sample per `(account_fingerprint, bucket_start_utc)`. Retry after crash with idempotent write / conflict checking and a stable receipt; do not overwrite a previously accepted observed value with a later read.
4. If broker/account/readback is unavailable beyond the allowed delay: mark bucket `MISSING/UNAVAILABLE`, and retain an explicit gap. On service restart, **do not backfill missed timestamps with the present balance/equity**.
5. Prefer a durable chart-sampling table or an explicitly validated materialized projection on the existing account snapshots. Historical reconstruction is allowed **only when real account snapshot time falls within the declared sample tolerance**. Do not pick an arbitrary 3h-old point and stamp it 4h.
6. The observer keeps its independent faster operational telemetry cadence. The 4-hour setting belongs to **chart sampling**, not risk/readiness monitoring. Never slow broker-account health checks or execution reconciliation to four hours.
7. Index/filter by account fingerprint and bucket UTC. Protect the configured chart history/retention before pruning, and record whether a range is incomplete.

**Default view:** last 30 days at 4h cadence (up to ~180 intervals), not the latest 500 random raw snapshots. Backend can return 30d plus one boundary point for continuity when valid. Multi-account switching must not leak previous account values; missing active binding is an explicit unavailable state, not unscoped aggregation.

## 4. API contract (proposed, backward compatible)

Keep `GET /api/equity-history` as a read-only endpoint. Add explicitly identified sampled series, e.g.:

```json
{
  "source": "forex_ai_equity_history",
  "sampling": {
    "interval_seconds": 14400,
    "timezone": "UTC",
    "source_kind": "broker_account",
    "retention_days": 30
  },
  "sampled_points": [
    {
      "bucket_start_utc": "2026-11-13T08:00:00Z",
      "captured_at_utc": "2026-11-13T08:00:17Z",
      "equity": 1008.4,
      "balance": 1000.0,
      "currency": "USC",
      "status": "OBSERVED"
    }
  ],
  "missing_buckets": ["2026-11-13T12:00:00Z"],
  "trades": []
}
```

Values above are a **schema example, not actual account data**. The endpoint may preserve existing `points` for legacy clients during transition. The chart must consume `sampled_points` only once the backend contract is ready; never silently fall back to per-trade points or synthetic `NOW` without showing `SAMPLING_UNAVAILABLE`.

Maintain the existing account-scoped deals list and current profitability metric definitions. Changing the chart does not redefine a closed trade, PnL or win-rate denominator.

## 5. Frontend presentation rules — hiện hành (2026-11-23)

- Chỉ một biểu đồ `TĂNG TRƯỞNG LỆNH ĐÓNG (THEO PHÚT)`, **không có tab chuyển chế độ** và không render `sampled_points`, `missing_buckets`, raw snapshot Equity hoặc trục thời gian 4H.
- Các điểm do backend `minute_trade_points` cung cấp: mốc gốc tại thời điểm bind có X=0; mỗi phút có exit deals thêm một điểm theo số lệnh đóng tích lũy. Y = balance mốc bind + net realized PnL tích lũy. Không thêm điểm theo realtime Equity hay tự biến số dư thả nổi thành realized PnL.
- `minute_history_state=PARTIAL` / `BASELINE_UNAVAILABLE` cần hiển thị rõ; không giả vờ dữ liệu hoàn chỉnh hay biến N/A thành zero.
- Bảng `CLOSED ORDERS & DEALS HISTORY`, Current Equity/Balance và PnL cards là các phần độc lập. Backend 4H vẫn lưu vết theo account nhưng không ràng buộc nhịp cập nhật biểu đồ lệnh đóng.
- Nghiệm thu: `dashboard/ui/tests/equity-closed-trades-browser.mjs` (Chromium) và `dashboard/ui/tests/strategy-presentation.test.mjs` (source contract). Các unit test `equity-4h-chart.test.mjs` vẫn được giữ để chứng minh integrity của helper lịch sử, **không phải UI đang hiển thị 4H**.

## 6. Deterministic acceptance examples

| UTC boundary | Real broker Equity | Real broker Balance | Note |
| --- | ---: | ---: | --- |
| 00:00 | 1000 | 1000 | Initial observed sample |
| 04:00 | 1015 | 1000 | Floating profit despite **zero** closed deals |
| 08:00 | 1028 | 1018 | Part of PnL realized; still **one** point |
| 12:00 | — | — | Broker unavailable → **gap**, not a flat/zero invented point |
| 16:00 | 1030 | 1018 | Fresh successful readback |

All numbers are synthetic testing fixtures. Assertions:
- One, ten or zero closed trades within a 4h interval → always at most one chart sample, never an extra trade-derived marker.
- No trade closes, open position moves → Equity changes between samples while Balance may stay horizontal.
- Malformed timestamps, duplicate boundary, delayed capture, broker/account switch and DST crossing → fail safe with visible receipt/gaps.
- Restart during boundary capture → exactly-once accepted 4h sample; missing interval stays missing.
- API request without valid scoped account never aggregates the `accounts` table across unrelated accounts.
- Across 30 days, point spacing equals elapsed time and bounded sample count; test gaps and baseline separately.
- UI and API tests run on the real contract; a snapshot-only unit test does not establish the chart visual behavior.

## 7. Implementation sequence and boundaries

1. Add broker-source 4h sampling persistence / idempotency to the existing read-only observer path, migrate schema and index without changing trading controls.
2. Add account-scoped 4h query/API with `sampled_points`, time range, missing buckets, timezone and source status.
3. Change `EquityCurveAndTrades.tsx` to true temporal X and remove the live/`BASE V0` pseudo chart points. Preserve real-time stat cards and deals table.
4. Add Python integration tests (DB, account isolation, gap behavior, 4h boundary) and TypeScript/browser visual tests (true timing/hover/gaps).
5. Release/rollback via existing sealed artifact workflow and observe-only production review.

**Implementation status:** The Owner approved source edits separately. The observer and existing read-only live account worker are both eligible sources for one verified 4H sample; neither adds a broker connection. An additive `equity_4h_samples_v1` table stores `(account_fingerprint,bucket_start_utc)` uniquely, with actual capture timestamp and source. Only a 0–5-minute UTC-boundary capture qualifies, and missed periods are gaps. This is an additive v17 table; the existing schema-version number was not advanced. `GET /api/equity-history` now exposes `sampled_points`, `missing_buckets`, `sampling` and retains legacy raw `points` and closed-deal `trades` for compatibility. The **former 4H UI** consumed sampled data with time-proportional X and gap-safe paths. **Superseded 2026-11-23:** current Dashboard draws only closed-deal growth from `minute_trade_points`, with cards and deals table independent.

**Local acceptance receipts (2026-11-13, dirty working tree):** Focused Python suite **56 PASS** (4H sampling, HTTP, observer, account baseline, v17 migration); Node TypeScript compilation **PASS**; native Linux Vite build using matching optional binary dependencies staged outside repository **PASS**; **76/76 frontend Node tests PASS** after executing the required build-integrity stamp; Chromium browser fixture **PASS** (3 actual sample points, timeline spacing, no added point from a live card, gap-safe lines). The normal `npm run build` command cannot run on the gateway's Windows-generated `node_modules`, which invokes `node.exe`; this was not fixed by changing the application's lockfiles. Source did not undergo production deployment or MT5-live sampling acceptance.

**Other-suite limit:** A broad Linux backend run excluding four test modules that fail to import without `pandas` returned **1,806 PASS / 5 FAIL / 8 warnings**. Three failures are other tests importing missing `pandas`, one is a legacy external-RPyC test requiring `rpyc.classic` unavailable in this environment, and one is a 3-second worker ACK timing test exceeding its bound (3.47s; 3.95s when isolated). No threshold was relaxed. These are **not** represented as a fully passing suite. See execution logs in `/tmp/fx-ai-4h-*.log` on the gateway; they are not Git-tracked release receipts.

**Source locations:** `src/forex_ai/journal/equity_samples.py`; `journal/db.py`; `runtime/observer.py`; `dashboard/live_account.py`; `dashboard/server.py`; `dashboard/ui/src/equity-4h.ts`; `dashboard/ui/src/EquityCurveAndTrades.tsx`. Tests: `tests/test_equity_4h_sampling.py`, `tests/test_operator_dashboard.py`, `dashboard/ui/tests/equity-4h-chart.test.mjs`, `equity-closed-trades-browser.mjs` (current UI; 4H view retired).

**Next acceptance before release:** Re-run full Python suite in complete hash-locked Linux environment, full frontend unit/build/browser suite with platform-correct installed dependencies, exact-code fingerprint and account-bound demo MT5 over at least two 4-hour boundaries. Leave deployment/ARM/live execution as separately authorized operations.
