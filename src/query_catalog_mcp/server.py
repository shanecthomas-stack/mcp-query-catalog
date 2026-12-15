"""MCP server that exposes each catalog query as its own read-only tool."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
from typing import Annotated, Any, Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .catalog import Catalog, CatalogError, ParamError, Query, load_catalog
from .db import Database, QueryTimeout

PY_TYPES = {"string": str, "integer": int, "number": float, "boolean": bool, "date": str}


def execute(catalog: Catalog, db: Database, name: str, values: dict[str, Any] | None) -> dict[str, Any]:
    """Validate, run and shape one query. Shared by the MCP tools and the CLI."""
    query = catalog.get(name)
    bound = query.bind(values)
    max_rows = min(query.max_rows or catalog.max_rows, catalog.max_rows)
    result = db.run(query.sql, bound, max_rows, catalog.timeout_seconds)
    result["query"] = name
    if result["truncated"]:
        result["note"] = f"Only the first {max_rows} rows are shown. Narrow the filters to see the rest."
    return result


def _signature(query: Query) -> inspect.Signature:
    params = []
    for p in query.params:
        base: Any = Literal[tuple(p.enum)] if p.enum else PY_TYPES[p.type]  # type: ignore[valid-type]
        desc = p.description or p.name
        if p.type == "date":
            desc += " (YYYY-MM-DD)"
        if p.min is not None or p.max is not None:
            desc += f" (range {p.min if p.min is not None else '-inf'} to {p.max if p.max is not None else 'inf'})"
        optional = not p.required or p.default is not None
        annotation = Annotated[Optional[base] if optional else base, Field(description=desc)]
        default = p.default if p.default is not None else (None if optional else inspect.Parameter.empty)
        params.append(inspect.Parameter(p.name, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=annotation))
    return inspect.Signature(params, return_annotation=dict[str, Any])


def _make_tool(catalog: Catalog, db: Database, query: Query):
    def tool(**kwargs: Any) -> dict[str, Any]:
        try:
            return execute(catalog, db, query.name, kwargs)
        except (ParamError, QueryTimeout) as exc:
            # ToolError text reaches the model so it can fix its call. Any other error (for example a
            # database error) reaches the model only as a generic failure, and details stay in the server log.
            raise ToolError(str(exc)) from None

    tool.__name__ = query.name
    tool.__doc__ = query.description
    tool.__signature__ = _signature(query)  # type: ignore[attr-defined]
    return tool


def build_server(catalog: Catalog, db: Database) -> MCPServer:
    instructions = catalog.instructions or (
        "Read-only tools backed by a fixed catalog of SQL queries. "
        "Pick the tool that matches the question; you cannot run arbitrary SQL. "
        "Call list_queries to see every query and its parameters."
    )
    server = MCPServer(catalog.name, instructions=instructions)
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

    for query in catalog.queries.values():
        server.add_tool(_make_tool(catalog, db, query), name=query.name, description=query.description, annotations=read_only)

    def list_queries() -> list[dict[str, Any]]:
        """List every available query with its description and parameters."""
        return [
            {
                "name": q.name,
                "description": q.description,
                "params": [
                    {k: v for k, v in vars(p).items() if v is not None and k != "max_length"} for p in q.params
                ],
            }
            for q in catalog.queries.values()
        ]

    server.add_tool(list_queries, annotations=read_only)
    return server


def _parse_kv(pairs: list[str]) -> dict[str, str]:
    out = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep:
            raise SystemExit(f"--param expects name=value, got {pair!r}")
        out[key] = value
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        prog="mcp-query-catalog",
        description="Serve a YAML catalog of read-only SQL queries as MCP tools.",
    )
    ap.add_argument("--catalog", default=os.environ.get("QUERY_CATALOG"), help="path to queries.yaml (env QUERY_CATALOG)")
    ap.add_argument("--db", default=os.environ.get("DATABASE_URL"), help="sqlite:///file.db or postgresql://... (env DATABASE_URL)")
    ap.add_argument("--demo", action="store_true", help="use the bundled demo catalog and a generated SQLite database")
    ap.add_argument("--check", action="store_true", help="validate the catalog and exit")
    ap.add_argument("--run", metavar="QUERY", help="run one query and print JSON, without starting the server")
    ap.add_argument("--param", action="append", default=[], metavar="NAME=VALUE", help="parameter for --run (repeatable)")
    ap.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    args = ap.parse_args(argv)

    if args.demo:
        from .demo import demo_paths

        catalog_path, db_url = demo_paths()
        args.catalog, args.db = args.catalog or catalog_path, args.db or db_url

    if not args.catalog:
        ap.error("--catalog (or QUERY_CATALOG) is required, or use --demo")
    try:
        catalog = load_catalog(args.catalog)
    except CatalogError as exc:
        sys.exit(f"Catalog error: {exc}")

    if args.check:
        print(f"OK: {len(catalog.queries)} queries: {', '.join(catalog.queries)}")
        return
    if not args.db:
        ap.error("--db (or DATABASE_URL) is required, or use --demo")
    db = Database(args.db)

    if args.run:
        try:
            print(json.dumps(execute(catalog, db, args.run, _parse_kv(args.param)), indent=2))
        except (ParamError, QueryTimeout) as exc:
            sys.exit(f"Error: {exc}")
        return

    build_server(catalog, db).run(transport=args.transport)


if __name__ == "__main__":
    main()
