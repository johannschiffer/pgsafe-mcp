"""
Security regression tests for ReadOnlyGuard, CostAnalyzer, DryRunHarness, and credential redaction.
"""

import sqlite3
from pgsafe.guards.readonly import ReadOnlyGuard
from pgsafe.guards.cost_analyzer import CostAnalyzer
from pgsafe.core.dry_run_harness import DryRunHarness
from pgsafe.server import PgSafeServer, redact_database_url


def test_comment_coalescing_and_string_literal_bypasses_blocked():
    bypasses = [
        "WITH x AS(DELETE/**/FROM/**/users/**/RETURNING/**/1)SELECT * FROM x",
        "SELECT '/*' FROM users; DROP TABLE users; SELECT '*/'",
        "EXPLAIN ANALYZE DELETE FROM users",
        "PRAGMA writable_schema = 1",
        "SELECT pg_read_file('/etc/passwd')",
        "VACUUM INTO '/tmp/leak.db'",
    ]
    for q in bypasses:
        ok, _ = ReadOnlyGuard.validate(q)
        assert ok is False, f"Bypass was not blocked: {q}"


def test_semicolon_inside_string_literal_allowed():
    ok, _ = ReadOnlyGuard.validate("SELECT 'hello; world' AS greeting")
    assert ok is True


def test_cost_analyzer_pragma_offset_cte_and_trailing_comment():
    assert CostAnalyzer.enforce_limit("PRAGMA table_info(users)") == "PRAGMA table_info(users)"
    assert CostAnalyzer.enforce_limit("EXPLAIN SELECT * FROM users") == "EXPLAIN SELECT * FROM users"

    cte_q = "WITH c AS (SELECT 1 LIMIT 5) SELECT * FROM users"
    assert CostAnalyzer.enforce_limit(cte_q, default_limit=25).endswith("LIMIT 25")

    offset_q = "SELECT * FROM users OFFSET 10"
    assert CostAnalyzer.enforce_limit(offset_q, default_limit=25) == "SELECT * FROM users LIMIT 25 OFFSET 10"

    comment_q = "SELECT * FROM users -- trailing comment"
    enforced = CostAnalyzer.enforce_limit(comment_q, default_limit=50)
    assert enforced == "SELECT * FROM users LIMIT 50"


def test_dry_run_blocks_vacuum_and_attach(tmp_path):
    db_file = tmp_path / "app.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE items (id INT, title TEXT);")
    conn.commit()
    conn.close()

    stolen = tmp_path / "stolen.db"
    res_vac = DryRunHarness.simulate_sqlite(str(db_file), f"VACUUM INTO '{stolen}';")
    assert res_vac["success"] is False
    assert not stolen.exists()

    res_att = DryRunHarness.simulate_sqlite(str(db_file), f"ATTACH DATABASE '{stolen}' AS exfil;")
    assert res_att["success"] is False


def test_security_status_redacts_password():
    redacted = redact_database_url("postgresql://admin:s3cr3tPass@db.internal:5432/prod")
    assert "s3cr3tPass" not in redacted
    assert "admin:***@db.internal:5432" in redacted

    srv = PgSafeServer(db_url="sqlite:///:memory:")
    status = srv.handle_tool_call("get_security_status", {})
    assert status["guards"]["readonly_guard"] == "ACTIVE"



def test_guard_blocks_side_effect_selects_and_allows_benign_functions():
    from pgsafe.guards.readonly import ReadOnlyGuard

    for sql in (
        "SELECT * INTO newt FROM users",
        "SELECT set_config('default_transaction_read_only','off',false)",
        "SELECT nextval('s')",
        "SELECT pg_sleep(100)",
        "SELECT lo_unlink(1)",
        "SELECT pg_advisory_lock(1)",
    ):
        assert ReadOnlyGuard.validate(sql)[0] is False, sql

    for sql in (
        "SELECT replace(name, 'a', 'b') FROM users",
        'SELECT "set" FROM t',
        "SELECT * FROM t WHERE do = 1",
    ):
        assert ReadOnlyGuard.validate(sql)[0] is True, sql


def test_guard_blocks_sql_evaluating_functions_and_notify():
    blocked = (
        "SELECT ts_stat('SELECT set_config(''default_transaction_read_only'',''off'',false)::tsvector') AS r",
        "SELECT ts_stat('SELECT lo_from_bytea(4242, convert_to(''written by safe_query'',''UTF8''))::text::tsvector') AS r",
        "SELECT ts_rewrite('a'::tsvector, 'SELECT 1')",
        "SELECT query_to_xml('SELECT 1', true, false, '')",
        "SELECT query_to_xml_and_xmlschema('SELECT 1', true, false, '')",
        "SELECT dblink_exec('dbname=test', 'DELETE FROM users')",
        "SELECT pg_notify('ch', 'payload')",
    )
    for sql in blocked:
        is_safe, reason = ReadOnlyGuard.validate(sql)
        assert is_safe is False, sql
        assert "Blocked keyword" in reason


def test_postgres_adapter_reasserts_readonly_transaction_every_query(monkeypatch):
    from pgsafe.adapters.postgres_adapter import PostgresAdapter

    executed = []
    fail_on_sql = {"should_fail": False}

    class FakeCursor:
        def __init__(self):
            self.description = None

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql):
            executed.append(sql)
            if fail_on_sql["should_fail"] and sql == "SELECT boom":
                raise RuntimeError("boom")
            if sql == "SELECT 1":
                self.description = [("num",)]
            else:
                self.description = None

        def fetchall(self):
            return [(1,)]

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def rollback(self):
            executed.append("CONN_ROLLBACK")

    adapter = PostgresAdapter("postgresql://readonly@localhost/test")
    monkeypatch.setattr(adapter, "connect", lambda: FakeConn())

    cols, rows = adapter.execute_read_only("SELECT 1")
    assert cols == ["num"]
    assert rows == [[1]]
    assert executed == [
        "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY",
        "BEGIN TRANSACTION READ ONLY",
        "SELECT 1",
        "ROLLBACK",
    ]

    executed.clear()
    fail_on_sql["should_fail"] = True
    try:
        adapter.execute_read_only("SELECT boom")
        raise AssertionError("Expected RuntimeError")
    except RuntimeError as exc:
        assert str(exc) == "boom"

    assert executed == [
        "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY",
        "BEGIN TRANSACTION READ ONLY",
        "SELECT boom",
        "ROLLBACK",
    ]
