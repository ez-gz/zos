"""Declarative `zos-app.json` manifest parsing, JSON Schema subset validation, and action binding.

Apps remain strictly static HTML/CSS/JS with zero server-supplied code. Actions in `zos-app.json`
declare typed MCP tool bindings onto the standard per-app document store (`get | query | put |
merge | delete`), and collection schemas validate documents across action tools, `apps_data_*`,
and the browser `window.zos.db` SDK.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any
from uuid import uuid4

from jsonschema import Draft202012Validator, SchemaError

from . import model

MANIFEST_PATH = "zos-app.json"
MAX_COLLECTIONS = 16
MAX_ACTIONS = 32
MAX_DESCRIPTION_LEN = 300
MAX_TITLE_LEN = 80
MAX_TOOL_NAME_LEN = 64
MAX_SCHEMA_DEPTH = 6
MAX_PATTERN_LEN = 200
MAX_RAW_TEXT_LEN = 1000

VALID_OPS = frozenset({"get", "query", "put", "merge", "delete"})
READ_OPS = frozenset({"get", "query"})
ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")

BUILTIN_LOCAL_TOOLS = frozenset(
    {
        "list",
        "get",
        "describe",
        "write",
        "delete",
        "data_get",
        "data_query",
        "data_put",
        "data_delete",
    }
)

# Modest, safe Draft 2020-12 JSON Schema subset (no $ref/$defs/external refs/dynamic evaluation).
ALLOWED_SCHEMA_KEYWORDS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "enum",
        "const",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minItems",
        "maxItems",
        "items",
        "anyOf",
        "oneOf",
        "description",
        "title",
        "default",
    }
)
ALLOWED_JSON_TYPES = frozenset({"object", "array", "string", "number", "integer", "boolean", "null"})

_MANIFEST_TOP_KEYS = frozenset({"collections", "actions"})
_COLLECTION_KEYS = frozenset({"description", "schema"})
_ACTION_KEYS = frozenset(
    {"name", "description", "input_schema", "op", "collection", "id", "doc", "defaults", "where"}
)


def sanitize_text(
    value: Any,
    *,
    field: str,
    max_len: int = MAX_DESCRIPTION_LEN,
    allow_empty: bool = False,
) -> str:
    """Strip ASCII/C1 control characters and enforce maximum length."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    if len(value) > MAX_RAW_TEXT_LEN:
        raise ValueError(f"{field} exceeds maximum length of {max_len} characters")
    cleaned = CONTROL_CHAR_RE.sub(" ", value).strip()
    cleaned = re.sub(r" {2,}", " ", cleaned)
    if not cleaned and not allow_empty:
        raise ValueError(f"{field} must be non-empty")
    if len(cleaned) > max_len:
        raise ValueError(f"{field} exceeds maximum length of {max_len} characters")
    return cleaned


def format_action_description(app_title: str, app_slug: str, action_description: str) -> str:
    """Prefix an app action tool description with provenance so other clients see its origin."""
    raw_title = app_title if isinstance(app_title, str) else app_slug
    clean_title = CONTROL_CHAR_RE.sub(" ", raw_title).strip()
    clean_title = re.sub(r" {2,}", " ", clean_title)[:MAX_TITLE_LEN] or app_slug
    clean_desc = sanitize_text(action_description, field="action description")
    return f"[app: {clean_title}, agent-built] {clean_desc}"


def local_tool_name(app_slug: str, action_name: str) -> str:
    """Compute the module-local MCP tool name (`<app_underscored>_<action>`) and enforce limits."""
    clean_slug = model.slug(app_slug)
    if not isinstance(action_name, str) or not ACTION_NAME_RE.fullmatch(action_name):
        raise ValueError(
            f"Invalid action name {action_name!r}: use lowercase letters, digits, and underscores"
        )
    local = f"{clean_slug.replace('-', '_')}_{action_name}"
    exposed = f"apps_{local}"
    if len(exposed) > MAX_TOOL_NAME_LEN:
        raise ValueError(
            f"Tool name '{exposed}' exceeds {MAX_TOOL_NAME_LEN} characters; shorten app slug or action name"
        )
    if local in BUILTIN_LOCAL_TOOLS:
        raise ValueError(f"Action tool name '{exposed}' collides with built-in apps tool")
    return local


