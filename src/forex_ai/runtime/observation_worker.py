"""Durable D3 observation worker; never imports broker execution."""
from datetime import datetime, timedelta, timezone
import json, uuid
from forex_ai.journal.db import session
from forex_ai.journal.integration_repository import load_candidate
from forex_ai.advisory.d3_history import D3EvaluationQueue, FencingError

UTC=timezone.utc

class ObservationWorker:
    def __init__(self, db_path, *, client, model_id, lease_seconds=60, max_attempts=3, retry_seconds=10):
        if lease_seconds < 30 or max_attempts < 1 or retry_seconds < 1:
            raise ValueError("invalid worker settings")
        self.db_path=db_path
        self.client=client
        self.model_id=model_id
        self.lease_seconds=lease_seconds
        self.max_attempts=max_attempts
        self.retry_seconds=retry_seconds
        with session(db_path) as con:
            con.execute("""CREATE TABLE IF NOT EXISTS observation_jobs_v1(
              request_id TEXT PRIMARY KEY REFERENCES d3_requests_queue_v1(request_id),
              status TEXT NOT NULL, owner TEXT, lease_until TEXT,
              attempts INTEGER NOT NULL DEFAULT 0, next_at TEXT NOT NULL,
              last_error TEXT NOT NULL DEFAULT '')""")

    @staticmethod
    def _close_dead_requests(con, stamp):
        # A missing result is not a model response. Do not synthesize a score
        # or overwrite the last durable FALLBACK/UNAVAILABLE receipt.
        con.execute("""UPDATE d3_requests_queue_v1 SET status='UNAVAILABLE',
            completed_at_utc=?,fallback_reason='ATTEMPTS_EXHAUSTED'
            WHERE status='QUEUED' AND EXISTS (
                SELECT 1 FROM observation_jobs_v1 j
                WHERE j.request_id=d3_requests_queue_v1.request_id AND j.status='DEAD'
            )""", (stamp,))

    def claim(self, now):
        stamp=now.astimezone(UTC).isoformat()
        token=uuid.uuid4().hex
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            # Recover a crash after the result commit but before job ACK.
            # Successful receipts always win, even at the last lease.
            con.execute("""UPDATE observation_jobs_v1 SET status='DONE', owner=NULL,
                lease_until=NULL,last_error='' WHERE status IN ('READY','RUNNING','DEAD')
                AND EXISTS (SELECT 1 FROM d3_requests_queue_v1 q
                            WHERE q.request_id=observation_jobs_v1.request_id
                            AND q.status IN ('COMPLETED','NO_HISTORY'))""")
            # Expire orphaned routes without claiming another model's work.
            # Preserve active simulations and fenced leases.
            expired = con.execute("""SELECT q.request_id FROM d3_requests_queue_v1 q
                JOIN candidate_decisions c ON c.candidate_id=q.candidate_id
                LEFT JOIN observation_jobs_v1 j ON j.request_id=q.request_id
                WHERE q.status='QUEUED' AND q.model_id<>?
                AND julianday(c.expires_at_utc)<julianday(?)
                AND (j.status IS NULL OR j.status='READY' OR
                     (j.status='RUNNING' AND j.lease_until<=?))
                AND NOT EXISTS (SELECT 1 FROM missed_setups_v1 m
                    WHERE m.candidate_id=q.candidate_id AND m.status='OPEN_SIMULATED')
                ORDER BY q.enqueued_at_utc LIMIT 50""",(self.model_id,stamp,stamp)).fetchall()
            for item in expired:
                con.execute("""UPDATE observation_jobs_v1 SET status='DEAD',owner=NULL,
                    lease_until=NULL,last_error='CANDIDATE_EXPIRED' WHERE request_id=?""",
                    (item["request_id"],))
                con.execute("""UPDATE d3_requests_queue_v1 SET status='EXPIRED',
                    completed_at_utc=?,fallback_used=1,fallback_reason='CANDIDATE_EXPIRED'
                    WHERE request_id=?""",(stamp,item["request_id"]))
            con.execute("""INSERT OR IGNORE INTO observation_jobs_v1(request_id,status,next_at)
                SELECT request_id,'READY',enqueued_at_utc FROM d3_requests_queue_v1
                WHERE status='QUEUED' AND model_id=?""",(self.model_id,))
            con.execute("""UPDATE observation_jobs_v1 SET status='DEAD',owner=NULL,
                lease_until=NULL,last_error='ATTEMPTS_EXHAUSTED'
                WHERE attempts>=? AND (status='READY' OR (status='RUNNING' AND lease_until<=?))
                AND EXISTS (SELECT 1 FROM d3_requests_queue_v1 q
                            WHERE q.request_id=observation_jobs_v1.request_id AND q.model_id=?)""",
                (self.max_attempts,stamp,self.model_id))
            self._close_dead_requests(con, stamp)
            row=con.execute("""SELECT j.request_id FROM observation_jobs_v1 j
                JOIN d3_requests_queue_v1 q ON q.request_id=j.request_id
                WHERE q.model_id=? AND j.attempts<?
                AND q.status IN ('QUEUED','FALLBACK','UNAVAILABLE') AND
                ((j.status='READY' AND j.next_at<=?) OR
                 (j.status='RUNNING' AND j.lease_until<=?))
                ORDER BY j.next_at,j.request_id LIMIT 1""",
                (self.model_id,self.max_attempts,stamp,stamp)).fetchone()
            if row is None:return None
            until=(now+timedelta(seconds=self.lease_seconds)).astimezone(UTC).isoformat()
            con.execute("""UPDATE observation_jobs_v1 SET status='RUNNING',owner=?,lease_until=?,attempts=attempts+1
                WHERE request_id=?""",(token,until,row["request_id"]))
            return row["request_id"],token

    def heartbeat(self, request_id: str, token: str, now: datetime | None = None, extension_seconds: int | None = None) -> bool:
        """Kéo dài lease cho job đang thực thi nếu token còn hợp lệ."""
        now = now or datetime.now(UTC)
        ext = extension_seconds or self.lease_seconds
        stamp = now.astimezone(UTC).isoformat()
        new_until = (now + timedelta(seconds=ext)).astimezone(UTC).isoformat()
        with session(self.db_path) as con:
            cur = con.execute(
                """UPDATE observation_jobs_v1
                SET lease_until=?
                WHERE request_id=? AND owner=? AND status='RUNNING' AND lease_until>=?""",
                (new_until, request_id, token, stamp),
            )
            return cur.rowcount > 0

    def run_once(self, now=None):
        realtime = now is None
        now=now or datetime.now(UTC)
        job=self.claim(now)
        if job is None:return None
        rid,token=job
        try:
            with session(self.db_path) as con:
                row=con.execute("SELECT candidate_id FROM d3_requests_queue_v1 WHERE request_id=?",(rid,)).fetchone()
            candidate=load_candidate(self.db_path,row["candidate_id"])
            if candidate is None:raise ValueError("MISSING_CANDIDATE")

            with session(self.db_path) as con:
                active_open = con.execute("SELECT 1 FROM missed_setups_v1 WHERE candidate_id=? AND status='OPEN_SIMULATED' LIMIT 1",
                                          (candidate.candidate_id,)).fetchone()
            if candidate.expires_at_utc and now > candidate.expires_at_utc.astimezone(UTC) and not active_open:
                with session(self.db_path) as con:
                    con.execute("BEGIN IMMEDIATE")
                    stamp = now.astimezone(UTC).isoformat()
                    updated = con.execute(
                        "UPDATE observation_jobs_v1 SET status='DEAD', owner=NULL, lease_until=NULL, last_error='CANDIDATE_EXPIRED' "
                        "WHERE request_id=? AND owner=? AND status='RUNNING' AND lease_until>? "
                        "AND EXISTS (SELECT 1 FROM d3_requests_queue_v1 WHERE request_id=? AND status='QUEUED')",
                        (rid, token, stamp, rid)
                    )
                    if updated.rowcount:
                        con.execute(
                            "UPDATE d3_requests_queue_v1 SET status='EXPIRED', completed_at_utc=?, fallback_used=1, fallback_reason='CANDIDATE_EXPIRED' WHERE request_id=? AND status='QUEUED'",
                            (stamp, rid)
                        )
                return rid

            result=D3EvaluationQueue(self.db_path,model_id=self.model_id).process_request(
                rid,candidate,now_utc=now,client_fn=self.client,fencing_token=token)
            success=result.status in {"COMPLETED","NO_HISTORY"}
            error="" if success else result.status
        except FencingError:
            # Fenced out by lease expiration or competing worker
            return None
        except Exception as exc:
            success=False
            error=type(exc).__name__  # Never persist arbitrary exception text.
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            row=con.execute("SELECT attempts FROM observation_jobs_v1 WHERE request_id=? AND owner=?",
                            (rid,token)).fetchone()
            if row is None:return rid
            status="DONE" if success else ("DEAD" if row["attempts"]>=self.max_attempts else "READY")
            finished = datetime.now(UTC) if realtime else now
            next_at=(finished+timedelta(seconds=self.retry_seconds*row["attempts"])).astimezone(UTC).isoformat()
            con.execute("""UPDATE observation_jobs_v1 SET status=?,owner=NULL,lease_until=NULL,
                next_at=?,last_error=? WHERE request_id=? AND owner=?""",
                (status,next_at,error,rid,token))
            if status == "DEAD":
                self._close_dead_requests(con, finished.astimezone(UTC).isoformat())
        return rid
