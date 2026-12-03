"""Narrow local stdio MCP pilot exposing bounded profile and evidence reads."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from src.core.mcp.stdio_server import McpDisclosurePolicy, WizardStdioMcpServer

__all__ = ["McpDisclosurePolicy", "WizardStdioMcpServer"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from src.core.mcp import stdio_server

        return getattr(stdio_server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
