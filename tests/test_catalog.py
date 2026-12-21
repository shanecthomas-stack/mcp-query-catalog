import json
import sqlite3
import textwrap

import anyio
import pytest
from mcp import Client

from query_catalog_mcp import CatalogError, Database, ParamError, build_server, execute, load_catalog
from query_catalog_mcp.catalog import to_pyformat
from query_catalog_mcp.demo import build_sqlite, demo_paths


@pytest.fixture(scope="session")
def demo(tmp_path_factory):
    db_path = build_sqlite(tmp_path_factory.mktemp("demo") / "demo.db")
    catalog_path, _ = demo_paths()
    return load_catalog(catalog_path), Database(f"sqlite:///{db_path.as_posix()}"), db_path


def write_catalog(tmp_path, body: str):
    path = tmp_path / "queries.yaml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


# --- catalog validation -------------------------------------------------------


@pytest.mark.parametrize(
    "sql, message",
    [
        ("DELETE FROM advertisers", "only SELECT"),
        ("SELECT 1; DROP TABLE advertisers", "one statement"),
        ("WITH x AS (DELETE FROM advertisers RETURNING *) SELECT * FROM x", "data-modifying"),
        ("SELECT * INTO copy_of_t FROM t", "data-modifying"),
        ("SELECT '--'; DROP TABLE advertisers", "one statement"),
        ("SELECT pg_read_file('/etc/passwd')", "pg_read_file"),
        ('SELECT "pg_read_file"(\'/etc/passwd\')', "pg_read_file"),
        ("SELECT pg_sleep(60)", "pg_sleep"),
    ],
)
def test_rejects_unsafe_sql(tmp_path, sql, message):
    path = write_catalog(tmp_path, f"queries:\n  q:\n    description: d\n    sql: {json.dumps(sql)}\n")
    with pytest.raises(CatalogError, match=message):
        load_catalog(path)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'please update; or delete' AS x",
        "SELECT 'it''s :not_a_param' AS x",
        'SELECT "update" FROM t',
        "SELECT 1 -- drop this later; :not_a_param",
        "SELECT replace(name, 'a', 'b') FROM t;",
    ],
)
def test_text_and_comments_are_not_code(tmp_path, sql):
    path = write_catalog(tmp_path, f"queries:\n  q:\n    description: d\n    sql: {json.dumps(sql)}\n")
    assert load_catalog(path).queries["q"].params == []


def test_pyformat_conversion_skips_strings_and_casts():
    sql = "SELECT ':a 5%', :a::date FROM t WHERE x LIKE '%' || :b -- :c"
    assert to_pyformat(sql) == "SELECT ':a 5%%', %(a)s::date FROM t WHERE x LIKE '%%' || %(b)s -- :c"


def test_rejects_undeclared_and_unused_params(tmp_path):
    path = write_catalog(tmp_path, "queries:\n  q:\n    description: d\n    sql: SELECT :x\n")
    with pytest.raises(CatalogError, match="undeclared"):
        load_catalog(path)
    path = write_catalog(
        tmp_path, "queries:\n  q:\n    description: d\n    params: [{name: y}]\n    sql: SELECT 1\n"
    )
    with pytest.raises(CatalogError, match="not used"):
        load_catalog(path)


def test_postgres_casts_are_not_placeholders(tmp_path):
    path = write_catalog(
        tmp_path,
        "queries:\n  q:\n    description: d\n    params: [{name: d, type: date}]\n    sql: SELECT :d::date\n",
    )
    assert load_catalog(path).queries["q"].params[0].name == "d"


def test_created_at_column_is_not_a_blocked_keyword(tmp_path):
    path = write_catalog(tmp_path, "queries:\n  q:\n    description: d\n    sql: SELECT created_at, updated_at FROM t\n")
    load_catalog(path)


# --- parameters ---------------------------------------------------------------


def test_param_validation(demo):
    catalog, db, _ = demo
    q = catalog.get("ctr_outliers")
    bound = q.bind({"start_date": "2026-11-01", "end_date": "2026-11-30"})
    assert bound["min_ratio"] == 5.0 and bound["min_impressions"] == 100

    with pytest.raises(ParamError, match="required"):
        q.bind({"start_date": "2026-11-01"})
    with pytest.raises(ParamError, match="must be a date"):
        q.bind({"start_date": "Nov 1", "end_date": "2026-11-30"})
    with pytest.raises(ParamError, match=">= 1.5"):
        q.bind({"start_date": "2026-11-01", "end_date": "2026-11-30", "min_ratio": 1})
    with pytest.raises(ParamError, match="limited to 92 days"):
        q.bind({"start_date": "2026-01-01", "end_date": "2026-11-30"})
    with pytest.raises(ParamError, match="unknown parameter"):
        q.bind({"start_date": "2026-11-01", "end_date": "2026-11-30", "sql": "DROP TABLE x"})
    with pytest.raises(ParamError, match="must be one of"):
        catalog.get("campaign_performance").bind(
            {"start_date": "2026-11-01", "end_date": "2026-11-30", "channel": "radio"}
        )


# --- running queries ----------------------------------------------------------


def test_demo_queries_run(demo):
    catalog, db, _ = demo
    r = execute(catalog, db, "find_advertisers", {"search": "home services"})
    assert r["row_count"] == 4

    r = execute(catalog, db, "campaign_performance", {"start_date": "2026-11-01", "end_date": "2026-11-30", "channel": "search"})
    assert r["row_count"] > 0 and all(row["channel"] == "search" for row in r["rows"])

    r = execute(catalog, db, "ctr_outliers", {"start_date": "2026-11-01", "end_date": "2026-11-30"})
    assert {row["campaign_id"] for row in r["rows"]} == {17}


def test_injection_is_just_data(demo):
    catalog, db, _ = demo
    r = execute(catalog, db, "find_advertisers", {"search": "x' OR '1'='1"})
    assert r["row_count"] == 0


def test_row_cap_truncates(demo):
    catalog, db, _ = demo
    catalog.max_rows = 5
    try:
        r = execute(catalog, db, "campaign_performance", {"start_date": "2026-08-01", "end_date": "2026-11-30"})
    finally:
        catalog.max_rows = 200
    assert r["row_count"] == 5 and r["truncated"] and "note" in r


def test_sqlite_connection_is_read_only(demo):
    _, db, _ = demo
    with pytest.raises(sqlite3.OperationalError, match="readonly|read-only"):
        db.run("DELETE FROM advertisers", {}, 10, 5)


# --- MCP protocol ---------------------------------------------------------------


def test_mcp_tools_end_to_end(demo):
    catalog, db, _ = demo
    server = build_server(catalog, db)

    async def scenario():
        async with Client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(catalog.queries) | {"list_queries"} == set(tools)
            schema = tools["campaign_performance"].input_schema
            assert set(schema["required"]) == {"start_date", "end_date"}
            assert tools["daily_trend"].annotations.read_only_hint is True

            ok = await client.call_tool("channel_summary", {"start_date": "2026-11-01", "end_date": "2026-11-30"})
            assert not ok.is_error and ok.structured_content["row_count"] == 4

            bad = await client.call_tool("daily_trend", {"campaign_id": 1, "start_date": "2026-01-01", "end_date": "2026-11-30"})
            assert bad.is_error and "92 days" in bad.content[0].text

    anyio.run(scenario)
