from datetime import datetime,timezone
from forex_ai.journal.db import session

def heartbeat(db_path,worker):
    with session(db_path) as con:
        con.execute("""INSERT INTO observation_worker_health_v1 VALUES(?,?)
            ON CONFLICT(worker) DO UPDATE SET updated_at_utc=excluded.updated_at_utc""",
            (worker,datetime.now(timezone.utc).isoformat()))
