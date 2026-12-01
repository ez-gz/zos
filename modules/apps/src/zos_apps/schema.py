from jsonschema import Draft202012Validator

from . import model


def obj(properties, *required):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


KEY = {"type": "string", "minLength": 1, "maxLength": 200}
NAME = {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,62}$"}
PATH = {"type": "string", "minLength": 1, "maxLength": 512}
DOC = {"type": "object"}
DOCUMENT_ARGS = {
    "get": obj({"collection": KEY, "id": KEY}, "collection", "id"),
    "delete": obj({"collection": KEY, "id": KEY}, "collection", "id"),
    "put": obj(
        {"collection": KEY, "id": KEY, "doc": DOC, "merge": {"type": "boolean"}},
        "collection",
        "id",
        "doc",
    ),
    "query": obj(
        {
            "collection": KEY,
            "where": DOC,
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            "cursor": {"anyOf": [KEY, {"type": "null"}]},
        },
        "collection",
    ),
}
FILE = obj(
    {"path": PATH, "content": {"type": "string"}, "encoding": {"enum": ["utf8", "base64"]}},
    "path",
    "content",
)
SCHEMAS = {
    "list": obj({}),
    "get": obj({"name": NAME, "path": PATH}, "name"),
    "describe": obj({"name": NAME}, "name"),
    "write": obj(
        {
            "name": NAME,
            "title": {"type": "string", "maxLength": 500},
            "description": {"type": "string", "maxLength": 4000},
            "files": {"type": "array", "items": FILE, "maxItems": model.APP_FILES},
            "delete_paths": {"type": "array", "items": PATH, "maxItems": model.APP_FILES},
        },
        "name",
    ),
    "delete": obj({"name": NAME}, "name"),
    **{
        "data_" + method: obj({"name": NAME, **schema["properties"]}, "name", *schema["required"])
        for method, schema in DOCUMENT_ARGS.items()
    },
}
VALIDATORS = {name: Draft202012Validator(schema) for name, schema in SCHEMAS.items()}


def validate(name, args):
    if name not in VALIDATORS:
        raise ValueError("Unknown operation")
    error = next(VALIDATORS[name].iter_errors(args), None)
    if error:
        raise ValueError(f"Invalid {name} arguments at {error.json_path} ({error.validator})")
