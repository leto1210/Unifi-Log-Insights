"""Regression tests for queue-budget gating (issue #103)."""

from types import SimpleNamespace
import sys
from unittest.mock import MagicMock

from backfill import BackfillTask, QUEUE_BATCH_SIZE, _min_queue_hits


def _make_task(*, budget: int, enabled: bool, rate_limit_remaining):
    db = MagicMock()
    enricher = MagicMock()

    abuseipdb = MagicMock()
    abuseipdb.remaining_budget = budget
    abuseipdb.enabled = enabled
    abuseipdb._rate_limit_remaining = rate_limit_remaining
    abuseipdb.is_rate_limit_known.return_value = (rate_limit_remaining is not None)

    enricher.abuseipdb = abuseipdb
    enricher.geoip = MagicMock()
    enricher.rdns = MagicMock()

    return BackfillTask(db=db, enricher=enricher), db


def test_process_queue_skips_db_pull_when_budget_exhausted(monkeypatch):
    task, db = _make_task(budget=0, enabled=True, rate_limit_remaining=0)

    # _process_queue imports this helper lazily from `db`.
    monkeypatch.setitem(
        sys.modules,
        'db',
        SimpleNamespace(get_wan_ips_from_config=lambda _db: []),
    )

    task._process_queue()

    db.pull_due_queue_batch.assert_not_called()


def test_process_queue_pulls_when_bootstrap_allowed(monkeypatch):
    task, db = _make_task(budget=0, enabled=True, rate_limit_remaining=None)
    db.pull_due_queue_batch.return_value = []

    monkeypatch.setitem(
        sys.modules,
        'db',
        SimpleNamespace(get_wan_ips_from_config=lambda _db: []),
    )

    task._process_queue()

    # Bootstrap pass ignores the hit threshold so it can learn rate-limit state.
    db.pull_due_queue_batch.assert_called_once_with(limit=QUEUE_BATCH_SIZE, min_hits=1)


def test_process_queue_pulls_when_budget_available(monkeypatch):
    """Verify that queue is pulled when budget is positive (normal path)."""
    task, db = _make_task(budget=5, enabled=True, rate_limit_remaining=50)
    db.pull_due_queue_batch.return_value = []

    monkeypatch.setitem(
        sys.modules,
        'db',
        SimpleNamespace(get_wan_ips_from_config=lambda _db: []),
    )

    task._process_queue()

    # Normal (non-bootstrap) pass gates on the recurrence threshold.
    db.pull_due_queue_batch.assert_called_once_with(
        limit=QUEUE_BATCH_SIZE, min_hits=_min_queue_hits()
    )


def test_min_queue_hits_env(monkeypatch):
    monkeypatch.delenv('ABUSEIPDB_MIN_HITS', raising=False)
    assert _min_queue_hits() == 3
    monkeypatch.setenv('ABUSEIPDB_MIN_HITS', '5')
    assert _min_queue_hits() == 5
    monkeypatch.setenv('ABUSEIPDB_MIN_HITS', '0')  # clamped to >= 1
    assert _min_queue_hits() == 1
    monkeypatch.setenv('ABUSEIPDB_MIN_HITS', 'bad')  # fallback
    assert _min_queue_hits() == 3


def test_prune_threat_backfill_queue_deletes_rows_unseen_past_retention(monkeypatch):
    """IPs unseen past log retention leave the queue, so they stop taking budget."""
    from contextlib import contextmanager
    from db import Database

    cur = MagicMock(rowcount=47030)
    cur.__enter__.return_value = cur
    conn = MagicMock()
    conn.cursor.return_value = cur
    db = Database(conn_params={'user': 'unifi'})

    @contextmanager
    def fake_get_conn():
        yield conn

    monkeypatch.setattr(db, 'get_conn', fake_get_conn)

    assert db.prune_threat_backfill_queue(30) == 47030
    sql, params = cur.execute.call_args.args
    assert sql.startswith("DELETE FROM threat_backfill_queue")
    assert "last_seen_at < NOW() - make_interval(days => %s)" in sql
    assert params == [30]
