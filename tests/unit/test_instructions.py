"""Default MCP instructions name the owner principal, falling back to "the owner"."""

from __future__ import annotations

from pathlib import Path

import pytest

from zos.instructions import (
    DEFAULT_MCP_INSTRUCTIONS,
    DEFAULT_MCP_INSTRUCTIONS_TEMPLATE,
    default_mcp_instructions,
    load_mcp_instructions,
)


def test_default_instructions_use_owner_display_name() -> None:
    text = default_mcp_instructions("Ada Lovelace")
    assert text.startswith("ZOS is Ada Lovelace's personal context and tool routing layer.")
    assert "depend on Ada Lovelace's preferences" in text
    assert text.count("Ada Lovelace's") == 2
    assert "{owner}" not in text
    # Only the owner name varies; everything else is the fixed template text.
    assert text == DEFAULT_MCP_INSTRUCTIONS_TEMPLATE.replace("{owner}", "Ada Lovelace")
    assert load_mcp_instructions(owner_display_name="  Ada Lovelace ") == text


@pytest.mark.parametrize("name", [None, "", "   "])
def test_default_instructions_fall_back_to_the_owner(name: str | None) -> None:
    text = default_mcp_instructions(name)
    assert text.startswith("ZOS is the owner's personal context and tool routing layer.")
    assert "depend on the owner's preferences" in text
    assert text == DEFAULT_MCP_INSTRUCTIONS
    assert load_mcp_instructions("", owner_display_name=name) == text


def test_instructions_file_override_ignores_owner_name(tmp_path: Path) -> None:
    custom = tmp_path / "custom.txt"
    custom.write_text("Custom text.\n", encoding="utf-8")
    assert load_mcp_instructions(str(custom), owner_display_name="Ada Lovelace") == "Custom text."
