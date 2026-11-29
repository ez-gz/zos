"""MCP server `instructions` returned in InitializeResult (spec-native, client-agnostic)."""

from __future__ import annotations

from pathlib import Path

DEFAULT_MCP_INSTRUCTIONS_TEMPLATE = (
    "ZOS is {owner}'s personal context and tool routing layer.\n\n"
    "- Context first: before starting work that may depend on {owner}'s preferences, "
    "background, or ongoing projects, search memory with `memory_search` or browse keys "
    "with `memory_list`.\n"
    "- Saving memories: persist durable facts with `memory_put` using descriptive "
    "kebab-case keys and relevant tags (e.g. `type:preference`, `project:<name>`). "
    "Never store secrets, tokens, or passwords.\n"
    "- Providers: tool prefixes map to installed modules, connectors, and connected devices "
    "(e.g. `memory_*`, `inbox_*`); call `zos_status` to check which providers are currently online.\n"
    "- Approvals: `external`-tier tools (sending email, changing external state, "
    "or running local device actions) require explicit owner approval before executing."
)

FALLBACK_OWNER_NAME = "the owner"


def default_mcp_instructions(owner_display_name: str | None = None) -> str:
    """Default instructions naming the owner principal, or "the owner" when no name is set."""
    owner = (owner_display_name or "").strip() or FALLBACK_OWNER_NAME
    return DEFAULT_MCP_INSTRUCTIONS_TEMPLATE.replace("{owner}", owner)


DEFAULT_MCP_INSTRUCTIONS = default_mcp_instructions(None)


def load_mcp_instructions(instructions_file: str = "", owner_display_name: str | None = None) -> str:
    """Return default MCP server instructions, or load an override from `ZOS_INSTRUCTIONS_FILE`."""
    path_str = instructions_file.strip()
    if not path_str:
        return default_mcp_instructions(owner_display_name)
    path = Path(path_str).expanduser()
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"ZOS_INSTRUCTIONS_FILE is empty: {path}")
    return text
