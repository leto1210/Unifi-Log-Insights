"""Threat data patching from ip_threats to logs must stay index-driven.

Without the IP list on the logs column, the planner may hash-join ip_threats
against every blocked row of every partition (75 min per run on prod). The
integration tests need ULI_TEST_PG_DSN, see tests/test_partitioning.py.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from db import Database
from tests.test_partitioning import PG_DSN, _connect, fresh_db  # noqa: F401  (fixture)

pg = pytest.mark.skipif(not PG_DSN, reason="ULI_TEST_PG_DSN not set (needs a disposable PostgreSQL)")

PATCHERS = ['patch_from_cache_for_ips', 'patch_abuse_fields_for_ips']
WAN = '203.0.113.1'
SCORED = '198.51.100.7'


def _captured_statements(method, ips, wan_ips):
    """Run a patcher against a mock connection and return its (sql, params) calls."""
    cur = MagicMock(rowcount=0)
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur

    @contextmanager
    def get_conn():
        """Yield the mock connection."""
        yield conn

    db = Database.__new__(Database)
    db.get_conn = get_conn
    getattr(db, method)(ips, wan_ips)
    return [call.args for call in cur.execute.call_args_list]


@pytest.mark.parametrize('method', PATCHERS)
def test_both_passes_filter_logs_on_the_ip_list(method):
    """Each pass restricts the logs column itself, not only ip_threats."""
    statements = _captured_statements(method, [SCORED], [WAN])
    assert len(statements) == 2
    for side, (sql, params) in zip(('src', 'dst'), statements):
        assert f"AND logs.{side}_ip = ANY(%s::inet[])" in sql
        assert sql.count('%s') == len(params)
        assert params == [[SCORED], [SCORED], [WAN]]


@pytest.mark.parametrize('method', PATCHERS)
def test_no_ips_runs_no_statement(method):
    """An empty batch never reaches the database."""
    assert _captured_statements(method, [], [WAN]) == []


def _scans(node):
    """Yield every scan of a logs partition in an EXPLAIN (FORMAT JSON) plan."""
    if node.get('Relation Name', '').startswith('logs'):
        yield node
    for child in node.get('Plans', []):
        yield from _scans(child)


@pg
@pytest.mark.parametrize('method', PATCHERS)
def test_every_partition_scan_is_bounded_by_the_ip_list(fresh_db, method):  # noqa: F811
    """Even when the planner picks a hash join, no partition is read unfiltered."""
    params, raw, opened = fresh_db
    _connect(params, opened)
    with raw.cursor() as cur:
        cur.execute("SET enable_nestloop = off")  # the join order prod flipped to
        for side, (sql, args) in zip(('src', 'dst'), _captured_statements(method, [SCORED, '198.51.100.8'], [WAN])):
            cur.execute("EXPLAIN (FORMAT JSON) " + sql, args)
            scans = [n for n in _scans(cur.fetchone()[0][0]['Plan']) if 'Scan' in n['Node Type']]
            assert scans
            for node in scans:
                conds = node.get('Index Cond', '') + node.get('Recheck Cond', '') + node.get('Filter', '')
                assert f"{side}_ip = ANY" in conds, node


@pg
def test_patching_keeps_every_score_and_touches_nothing_else(fresh_db):  # noqa: F811
    """Old and new blocked rows get the score on either side; other rows are untouched."""
    params, raw, opened = fresh_db
    db = _connect(params, opened)
    now = datetime.now(timezone.utc)
    rows = {
        'src_now': (now, 'block', SCORED, '192.168.1.2', None),
        'src_old': (now - timedelta(days=29), 'block', SCORED, WAN, None),
        'dst_now': (now, 'block', '192.168.1.2', SCORED, None),
        'allowed': (now, 'allow', SCORED, '192.168.1.2', None),
        'other_ip': (now, 'block', '198.51.100.9', '192.168.1.2', None),
        'wan_src': (now, 'block', WAN, '192.168.1.2', None),
        'kept': (now, 'block', SCORED, '192.168.1.2', 10),
    }
    with raw.cursor() as cur:
        cur.execute("INSERT INTO ip_threats (ip, threat_score, abuse_usage_type) VALUES "
                    "(%s, 90, 'hosting'), (%s, 50, 'isp'), ('198.51.100.9', 70, 'isp')", [SCORED, WAN])
        for name, row in rows.items():
            cur.execute("INSERT INTO logs (timestamp, rule_action, src_ip, dst_ip, threat_score, log_type, raw_log) "
                        "VALUES (%s, %s, %s, %s, %s, 'firewall', %s)", [*row, name])

    assert db.patch_from_cache_for_ips([SCORED, WAN], [WAN]) == 3
    assert db.patch_abuse_fields_for_ips([SCORED, WAN], [WAN]) == 1  # 'kept' had a score, no detail

    with raw.cursor() as cur:
        cur.execute("SELECT raw_log, threat_score, abuse_usage_type FROM logs")
        result = {name: (score, usage) for name, score, usage in cur.fetchall()}
    assert result == {
        'src_now': (90, 'hosting'), 'src_old': (90, 'hosting'), 'dst_now': (90, 'hosting'),
        'allowed': (None, None), 'other_ip': (None, None), 'wan_src': (None, None),
        'kept': (10, 'hosting'),
    }