def _validate_safe_schema(
    schema: Any,
    *,
    context: str,
    require_object_root: bool = False,
    depth: int = 0,
) -> dict[str, Any]:
    if depth > MAX_SCHEMA_DEPTH:
        raise ValueError(f"{context}: schema nesting exceeds maximum depth of {MAX_SCHEMA_DEPTH}")
    if not isinstance(schema, dict):
        raise ValueError(f"{context}: schema must be a JSON object")

    unknown = sorted(set(schema) - ALLOWED_SCHEMA_KEYWORDS)
    if unknown:
        raise ValueError(f"{context}: unsupported JSON Schema keyword(s): {', '.join(unknown)}")

    out: dict[str, Any] = {}
    if "type" in schema:
        t = schema["type"]
        if isinstance(t, str):
            if t not in ALLOWED_JSON_TYPES:
                raise ValueError(f"{context}: invalid type {t!r}")
            out["type"] = t
        elif isinstance(t, list) and t and all(isinstance(x, str) and x in ALLOWED_JSON_TYPES for x in t):
            out["type"] = list(t)
        else:
            raise ValueError(f"{context}: invalid 'type' declaration")

    if require_object_root and out.get("type") != "object":
        raise ValueError(f"{context}: root schema must declare type='object'")

    if "description" in schema:
        out["description"] = sanitize_text(
            schema["description"],
            field=f"{context}.description",
            max_len=MAX_DESCRIPTION_LEN,
            allow_empty=True,
        )
    if "title" in schema:
        out["title"] = sanitize_text(
            schema["title"],
            field=f"{context}.title",
            max_len=MAX_TITLE_LEN,
            allow_empty=True,
        )

    if "pattern" in schema:
        pat = schema["pattern"]
        if not isinstance(pat, str) or len(pat) > MAX_PATTERN_LEN:
            raise ValueError(f"{context}: 'pattern' must be a string <= {MAX_PATTERN_LEN} chars")
        try:
            re.compile(pat)
        except re.error as exc:
            raise ValueError(f"{context}: invalid regex pattern: {exc}") from exc
        out["pattern"] = pat

    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            raise ValueError(f"{context}: 'properties' must be an object")
        out["properties"] = {
            str(k): _validate_safe_schema(v, context=f"{context}.properties.{k}", depth=depth + 1)
            for k, v in props.items()
        }

    if "required" in schema:
        req = schema["required"]
        if not isinstance(req, list) or not all(isinstance(x, str) for x in req):
            raise ValueError(f"{context}: 'required' must be an array of strings")
        out["required"] = list(req)

    if "additionalProperties" in schema:
        ap = schema["additionalProperties"]
        if isinstance(ap, bool):
            out["additionalProperties"] = ap
        elif isinstance(ap, dict):
            out["additionalProperties"] = _validate_safe_schema(
                ap, context=f"{context}.additionalProperties", depth=depth + 1
            )
        else:
            raise ValueError(f"{context}: 'additionalProperties' must be a boolean or schema")

    if "items" in schema:
        out["items"] = _validate_safe_schema(
            schema["items"], context=f"{context}.items", depth=depth + 1
        )

    for comb in ("anyOf", "oneOf"):
        if comb in schema:
            branches = schema[comb]
            if not isinstance(branches, list) or not branches:
                raise ValueError(f"{context}: '{comb}' must be a non-empty array")
            out[comb] = [
                _validate_safe_schema(b, context=f"{context}.{comb}[{i}]", depth=depth + 1)
                for i, b in enumerate(branches)
            ]

    for scalar_kw in (
        "enum",
        "const",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minItems",
        "maxItems",
        "default",
    ):
        if scalar_kw in schema:
            out[scalar_kw] = copy.deepcopy(schema[scalar_kw])

    if depth == 0:
        try:
            Draft202012Validator.check_schema(out)
        except SchemaError as exc:
            raise ValueError(f"{context}: invalid Draft 2020-12 schema: {exc.message}") from exc
    return out


