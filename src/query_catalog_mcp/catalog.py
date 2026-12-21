"""Load and validate a query catalog (a YAML file of named, parameterized SELECT queries)."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# :name placeholders, but not ::casts and not inside words like 'a:b'
PLACEHOLDER_RE = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")
PARAM_TYPES = ("string", "integer", "number", "boolean", "date")


class CatalogError(ValueError):
    """The catalog file is invalid."""


class ParamError(ValueError):
    """A caller supplied a bad parameter value."""


# The parts of a statement that are not code. Matched left to right, so a '--' inside a string is not a comment.
_NON_CODE_RE = re.compile(
    r"""
      (?P<string> \b[eE]'(?:[^'\\]|\\.|'')*' | '(?:[^']|'')*' | \$(?P<tag>\w*)\$.*?\$(?P=tag)\$ )
    | (?P<ident> "(?:[^"]|"")*" )
    | (?P<comment> --[^\n]* | /\*.*?\*/ )
    """,
    re.S | re.X,
)


def _code_only(sql: str) -> str:
    """The SQL with comments removed and string contents blanked."""

    def blank(m: re.Match[str]) -> str:
        if m["comment"]:
            return " "
        return "''" if m["string"] else m[0]

    return _NON_CODE_RE.sub(blank, sql)


def _without_identifiers(code: str) -> str:
    return re.sub(r'"(?:[^"]|"")*"', '""', code)


def placeholders(sql: str) -> set[str]:
    return set(PLACEHOLDER_RE.findall(_without_identifiers(_code_only(sql))))


def to_pyformat(sql: str) -> str:
    """Convert :name placeholders to psycopg's %(name)s, leaving strings, identifiers and comments alone."""
    sql = sql.replace("%", "%%")
    out, pos = [], 0
    for m in _NON_CODE_RE.finditer(sql):
        out += [PLACEHOLDER_RE.sub(r"%(\1)s", sql[pos : m.start()]), m[0]]
        pos = m.end()
    return "".join(out) + PLACEHOLDER_RE.sub(r"%(\1)s", sql[pos:])


@dataclass
class Param:
    name: str
    type: str = "string"
    description: str = ""
    required: bool = True
    default: Any = None
    enum: list[Any] | None = None
    min: float | None = None
    max: float | None = None
    max_length: int = 200

    def coerce(self, value: Any) -> Any:
        """Validate and convert a caller-supplied value. Returns None for an omitted optional param."""
        if value is None or value == "":
            if self.default is not None:
                value = self.default
            elif self.required:
                raise ParamError(f"'{self.name}' is required")
            else:
                return None
        try:
            if self.type == "string":
                out: Any = str(value)
                if len(out) > self.max_length:
                    raise ParamError(f"'{self.name}' is longer than {self.max_length} characters")
            elif self.type == "integer":
                if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
                    raise ValueError
                out = int(value)
            elif self.type == "number":
                if isinstance(value, bool):
                    raise ValueError
                out = float(value)
            elif self.type == "boolean":
                if isinstance(value, bool):
                    out = value
                elif str(value).lower() in ("true", "1", "yes"):
                    out = True
                elif str(value).lower() in ("false", "0", "no"):
                    out = False
                else:
                    raise ValueError
            else:  # date
                out = value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value))
        except (TypeError, ValueError) as exc:
            if isinstance(exc, ParamError):
                raise
            raise ParamError(f"'{self.name}' must be a {self.type}, got {value!r}") from None

        if self.enum is not None and out not in self.enum:
            raise ParamError(f"'{self.name}' must be one of {self.enum}")
        if self.type in ("integer", "number"):
            if self.min is not None and out < self.min:
                raise ParamError(f"'{self.name}' must be >= {self.min}")
            if self.max is not None and out > self.max:
                raise ParamError(f"'{self.name}' must be <= {self.max}")
        # Dates go to the driver as ISO strings so the same SQL works on SQLite and Postgres.
        return out.isoformat() if self.type == "date" else out


@dataclass
class Query:
    name: str
    description: str
    sql: str
    params: list[Param] = field(default_factory=list)
    max_rows: int | None = None
    # Optional guard: [start_param, end_param, max_days]
    date_range: tuple[str, str, int] | None = None

    def bind(self, values: dict[str, Any] | None) -> dict[str, Any]:
        """Validate caller values against the declared params. Unknown names are rejected."""
        values = dict(values or {})
        unknown = set(values) - {p.name for p in self.params}
        if unknown:
            raise ParamError(f"unknown parameter(s) for '{self.name}': {sorted(unknown)}")
        bound = {p.name: p.coerce(values.get(p.name)) for p in self.params}
        if self.date_range:
            start, end, max_days = self.date_range
            if bound[start] and bound[end]:
                s, e = dt.date.fromisoformat(bound[start]), dt.date.fromisoformat(bound[end])
                if e < s:
                    raise ParamError(f"'{end}' is before '{start}'")
                if (e - s).days > max_days:
                    raise ParamError(f"date range is limited to {max_days} days for '{self.name}'")
        return bound


