"""Synthetic demo data: small-business ad campaigns with daily stats.

Everything here is generated from a fixed random seed, so the demo gives the same answers on every machine.
"""

from __future__ import annotations

import argparse
import datetime as dt
import random
import sqlite3
from importlib import resources
from pathlib import Path

END_DAY = dt.date(2026, 11, 30)
DAYS = 120

ADVERTISERS = [
    ("Harbor Dental", "Dental", "US-West"),
    ("Summit Roofing", "Home Services", "US-Mountain"),
    ("Bluebird Bakery", "Restaurants", "US-East"),
    ("Northside Auto Repair", "Automotive", "US-Midwest"),
    ("Cedar Lane Law", "Legal", "US-East"),
    ("Brightpath Tutoring", "Education", "US-West"),
    ("Riverbend Plumbing", "Home Services", "US-South"),
    ("Lumen Yoga Studio", "Fitness", "US-West"),
    ("Oakridge Veterinary", "Pet Care", "US-Midwest"),
    ("Coastal Realty Group", "Real Estate", "US-South"),
    ("Maple & Main Florist", "Retail", "US-East"),
    ("Ironworks CrossFit", "Fitness", "US-Mountain"),
    ("Greenleaf Landscaping", "Home Services", "US-West"),
    ("Pioneer HVAC", "Home Services", "US-South"),
    ("Tidewater Seafood Grill", "Restaurants", "US-East"),
]

# channel: (base CTR, CPM range, conversion rate from clicks)
CHANNELS = {
    "display": (0.0015, (2.0, 6.0), 0.03),
    "search": (0.035, (15.0, 40.0), 0.06),
    "social": (0.009, (5.0, 12.0), 0.025),
    "video": (0.004, (12.0, 25.0), 0.015),
}

SCHEMA = [
    """CREATE TABLE advertisers (
        advertiser_id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        industry TEXT NOT NULL,
        region TEXT NOT NULL
    )""",
    """CREATE TABLE campaigns (
        campaign_id INTEGER PRIMARY KEY,
        advertiser_id INTEGER NOT NULL REFERENCES advertisers(advertiser_id),
        name TEXT NOT NULL,
        channel TEXT NOT NULL,
        status TEXT NOT NULL,
        daily_budget NUMERIC(10,2) NOT NULL,
        start_date DATE NOT NULL
    )""",
    """CREATE TABLE daily_stats (
        campaign_id INTEGER NOT NULL REFERENCES campaigns(campaign_id),
        day DATE NOT NULL,
        impressions INTEGER NOT NULL,
        clicks INTEGER NOT NULL,
        conversions INTEGER NOT NULL,
        spend NUMERIC(10,2) NOT NULL,
        PRIMARY KEY (campaign_id, day)
    )""",
    "CREATE INDEX daily_stats_day ON daily_stats(day)",
]


def generate():
    rng = random.Random(2026)
    advertisers = [(i + 1, *a) for i, a in enumerate(ADVERTISERS)]
    campaigns, stats = [], []
    cid = 0
    for adv_id, adv_name, _industry, _region in advertisers:
        for channel in rng.sample(list(CHANNELS), rng.randint(2, 4)):
            cid += 1
            base_ctr, (cpm_lo, cpm_hi), cvr = CHANNELS[channel]
            budget = round(rng.choice([10, 15, 20, 25, 35, 50, 75, 100]) * 1.0, 2)
            start = END_DAY - dt.timedelta(days=rng.randint(30, DAYS - 1))
            status = "paused" if rng.random() < 0.15 else "active"
            campaigns.append((cid, adv_id, f"{adv_name} - {channel.title()}", channel, status, budget, start.isoformat()))
            ctr_mult = rng.uniform(0.6, 1.6)
            # One campaign gets a burst of suspicious clicks, to give the outlier query something to find.
            suspicious = cid == 17
            last = END_DAY if status == "active" else END_DAY - dt.timedelta(days=rng.randint(5, 25))
            day = start
            while day <= last:
                weekend = day.weekday() >= 5
                cpm = rng.uniform(cpm_lo, cpm_hi)
                spend = budget * rng.uniform(0.7, 1.0) * (0.8 if weekend else 1.0)
                impressions = max(1, int(spend / cpm * 1000))
                ctr = base_ctr * ctr_mult * rng.uniform(0.7, 1.3)
                if suspicious and (END_DAY - day).days < 10:
                    ctr *= 25
                clicks = int(impressions * ctr + rng.random())
                conversions = sum(1 for _ in range(clicks) if rng.random() < cvr) if not suspicious else 0
                stats.append((cid, day.isoformat(), impressions, clicks, conversions, round(spend, 2)))
                day += dt.timedelta(days=1)
    return advertisers, campaigns, stats


def seed(conn, placeholder: str = "?") -> None:
    """Create and fill the demo tables on any DB-API connection (SQLite uses ?, psycopg uses %s)."""
    advertisers, campaigns, stats = generate()
    cur = conn.cursor()
    for ddl in SCHEMA:
        cur.execute(ddl)

    def insert(table: str, rows: list[tuple]) -> None:
        marks = ", ".join([placeholder] * len(rows[0]))
        cur.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)

    insert("advertisers", advertisers)
    insert("campaigns", campaigns)
    insert("daily_stats", stats)
    conn.commit()


def build_sqlite(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    try:
        seed(conn)
    finally:
        conn.close()
    tmp.replace(path)
    return path


def demo_paths() -> tuple[str, str]:
    """Return (catalog path, database URL) for the demo, building the SQLite file on first use."""
    db_path = Path.home() / ".cache" / "mcp-query-catalog" / "demo.db"
    if not db_path.exists():
        build_sqlite(db_path)
    catalog = resources.files("query_catalog_mcp") / "demo_queries.yaml"
    return str(catalog), f"sqlite:///{db_path.as_posix()}"


def main() -> None:
    ap = argparse.ArgumentParser(description="Build the demo database.")
    ap.add_argument("--sqlite", metavar="PATH", help="write a SQLite file")
    ap.add_argument("--postgres", metavar="URL", help="load into an empty Postgres database")
    args = ap.parse_args()
    if args.sqlite:
        print(f"Wrote {build_sqlite(Path(args.sqlite))}")
    if args.postgres:
        import psycopg

        with psycopg.connect(args.postgres) as conn:
            seed(conn, "%s")
        print("Loaded demo data into Postgres")
    if not (args.sqlite or args.postgres):
        ap.print_help()


if __name__ == "__main__":
    main()
