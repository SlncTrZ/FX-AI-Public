import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from forex_ai.journal.db import initialize, session
from forex_ai.learning.steward_attribution import (
    aggregate,
    instant,
    payload,
    read_outcomes,
    session_name,
)
from forex_ai.macro.economic_calendar import canonical_calendar_symbol
from forex_ai.risk.candidate_priority import MAX_STEWARD_DELTA

STEWARD_MODE = "SHADOW_ONLY"
MIN_SAMPLES_FOR_RANKING = 5
MIN_SAMPLES_FOR_DEMOTION = 8
MAX_BLOCK_QUOTA_RATIO = 0.25
DIRECTIVE_TTL_HOURS = 6
MISSED_OPP_PENALTY_WEIGHT = 2.0
EVENT = "STEWARD_ADVISORY_DECISION"
EVIDENCE_WINDOW = timedelta(days=30)
EXPECTANCY_SAMPLE = 10
COLD_STOP_COUNT = 4
RECOVERY_SAMPLE = 5


def load_active_steward_advisory(
    db_path: Path, now_utc: datetime, *, config_path: Path | str | None = None
) -> dict[str, Any] | None:
    if not Path(db_path).is_file():
        return None
    with closing(
        sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    ) as con:
        try:
            row = con.execute(
                "SELECT payload_json FROM audit_events WHERE event_type=? AND source='steward_agent' AND symbol='PORTFOLIO' ORDER BY id DESC LIMIT 1",
                (EVENT,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such" in str(exc):
                return None
            raise
    if row:
        try:
            data = json.loads(row[0])
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        start, end = (
            instant(data.get("generated_at_utc")),
            instant(data.get("expires_at_utc")),
        )
        if start and end and start <= now_utc < end:
            if data.get("effective_mode") == "RANKING_ACTIVE":
                from forex_ai.learning.steward_config import advisory_is_active

                # Switching the Owner config to SHADOW (or changing its revision)
                # fences old ACTIVE advice immediately, including late receipts.
                if not advisory_is_active(
                    db_path, data, now_utc=now_utc, config_path=config_path
                ):
                    return None
            return data
    return None


def rank(buckets, mode):
    peers = defaultdict(list)
    for b in buckets:
        peers[b["symbol"], b["regime"], b["session"]].append(b)
    for group in peers.values():
        eligible = [
            b
            for b in group
            if b["total_samples"] >= MIN_SAMPLES_FOR_RANKING
            and b["strategy_id"] != "UNKNOWN"
        ]
        for b in group:
            others = [p["clean_win_score"] for p in eligible if p is not b]
            delta = sum(
                (b["clean_win_score"] > x) - (b["clean_win_score"] < x) for x in others
            )
            b["priority_delta"] = (
                float(MAX_STEWARD_DELTA) * delta / len(others)
                if others and b in eligible
                else 0
            )
            b["shadow_first"] = False
        quota = int(len(eligible) * MAX_BLOCK_QUOTA_RATIO)
        if mode == "RANKING_ACTIVE":
            losers = sorted(
                (
                    b
                    for b in eligible
                    if b["total_samples"] >= MIN_SAMPLES_FOR_DEMOTION
                    and b["expectancy"] < 0
                    and b["priority_delta"] < 0
                ),
                key=lambda b: (b["clean_win_score"], b["strategy_id"]),
            )
            for b in losers[:quota]:
                b["shadow_first"] = True
    return buckets


def _recent_performance(outcomes, previous, now):
    """Use only known, scoped outcomes and one observation per opportunity."""
    groups = defaultdict(list)
    for item in outcomes:
        scope, known = item.get("scope"), item.get("known_at")
        if (scope and all(isinstance(part, str) and part for part in scope)
                and item["generated_at"] is not None and known is not None
                and item["generated_at"] <= known and now - EVIDENCE_WINDOW <= known <= now
                and item["candidate_id"] and item["realized_r"] is not None
                and item["classification"] != "EXECUTION_OR_NEWS_DRAG"):
            groups[item["symbol"], *scope].append(item)

    last = {tuple(row["scope"]): row for row in previous if row.get("cold_since") or row.get("recovered_at")}
    result = []
    for scope in sorted(groups.keys() | last.keys()):
        items = groups[scope]
        unique = {item["candidate_id"]: item for item in sorted(
            items, key=lambda item: (item["stream"] == "real", item["known_at"]),
        )}
        recent = sorted(unique.values(), key=lambda item: (item["known_at"], item["candidate_id"]))
        old = last.get(scope, {})
        cold_since = instant(old.get("cold_since"))
        recovered_at = instant(old.get("recovered_at"))
        eligible = [item for item in recent if recovered_at is None or item["known_at"] > recovered_at]
        tail = eligible[-EXPECTANCY_SAMPLE:]
        if cold_since is None and tail:
            stops = tail[-COLD_STOP_COUNT:]
            if (len(stops) == COLD_STOP_COUNT and all(i["stop_loss"] and i["realized_r"] < 0 for i in stops)
                    or (len(tail) == EXPECTANCY_SAMPLE and sum(i["realized_r"] for i in tail) < 0)):
                cold_since = now
        elif cold_since is not None:
            shadow = {i["candidate_id"]: i for i in sorted(items, key=lambda i: i["known_at"])
                      if i["stream"] == "shadow" and i["known_at"] > cold_since
                      and i["generated_at"] >= cold_since}
            recovery = sorted(shadow.values(), key=lambda i: (i["known_at"], i["candidate_id"]))[-RECOVERY_SAMPLE:]
            if len(recovery) == RECOVERY_SAMPLE and sum(i["realized_r"] for i in recovery) > 0:
                cold_since, recovered_at = None, now

        profiles = defaultdict(list)
        for item in recent:
            profiles["*", "*"].append(item)
            profiles[item["regime"], item["session"]].append(item)
        ranking = []
        for (regime, market_session), samples in sorted(profiles.items()):
            samples = samples[-EXPECTANCY_SAMPLE:]
            if len(samples) < MIN_SAMPLES_FOR_RANKING:
                continue
            weights = [1.5 if i["stream"] == "real" else 1.0 for i in samples]
            expectancy = sum(i["realized_r"] * w for i, w in zip(samples, weights)) / sum(weights)
            # Shrink sparse estimates toward neutral; +1R is the upper scoring anchor.
            delta = float(MAX_STEWARD_DELTA) * max(-1, min(1, expectancy * len(samples) / EXPECTANCY_SAMPLE))
            ranking.append({"regime": regime, "session": market_session, "priority_delta": delta,
                            "samples": len(samples), "expectancy": expectancy})
        result.append({"scope": list(scope), "ranking": ranking,
                       "cold_since": cold_since.isoformat() if cold_since else None,
                       "recovered_at": recovered_at.isoformat() if recovered_at else None})
    return result


def cold_streak_directives(snapshot, symbol, account, active_configs):
    if not snapshot or snapshot.get("effective_mode") != "RANKING_ACTIVE":
        return set()
    symbol = canonical_calendar_symbol(symbol)
    by_priority = sorted(
        (row["cold_since"], instance)
        for row in snapshot.get("recent_performance", ()) if row.get("cold_since")
        for asset, scope_account, instance, fingerprint in (row["scope"],)
        if (asset, scope_account) == (symbol, account) and active_configs.get(instance) == fingerprint
    )
    return {instance for _, instance in by_priority[:int(len(active_configs) * MAX_BLOCK_QUOTA_RATIO)]}


def scan_hooks(snapshot, symbol, regime, now, active_ids, *, account=None):
    if not snapshot or snapshot.get("effective_mode") != "RANKING_ACTIVE":
        return None, None
    if account is not None:
        configs = active_ids
        directives = cold_streak_directives(snapshot, symbol, account, configs)
        asset = canonical_calendar_symbol(symbol)
        context = (regime, session_name(now))
        deltas = {}
        for row in snapshot.get("recent_performance", ()):
            sym, acct, instance, fingerprint = row["scope"]
            if (sym, acct) != (asset, account) or configs.get(instance) != fingerprint:
                continue
            profile = {(p["regime"], p["session"]): p["priority_delta"] for p in row["ranking"]}
            deltas[instance] = Decimal(str(profile.get(context, profile.get(("*", "*"), 0))))

        def scoped_priority(binding, result, confluence):
            return deltas.get(binding.config.resolved_instance_id, Decimal(0))

        def scoped_shadow(binding):
            return "COLD_STREAK" if binding.config.resolved_instance_id in directives else None

        return scoped_priority, scoped_shadow
    buckets = {}
    for b in sorted(snapshot["buckets"], key=lambda b: b["regime"] != "*"):
        if (
            b["symbol"] == canonical_calendar_symbol(symbol)
            and b["total_samples"] >= MIN_SAMPLES_FOR_RANKING
            and (b["regime"], b["session"]) in {("*", "*"), (regime, session_name(now))}
        ):
            buckets[b["strategy_id"]] = b
    losers = sorted(
        (sid for sid in set(active_ids) if buckets.get(sid, {}).get("shadow_first")),
        key=lambda sid: (buckets[sid]["clean_win_score"], sid),
    )[: int(len(set(active_ids)) * MAX_BLOCK_QUOTA_RATIO)]

    def priority(binding, result, confluence):
        return Decimal(
            str(
                buckets.get(binding.config.version.strategy_id, {}).get(
                    "priority_delta", 0
                )
            )
        )

    def shadow(binding):
        return (
            "NEGATIVE_STRUCTURAL_EXPECTANCY"
            if binding.config.version.strategy_id in losers
            else None
        )

    return priority, shadow


def eligible_configs(entries, symbol, canonical_symbol):
    from forex_ai.integration.engine import instance_eligible_for_symbol

    return {item.config.resolved_instance_id: item.config.fingerprint for item in entries
            if item.can_trade and instance_eligible_for_symbol(item.config, symbol, canonical_symbol=canonical_symbol)}


def run_steward_agent(db_path, *, mode=None, now_utc=None, dry_run=False, config_path=None):
    from forex_ai.learning.steward_config import (
        read_steward_config,
        resolve_runtime_mode,
    )

    now = now_utc or datetime.now(UTC)
    owner_config = read_steward_config(config_path, db_path=db_path)
    if owner_config.get("present"):
        # Durable Owner config is the single authority once it exists. ACTIVE
        # stays SHADOW_ONLY until ceiling/owner/ACK/evidence gates pass.
        resolved = resolve_runtime_mode(Path(db_path), owner_config, now_utc=now)
        configured_mode = resolved["configured_mode"]
        effective_mode = resolved["effective_mode"]
        config_revision = resolved.get("config_revision")
        initial_reason = resolved.get("reason")
        requested_mode = resolved.get("requested_mode")
    else:
        configured_mode = mode or os.getenv("FOREX_AI_STEWARD_MODE", STEWARD_MODE)
        if configured_mode not in {"SHADOW_ONLY", "RANKING_ACTIVE"}:
            raise ValueError("Invalid Steward mode")
        effective_mode = configured_mode
        config_revision = None
        initial_reason = None
        requested_mode = "SHADOW" if effective_mode == "SHADOW_ONLY" else "ACTIVE"
    outcomes = read_outcomes(db_path, now_utc=now)
    snapshot = {
        "generated_at_utc": now.isoformat(),
        "expires_at_utc": (now + timedelta(hours=DIRECTIVE_TTL_HOURS)).isoformat(),
        "configured_mode": configured_mode,
        "effective_mode": effective_mode,
        "requested_mode": requested_mode,
        "steward_config_revision": config_revision,
        "negative_runs": 0,
    }
    if initial_reason:
        snapshot["reason"] = initial_reason
    if not dry_run:
        initialize(db_path)
    elif not Path(db_path).is_file():
        return dict(snapshot, buckets=[], recent_performance=[])
    connection = (closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True))
                  if dry_run else session(db_path))
    with connection as con:
        if dry_run and not con.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='audit_events'").fetchone():
            return dict(snapshot, buckets=[], recent_performance=[])
        if not dry_run:
            con.execute("BEGIN IMMEDIATE")
        previous = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type=? AND source=? AND symbol='PORTFOLIO' ORDER BY id DESC LIMIT 1",
            (EVENT, "steward_agent"),
        ).fetchone()
        prior = json.loads(previous[0]) if previous else {}
        snapshot["recent_performance"] = _recent_performance(outcomes, prior.get("recent_performance", []), now)
        evaluated = {}
        for row in con.execute(
            "SELECT entity_id,id,timestamp_utc,payload_json FROM audit_events "
            "WHERE event_type='STEWARD_INTERVENTION' AND source='decision_orchestrator' ORDER BY id"
        ):
            scope = payload({"payload_json": row[3]}).get("scope")
            if isinstance(scope, list) and len(scope) == 3 and all(isinstance(part, str) for part in scope):
                evaluated.setdefault((row[0], tuple(scope)), (row[1], instant(row[2])))
            elif scope is None:
                evaluated[row[0], None] = (row[1], None)  # Legacy intervention evidence.
        scores = []
        counterfactuals = []
        for o in outcomes:
            cid, r = o["candidate_id"], o["realized_r"]
            if o["stream"] != "shadow" or r is None:
                continue
            intervention = evaluated.get((cid, o.get("scope"))) or evaluated.get((cid, None))
            if intervention is None:
                continue
            audit_id, acted_at = intervention
            if acted_at is not None and (o["known_at"] is None or o["known_at"] < acted_at):
                continue
            score = -MISSED_OPP_PENALTY_WEIGHT * r if r > 0 else -r
            scores.append((audit_id, score))
            if not dry_run:
                counterfactuals.append(
                    (
                        cid,
                        now.isoformat(),
                        json.dumps({"realized_r": r, "score": score}),
                    ),
                )
        recent = sorted(scores)[-20:]
        net = sum(score for _, score in recent)
        snapshot.update(counterfactual_net=net, evaluated_interventions=len(recent))
        if len(recent) >= 5 and net < 0:
            snapshot["negative_runs"] = 1 + (
                prior.get("negative_runs", 0)
            )
            if snapshot["negative_runs"] >= 2:
                snapshot.update(
                    effective_mode="SHADOW_ONLY",
                    reason="COUNTERFACTUAL_PENALTY_AUTO_FALLBACK",
                )
        snapshot["buckets"] = rank(aggregate(outcomes), snapshot["effective_mode"])
        if not dry_run:
            con.executemany("""INSERT INTO counterfactuals_v1 VALUES(?,?,?) ON CONFLICT(candidate_id) DO UPDATE SET
                updated_at_utc=excluded.updated_at_utc,payload_json=excluded.payload_json
                WHERE counterfactuals_v1.payload_json IS NOT excluded.payload_json""", counterfactuals)
            current_keys = set()
            for b in snapshot["buckets"]:
                key = (
                    b["symbol"],
                    b["strategy_id"],
                    b["regime"],
                    "STEWARD_RANK_" + b["session"],
                )
                current_keys.add(key)
                evidence = json.dumps(b)
                if con.execute("""SELECT 1 FROM lessons WHERE symbol=? AND setup=? AND regime=?
                    AND lesson_type=? AND active=1 AND evidence_json=?""", (*key, evidence)).fetchone():
                    continue
                new = con.execute(
                    "INSERT INTO lessons(timestamp,symbol,setup,regime,lesson_type,lesson_text,evidence_json,confidence) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        now.isoformat(),
                        *key,
                        f"Relative priority {b['priority_delta']:+g} ({b['total_samples']} samples)",
                        evidence,
                        min(1, b["total_samples"] / 8),
                    ),
                ).lastrowid
                con.execute(
                    "UPDATE lessons SET active=0,superseded_by=? WHERE symbol=? AND setup=? AND regime=? AND lesson_type=? AND active=1 AND id<>?",
                    (new, *key, new),
                )
            active_lessons = con.execute("""SELECT id,symbol,setup,regime,lesson_type FROM lessons
                WHERE active=1 AND lesson_type GLOB 'STEWARD_RANK_*'""").fetchall()
            con.executemany("UPDATE lessons SET active=0 WHERE id=?",
                            [(row[0],) for row in active_lessons if tuple(row[1:]) not in current_keys])
            con.execute(
                "INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,symbol,payload_json) VALUES(?,?,?,?,?,?)",
                (
                    now.isoformat(),
                    int(now.timestamp() * 1000),
                    EVENT,
                    "steward_agent",
                    "PORTFOLIO",
                    json.dumps(snapshot),
                ),
            )
    return snapshot
