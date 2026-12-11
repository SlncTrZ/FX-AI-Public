"""Bounded periodic scheduling and repair of persisted candidates missing initial jobs."""
from datetime import timezone
import hashlib,json
from forex_ai.journal.db import session
from forex_ai.journal.integration_repository import load_candidate
from forex_ai.advisory.d3_history import D3EvaluationQueue

def schedule_candidates(db_path, *, now, model_id, interval_seconds, batch_size):
    if interval_seconds<1 or batch_size<1:
        raise ValueError("invalid scheduling limits")
    stamp=now.astimezone(timezone.utc).isoformat()
    window=str(int(now.timestamp())//interval_seconds)
    policy_hash=hashlib.sha256(json.dumps({"interval_seconds":interval_seconds,"version":1},sort_keys=True).encode()).hexdigest()
    with session(db_path) as con:
        rows=con.execute("""
          SELECT c.candidate_id FROM candidate_decisions c
          WHERE c.generated_at_utc<=? AND (c.expires_at_utc>?
              OR EXISTS(SELECT 1 FROM missed_setups_v1 a WHERE a.candidate_id=c.candidate_id
                AND a.status='OPEN_SIMULATED'))
          AND NOT EXISTS(SELECT 1 FROM missed_setups_v1 m WHERE m.candidate_id=c.candidate_id
              AND m.status IN ('TP_HIT','SL_HIT','TIME_EXIT','EXPIRED_UNFILLED','AMBIGUOUS'))
          AND NOT EXISTS(SELECT 1 FROM d3_requests_queue_v1 w WHERE w.candidate_id=c.candidate_id
              AND w.model_id=? AND w.evaluation_window=?)
          ORDER BY COALESCE((SELECT MAX(q.enqueued_at_utc) FROM d3_requests_queue_v1 q
              WHERE q.candidate_id=c.candidate_id),''),c.candidate_id LIMIT ?
        """,(stamp,stamp,model_id,"periodic:"+window,batch_size)).fetchall()
    queue=D3EvaluationQueue(db_path,model_id=model_id)
    for row in rows:
        candidate=load_candidate(db_path,row["candidate_id"])
        queue.enqueue(candidate,evaluation_window="periodic:"+window,policy_hash=policy_hash,now_utc=now)
    return len(rows)
