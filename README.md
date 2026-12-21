# mcp-query-catalog

Give Claude, Copilot or any MCP client **safe, read-only access to your database** without letting it write SQL.

You list the questions your data can answer in a YAML file: named SQL queries with typed parameters. Each query becomes an MCP tool. The assistant picks a tool and fills in the parameters, and the server validates them, runs the query on a read-only connection, and returns at most a fixed number of rows.

```yaml
queries:
  campaign_performance:
    description: Performance totals per campaign for a date range, best spenders first.
    params:
      - {name: start_date, type: date}
      - {name: end_date, type: date}
      - {name: channel, required: false, enum: [display, search, social, video]}
    date_range: [start_date, end_date, 366]
    sql: |
      SELECT c.name, SUM(s.clicks) AS clicks, SUM(s.spend) AS spend
      FROM daily_stats s JOIN campaigns c USING (campaign_id)
      WHERE s.day BETWEEN :start_date AND :end_date
        AND (CAST(:channel AS TEXT) IS NULL OR c.channel = :channel)
      GROUP BY c.name ORDER BY spend DESC
```

> "Which campaigns spent the most on search in November, and did any of them have suspicious click spikes?"
> The assistant calls `campaign_performance` and then `ctr_outliers`, and answers from real data.

## Why not just give the model a SQL tool?

Free-form "run any SQL" tools are easy to build and hard to trust:

- one bad query can scan a 50 GB table or lock production;
- the model can read tables it should never see;
- results vary because the model writes different SQL each time;
- prompt injection through your own data can turn into database commands.

A catalog fixes these by design. **The model chooses *which* approved query runs and *with what values*. It never writes SQL.**

## Quick start (2 minutes, no database needed)

```bash
pip install "git+https://github.com/shanecthomas-stack/mcp-query-catalog"

# A demo database of synthetic ad campaigns is generated on first use.
mcp-query-catalog --demo --check
mcp-query-catalog --demo --run channel_summary --param start_date=2026-11-01 --param end_date=2026-11-30
```

### Connect it to an assistant

**Claude Code**

```bash
claude mcp add campaigns -- mcp-query-catalog --demo
```

**Claude Desktop** (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "campaigns": {
      "command": "mcp-query-catalog",
      "args": ["--demo"]
    }
  }
}
```

**VS Code / GitHub Copilot** (`.vscode/mcp.json`)

```json
{
  "servers": {
    "campaigns": {
      "type": "stdio",
      "command": "mcp-query-catalog",
      "args": ["--demo"]
    }
  }
}
```

If the client can't find the command, use the full path to `mcp-query-catalog` in your Python environment.

## Use it with your own database

1. Write a `queries.yaml` (start from [the demo catalog](src/query_catalog_mcp/demo_queries.yaml)).
2. Validate it: `mcp-query-catalog --catalog queries.yaml --check`
3. Try a query: `mcp-query-catalog --catalog queries.yaml --db "$DATABASE_URL" --run my_query --param x=1`
4. Point your MCP client at it:

```json
{
  "mcpServers": {
    "sales-db": {
      "command": "mcp-query-catalog",
      "args": ["--catalog", "/path/to/queries.yaml"],
      "env": { "DATABASE_URL": "postgresql://readonly_user:...@host:5432/sales" }
    }
  }
}
```

Supported databases: **SQLite** (`sqlite:///path/to/file.db`) and **PostgreSQL**, which needs an extra driver:

```bash
pip install "mcp-query-catalog[postgres] @ git+https://github.com/shanecthomas-stack/mcp-query-catalog"
```

### Catalog reference

```yaml
settings:
  server_name: sales-db        # name shown to the client
  max_rows: 500                # hard cap for every query (default 500)
  timeout_seconds: 15          # per-query timeout (default 15)
  instructions: >              # optional: tell the model what the data is
    Orders and customers for ...

queries:
  query_name:                  # becomes the tool name (lowercase, digits, _)
    description: ...           # the model reads this to choose the tool: be specific
    max_rows: 50               # optional, lower than the global cap
    date_range: [start_param, end_param, 92]   # optional: cap the span between two date params
    params:
      - name: region
        type: string           # string | integer | number | boolean | date
        description: ...
        required: true         # default true
        default: ...           # makes it optional
        enum: [east, west]     # allowed values
        min: 1                 # numbers only
        max: 100
        max_length: 200        # strings only (default 200)
    sql: |
      SELECT ... WHERE region = :region
```

Tips:

- Use `:name` placeholders. Postgres casts like `::date` are fine.
- For optional filters, write `(CAST(:p AS TEXT) IS NULL OR col = :p)`. The cast lets Postgres type a NULL parameter.
- Write descriptions for the model, not for people: say what the query answers and when to use it.

## Safety model

| Layer | What it does |
|---|---|
| Catalog validation | Only single `SELECT`/`WITH` statements. Data-modifying keywords, `SELECT ... INTO` and functions that reach server files or other sessions (such as `pg_read_file`) are rejected. Every placeholder must be declared and every declared param used. |
| Parameters | Typed, range-checked and enum-checked. Unknown parameters are rejected. Values are always bound by the driver, never formatted into SQL. |
| Connection | SQLite opens the file read-only with `query_only`. Postgres runs every query in a read-only transaction that is rolled back. |
| Limits | Row cap (with a `truncated` flag the model can see; rows past the cap are never fetched), per-query timeout, optional date-range caps. |
| Errors | Parameter mistakes go back to the model so it can correct itself. Database errors return a generic message, and the details stay in the server log. |
| MCP hints | Every tool is marked `readOnlyHint`, so clients can run them without write-level confirmations. |

**Still use a read-only database user.** The server is defense in depth, not a replacement for database permissions. For Postgres:

```sql
CREATE ROLE mcp_reader LOGIN PASSWORD '...';
GRANT CONNECT ON DATABASE sales TO mcp_reader;
GRANT USAGE ON SCHEMA public TO mcp_reader;
GRANT SELECT ON orders, customers TO mcp_reader;   -- only what the catalog needs
ALTER ROLE mcp_reader SET default_transaction_read_only = on;
```

## Demo data

`--demo` uses a generated SQLite database of 15 fictional small businesses, their display, search, social and video campaigns, and 120 days of daily stats. One campaign contains a planted burst of fraudulent clicks for `ctr_outliers` to find. To load the same data into Postgres:

```bash
docker compose up -d
python -m query_catalog_mcp.demo --postgres postgresql://postgres:demo@localhost:55432/demo
mcp-query-catalog --demo --db postgresql://postgres:demo@localhost:55432/demo --run channel_summary \
  --param start_date=2026-11-01 --param end_date=2026-11-30
```

## Development

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[postgres,dev]"
pytest                                            # SQLite tests
TEST_DATABASE_URL=postgresql://postgres:demo@localhost:55432/demo pytest   # plus Postgres parity tests
```

## Roadmap

- MySQL and SQL Server drivers
- REST API endpoints as catalog entries (same params, HTTP instead of SQL)
- Per-query access groups, and a query audit log
- Streamable HTTP deployment guide (Docker, auth)

## License

MIT
