"""D3 History Retrieval & Durable Evaluation Queue.
Wing: advisory | Topic: d3_history | Updated: 2026-11-02 15:20

Truy hồi lịch sử as-of nghiêm ngặt:
- outcome_known_at_utc <= decision_time
- generated_at_utc <= decision_time
- Giữ cả ví dụ thắng và thua, không cherry-pick.
- Thiếu lịch sử -> NO_COMPARABLE_HISTORY.
- Hàng đợi bền vững d3_requests_queue_v1, bounded retries, restart idempotency.
- Phân biệt độ trễ: queue_lag, retrieval_latency, inference_latency.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from forex_ai.advisory.usage import measured_usage
from forex_ai.journal.db import session
from forex_ai.strategy.contracts import CandidateEnvelope, fingerprint

UTC = timezone.utc


class FencingError(RuntimeError):
    """Ngoại lệ khi token phân xử (fencing token) bị vô hiệu hoá hoặc hết hạn lease."""
    pass


@dataclass(frozen=True)
class HistoricalCase:
    """Một trường hợp giao dịch/missed setup trong quá khứ được truy hồi."""
    candidate_id: str
    symbol: str
    strategy_id: str
    side: str
    decision_time_utc: datetime
    outcome_known_at_utc: datetime
    origin: str  # BROKER_TRADE | MISSED_SIMULATED
    realized_r: float
    pnl_net: float
    exit_reason: str
    regime: str = ""
    features: dict[str, Any] = field(default_factory=dict)


# Bounded D3 prompt evidence (COST-01): history is balanced per side and each
# case carries only a small feature projection, so prompt size stays predictable.
D3_MAX_CASES_PER_SIDE = 3
D3_MAX_FEATURES_PER_CASE = 8
D3_MAX_FEATURE_CHARS = 80
D3_MAX_CASE_TEXT_CHARS = 120


def _bounded_feature(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)[:D3_MAX_FEATURE_CHARS]


def _bounded_case(case: HistoricalCase) -> dict[str, Any]:
    record = asdict(case)
    record["features"] = {
        str(key)[:40]: _bounded_feature(value)
        for key, value in list(case.features.items())[:D3_MAX_FEATURES_PER_CASE]
    }
    for key, value in list(record.items()):
        if isinstance(value, str):
            record[key] = value[:D3_MAX_CASE_TEXT_CHARS]
    return record


def bounded_history_cases(
    winners: tuple[HistoricalCase, ...] | list[HistoricalCase],
    losers: tuple[HistoricalCase, ...] | list[HistoricalCase],
) -> tuple[list[dict[str, Any]], bool]:
    """Return a balanced bounded projection and whether evidence was dropped."""
    selected = list(winners)[:D3_MAX_CASES_PER_SIDE] + list(losers)[:D3_MAX_CASES_PER_SIDE]
    truncated = len(winners) > D3_MAX_CASES_PER_SIDE or len(losers) > D3_MAX_CASES_PER_SIDE
    return [_bounded_case(case) for case in selected], truncated


@dataclass(frozen=True)
class RetrievalResult:
    """Kết quả truy hồi as-of cho một candidate tại thời điểm ra quyết định."""
    status: str  # SUCCESS | NO_COMPARABLE_HISTORY
    as_of_time: datetime
    winning_cases: tuple[HistoricalCase, ...]
    losing_cases: tuple[HistoricalCase, ...]
    total_found: int
    retrieval_latency_ms: int
    limitations: tuple[str, ...] = ()

    @property
    def all_cases(self) -> tuple[HistoricalCase, ...]:
        return self.winning_cases + self.losing_cases

    @property
    def candidate_ids(self) -> tuple[str, ...]:
        return tuple(c.candidate_id for c in self.all_cases)


class D3HistoryRetriever:
    """Bộ truy hồi lịch sử as-of chống rò rỉ tương lai (no future leakage)."""

    def __init__(self, db_path: Path):
        self.db_path = db_path

    def retrieve_as_of(
        self,
        *,
        candidate: CandidateEnvelope,
        as_of_time: datetime,
        min_cases: int = 2,
        max_cases: int = 10,
        regime: str | None = None,
    ) -> RetrievalResult:
        """Truy hồi các trường hợp tương đồng trong quá khứ đã có kết quả trước as_of_time."""
        start_t = time.perf_counter()
        as_of = as_of_time.astimezone(UTC)
        as_of_iso = as_of.isoformat()

        if not self.db_path.is_file():
            elapsed_ms = int((time.perf_counter() - start_t) * 1000)
            return RetrievalResult(
                status="NO_COMPARABLE_HISTORY",
                as_of_time=as_of,
                winning_cases=(),
                losing_cases=(),
                total_found=0,
                retrieval_latency_ms=elapsed_ms,
            )

        cases: list[HistoricalCase] = []
        # Exact package identity only: legacy aliases are not resolved anywhere.
        strategy_ids = (candidate.strategy_id,)
        strategy_slots = ", ".join("?" for _ in strategy_ids)

        with session(self.db_path) as con:
            # 1. Truy hồi từ missed_setups_v1 (chỉ lấy outcome_known_at_utc <= as_of)
            query_missed = f"""
                SELECT m.candidate_id, m.symbol, m.strategy_id, m.side, m.generated_at_utc,
                       m.outcome_known_at_utc, m.realized_r, m.pnl_net, m.reason, m.status, m.payload_json
                FROM missed_setups_v1 m
                JOIN candidate_decisions c ON c.candidate_id = m.candidate_id
                WHERE outcome_known_at_utc IS NOT NULL
                  AND outcome_known_at_utc <= ?
                  AND m.generated_at_utc <= ?
                  AND m.symbol = ?
                  AND m.strategy_id IN ({strategy_slots}) AND m.side = ?
                  AND c.strategy_config_fingerprint = ?
                  AND status IN ('TP_HIT', 'SL_HIT', 'TIME_EXIT')
                  AND realized_r IS NOT NULL AND pnl_net IS NOT NULL
                ORDER BY outcome_known_at_utc DESC
                LIMIT ?
            """
            rows_missed = con.execute(
                query_missed,
                (as_of_iso, as_of_iso, candidate.symbol, *strategy_ids, candidate.side, candidate.strategy_config_fingerprint, max_cases * 2),
            ).fetchall()

            for r in rows_missed:
                # Anti-future invariant check
                out_known = datetime.fromisoformat(r["outcome_known_at_utc"]).astimezone(UTC)
                gen_time = datetime.fromisoformat(r["generated_at_utc"]).astimezone(UTC)
                if out_known > as_of or gen_time > as_of:
                    continue

                r_val = float(r["realized_r"])
                pnl = float(r["pnl_net"])
                if not math.isfinite(r_val) or not math.isfinite(pnl):
                    continue
                payload = json.loads(r["payload_json"]) if r["payload_json"] else {}

                cases.append(HistoricalCase(
                    candidate_id=str(r["candidate_id"]),
                    symbol=str(r["symbol"]),
                    strategy_id=str(r["strategy_id"]),
                    side=str(r["side"]),
                    decision_time_utc=gen_time,
                    outcome_known_at_utc=out_known,
                    origin="MISSED_SIMULATED",
                    realized_r=r_val,
                    pnl_net=pnl,
                    exit_reason=str(r["status"]),
                    regime=payload.get("regime", ""),
                    features=payload,
                ))

            # Broker identity comes from persisted intent/candidate linkage.
            # Legacy trades without known-at/risk evidence are explicitly excluded.
            rows_trades = con.execute(f"""
                SELECT t.*, i.candidate_id, i.side, c.strategy_id
                FROM trades t
                JOIN order_intents_v1 i ON i.broker_position_ticket=t.mt5_position_id
                JOIN candidate_decisions c ON c.candidate_id=i.candidate_id
                WHERE t.symbol=? AND t.close_time IS NOT NULL AND t.net_pnl IS NOT NULL
                  AND c.strategy_id IN ({strategy_slots}) AND i.side=?
                  AND c.strategy_config_fingerprint=?
                ORDER BY t.close_time DESC
            """, (candidate.symbol, *strategy_ids, candidate.side, candidate.strategy_config_fingerprint)).fetchall()
            skipped_broker = 0
            for rt in rows_trades:
                payload = json.loads(rt["payload_json"])
                known = payload.get("outcome_known_at_utc")
                risk = payload.get("initial_risk_amount")
                if known is None or risk is None or float(risk) <= 0:
                    skipped_broker += 1
                    continue
                known_at = datetime.fromisoformat(known).astimezone(UTC)
                entry_at = datetime.fromisoformat(rt["open_time"]).astimezone(UTC)
                exit_at = datetime.fromisoformat(rt["close_time"]).astimezone(UTC)
                if max(known_at, entry_at, exit_at) > as_of:
                    continue
                cases.append(HistoricalCase(
                    candidate_id=rt["candidate_id"], symbol=rt["symbol"],
                    strategy_id=rt["strategy_id"], side=rt["side"],
                    decision_time_utc=entry_at, outcome_known_at_utc=known_at,
                    origin="BROKER_TRADE", realized_r=float(rt["net_pnl"])/float(risk),
                    pnl_net=float(rt["net_pnl"]), exit_reason=rt["exit_reason"] or "UNKNOWN",
                    regime=payload.get("regime", ""), features=payload,
                ))

        elapsed_ms = int((time.perf_counter() - start_t) * 1000)

        # Phân loại thắng/thua khách quan (không cherry-pick)
        winners = tuple(c for c in cases if c.realized_r > 0)[:max_cases // 2 + 1]
        losers = tuple(c for c in cases if c.realized_r <= 0)[:max_cases // 2 + 1]
        total_found = len(winners) + len(losers)

        if total_found < min_cases:
            return RetrievalResult(
                status="NO_COMPARABLE_HISTORY",
                as_of_time=as_of,
                winning_cases=(),
                losing_cases=(),
                total_found=total_found,
                limitations=(f"BROKER_MISSING_RISK_OR_KNOWN_AT:{skipped_broker}",) if skipped_broker else (),
                retrieval_latency_ms=elapsed_ms,
            )

        return RetrievalResult(
            status="SUCCESS",
            as_of_time=as_of,
            winning_cases=winners,
            losing_cases=losers,
            total_found=total_found,
            limitations=(f"BROKER_MISSING_RISK_OR_KNOWN_AT:{skipped_broker}",) if skipped_broker else (),
            retrieval_latency_ms=elapsed_ms,
        )


@dataclass(frozen=True)
class D3EvaluationResult:
    """Kết quả đánh giá từ mô hình D3 kèm đo lường hiệu năng."""
    request_id: str
    candidate_id: str
    status: str  # COMPLETED | TIMEOUT | FAILED | NO_HISTORY
    suggested_action: str  # NO_CHANGE | REDUCE_RISK | VETO
    suggested_multiplier: float
    confidence: float
    reason: str
    model_id: str
    retrieved_candidate_ids: tuple[str, ...]
    queue_lag_ms: int
    retrieval_latency_ms: int
    inference_latency_ms: int
    cost_usd: float | None
    fallback_used: bool
    fallback_reason: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    usage_source: str = "NO_PROVIDER_CALL"


class D3EvaluationQueue:
    """Hàng đợi đánh giá D3 bền vững, lưu trữ SQLite và hỗ trợ restart idempotency."""

    def __init__(
        self,
        db_path: Path,
        *,
        model_id: str = "deepseek-reasoner-d3",
        timeout_seconds: float = 5.0,
        retriever: D3HistoryRetriever | None = None,
    ):
        self.db_path = db_path
        self.model_id = model_id
        self.timeout_seconds = timeout_seconds
        self.retriever = retriever or D3HistoryRetriever(db_path)

    def enqueue(
        self,
        candidate: CandidateEnvelope,
        *,
        evaluation_window: str,
        policy_hash: str,
        now_utc: datetime,
    ) -> str:
        """Đưa candidate vào hàng đợi đánh giá D3 (idempotent theo dedup_key)."""
        dedup_key = fingerprint({
            "candidate_id": candidate.candidate_id,
            "window": evaluation_window,
            "policy": policy_hash,
            "model": self.model_id,
        })[:32]
        request_id = f"d3req-{dedup_key[:24]}"
        now = now_utc.astimezone(UTC).isoformat()

        with session(self.db_path) as con:
            con.execute(
                """INSERT INTO d3_requests_queue_v1(
                    request_id, candidate_id, dedup_key, evaluation_window, policy_hash,
                    status, model_id, prompt_hash, input_hash, enqueued_at_utc, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(dedup_key) DO NOTHING""",
                (
                    request_id, candidate.candidate_id, dedup_key, evaluation_window, policy_hash,
                    "QUEUED", self.model_id, "", "", now, json.dumps({"symbol": candidate.symbol, "side": candidate.side}),
                ),
            )
        return request_id

    def process_request(
        self,
        request_id: str,
        candidate: CandidateEnvelope,
        *,
        now_utc: datetime,
        client_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        regime: str | None = None,
        fencing_token: str | None = None,
    ) -> D3EvaluationResult:
        """Thực thi đánh giá D3 với đo lường độ trễ tách biệt và fallback fail-closed."""
        now = now_utc.astimezone(UTC)
        start_eval = time.perf_counter()

        # Đọc bản ghi hàng đợi
        with session(self.db_path) as con:
            row = con.execute("SELECT * FROM d3_requests_queue_v1 WHERE request_id=?", (request_id,)).fetchone()
            if not row:
                raise KeyError(f"request {request_id} not found")
            enqueued_at = datetime.fromisoformat(row["enqueued_at_utc"]).astimezone(UTC)

        queue_lag_ms = max(0, int((now - enqueued_at).total_seconds() * 1000))

        # 1. Truy hồi lịch sử as-of
        retrieval = self.retriever.retrieve_as_of(
            candidate=candidate,
            as_of_time=now,
            min_cases=2,
            max_cases=8,
            regime=regime,
        )
        retrieval_ms = retrieval.retrieval_latency_ms
        retrieved_ids = retrieval.candidate_ids

        # 2. Xử lý khi không đủ lịch sử đối chuẩn
        if retrieval.status == "NO_COMPARABLE_HISTORY":
            res = D3EvaluationResult(
                request_id=request_id,
                candidate_id=candidate.candidate_id,
                status="NO_HISTORY",
                suggested_action="NO_CHANGE",
                suggested_multiplier=1.0,
                confidence=0.0,
                reason="NO_COMPARABLE_HISTORY",
                model_id=self.model_id,
                retrieved_candidate_ids=retrieved_ids,
                queue_lag_ms=queue_lag_ms,
                retrieval_latency_ms=retrieval_ms,
                inference_latency_ms=0,
                cost_usd=None,
                fallback_used=False,
            )
            self._update_queue_status(request_id, res, now + timedelta(seconds=time.perf_counter()-start_eval), fencing_token=fencing_token)
            return res

        # 3. Chuẩn bị prompt input & hash (bounded evidence, valid JSON)
        history_cases, history_truncated = bounded_history_cases(
            retrieval.winning_cases, retrieval.losing_cases)
        input_payload = {
            "candidate_id": candidate.candidate_id,
            "symbol": candidate.symbol,
            "side": candidate.side,
            "reference_entry": candidate.reference_entry,
            "stop_loss": candidate.stop_loss,
            "take_profit": candidate.take_profit,
            "winning_cases_count": len(retrieval.winning_cases),
            "losing_cases_count": len(retrieval.losing_cases),
            "history_cases_truncated": history_truncated,
            "history_cases": history_cases,
        }
        input_hash = fingerprint(input_payload)[:32]
        # Do not replay responses normalized under an older, unbounded prompt.
        prompt_hash = fingerprint({"model": self.model_id, "prompt_version": "d3-history-v3-bounded"})[:32]
        cache_key = fingerprint({"model": self.model_id, "prompt": prompt_hash, "input": input_hash})[:32]

        if client_fn is None:
            res = D3EvaluationResult(
                request_id=request_id, candidate_id=candidate.candidate_id,
                status="UNAVAILABLE", suggested_action="NO_CHANGE",
                suggested_multiplier=1.0, confidence=0.0,
                reason="D3_CLIENT_UNAVAILABLE", model_id=self.model_id,
                retrieved_candidate_ids=retrieved_ids, queue_lag_ms=queue_lag_ms,
                retrieval_latency_ms=retrieval_ms, inference_latency_ms=0,
                cost_usd=None, fallback_used=True,
                fallback_reason="D3_CLIENT_UNAVAILABLE",
            )
            self._update_queue_status(request_id, res, now + timedelta(seconds=time.perf_counter()-start_eval), prompt_hash=prompt_hash, input_hash=input_hash, fencing_token=fencing_token)
            return res

        # 4. Kiểm tra cache
        cached = self._get_cached_response(cache_key)
        if cached is not None:
            cached_data = json.loads(cached["response_json"])
            original_usage = measured_usage({**cached_data, "cost_usd": cached.get("measured_cost_usd")})
            res = D3EvaluationResult(
                request_id=request_id,
                candidate_id=candidate.candidate_id,
                status="COMPLETED",
                suggested_action=cached_data.get("action", "NO_CHANGE"),
                suggested_multiplier=float(cached_data.get("risk_multiplier", 1.0)),
                confidence=float(cached_data.get("confidence", 0.5)),
                reason=cached_data.get("reason", "CACHED_D3_EVALUATION"),
                model_id=self.model_id,
                retrieved_candidate_ids=retrieved_ids,
                queue_lag_ms=queue_lag_ms,
                retrieval_latency_ms=retrieval_ms,
                inference_latency_ms=0,
                cost_usd=original_usage["cost_usd"],
                input_tokens=original_usage["input_tokens"],
                output_tokens=original_usage["output_tokens"],
                fallback_used=False,
                usage_source="CACHE_ORIGINAL_CALL",
            )
            self._update_queue_status(request_id, res, now + timedelta(seconds=time.perf_counter()-start_eval), prompt_hash=prompt_hash, input_hash=input_hash, fencing_token=fencing_token)
            return res

        # 5. Gọi inference (hoặc fallback nếu lỗi / timeout)
        inference_start = time.perf_counter()
        save_to_cache = False
        response_data: dict[str, Any] = {}
        usage = measured_usage({})
        try:
            response_data = client_fn(input_payload)
            inference_ms = int((time.perf_counter() - inference_start) * 1000)
            import math
            if not isinstance(response_data, dict):
                raise ValueError("INVALID_D3_RESPONSE_TYPE")
            usage = measured_usage(response_data)
            if response_data.get("action") not in {"NO_CHANGE", "REDUCE_RISK", "VETO"}:
                raise ValueError("INVALID_D3_ACTION")
            for key, upper in (("confidence", 1.0), ("risk_multiplier", 1.0)):
                value = float(response_data[key])
                if not math.isfinite(value) or not 0 <= value <= upper:
                    raise ValueError("INVALID_D3_NUMERIC_RESPONSE")

            used_model = str(response_data.get("model_id") or self.model_id)
            fb_used = bool(response_data.get("fallback_used", False))
            fb_reason = str(response_data.get("fallback_reason") or "")

            res = D3EvaluationResult(
                request_id=request_id,
                candidate_id=candidate.candidate_id,
                status="COMPLETED",
                suggested_action=response_data.get("action", "NO_CHANGE"),
                suggested_multiplier=float(response_data.get("risk_multiplier", 1.0)),
                confidence=float(response_data.get("confidence", 0.5)),
                reason=response_data.get("reason", "D3_EVALUATED"),
                model_id=used_model,
                retrieved_candidate_ids=retrieved_ids,
                queue_lag_ms=queue_lag_ms,
                retrieval_latency_ms=retrieval_ms,
                inference_latency_ms=inference_ms,
                cost_usd=usage["cost_usd"],
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
                usage_source=usage["usage_source"],
                fallback_used=fb_used,
                fallback_reason=fb_reason,
            )
            save_to_cache = not fb_used

        except Exception as exc:
            import re
            from forex_ai.advisory.decision_provider import GateUnavailable

            inference_ms = int((time.perf_counter() - inference_start) * 1000)
            safe_code = str(exc) if isinstance(exc, GateUnavailable) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,64}", str(exc)) else type(exc).__name__
            res = D3EvaluationResult(
                request_id=request_id,
                candidate_id=candidate.candidate_id,
                status="FALLBACK",
                suggested_action="VETO",
                suggested_multiplier=0.0,
                confidence=0.0,
                reason=safe_code if safe_code != type(exc).__name__ else f"FALLBACK_{type(exc).__name__}",
                model_id=self.model_id,
                retrieved_candidate_ids=retrieved_ids,
                queue_lag_ms=queue_lag_ms,
                retrieval_latency_ms=retrieval_ms,
                inference_latency_ms=inference_ms,
                cost_usd=usage["cost_usd"],
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
                usage_source=usage["usage_source"],
                fallback_used=True,
                fallback_reason=safe_code,
            )

        self._update_queue_status(
            request_id,
            res,
            now + timedelta(seconds=time.perf_counter() - start_eval),
            prompt_hash=prompt_hash,
            input_hash=input_hash,
            cache_key=cache_key if save_to_cache else None,
            cache_data=response_data if save_to_cache else None,
            fencing_token=fencing_token,
        )
        return res

    def _get_cached_response(self, cache_key: str) -> dict[str, Any] | None:
        with session(self.db_path) as con:
            row = con.execute("SELECT * FROM d3_cache_v1 WHERE cache_key=?", (cache_key,)).fetchone()
            if row:
                return dict(row)
        return None

    def _save_cache(
        self,
        cache_key: str,
        model_id: str,
        response_data: dict[str, Any],
        now: datetime,
        cost: float | None,
        latency_ms: int,
    ) -> None:
        with session(self.db_path) as con:
            con.execute(
                """INSERT INTO d3_cache_v1(cache_key, model_id, response_json, cached_at_utc, measured_cost_usd, latency_ms)
                VALUES(?,?,?,?,?,?) ON CONFLICT(cache_key) DO NOTHING""",
                (cache_key, model_id, json.dumps(response_data), now.isoformat(), cost, latency_ms),
            )

    def _update_queue_status(
        self,
        request_id: str,
        res: D3EvaluationResult,
        now: datetime,
        prompt_hash: str = "",
        input_hash: str = "",
        cache_key: str | None = None,
        cache_data: dict[str, Any] | None = None,
        fencing_token: str | None = None,
    ) -> None:
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            # 1. Fencing token verification in the same transaction
            if fencing_token is not None:
                has_jobs = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observation_jobs_v1'"
                ).fetchone()
                if has_jobs:
                    job = con.execute(
                        "SELECT owner, lease_until, status FROM observation_jobs_v1 WHERE request_id=?",
                        (request_id,),
                    ).fetchone()
                    if job is None:
                        raise FencingError(f"Job not found for fencing token {fencing_token}")
                    if job["status"] != "RUNNING" or job["lease_until"] is None:
                        raise FencingError("Job is not actively leased")
                    if job["owner"] != fencing_token:
                        raise FencingError(f"Fencing token mismatch: expected {job['owner']}, got {fencing_token}")
                    if job["lease_until"] is not None:
                        lease_limit = datetime.fromisoformat(job["lease_until"]).astimezone(UTC)
                        if now >= lease_limit:
                            raise FencingError(f"Fencing lease expired at {job['lease_until']} (now={now.isoformat()})")

            # 2. Check current queue status to avoid overwriting completed state if fenced
            curr = con.execute("SELECT status FROM d3_requests_queue_v1 WHERE request_id=?", (request_id,)).fetchone()
            if curr and curr["status"] in {"COMPLETED", "NO_HISTORY"} and curr["status"] != res.status:
                if fencing_token is not None:
                    raise FencingError(f"Request {request_id} already finalized with status {curr['status']}")

            # 3. Update d3_requests_queue_v1
            con.execute(
                """UPDATE d3_requests_queue_v1 SET
                    status=?, prompt_hash=?, input_hash=?,
                    retrieved_candidate_ids_json=?, completed_at_utc=?,
                    queue_lag_ms=?, retrieval_latency_ms=?, inference_latency_ms=?,
                    measured_cost_usd=?, response_json=?, fallback_used=?, fallback_reason=?
                WHERE request_id=?""",
                (
                    res.status, prompt_hash, input_hash,
                    json.dumps(list(res.retrieved_candidate_ids)), now.isoformat(),
                    res.queue_lag_ms, res.retrieval_latency_ms, res.inference_latency_ms,
                    res.cost_usd, json.dumps(asdict(res)), 1 if res.fallback_used else 0,
                    res.fallback_reason, request_id,
                ),
            )

            # 4. Atomic cache insertion in the same transaction
            if cache_key is not None and cache_data is not None:
                con.execute(
                    """INSERT INTO d3_cache_v1(cache_key, model_id, response_json, cached_at_utc, measured_cost_usd, latency_ms)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(cache_key) DO NOTHING""",
                    (
                        cache_key,
                        self.model_id,
                        json.dumps(cache_data),
                        now.isoformat(),
                        res.cost_usd,
                        res.inference_latency_ms,
                    ),
                )


def enqueue_d3_outbox(
    db_path: Path,
    candidate: CandidateEnvelope,
    *,
    evaluation_window: str,
    policy_hash: str,
    model_id: str = "deepseek-reasoner-d3",
    now_utc: datetime | None = None,
) -> str:
    """Outbox primitive: đưa candidate vào hàng đợi D3 và lập lịch job atomic."""
    now = now_utc or datetime.now(UTC)
    queue = D3EvaluationQueue(db_path, model_id=model_id)
    rid = queue.enqueue(
        candidate,
        evaluation_window=evaluation_window,
        policy_hash=policy_hash,
        now_utc=now,
    )
    now_iso = now.astimezone(UTC).isoformat()
    with session(db_path) as con:
        con.execute(
            """CREATE TABLE IF NOT EXISTS observation_jobs_v1(
                request_id TEXT PRIMARY KEY REFERENCES d3_requests_queue_v1(request_id),
                status TEXT NOT NULL, owner TEXT, lease_until TEXT,
                attempts INTEGER NOT NULL DEFAULT 0, next_at TEXT NOT NULL,
                last_error TEXT NOT NULL DEFAULT '')"""
        )
        con.execute(
            """INSERT OR IGNORE INTO observation_jobs_v1(request_id, status, next_at)
            VALUES(?, 'READY', ?)""",
            (rid, now_iso),
        )
    return rid
