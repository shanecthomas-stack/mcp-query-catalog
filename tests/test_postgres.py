"""Runs every demo query on Postgres and checks it matches SQLite.

Skipped unless TEST_DATABASE_URL points at a Postgres database the test may write demo tables into, e.g.
    docker compose up -d
    TEST_DATABASE_URL=postgresql://postgres:demo@localhost:55432/demo pytest
"""

import os

import pytest

from query_catalog_mcp import Database, execute, load_catalog
from query_catalog_mcp.db import QueryTimeout
from query_catalog_mcp.demo import build_sqlite, demo_paths, seed

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")

CALLS = [
    ("find_advertisers", {"search": "home"}),
    ("campaign_performance", {"start_date": "2026-11-01", "end_date": "2026-11-30"}),
    ("campaign_performance", {"start_date": "2026-11-01", "end_date": "2026-11-30", "channel": "search"}),
    ("campaign_performance", {"start_date": "2026-11-01", "end_date": "2026-11-30", "advertiser_id": 3}),
    ("daily_trend", {"campaign_id": 3, "start_date": "2026-11-01", "end_date": "2026-11-30"}),
    ("channel_summary", {"start_date": "2026-11-01", "end_date": "2026-11-30"}),
    ("ctr_outliers", {"start_date": "2026-11-01", "end_date": "2026-11-30"}),
]


@pytest.fixture(scope="module")
def dbs(tmp_path_factory):
    import psycopg

    with psycopg.connect(URL) as conn:
        conn.execute("DROP TABLE IF EXISTS daily_stats, campaigns, advertisers")
        seed(conn, "%s")
        conn.execute("CREATE SEQUENCE IF NOT EXISTS read_only_check")
    sqlite_path = build_sqlite(tmp_path_factory.mktemp("pg") / "demo.db")
    return Database(URL), Database(f"sqlite:///{sqlite_path.as_posix()}")


@pytest.mark.parametrize("name, params", CALLS)
def test_postgres_matches_sqlite(dbs, name, params):
    pg, lite = dbs
    catalog = load_catalog(demo_paths()[0])
    a, b = execute(catalog, pg, name, params), execute(catalog, lite, name, params)
    assert a["columns"] == b["columns"]
    assert a["row_count"] == b["row_count"] > 0
    for row_a, row_b in zip(a["rows"][:5], b["rows"][:5]):
        for col in a["columns"]:
            va, vb = row_a[col], row_b[col]
            if isinstance(va, float) or isinstance(vb, float):
                assert va == pytest.approx(vb, abs=0.01), col
            else:
                assert va == vb, col


def test_postgres_connection_is_read_only(dbs):
    import psycopg

    pg, _ = dbs
    # A plain write isn't valid in a server-side cursor; a function that writes is stopped by the read-only transaction.
    with pytest.raises(psycopg.errors.SyntaxError):
        pg.run("DELETE FROM advertisers", {}, 10, 5)
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        pg.run("SELECT nextval('read_only_check')", {}, 10, 5)


def test_postgres_row_cap_does_not_run_the_whole_query(dbs):
    # Producing every row would take far longer than the timeout; the server-side cursor stops after the cap.
    pg, _ = dbs
    sql = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT i FROM n"
    r = pg.run(sql, {}, 10, 5)
    assert r["row_count"] == 10 and r["truncated"]


def test_postgres_timeout(dbs):
    pg, _ = dbs
    with pytest.raises(QueryTimeout):
        pg.run("SELECT pg_sleep(5)", {}, 10, 0.3)


def test_postgres_percent_and_colon_in_strings(dbs):
    pg, _ = dbs
    r = pg.run("SELECT '5% :x' AS s, CAST(:x AS TEXT) AS x", {"x": "ok"}, 10, 5)
    assert r["rows"] == [{"s": "5% :x", "x": "ok"}]
