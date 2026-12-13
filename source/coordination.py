"""Only network mutations serialize; probes and telemetry keep running."""
from contextlib import contextmanager
import threading

def operation_lock(app):
    lock=getattr(app,'network_operation_lock',None)
    if lock is None:
        lock=threading.Lock();app.network_operation_lock=lock
    return lock

@contextmanager
def automatic_turn(app):
    lock=operation_lock(app)
    if getattr(app,'api_handoff',False) or not lock.acquire(blocking=False):
        yield False;return
    try:yield not getattr(app,'api_handoff',False)
    finally:lock.release()
