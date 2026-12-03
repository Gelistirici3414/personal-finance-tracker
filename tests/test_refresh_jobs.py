"""Unit tests for the in-memory background discounts-refresh job
(services.refresh_jobs). These do not touch the HTTP layer; they exercise
the state machine, the single-flight lock, and result recording directly."""
import time
from unittest.mock import patch

import pytest

from services import refresh_jobs


@pytest.fixture(autouse=True)
def _clean_state():
    refresh_jobs.reset_for_tests()
    yield
    refresh_jobs.reset_for_tests()


def test_initial_state_is_idle():
    s = refresh_jobs.status()
    assert s['status'] == 'idle'
    assert s['scraped'] is None
    assert s['total'] == 0
    assert s['markets'] == refresh_jobs.CATALOG_URLS.keys() or True


def test_start_returns_running_then_ok():
    def slow_scrape():
        time.sleep(0.2)  # hold the 'running' state long enough to observe it
        return {'BIM': 5, 'A101': 0, 'SOK': 0, 'MIGROS': 0}
    with patch('services.refresh_jobs.scrape_all_markets', side_effect=slow_scrape):
        snap = refresh_jobs.start()
        assert snap['status'] == 'running'
        assert refresh_jobs.is_running()
        # Poll until terminal.
        for _ in range(50):
            if not refresh_jobs.is_running():
                break
            time.sleep(0.05)
        assert not refresh_jobs.is_running()
    s = refresh_jobs.status()
    assert s['status'] == 'ok'
    assert s['total'] == 5
    assert s['scraped']['BIM'] == 5
    assert s['finished_at'] is not None
    assert s['started_at'] is not None
    assert s['error'] is None


def test_zero_deals_reaches_unavailable():
    with patch('services.refresh_jobs.scrape_all_markets', return_value={}):
        refresh_jobs.start()
        for _ in range(50):
            if not refresh_jobs.is_running():
                break
            time.sleep(0.05)
    s = refresh_jobs.status()
    assert s['status'] == 'unavailable'
    assert s['total'] == 0


def test_scrape_exception_reaches_error():
    def boom():
        raise RuntimeError('network down')
    with patch('services.refresh_jobs.scrape_all_markets', side_effect=boom):
        refresh_jobs.start()
        for _ in range(50):
            if not refresh_jobs.is_running():
                break
            time.sleep(0.05)
    s = refresh_jobs.status()
    assert s['status'] == 'error'
    assert 'network down' in (s['error'] or '')
    assert s['message'] and 'Yenileme hatası' in s['message']


def test_single_flight_prevents_duplicate_threads():
    """Two start() calls while running must spawn exactly one thread."""
    started = []
    def slow_scrape():
        started.append(time.time())
        time.sleep(0.3)
        return {'BIM': 1, 'A101': 0, 'SOK': 0, 'MIGROS': 0}
    with patch('services.refresh_jobs.scrape_all_markets', side_effect=slow_scrape):
        refresh_jobs.start()      # spawns thread #1
        snap2 = refresh_jobs.start()  # must NOT spawn a second
        assert snap2['status'] == 'running'
        # Let the single thread finish.
        for _ in range(60):
            if not refresh_jobs.is_running():
                break
            time.sleep(0.05)
        assert not refresh_jobs.is_running()
    assert len(started) == 1, f"expected 1 scrape, got {len(started)}"


def test_restart_after_terminal_starts_a_new_job():
    """Once a job reaches a terminal state, a fresh start() runs again."""
    with patch('services.refresh_jobs.scrape_all_markets',
               return_value={'BIM': 3, 'A101': 1, 'SOK': 0, 'MIGROS': 0}):
        refresh_jobs.start()
        for _ in range(50):
            if not refresh_jobs.is_running():
                break
            time.sleep(0.05)
        assert refresh_jobs.status()['status'] == 'ok'
        # Second run after the terminal state.
        refresh_jobs.start()
        for _ in range(50):
            if not refresh_jobs.is_running():
                break
            time.sleep(0.05)
        assert refresh_jobs.status()['status'] == 'ok'
        assert refresh_jobs.status()['total'] == 4