@dataclass
class Catalog:
    queries: dict[str, Query]
    max_rows: int = 500
    timeout_seconds: float = 15
    name: str = "query-catalog"
    instructions: str = ""

    def get(self, name: str) -> Query:
        try:
            return self.queries[name]
        except KeyError:
            raise ParamError(f"no query named '{name}'. Available: {sorted(self.queries)}") from None


# Functions that reach outside the query (server files, other sessions, other databases) or hold a connection
# open. A read-only transaction does not stop these. This catches mistakes; database permissions are the real limit.
_BLOCKED_FUNCTIONS_RE = re.compile(
    r"""(?ix)\b(
        pg_read_\w+ | pg_ls_\w+ | pg_stat_file | pg_sleep\w* | pg_terminate_backend | pg_cancel_backend
      | lo_import | lo_export | dblink\w* | set_config | load_extension
    )"?\s*\("""
)


def _check_sql(name: str, sql: str) -> None:
    code = _code_only(sql)
    blocked = _BLOCKED_FUNCTIONS_RE.search(code)
    if blocked:
        raise CatalogError(f"query '{name}': function '{blocked[1]}' is not allowed")
    body = _without_identifiers(code).strip().rstrip(";").strip()
    if not re.match(r"(?is)^(select|with)\b", body):
        raise CatalogError(f"query '{name}': only SELECT (or WITH ... SELECT) queries are allowed")
    if ";" in body:
        raise CatalogError(f"query '{name}': only one statement is allowed")
    # A WITH clause can still hide a data-modifying statement in Postgres, and SELECT ... INTO creates a table.
    if re.search(r"(?is)\b(insert|into|update|delete|merge|truncate|drop|alter|create|grant|copy)\b", body):
        raise CatalogError(f"query '{name}': contains a data-modifying keyword")


def _parse_param(qname: str, raw: dict[str, Any]) -> Param:
    if not isinstance(raw, dict) or "name" not in raw:
        raise CatalogError(f"query '{qname}': each param needs a 'name'")
    allowed = set(Param.__dataclass_fields__)
    extra = set(raw) - allowed
    if extra:
        raise CatalogError(f"query '{qname}', param '{raw['name']}': unknown keys {sorted(extra)}")
    p = Param(**raw)
    if not NAME_RE.match(p.name):
        raise CatalogError(f"query '{qname}': bad param name '{p.name}'")
    if p.type not in PARAM_TYPES:
        raise CatalogError(f"query '{qname}', param '{p.name}': type must be one of {PARAM_TYPES}")
    return p


def load_catalog(path: str | Path) -> Catalog:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not isinstance(data.get("queries"), dict) or not data["queries"]:
        raise CatalogError("catalog needs a 'queries:' mapping with at least one query")

    settings = data.get("settings") or {}
    queries: dict[str, Query] = {}
    for qname, raw in data["queries"].items():
        if not NAME_RE.match(str(qname)):
            raise CatalogError(f"bad query name '{qname}': use lowercase letters, digits and _")
        if not isinstance(raw, dict) or not raw.get("sql") or not raw.get("description"):
            raise CatalogError(f"query '{qname}' needs 'description' and 'sql'")
        sql = str(raw["sql"])
        _check_sql(qname, sql)
        params = [_parse_param(qname, p) for p in raw.get("params") or []]

        declared, used = {p.name for p in params}, placeholders(sql)
        if used - declared:
            raise CatalogError(f"query '{qname}': SQL uses undeclared params {sorted(used - declared)}")
        if declared - used:
            raise CatalogError(f"query '{qname}': params declared but not used {sorted(declared - used)}")

        date_range = raw.get("date_range")
        if date_range is not None:
            if (
                not isinstance(date_range, list)
                or len(date_range) != 3
                or date_range[0] not in declared
                or date_range[1] not in declared
                or not isinstance(date_range[2], int)
            ):
                raise CatalogError(f"query '{qname}': date_range must be [start_param, end_param, max_days]")
            date_range = tuple(date_range)

        queries[qname] = Query(
            name=qname,
            description=str(raw["description"]).strip(),
            sql=sql,
            params=params,
            max_rows=raw.get("max_rows"),
            date_range=date_range,
        )

    return Catalog(
        queries=queries,
        max_rows=int(settings.get("max_rows", 500)),
        timeout_seconds=float(settings.get("timeout_seconds", 15)),
        name=str(settings.get("server_name", "query-catalog")),
        instructions=str(settings.get("instructions", "")).strip(),
    )
