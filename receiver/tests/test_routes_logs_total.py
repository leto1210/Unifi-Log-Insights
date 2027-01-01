"""Tests for how /api/logs computes `total`.

Regression: the handler ran a raw COUNT(*) before fetching the page, so the
first load of the UI waited over a minute on a cold PostgreSQL cache.
"""

from datetime import datetime, timedelta, timezone

import pytest

import stats_rollup
from query_helpers import build_log_query
from tests.test_routes_logs_dropdowns import (  # noqa: F401 (fixtures)
    _clear_response_cache, _executed_sql, _mock_conn, client)
from tests.test_stats_rollup import pg, pg_stats  # noqa: F401 (fixture)

ROWS = [{'id': i} for i in range(2)]


def _raw_counts(cur):
    """Raw COUNT(*) statements the handler executed."""
    return [s for s in _executed_sql(cur) if s.startswith('SELECT COUNT(*) as total FROM logs')]


@pytest.fixture
def rollup(monkeypatch):
    """Make the rollup cover the range and record the filters passed to counts()."""
    now = datetime.now(timezone.utc)
    calls = []
    monkeypatch.setattr(stats_rollup, 'plan', lambda *_a: (now - timedelta(hours=23), now))

    def counts(_cur, _cutoff, _span, _group, where, params):
        """Record the call and return a fixed total."""
        calls.append((where, params))
        return {(): 1234}
    monkeypatch.setattr(stats_rollup, 'counts', counts)
    return calls


def test_restored_filters_use_rollup(client, rollup):  # noqa: F811
    """Filters that Log Stream restores on load never trigger a raw COUNT(*)."""
    test_client, deps = client
    _, cur = _mock_conn(deps, ROWS)
    body = test_client.get('/api/logs?time_range=24h&per_page=2&log_type=firewall,dns&rule_action=block').json()
    assert (body['total'], body['pages']) == (1234, 617)
    assert not _raw_counts(cur)
    assert rollup == [('log_type IN (%s,%s) AND (rule_action IN (%s))', ['firewall', 'dns', 'block'])]


@pytest.mark.parametrize('query', [
    'src_ip=10.0.0.1', 'dst_ip=10.0.0.1', 'ip=10.0.0.1', 'rule_name=x', 'country=FR',
    'threat_min=0', 'search=x', 'service=dns', 'interface=br0', 'vpn_only=true', 'asn=x',
    'dst_port=53', 'src_port=53', 'protocol=tcp',
    'time_to=2026-01-02T00:00:00Z', 'time_from=2026-01-01T00:00:00Z'])
def test_other_filters_count_raw(client, rollup, query):  # noqa: F811
    """Any filter the rollup cannot express falls back to an exact raw count."""
    test_client, deps = client
    _, cur = _mock_conn(deps, ROWS)
    cur.fetchone.return_value = {'total': 7}
    assert test_client.get(f'/api/logs?time_range=24h&per_page=2&{query}').json()['total'] == 7
    assert len(_raw_counts(cur)) == 1 and not rollup


def test_uncovered_rollup_counts_raw(client, monkeypatch):  # noqa: F811
    """Short ranges or a running backfill keep the raw count."""
    test_client, deps = client
    monkeypatch.setattr(stats_rollup, 'plan', lambda *_a: None)
    _, cur = _mock_conn(deps, ROWS)
    cur.fetchone.return_value = {'total': 7}
    assert test_client.get('/api/logs?time_range=1h&per_page=2').json()['total'] == 7


@pytest.mark.parametrize('rows,page,total', [(ROWS, 1, 2), (ROWS, 3, 22), ([], 1, 0)])
def test_short_page_needs_no_count(client, rollup, rows, page, total):  # noqa: F811
    """A page that is not full already tells the total."""
    test_client, deps = client
    _, cur = _mock_conn(deps, rows)
    body = test_client.get(f'/api/logs?search=x&per_page=10&page={page}').json()
    assert body['total'] == total
    assert not _raw_counts(cur) and not rollup


def test_empty_page_past_the_end_still_counts(client, rollup):  # noqa: F811
    """An empty page beyond the end says nothing about the total, so count."""
    test_client, deps = client
    _, cur = _mock_conn(deps, [])
    cur.fetchone.return_value = {'total': 7}
    assert test_client.get('/api/logs?search=x&per_page=10&page=5').json()['total'] == 7


@pg
@pytest.mark.parametrize('filters', [
    {}, {'log_type': 'firewall,dns'}, {'direction': 'inbound,outbound'},
    {'rule_action': 'block'}, {'rule_action': '!block'}, {'rule_action': 'allow,unknown'},
    {'log_type': 'firewall', 'direction': 'inbound', 'rule_action': '!allow,unknown'}])
def test_rollup_total_matches_raw_on_real_postgres(pg_stats, filters):  # noqa: F811
    """Rollup and raw totals agree for every filter form, NULL actions included."""
    _stats, conn, _db, _clear, dict_cursor = pg_stats
    import routes.logs as logs
    dims = {'log_type': None, 'direction': None, 'rule_action': None, **filters}
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    where, params = build_log_query(
        time_range=None, time_from=cutoff, time_to=None, src_ip=None, dst_ip=None, ip=None,
        rule_name=None, country=None, threat_min=None, search=None, service=None,
        interface=None, **dims)
    with conn.cursor(cursor_factory=dict_cursor) as cur:
        assert stats_rollup.plan(cur, cutoff, datetime.now(timezone.utc))
        raw = logs._count_logs(cur, where, params)
        assert logs._count_logs(cur, where, params, cutoff, dims) == raw > 0