def parse_manifest(raw: bytes | str, *, app_slug: str) -> dict[str, Any]:
    """Parse and strictly validate a `zos-app.json` manifest."""
    clean_slug = model.slug(app_slug)
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        parsed = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid {MANIFEST_PATH}: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid {MANIFEST_PATH}: root must be a JSON object")

    # Enforce JSON safety (no NaN/Infinity, reasonable size).
    model.check_object(parsed)

    unknown_top = sorted(set(parsed) - _MANIFEST_TOP_KEYS)
    if unknown_top:
        raise ValueError(
            f"Invalid {MANIFEST_PATH}: unknown top-level field(s): {', '.join(unknown_top)}"
        )

    raw_collections = parsed.get("collections", {})
    if not isinstance(raw_collections, dict):
        raise ValueError(f"Invalid {MANIFEST_PATH}: 'collections' must be an object")
    if len(raw_collections) > MAX_COLLECTIONS:
        raise ValueError(
            f"Invalid {MANIFEST_PATH}: at most {MAX_COLLECTIONS} collections allowed"
        )

    collections: dict[str, dict[str, Any]] = {}
    for col_name, col_def in raw_collections.items():
        clean_col = model.key(col_name)
        if not isinstance(col_def, dict):
            raise ValueError(f"Invalid collection '{clean_col}': definition must be an object")
        unknown_col = sorted(set(col_def) - _COLLECTION_KEYS)
        if unknown_col:
            raise ValueError(
                f"Invalid collection '{clean_col}': unknown field(s): {', '.join(unknown_col)}"
            )
        if "schema" not in col_def:
            raise ValueError(f"Invalid collection '{clean_col}': 'schema' is required")
        col_desc = ""
        if "description" in col_def:
            col_desc = sanitize_text(
                col_def["description"],
                field=f"collection '{clean_col}' description",
                max_len=MAX_DESCRIPTION_LEN,
                allow_empty=True,
            )
        col_schema = _validate_safe_schema(
            col_def["schema"],
            context=f"collection '{clean_col}' schema",
            require_object_root=True,
        )
        collections[clean_col] = {"description": col_desc, "schema": col_schema}

    raw_actions = parsed.get("actions", [])
    if not isinstance(raw_actions, list):
        raise ValueError(f"Invalid {MANIFEST_PATH}: 'actions' must be an array")
    if len(raw_actions) > MAX_ACTIONS:
        raise ValueError(f"Invalid {MANIFEST_PATH}: at most {MAX_ACTIONS} actions allowed")

    actions: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for idx, act in enumerate(raw_actions):
        if not isinstance(act, dict):
            raise ValueError(f"Invalid action[{idx}]: must be an object")
        unknown_act = sorted(set(act) - _ACTION_KEYS)
        if unknown_act:
            raise ValueError(
                f"Invalid action[{idx}]: unknown field(s): {', '.join(unknown_act)}"
            )

        act_name = act.get("name")
        local_name = local_tool_name(clean_slug, act_name)
        if act_name in seen_names:
            raise ValueError(f"Duplicate action name '{act_name}' in {MANIFEST_PATH}")
        seen_names.add(act_name)

        act_desc = sanitize_text(
            act.get("description"),
            field=f"action '{act_name}' description",
            max_len=MAX_DESCRIPTION_LEN,
        )

        op = act.get("op")
        if not isinstance(op, str) or op not in VALID_OPS:
            raise ValueError(
                f"Invalid action '{act_name}': 'op' must be one of {sorted(VALID_OPS)}"
            )

        col_name = act.get("collection")
        if not isinstance(col_name, str):
            raise ValueError(f"Invalid action '{act_name}': 'collection' is required")
        clean_col = model.key(col_name)

        if "input_schema" not in act:
            raise ValueError(f"Invalid action '{act_name}': 'input_schema' is required")
        input_schema = _validate_safe_schema(
            act["input_schema"],
            context=f"action '{act_name}' input_schema",
            require_object_root=True,
        )
        input_props = set((input_schema.get("properties") or {}).keys())

        normalized: dict[str, Any] = {
            "name": act_name,
            "local_name": local_name,
            "description": act_desc,
            "op": op,
            "collection": clean_col,
            "input_schema": input_schema,
        }

        if op in ("get", "delete"):
            if any(k in act for k in ("doc", "defaults", "where")):
                raise ValueError(
                    f"Invalid action '{act_name}': op '{op}' does not accept doc, defaults, or where"
                )
            id_spec = act.get("id")
            if not isinstance(id_spec, str) or id_spec == "$uuid" or id_spec not in input_props:
                raise ValueError(
                    f"Invalid action '{act_name}': op '{op}' requires 'id' naming an input_schema property"
                )
            normalized["id"] = id_spec

        elif op == "query":
            if any(k in act for k in ("id", "doc", "defaults")):
                raise ValueError(
                    f"Invalid action '{act_name}': op 'query' does not accept id, doc, or defaults"
                )
            if "where" in act:
                raw_where = act["where"]
                if isinstance(raw_where, list) and all(isinstance(k, str) for k in raw_where):
                    for k in raw_where:
                        if k not in input_props:
                            raise ValueError(
                                f"Invalid action '{act_name}': where field '{k}' not in input_schema.properties"
                            )
                    normalized["where"] = list(raw_where)
                elif isinstance(raw_where, dict) and all(
                    isinstance(dk, str) and isinstance(ik, str) for dk, ik in raw_where.items()
                ):
                    for ik in raw_where.values():
                        if ik not in input_props:
                            raise ValueError(
                                f"Invalid action '{act_name}': where input '{ik}' not in input_schema.properties"
                            )
                    normalized["where"] = dict(raw_where)
                else:
                    raise ValueError(
                        f"Invalid action '{act_name}': 'where' must be a list of input field names or a doc->input map"
                    )

        elif op in ("put", "merge"):
            if "where" in act:
                raise ValueError(f"Invalid action '{act_name}': op '{op}' does not accept 'where'")
            id_spec = act.get("id")
            if op == "put":
                if not isinstance(id_spec, str) or (id_spec != "$uuid" and id_spec not in input_props):
                    raise ValueError(
                        f"Invalid action '{act_name}': op 'put' requires 'id' to be '$uuid' or an input_schema property"
                    )
            else:
                if not isinstance(id_spec, str) or id_spec == "$uuid" or id_spec not in input_props:
                    raise ValueError(
                        f"Invalid action '{act_name}': op 'merge' requires 'id' naming an input_schema property"
                    )
            normalized["id"] = id_spec

            if "doc" in act:
                raw_doc = act["doc"]
                if isinstance(raw_doc, list) and all(isinstance(k, str) for k in raw_doc):
                    for k in raw_doc:
                        if k not in input_props:
                            raise ValueError(
                                f"Invalid action '{act_name}': doc field '{k}' not in input_schema.properties"
                            )
                    normalized["doc"] = list(raw_doc)
                elif isinstance(raw_doc, dict) and all(
                    isinstance(dk, str) and isinstance(ik, str) for dk, ik in raw_doc.items()
                ):
                    for ik in raw_doc.values():
                        if ik not in input_props:
                            raise ValueError(
                                f"Invalid action '{act_name}': doc input '{ik}' not in input_schema.properties"
                            )
                    normalized["doc"] = dict(raw_doc)
                else:
                    raise ValueError(
                        f"Invalid action '{act_name}': 'doc' must be a list of input field names or a doc->input map"
                    )

            if "defaults" in act:
                defaults = act["defaults"]
                if not isinstance(defaults, dict):
                    raise ValueError(f"Invalid action '{act_name}': 'defaults' must be a JSON object")
                model.check_object(defaults)
                normalized["defaults"] = copy.deepcopy(defaults)

        actions.append(normalized)

    return {"collections": collections, "actions": actions}


