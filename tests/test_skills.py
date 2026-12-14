"""Validation tests for client-side ZOS Agent Skills (`skills/`)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote

import click
import pytest
import typer.main
import yaml

from zos.cli import app as zos_cli_app

ZOS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ZOS_ROOT
SKILLS_DIR = ZOS_ROOT / "skills"
APPS_SRC = ZOS_ROOT / "modules" / "apps" / "src"

EXPECTED_SKILLS = {
    "zos-host-setup",
    "zos-connect-client",
    "zos-add-device",
    "zos-approvals-and-policy",
    "zos-build-app",
    "zos-develop",
}

FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
FENCED_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")

# Top-level docs that live directly under zos/
ZOS_TOP_LEVEL_DOCS = {
    "AGENTS.md",
    "BUILD.md",
    "DECISIONS.md",
    "DEVICES.md",
    "HOSTING.md",
    "INVARIANTS.md",
    "MODULES.md",
    "PLAN.md",
    "README.md",
    "RESUME.md",
    "SCHEMA.md",
    "TESTING.md",
    "V2.md",
}

# Repo-relative path prefixes that must exist on disk when mentioned in backticks.
REPO_PATH_PREFIXES = (
    ".github/",
    "deploy/",
    "catalog/",
    "modules/",
    "migrations/",
    "src/",
    "tests/",
    "device/",
    "devices/",
    "zos_module_sdk/",
    "references/",
)

SECRET_OR_PERSONAL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("zos device token", re.compile(r"\bzos_a_[A-Za-z0-9_-]{8,}\b")),
    ("zos bearer token", re.compile(r"\bzos_t_[A-Za-z0-9_-]{8,}\b")),
    ("zos recovery kit", re.compile(r"\bzosrk1-[A-Za-z0-9_-]{20,}\b")),
    ("github pat", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("api key", re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16})\b")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("argon2 hash", re.compile(r"\$argon2id\$")),
    ("personal email", re.compile(r"\b[A-Za-z0-9._%+-]+@(?:gmail|icloud|me|yahoo|hotmail)\.com\b", re.I)),
    ("mac home path", re.compile(r"/Users/(?!<)[A-Za-z0-9._-]+")),
    ("phone number", re.compile(r"\+1\d{10}\b")),
    ("non-example exe.xyz host", re.compile(r"(?<![a-z0-9-])(?!my-zos\.exe\.xyz\b)[a-z0-9][a-z0-9-]+\.exe\.xyz\b")),
]


def _skill_dirs() -> list[Path]:
    return sorted(p for p in SKILLS_DIR.iterdir() if p.is_dir() and not p.name.startswith("."))


def _all_markdown_files() -> list[Path]:
    return sorted(SKILLS_DIR.rglob("*.md"))


def _introspect_cli_tree() -> dict[str, set[str] | None]:
    """Build {top_cmd: None | {subcmd, ...}} by introspecting the Typer/Click CLI."""
    root = typer.main.get_command(zos_cli_app)
    assert hasattr(root, "list_commands") and hasattr(root, "get_command")
    ctx = click.Context(root)
    tree: dict[str, set[str] | None] = {}
    for name in root.list_commands(ctx):
        cmd = root.get_command(ctx, name)
        if cmd is not None and hasattr(cmd, "list_commands"):
            sub_ctx = click.Context(cmd, parent=ctx)
            tree[name] = set(cmd.list_commands(sub_ctx))
        else:
            tree[name] = None
    return tree


def _resolve_repo_path(raw: str, md_file: Path) -> Path | None:
    """Resolve a repo-relative path string against the skill dir, zos/, or repo root."""
    cleaned = raw.rstrip("/")
    candidates = [
        md_file.parent / cleaned,
        ZOS_ROOT / cleaned,
        REPO_ROOT / cleaned,
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def test_skill_frontmatter_and_length() -> None:
    dirs = _skill_dirs()
    assert {d.name for d in dirs} == EXPECTED_SKILLS

    readme = (SKILLS_DIR / "README.md").read_text(encoding="utf-8")
    for skill_dir in dirs:
        assert skill_dir.name in readme, f"{skill_dir.name} missing from zos/skills/README.md"
        skill_md = skill_dir / "SKILL.md"
        assert skill_md.is_file(), f"Missing {skill_md}"

        text = skill_md.read_text(encoding="utf-8")
        lines = text.splitlines()
        assert len(lines) <= 150, f"{skill_md} is {len(lines)} lines (limit 150)"

        match = FRONTMATTER_RE.match(text)
        assert match is not None, f"{skill_md} missing YAML frontmatter"
        data = yaml.safe_load(match.group(1))
        assert isinstance(data, dict), f"{skill_md} frontmatter must be a mapping"

        name = data.get("name")
        desc = data.get("description")
        assert isinstance(name, str) and KEBAB_RE.match(name), f"Invalid name in {skill_md}: {name!r}"
        assert name == skill_dir.name, f"{skill_md} name {name!r} != folder {skill_dir.name!r}"
        assert isinstance(desc, str) and desc.strip(), f"Missing description in {skill_md}"
        assert len(desc.strip()) <= 300, (
            f"{skill_md} description is {len(desc.strip())} chars (limit 300)"
        )


def test_relative_links_resolve() -> None:
    checked = 0
    for md_file in _all_markdown_files():
        text = FENCED_BLOCK_RE.sub("", md_file.read_text(encoding="utf-8"))
        for target in MD_LINK_RE.findall(text):
            target = target.strip()
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            path_part = unquote(target.split("#", 1)[0])
            if not path_part:
                continue
            resolved = (md_file.parent / path_part).resolve()
            assert resolved.exists(), f"Broken relative link in {md_file}: {target} -> {resolved}"
            checked += 1
    assert checked >= 15, f"Expected to verify at least 15 relative links, checked {checked}"


def test_backticked_repo_paths_exist() -> None:
    checked = 0
    for md_file in _all_markdown_files():
        prose = FENCED_BLOCK_RE.sub("", md_file.read_text(encoding="utf-8"))
        for raw in INLINE_CODE_RE.findall(prose):
            token = raw.strip()
            if not token or " " in token:
                continue
            if any(ch in token for ch in ("<", ">", "*", "$", "{", "}", ":")):
                continue
            if token.startswith(("~", "/", "http://", "https://", "wss://")):
                continue

            is_repo_path = token in ZOS_TOP_LEVEL_DOCS or token.startswith(REPO_PATH_PREFIXES)
            if not is_repo_path:
                continue

            assert _resolve_repo_path(token, md_file) is not None, (
                f"Backticked repo path does not exist in {md_file}: `{token}`"
            )
            checked += 1
    assert checked >= 20, f"Expected to verify at least 20 backticked repo paths, checked {checked}"


def test_zos_cli_subcommands_exist() -> None:
    cli_tree = _introspect_cli_tree()
    assert cli_tree, "Failed to introspect zos CLI commands"

    # Match `zos <cmd> [<subcmd>]` inside backticks or shell lines.
    cli_pattern = re.compile(
        r"(?:^|[`(\s])(?:uv run --no-sync\s+)?zos\s+([a-z][a-z0-9-]*)(?:\s+([a-z][a-z0-9-]*))?",
        re.MULTILINE,
    )
    # Phrases in prose/docker commands where `zos` is a service/server name rather than the CLI.
    non_cli_contexts = re.compile(
        r"(?:docker\s+compose\b[^\n]*\b(?:exec|restart|stop|start|logs)\s+(?:-T\s+)?zos\b|"
        r"(?:claude|codex)\s+mcp\s+add\b[^\n]*\bzos\b|"
        r"recreates?\s+`?zos`?|connect\s+`?zos`?|behind\s+`?zos`?)"
    )

    verified: set[tuple[str, str | None]] = set()
    for md_file in _all_markdown_files():
        text = md_file.read_text(encoding="utf-8")
        # Check inline code spans starting with `zos ` and fenced shell blocks.
        candidates: list[str] = []
        for span in INLINE_CODE_RE.findall(FENCED_BLOCK_RE.sub("", text)):
            stripped = span.strip()
            if stripped.startswith("zos "):
                candidates.append(stripped)
        for block in FENCED_BLOCK_RE.findall(text):
            if block.startswith(("```bash", "```sh", "```shell", "```\n")):
                body = block.split("\n", 1)[1].rsplit("```", 1)[0]
                for line in body.splitlines():
                    cleaned = non_cli_contexts.sub("", line).strip()
                    if cleaned.startswith("#"):
                        continue
                    candidates.append(cleaned)

        for candidate in candidates:
            for match in cli_pattern.finditer(candidate):
                cmd = match.group(1)
                sub = match.group(2)
                assert cmd in cli_tree, (
                    f"Unknown `zos {cmd}` referenced in {md_file}: {candidate!r} "
                    f"(valid: {sorted(cli_tree)})"
                )
                subcommands = cli_tree[cmd]
                if subcommands is not None:
                    assert sub is not None and sub in subcommands, (
                        f"Unknown subcommand `zos {cmd} {sub}` in {md_file}: {candidate!r} "
                        f"(valid: {sorted(subcommands)})"
                    )
                    verified.add((cmd, sub))
                else:
                    verified.add((cmd, None))

    assert len(verified) >= 10, f"Expected >= 10 CLI invocations verified, got {sorted(verified)}"


def test_no_secrets_or_personal_data() -> None:
    files = sorted(p for p in SKILLS_DIR.rglob("*") if p.is_file())
    assert files, "No skill files found"
    for path in files:
        content = path.read_text(encoding="utf-8")
        for label, pattern in SECRET_OR_PERSONAL_PATTERNS:
            match = pattern.search(content)
            assert match is None, (
                f"Potential {label} found in {path}: {match.group(0)!r}"
            )


def test_build_app_checklist_example_validates() -> None:
    example_path = SKILLS_DIR / "zos-build-app" / "references" / "checklist-example.json"
    assert example_path.is_file()
    payload = json.loads(example_path.read_text(encoding="utf-8"))

    if str(APPS_SRC) not in sys.path:
        sys.path.insert(0, str(APPS_SRC))
    from zos_apps import manifest, model, schema

    # Validate apps_write payload against the apps module's JSON schema and model rules.
    schema.validate("write", payload)
    assert model.slug(payload["name"]) == "checklist"

    files = payload["files"]
    assert 1 <= len(files) <= model.APP_FILES
    decoded_by_path: dict[str, tuple[str, bytes]] = {}
    total_bytes = 0
    for f in files:
        path, mime, raw = model.decode_file(f)
        decoded_by_path[path] = (mime, raw)
        total_bytes += len(raw)

    assert total_bytes <= model.APP_BYTES
    assert "zos-app.json" in decoded_by_path
    assert "index.html" in decoded_by_path
    assert "styles.css" in decoded_by_path
    assert "main.js" in decoded_by_path

    parsed = manifest.parse_manifest(decoded_by_path["zos-app.json"][1], app_slug=payload["name"])
    assert {a["name"] for a in parsed["actions"]} == {
        "add_item",
        "list_items",
        "toggle_item",
        "remove_item",
    }

    index_html = decoded_by_path["index.html"][1].decode("utf-8")
    main_js = decoded_by_path["main.js"][1].decode("utf-8")
    assert 'href="styles.css"' in index_html
    assert 'src="main.js"' in index_html
    assert "fetch(" not in main_js and "XMLHttpRequest" not in main_js
    assert "zos.db.put" in main_js
    assert "zos.db.delete" in main_js
    assert "zos.db.subscribe" in main_js

    # Validate sample MCP data calls compatible with the checklist app.
    sample_put = {
        "name": payload["name"],
        "collection": "items",
        "id": "item-1",
        "doc": {"text": "Review checklist", "done": False, "created_at": "2026-11-28T00:00:00Z"},
        "merge": False,
    }
    schema.validate("data_put", sample_put)
    model.key(sample_put["collection"])
    model.key(sample_put["id"])
    model.check_object(sample_put["doc"])

    sample_query = {
        "name": payload["name"],
        "collection": "items",
        "where": {"done": False},
        "limit": 50,
        "cursor": None,
    }
    schema.validate("data_query", sample_query)

    # Confirm bad payloads are still rejected by the imported validator.
    with pytest.raises(ValueError):
        schema.validate("write", {"name": "BAD_SLUG", "files": []})


def test_build_app_shopping_list_example_validates() -> None:
    example_path = SKILLS_DIR / "zos-build-app" / "references" / "shopping-list-example.json"
    assert example_path.is_file()
    payload = json.loads(example_path.read_text(encoding="utf-8"))

    if str(APPS_SRC) not in sys.path:
        sys.path.insert(0, str(APPS_SRC))
    from zos_apps import manifest, model, schema

    schema.validate("write", payload)
    assert model.slug(payload["name"]) == "shopping-list"

    decoded: dict[str, tuple[str, bytes]] = {}
    for f in payload["files"]:
        path, mime, raw = model.decode_file(f)
        decoded[path] = (mime, raw)

    assert {"zos-app.json", "index.html", "styles.css", "main.js"} <= set(decoded)
    parsed = manifest.parse_manifest(decoded["zos-app.json"][1], app_slug=payload["name"])
    actions_by_name = {a["name"]: a for a in parsed["actions"]}
    assert set(actions_by_name) == {"add_item", "list_items", "check_item", "remove_item"}

    # Validate add_item action mapping produces a document passing the collection schema
    method, store_args, doc_id = manifest.build_store_operation(
        actions_by_name["add_item"], {"name": "Oat milk", "qty": "2"}
    )
    assert method == "put" and doc_id
    manifest.validate_document(store_args["doc"], "items", parsed)
