# Tài liệu FX-AI — SSOT

**Single Source of Truth (SSOT)** cho toàn bộ hợp đồng kỹ thuật, kiến trúc và hướng dẫn vận hành của FX-AI. Bản đồ phân quyền máy đọc: [SSOT_MAP.json](SSOT_MAP.json). Owner quyết định product policy; **Contract** ghi nhận chính sách đã chốt; **Source/Config** chứng minh implementation; **Journal & Broker Readback** chứng minh trạng thái runtime.

## Quy tắc phân xử & Phân loại tài liệu

- **Conflict rule:** nếu phát hiện mâu thuẫn giữa hai tài liệu hoặc giữa source với contract, giữ nguyên runtime/control an toàn và báo Owner phân xử — không tự suy diễn chính sách từ code, kết quả test cục bộ hay lịch sử cũ. SSOT-01/02 đã chốt tại [Strategy Authority](STRATEGY_AUTHORITY.md#owner-decision); SSOT-03 chốt tại [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#entry-permission-versus-reduce-only-protection).
- **Trình tự đọc tài liệu chuẩn:** [Strategy Authority](STRATEGY_AUTHORITY.md) → [Account data/HWM](MT5_ACCOUNT_DRIVEN_RUNTIME.md) → [Runtime Policy](RUNTIME_POLICY_CONTRACT.md) → [Owner controls](STRATEGY_CONTROLS.md) → [Package lifecycle](STRATEGY_PROTOCOL.md) → [Certificate policy](STRATEGY_CERTIFICATE_POLICY.md).
- **Phân cấp tài liệu:**
  - `contract`: đặc tả chuẩn mực có hiệu lực ràng buộc theo từng domain; các tài liệu khác tham chiếu thay vì lặp lại.
  - `guide` / `derived`: hướng dẫn thực hành và chỉ mục điều hướng (số liệu động lấy trực tiếp từ nguồn trong `SSOT_MAP.json`).
  - `historical` / `evidence`: biên bản kiểm chứng theo mốc thời gian cụ thể; không sửa đổi dữ liệu lịch sử đã đóng băng và không dùng thay thế trạng thái runtime hiện tại.
- **Kiểm tra tự động:** CI chạy `python -I -B scripts/check_docs_ssot.py` để xác minh phân loại tài liệu, liên kết nội bộ, heading anchor và đồng bộ phiên bản.

## Tra cứu theo chủ đề

- [Calendar blackout](RUNTIME_POLICY_CONTRACT.md#calendar-blackout): sự kiện nào chặn mở lệnh và tài sản nào chịu tác động.
- [Steward Agent v1](RUNTIME_POLICY_CONTRACT.md#steward-agent-v1): chế độ tư vấn, giới hạn xếp hạng và điều kiện tự quay về SHADOW_ONLY.
- [Candle export](ARCHITECTURE.md#candle-export): `candles_latest.json` (50 nến đã đóng × 6 khung thời gian).

<!-- BEGIN SSOT INDEX (generated from SSOT_MAP.json) -->
| Domain | Document | Class |
|---|---|---|
| Project entry | [README.md](../README.md) | guide |
| Dated verification | [STATUS.md](../STATUS.md) | historical |
| Financial authority and sizing | [STRATEGY_AUTHORITY.md](STRATEGY_AUTHORITY.md) | contract |
| Strategy package and evaluator lifecycle | [STRATEGY_PROTOCOL.md](STRATEGY_PROTOCOL.md) | contract |
| Certificate entry authorization | [STRATEGY_CERTIFICATE_POLICY.md](STRATEGY_CERTIFICATE_POLICY.md) | contract |
| Execution, account entry permission and protection | [RUNTIME_POLICY_CONTRACT.md](RUNTIME_POLICY_CONTRACT.md) | contract |
| Account identity, native units and broker mapping | [MT5_ACCOUNT_DRIVEN_RUNTIME.md](MT5_ACCOUNT_DRIVEN_RUNTIME.md) | contract |
| Owner control API, CAS and worker ACK | [STRATEGY_CONTROLS.md](STRATEGY_CONTROLS.md) | contract |
| Independent signal and execution simulation | [SHADOW_SIGNAL_TRACKING.md](SHADOW_SIGNAL_TRACKING.md) | contract |
| Research evidence and acceptance | [BACKTEST_PROTOCOL.md](BACKTEST_PROTOCOL.md) | contract |
| LAB integration and parity | [MEI_QUANT_LAB_STRATEGY_HANDOFF.md](MEI_QUANT_LAB_STRATEGY_HANDOFF.md) | contract |
| Private plugin trust and artifact intake | [PRIVATE_STRATEGY_PLUGINS.md](PRIVATE_STRATEGY_PLUGINS.md) | contract |
| First installation procedure | [INSTALLATION.md](INSTALLATION.md) | contract |
| CI, artifact build and publication | [CI_CD.md](CI_CD.md) | contract |
| Update and rollback procedure | [UPDATE_RUNBOOK.md](UPDATE_RUNBOOK.md) | contract |
| Version and immutable release identity | [VERSION_CONTROL.md](VERSION_CONTROL.md) | contract |
| Owner/Viewer transport and access | [OWNER_TUNNEL.md](OWNER_TUNNEL.md) | contract |
| Broker trade-tick alignment | [BROKER_TICK_NORMALIZATION.md](BROKER_TICK_NORMALIZATION.md) | contract |
| Equity and Trades UI projection (section 5; remaining design historical) | [EQUITY_BALANCE_4H_SAMPLING.md](EQUITY_BALANCE_4H_SAMPLING.md) | contract |
| AI decision advisory | [OLLAMA_AI_SAFETY_GATE.md](OLLAMA_AI_SAFETY_GATE.md) | contract |
| News ingest contract | [NEWS_INGEST.md](NEWS_INGEST.md) | contract |
| Source topology and approved target boundaries | [ARCHITECTURE.md](ARCHITECTURE.md) | guide |
| Source strategy inventory navigation | [STRATEGY_CATALOG.md](STRATEGY_CATALOG.md) | derived |
| Sizing and Level implementation navigation | [COMPOUND_SIZING_GUIDE.md](COMPOUND_SIZING_GUIDE.md) | guide |
| Strategy development navigation | [CUSTOM_STRATEGY_GUIDE.md](CUSTOM_STRATEGY_GUIDE.md) | guide |
| Deployment prerequisites and compatibility | [DEPLOYMENT_GUIDE.md](DEPLOYMENT_GUIDE.md) | guide |
| First run source navigation with historical receipts | [FIRST_RUN_SETUP_V2.md](FIRST_RUN_SETUP_V2.md) | guide |
| Operator workflow | [OPERATOR_USER_MANUAL.md](OPERATOR_USER_MANUAL.md) | guide |
| Incident diagnostics | [TROUBLESHOOTING.md](TROUBLESHOOTING.md) | guide |
| Version reference | [VERSIONING.md](VERSIONING.md) | guide |
| Market context parameters | [MARKET_CONTEXT.md](../config/MARKET_CONTEXT.md) | guide |
| Strategy configuration navigation | [STRATEGY_CONFIG.md](../config/STRATEGY_CONFIG.md) | guide |
| Frontend development | [README.md](../dashboard/ui/README.md) | guide |
| Observation worker safety | [OBSERVATION_WORKERS_RUNBOOK.md](../deploy/OBSERVATION_WORKERS_RUNBOOK.md) | guide |
| Legacy research profile | [README.md](../backtest/README.md) | historical |
| Legacy exploration | [EXPLORATION_V1.md](../backtest/EXPLORATION_V1.md) | historical |
| Frozen historical dataset | [SCALPING_DATASET.md](../backtest/SCALPING_DATASET.md) | historical |
| Legacy reporting | [SCALPING_RESEARCH_REPORTING.md](../backtest/SCALPING_RESEARCH_REPORTING.md) | historical |
| Legacy backtest standard | [STANDARD.md](../backtest/STANDARD.md) | historical |

Historical release notes: [docs/releases/](releases/). Package evidence remains with its manifest.
<!-- END SSOT INDEX -->