def public_manifest_view(parsed: dict[str, Any]) -> dict[str, Any]:
    """Strip internal helper keys (like `local_name`) for `apps_describe` and UI rendering."""
    actions = [
        {k: v for k, v in act.items() if k != "local_name"}
        for act in parsed.get("actions", [])
    ]
    return {
        "collections": parsed.get("collections", {}),
        "actions": actions,
    }


def validate_document(doc: dict[str, Any], collection: str, parsed_manifest: dict[str, Any] | None) -> None:
    """Validate `doc` against `parsed_manifest['collections'][collection]['schema']` if declared."""
    if not parsed_manifest:
        return
    col_def = parsed_manifest.get("collections", {}).get(collection)
    if not col_def:
        return
    validator = Draft202012Validator(col_def["schema"])
    error = next(validator.iter_errors(doc), None)
    if error is not None:
        raise ValueError(
            f"Document in collection '{collection}' failed schema validation at {error.json_path} ({error.validator}: {error.message})"
        )


def build_store_operation(
    action: dict[str, Any],
    raw_args: dict[str, Any],
) -> tuple[str, dict[str, Any], str | None]:
    """Validate action input args and return `(store_method, store_args, doc_id)`."""
    validator = Draft202012Validator(action["input_schema"])
    error = next(validator.iter_errors(raw_args), None)
    if error is not None:
        raise ValueError(
            f"Invalid {action['name']} arguments at {error.json_path} ({error.validator}: {error.message})"
        )

    op = action["op"]
    col = action["collection"]

    if op in ("get", "delete"):
        doc_id = raw_args[action["id"]]
        model.key(doc_id)
        return op, {"collection": col, "id": doc_id}, doc_id

    if op == "query":
        where_map: dict[str, Any] = {}
        where_spec = action.get("where")
        if isinstance(where_spec, list):
            for field in where_spec:
                if field in raw_args and raw_args[field] is not None:
                    where_map[field] = raw_args[field]
        elif isinstance(where_spec, dict):
            for doc_key, input_key in where_spec.items():
                if input_key in raw_args and raw_args[input_key] is not None:
                    where_map[doc_key] = raw_args[input_key]
        store_args: dict[str, Any] = {"collection": col, "where": where_map}
        if "limit" in raw_args and raw_args["limit"] is not None:
            store_args["limit"] = raw_args["limit"]
        if "cursor" in raw_args and raw_args["cursor"] is not None:
            store_args["cursor"] = raw_args["cursor"]
        return "query", store_args, None

    if op in ("put", "merge"):
        id_spec = action["id"]
        doc_id = str(uuid4()) if id_spec == "$uuid" else raw_args[id_spec]
        model.key(doc_id)

        doc: dict[str, Any] = copy.deepcopy(action.get("defaults") or {})
        doc_spec = action.get("doc")
        if doc_spec is None:
            for k, v in raw_args.items():
                if id_spec != "$uuid" and k == id_spec:
                    continue
                doc[k] = v
        elif isinstance(doc_spec, list):
            for k in doc_spec:
                if k in raw_args:
                    doc[k] = raw_args[k]
        elif isinstance(doc_spec, dict):
            for doc_key, input_key in doc_spec.items():
                if input_key in raw_args:
                    doc[doc_key] = raw_args[input_key]

        return (
            "put",
            {"collection": col, "id": doc_id, "doc": doc, "merge": op == "merge"},
            doc_id,
        )

    raise ValueError(f"Unsupported action op: {op!r}")
