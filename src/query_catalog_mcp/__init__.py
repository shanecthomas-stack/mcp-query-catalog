"""Serve a YAML catalog of read-only SQL queries as MCP tools."""

from .catalog import Catalog, CatalogError, ParamError, load_catalog
from .db import Database
from .server import build_server, execute

__all__ = ["Catalog", "CatalogError", "ParamError", "Database", "build_server", "execute", "load_catalog"]
__version__ = "0.1.0"
