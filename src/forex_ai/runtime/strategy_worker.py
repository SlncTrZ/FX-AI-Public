"""Serial worker runner: config notification preempts the idle timer, never a send.

The child worker itself records APPLIED after parsing/registering the config.
No synthetic ACK, no overlapping child process, no interruption of broker calls.
"""
import argparse
from functools import wraps
import hashlib
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import time

from forex_ai.execution.locking import LockTimeoutError, file_lock
from forex_ai.runtime.local_transport import worker_endpoint

WORKERS={"candidate_scanner":("scan_candidates.py",30),"execution_worker":("execute_pending.py",15)}


def serial_invocation(worker):
    def decorate(fn):
        @wraps(fn)
        def run(*args,**kwargs):
            path=socket_path(worker).with_suffix(".run.lock")
            path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            try:
                with file_lock(path, exclusive=True, blocking=False):
                    return fn(*args,**kwargs)
            except LockTimeoutError:
                return 75
        return run
    return decorate


def socket_path(worker,config_path=None):
    from forex_ai.strategy.config import runtime_strategy_path
    selected=Path(config_path or runtime_strategy_path()).resolve()
    suffix=hashlib.sha256(str(selected).encode()).hexdigest()[:12]
    root=Path(os.environ.get("XDG_RUNTIME_DIR",str(Path.home()/".cache"))) / "forex-ai-controls"
    uid = getattr(os, "getuid", lambda: 1000)()
    if len(os.fsencode(str(root / (worker+"-"+suffix+".sock"))))>100:
        root=Path("/tmp") / ("fxctl-"+str(uid)+"-"+hashlib.sha256(str(root).encode()).hexdigest()[:10])
    return root / (worker+"-"+suffix+".sock")


def notify_workers(config_path=None, *, os_name=None):
    """Wake workers: Unix datagram socket on Linux, loopback UDP on Windows (PLAT-H03)."""
    delivered={}
    for worker in WORKERS:
        kind, address = worker_endpoint(socket_path=socket_path(worker, config_path), os_name=os_name)
        if kind == 'unix':
            if not hasattr(socket, "AF_UNIX"):
                delivered[worker]=False
                if (os_name or os.name) != "nt" and shutil.which("systemctl"):
                    svc_name = "forex-ai-candidate-scan.service" if worker == "candidate_scanner" else "forex-ai-execute-pending.service"
                    try:
                        subprocess.Popen(["systemctl", "--user", "start", svc_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception:
                        pass
                continue
            family, target = socket.AF_UNIX, str(address)
        else:
            # UDP sendto succeeds even with no listener, so delivery is
            # only claimed when the daemon replies with an ACK datagram.
            family, target = socket.AF_INET, address
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.settimeout(.05)
            try:
                sock.sendto(b"reload", target)
                if kind == 'udp':
                    delivered[worker] = sock.recv(64) == b"ack"
                else:
                    delivered[worker]=True
            except OSError:
                delivered[worker]=False  # Original timers remain a supported fallback.
                if (os_name or os.name) != "nt" and shutil.which("systemctl"):
                    svc_name = "forex-ai-candidate-scan.service" if worker == "candidate_scanner" else "forex-ai-execute-pending.service"
                    try:
                        subprocess.Popen(["systemctl", "--user", "start", svc_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception:
                        pass
    return delivered


def revision(path):
    try:return hashlib.sha256(path.read_bytes()).digest()
    except OSError:return b"unavailable"


def serve_worker(worker, *, config_path, project_root, popen=subprocess.Popen, stop=lambda:False, os_name=None):
    script,interval=WORKERS[worker]
    address=socket_path(worker,config_path)
    kind, endpoint = worker_endpoint(socket_path=address, os_name=os_name)
    address.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    if kind == 'unix':
        if not hasattr(socket, "AF_UNIX"):
            raise RuntimeError("AF_UNIX_REQUIRED_FOR_WORKER_DAEMON")
        getuid = getattr(os, "getuid", None)
        st = address.parent.stat()
        if address.parent.is_symlink() or (getuid is not None and (st.st_uid != getuid() or (st.st_mode & 0o077))):
            raise PermissionError("PRIVATE_WORKER_SOCKET_DIRECTORY_REQUIRED")
    # Fail-closed Cross-OS file lock covers both daemon and any legacy one-shot invocation.
    with file_lock(address.with_suffix(".lock"), exclusive=True, blocking=False):
        if kind == 'unix':
            address.unlink(missing_ok=True)
            wake = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            wake.bind(str(address));os.chmod(address,0o600)
        else:
            # Loopback UDP is the Windows wake channel (PLAT-H03): the
            # 127.0.0.1 bind is the isolation, no socket file to chmod.
            wake = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            wake.bind(endpoint)
        with wake:
            child=None;loaded=None;requested=True;next_run=0
            try:
                while not stop():
                    if child is not None and child.poll() is not None:
                        busy=child.poll()==75
                        child=None
                        requested=requested or busy
                        # Catch changes even if the notification was lost while busy.
                        requested=requested or revision(config_path)!=loaded
                    # Drain notifications without adding idle latency to work
                    # already known to be ready. Busy children still serialize.
                    due = child is None and (requested or time.monotonic() >= next_run)
                    ready=bool(select.select([wake],[],[],0 if due else .1)[0])
                    if ready:
                        data, sender = wake.recvfrom(64)
                        if kind == 'udp':
                            try:
                                wake.sendto(b"ack", sender)
                            except OSError:
                                pass
                        requested=True
                    if child is None and (requested or time.monotonic()>=next_run):
                        loaded=revision(config_path)
                        child=popen([sys.executable,str(Path(project_root)/"scripts"/script)],cwd=project_root)
                        requested=False;next_run=time.monotonic()+interval
            finally:
                # Shutdown waits for an in-flight call; never kill an unknown send.
                if child is not None:child.wait()
                if kind == 'unix':
                    address.unlink(missing_ok=True)


def main(*,project_root):
    from forex_ai.strategy.config import runtime_strategy_path
    import signal
    import threading
    stop=threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:stop.set())
    signal.signal(signal.SIGINT,lambda *_:stop.set())
    parser=argparse.ArgumentParser();parser.add_argument("worker",choices=WORKERS)
    args=parser.parse_args()
    root=Path(project_root).resolve()
    serve_worker(args.worker,config_path=runtime_strategy_path(),project_root=root,stop=stop.is_set)
