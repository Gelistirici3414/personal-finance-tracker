"""In-memory background refresh job for the discounts catalogue.

Manual "Yenile" requests trigger a *20–60 second* scrape across all
configured market catalogs.  Running that synchronously inside a web
request would (a) hold a Gunicorn worker hostage until the scrape
finishes, risking a worker timeout kill on Render/Heroku, and (b) block
the request thread so the user sees a frozen "Yenile" button.

This module therefore offloads the scrape to a **daemon thread** and keeps
the latest job state in a single process-local dict guarded by a lock.

Notes on multi-process deployments
------------------------------------
The state is in-memory per process.  With `gunicorn -w 2` there are two
processes, so a refresh started in process A is not visible to process B.
That is acceptable for this feature: the refresh *writes* to the shared
database (Postgres/SQLite), so once any process finishes a scrape the
data is visible to every process on the next request.  The status endpoint
reports the state of *the process that handled the request*.  To get a
globally-consistent status across workers, promote this to a Redis-backed
queue (Celery / RQ / Dramatiq) — the API shape here is intentionally
stable so that swap is mechanical.

Statuses
--------
    idle         – no refresh ever ran in this process (or it reset)
    running      – a scrape thread is in flight
    ok           – last scrape succeeded and returned >= 1 real deal
    unavailable  – last scrape finished but returned 0 deals
    error        – last scrape raised an exception
"""
import logging
import threading
from datetime import datetime
from typing import Dict, Optional

from services.scrapers import scrape_all_markets, CATALOG_URLS

logger = logging.getLogger(__name__)

_lock = threading.Lock()

# job state lives here; mutated only while holding _lock.
_state: Dict = {
    'status': 'idle',          # idle | running | ok | unavailable | error
    'started_at': None,        # ISO string when the current run began
    'finished_at': None,       # ISO string when the current run ended
    'scraped': None,           # {market: count} from the last finished run
    'total': 0,               # sum of scraped counts
    'message': None,          # human-readable (TR) message for the last run
    'error': None,            # exception text when status == 'error'
}

_thread: Optional[threading.Thread] = None


def _iso_now() -> str:
    return datetime.utcnow().isoformat() + 'Z'


def _snapshot_locked() -> Dict:
    """Return a copy of the current state. Caller MUST hold _lock."""
    return dict(_state)


def _snapshot() -> Dict:
    """Return a copy of the current state (thread-safe)."""
    with _lock:
        return _snapshot_locked()


def is_running() -> bool:
    with _lock:
        return _state['status'] == 'running'


def status() -> Dict:
    """Current job state, safe to serialize to JSON."""
    snap = _snapshot()
    out = {
        'status': snap['status'],
        'started_at': snap['started_at'],
        'finished_at': snap['finished_at'],
        'scraped': snap['scraped'],
        'total': snap['total'],
        'message': snap['message'],
        'error': snap['error'],
        'markets': list(CATALOG_URLS.keys()),
    }
    return out


def _run_job() -> None:
    """Body of the background thread: run the scrape, record the result."""
    try:
        results = scrape_all_markets()
    except Exception as exc:  # noqa: BLE001 — record and surface as 'error'
        logger.exception("Background discounts refresh failed")
        with _lock:
            _state['status'] = 'error'
            _state['finished_at'] = _iso_now()
            _state['error'] = str(exc)
            _state['message'] = ('Yenileme hatası; mevcut liste korunuyor. '
                                 'Tekrar deneyin.')
        return

    total = sum(int(n) for n in results.values())
    with _lock:
        _state['finished_at'] = _iso_now()
        _state['scraped'] = results
        _state['total'] = total
        if total == 0:
            _state['status'] = 'unavailable'
            _state['error'] = None
            _state['message'] = ('Anlık indirim verisi alınamadı, '
                                 'lütfen tekrar deneyin.')
        else:
            _state['status'] = 'ok'
            _state['error'] = None
            _state['message'] = (f'{total} güncel indirim kaydedildi '
                                 f"({', '.join(f'{k}: {v}' for k, v in results.items() if v)})")


def start() -> Dict:
    """Start a background refresh if one is not already running.

    Returns the current status dict *after* the attempt.  Callers inspect
    ``status``:
      - 'running'     → a new job was started (or one was already in flight)
      - 'ok'/'unavailable'/'error' → no new job started; this reflects the
        most recent completed run (caller can treat it as "up to date").
    """
    global _thread
    spawn = False
    with _lock:
        if _state['status'] == 'running':
            # Already in flight — report the in-flight job, spawn nothing.
            spawn = False
        else:
            # We are the caller that transitions idle/terminal -> running,
            # so we are responsible for spawning exactly one thread.
            _state['status'] = 'running'
            _state['started_at'] = _iso_now()
            _state['message'] = None
            _state['error'] = None
            spawn = True
        # Capture the authoritative "we just started / it's running" view
        # *before* the new thread can finish and flip the state, so the
        # caller's immediate response always reflects the start attempt.
        # (We already hold _lock, so use the lock-free variant.)
        immediate = _snapshot_locked()
    if spawn:
        _thread = threading.Thread(
            target=_run_job, name='discounts-refresh', daemon=True)
        _thread.start()
    return immediate


def reset_for_tests() -> None:
    """Clear state + thread (used by tests only). Joins any in-flight thread
    first so no stray background scrape leaks into the next test."""
    global _thread
    with _lock:
        _state.update({'status': 'idle', 'started_at': None,
                       'finished_at': None, 'scraped': None, 'total': 0,
                       'message': None, 'error': None})
        t = _thread
        _thread = None
    if t is not None and t.is_alive():
        t.join(timeout=5)


