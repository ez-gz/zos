import base64
import logging

import mcp_types as types
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import manifest, model

logger = logging.getLogger(__name__)


def create_pool(url):
    return AsyncConnectionPool(url, open=False, kwargs={"row_factory": dict_row})


def metadata(row):
    return {
        **row,
        "updated_at": row["updated_at"].isoformat(),
        "url": f"/admin/m/apps/{row['name']}/",
    }


async def app_row(conn, name, *, lock=False):
    query = "SELECT * FROM apps WHERE name=%s" + (" FOR UPDATE" if lock else "")
    row = await (await conn.execute(query, (model.slug(name),))).fetchone()
    if not row:
        raise KeyError("App not found")
    return row


async def _load_manifest_in_conn(conn, name):
    row = await (
        await conn.execute(
            "SELECT content FROM files WHERE app=%s AND path=%s",
            (name, manifest.MANIFEST_PATH),
        )
    ).fetchone()
    if not row:
        return None
    return manifest.parse_manifest(bytes(row["content"]), app_slug=name)


def _action_signature(title, parsed):
    if not parsed:
        return None
    return (
        title,
        [
            (
                a["local_name"],
                a["description"],
                a["op"],
                a["collection"],
                a["input_schema"],
            )
            for a in parsed.get("actions", [])
        ],
    )


class AppStore:
    def __init__(self, pool):
        self.pool = pool
        self._tools_changed_listeners = []

    def add_tools_changed_listener(self, callback):
        self._tools_changed_listeners.append(callback)

    async def _notify_tools_changed(self):
        for cb in list(self._tools_changed_listeners):
            try:
                await cb()
            except Exception as exc:
                logger.warning("Apps tools_changed listener failed: %s", exc)

    async def init_schema(self):
        async with self.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('mod_apps.migrations'))")
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS apps_migrations(version integer PRIMARY KEY)"
            )
            if await (
                await conn.execute("SELECT version FROM apps_migrations WHERE version=1")
            ).fetchone():
                return
            await conn.execute("""CREATE TABLE apps (
                name text PRIMARY KEY, title text NOT NULL, description text NOT NULL DEFAULT '',
                updated_at timestamptz NOT NULL DEFAULT now(), revision bigint NOT NULL DEFAULT 0);
                CREATE TABLE files (app text NOT NULL REFERENCES apps(name) ON DELETE CASCADE,
                path text NOT NULL, mime text NOT NULL, content bytea NOT NULL, PRIMARY KEY(app,path));
                CREATE TABLE documents (app text NOT NULL REFERENCES apps(name) ON DELETE CASCADE,
                collection text NOT NULL, id text NOT NULL, doc jsonb NOT NULL,
                updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(app,collection,id));
                INSERT INTO apps_migrations VALUES (1)""")

    async def list(self):
        async with self.pool.connection() as conn:
            rows = await (
                await conn.execute("""SELECT a.*,count(f.path) AS file_count
                FROM apps a LEFT JOIN files f ON f.app=a.name GROUP BY a.name ORDER BY a.name""")
            ).fetchall()
            return [metadata(r) for r in rows]

    async def get(self, name, path=None):
        async with self.pool.connection() as conn:
            row = metadata(await app_row(conn, name))
            if path is None:
                files = await (
                    await conn.execute(
                        """SELECT path,mime,octet_length(content) AS size
                    FROM files WHERE app=%s ORDER BY path""",
                        (name,),
                    )
                ).fetchall()
                return {**row, "files": files}
            model.file_type(path)
            f = await (
                await conn.execute(
                    "SELECT mime,content FROM files WHERE app=%s AND path=%s", (name, path)
                )
            ).fetchone()
            if not f:
                raise KeyError("File not found")
            binary = f["mime"] in model.BINARY
            return {
                "path": path,
                "mime": f["mime"],
                "encoding": "base64" if binary else "utf8",
                "content": base64.b64encode(f["content"]).decode()
                if binary
                else f["content"].decode(),
            }

    async def get_manifest(self, name):
        clean = model.slug(name)
        async with self.pool.connection() as conn:
            await app_row(conn, clean)
            return await _load_manifest_in_conn(conn, clean)

    async def describe(self, name):
        clean = model.slug(name)
        async with self.pool.connection() as conn:
            row = metadata(await app_row(conn, clean))
            parsed = await _load_manifest_in_conn(conn, clean)
            counts_rows = await (
                await conn.execute(
                    """SELECT collection,count(*) AS count FROM documents
                    WHERE app=%s GROUP BY collection ORDER BY collection""",
                    (clean,),
                )
            ).fetchall()

        counts = {r["collection"]: int(r["count"]) for r in counts_rows}
        declared_cols = parsed.get("collections", {}) if parsed else {}
        all_col_names = sorted(set(counts) | set(declared_cols))
        col_stats = [
            {
                "collection": col,
                "count": counts.get(col, 0),
                "description": declared_cols[col]["description"] if col in declared_cols else "",
                "has_schema": col in declared_cols,
            }
            for col in all_col_names
        ]
        return {
            **row,
            "manifest": manifest.public_manifest_view(parsed) if parsed else None,
            "collections": col_stats,
        }

    async def assets(self, name):
        async with self.pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT path,content FROM files WHERE app=%s", (model.slug(name),)
                )
            ).fetchall()
            return {r["path"]: r["content"] for r in rows}

    async def list_action_tools(self):
        """Return MCP `types.Tool` objects for every declared action across all hosted apps."""
        async with self.pool.connection() as conn:
            rows = await (
                await conn.execute(
                    """SELECT a.name, a.title, f.content
                    FROM apps a
                    JOIN files f ON f.app = a.name AND f.path = %s
                    ORDER BY a.name ASC""",
                    (manifest.MANIFEST_PATH,),
                )
            ).fetchall()

        tools = []
        seen_local = set()
        for row in rows:
            app_slug = row["name"]
            app_title = row["title"]
            try:
                parsed = manifest.parse_manifest(bytes(row["content"]), app_slug=app_slug)
            except ValueError as exc:
                logger.warning("Skipping invalid manifest for app '%s': %s", app_slug, exc)
                continue
            for act in parsed["actions"]:
                local_name = act["local_name"]
                if local_name in seen_local:
                    logger.warning(
                        "Skipping duplicate dynamic tool '%s' from app '%s'", local_name, app_slug
                    )
                    continue
                seen_local.add(local_name)
                op = act["op"]
                tools.append(
                    types.Tool(
                        name=local_name,
                        description=manifest.format_action_description(
                            app_title, app_slug, act["description"]
                        ),
                        input_schema=act["input_schema"],
                        annotations=types.ToolAnnotations(
                            read_only_hint=op in manifest.READ_OPS,
                            destructive_hint=op == "delete",
                            open_world_hint=False,
                        ),
                    )
                )
        return tools

    async def resolve_action(self, local_name):
        """Find `(app_slug, action_dict)` for a module-local dynamic action tool name."""
        async with self.pool.connection() as conn:
            rows = await (
                await conn.execute(
                    """SELECT a.name, f.content
                    FROM apps a
                    JOIN files f ON f.app = a.name AND f.path = %s
                    ORDER BY a.name ASC""",
                    (manifest.MANIFEST_PATH,),
                )
            ).fetchall()
        for row in rows:
            app_slug = row["name"]
            try:
                parsed = manifest.parse_manifest(bytes(row["content"]), app_slug=app_slug)
            except ValueError:
                continue
            for act in parsed["actions"]:
                if act["local_name"] == local_name:
                    return app_slug, act
        return None

    async def write(self, name, files=(), delete_paths=(), title=None, description=None):
        model.slug(name)
        if max(len(files), len(delete_paths)) > model.APP_FILES:
            raise ValueError("App limit is 200 files")
        edits = []
        total = 0
        new_manifest_parsed = None
        for file in files:
            edit = model.decode_file(file)
            total += len(edit[2])
            if total > model.APP_BYTES:
                raise ValueError("App exceeds 10 MiB")
            if edit[0] == manifest.MANIFEST_PATH:
                new_manifest_parsed = manifest.parse_manifest(edit[2], app_slug=name)
            edits.append(edit)
        paths = [f[0] for f in edits]
        for path in delete_paths:
            model.file_type(path)
        if len(set(paths)) != len(paths) or set(paths).intersection(delete_paths):
            raise ValueError("Ambiguous edits to the same path")

        manifest_touched = (
            new_manifest_parsed is not None
            or manifest.MANIFEST_PATH in delete_paths
            or title is not None
        )
        tools_changed = False
        async with self.pool.connection() as conn:
            if manifest_touched:
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('mod_apps.manifests'))")

            existing_app = await (
                await conn.execute("SELECT title FROM apps WHERE name=%s", (name,))
            ).fetchone()
            prev_title = existing_app["title"] if existing_app else name
            prev_manifest = await _load_manifest_in_conn(conn, name) if existing_app else None

            if new_manifest_parsed is not None and new_manifest_parsed["actions"]:
                # Reject cross-app tool name collisions (e.g. app 'a-b' action 'c' vs app 'a' action 'b_c').
                other_rows = await (
                    await conn.execute(
                        "SELECT app, content FROM files WHERE path=%s AND app<>%s",
                        (manifest.MANIFEST_PATH, name),
                    )
                ).fetchall()
                existing_tool_owners = {}
                for orow in other_rows:
                    try:
                        other_parsed = manifest.parse_manifest(
                            bytes(orow["content"]), app_slug=orow["app"]
                        )
                    except ValueError:
                        continue
                    for oact in other_parsed["actions"]:
                        existing_tool_owners[oact["local_name"]] = orow["app"]
                for act in new_manifest_parsed["actions"]:
                    owner = existing_tool_owners.get(act["local_name"])
                    if owner is not None:
                        raise ValueError(
                            f"Tool name collision: 'apps_{act['local_name']}' is already declared by app '{owner}'"
                        )

            await conn.execute(
                "INSERT INTO apps(name,title) VALUES (%s,%s) ON CONFLICT DO NOTHING", (name, name)
            )
            await app_row(conn, name, lock=True)
            await conn.execute(
                "DELETE FROM files WHERE app=%s AND path=ANY(%s)", (name, list(delete_paths))
            )
            async with conn.cursor() as cur:
                await cur.executemany(
                    """INSERT INTO files(app,path,mime,content) VALUES (%s,%s,%s,%s)
                    ON CONFLICT(app,path) DO UPDATE SET mime=excluded.mime,content=excluded.content""",
                    [(name, *edit) for edit in edits],
                )
            totals = await (
                await conn.execute(
                    """SELECT count(*) AS n, coalesce(sum(octet_length(content)),0) AS size
                FROM files WHERE app=%s""",
                    (name,),
                )
            ).fetchone()
            if totals["n"] > model.APP_FILES or totals["size"] > model.APP_BYTES:
                raise ValueError("App exceeds 200 files or 10 MiB")
            row = await (
                await conn.execute(
                    """UPDATE apps SET title=coalesce(%s,title),
                description=coalesce(%s,description),updated_at=clock_timestamp() WHERE name=%s RETURNING *""",
                    (title, description, name),
                )
            ).fetchone()

            if manifest_touched:
                final_manifest = (
                    new_manifest_parsed
                    if new_manifest_parsed is not None
                    else (None if manifest.MANIFEST_PATH in delete_paths else prev_manifest)
                )
                tools_changed = _action_signature(prev_title, prev_manifest) != _action_signature(
                    row["title"], final_manifest
                )

            result = {**metadata(row), "file_count": totals["n"]}

        if tools_changed:
            await self._notify_tools_changed()
        return result

    async def delete(self, name):
        clean = model.slug(name)
        had_actions = False
        async with self.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('mod_apps.manifests'))")
            prev_manifest = await _load_manifest_in_conn(conn, clean)
            had_actions = bool(prev_manifest and prev_manifest.get("actions"))
            cur = await conn.execute("DELETE FROM apps WHERE name=%s", (clean,))
            deleted = bool(cur.rowcount)
        if deleted and had_actions:
            await self._notify_tools_changed()
        return {"deleted": deleted}

    async def collections(self, name):
        async with self.pool.connection() as conn:
            return await (
                await conn.execute(
                    """SELECT collection,count(*) AS count FROM documents
                WHERE app=%s GROUP BY collection ORDER BY collection""",
                    (model.slug(name),),
                )
            ).fetchall()

    async def document(self, name, method, args):
        collection = model.key(args["collection"])
        async with self.pool.connection() as conn:
            app = await app_row(conn, name, lock=method in {"put", "delete"})
            if method == "query":
                limit = args.get("limit", 50)
                where = model.check_object(args.get("where", {}))
                cursor = args.get("cursor")
                if cursor is not None:
                    model.key(cursor)
                if type(limit) is not int or not 1 <= limit <= 100:
                    raise ValueError("Limit must be 1 to 100")
                rows = await (
                    await conn.execute(
                        """SELECT id,doc FROM documents d WHERE app=%s AND collection=%s
                    AND (%s::text IS NULL OR id>%s) AND NOT EXISTS (SELECT FROM jsonb_each(%s::jsonb) f
                    WHERE (d.doc -> f.key) IS DISTINCT FROM f.value) ORDER BY id LIMIT %s""",
                        (name, collection, cursor, cursor, Jsonb(where), limit + 1),
                    )
                ).fetchall()
                return {
                    "documents": rows[:limit],
                    "cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
                    "revision": app["revision"],
                }
            ident = model.key(args["id"])
            pk = (name, collection, ident)
            row = await (
                await conn.execute(
                    "SELECT doc FROM documents WHERE app=%s AND collection=%s AND id=%s", pk
                )
            ).fetchone()
            if method == "get":
                return row["doc"] if row else None
            if method == "put":
                doc = model.check_object(args["doc"])
                if row and args.get("merge"):
                    doc = model.check_object({**row["doc"], **doc})
                parsed_manifest = await _load_manifest_in_conn(conn, name)
                manifest.validate_document(doc, collection, parsed_manifest)
                if not row:
                    count = await (
                        await conn.execute(
                            "SELECT count(*) AS n FROM documents WHERE app=%s", (name,)
                        )
                    ).fetchone()
                    if count["n"] >= model.APP_DOCS:
                        raise ValueError("App limit is 10000 documents")
                await conn.execute(
                    """INSERT INTO documents(app,collection,id,doc) VALUES (%s,%s,%s,%s)
                    ON CONFLICT(app,collection,id) DO UPDATE SET doc=excluded.doc,updated_at=clock_timestamp()""",
                    (*pk, Jsonb(doc)),
                )
                result = doc
            elif method == "delete":
                if not row:
                    return {"deleted": False}
                await conn.execute(
                    "DELETE FROM documents WHERE app=%s AND collection=%s AND id=%s", pk
                )
                result = {"deleted": True}
            else:
                raise ValueError("Unknown document operation")
            await conn.execute(
                "UPDATE apps SET revision=revision+1,updated_at=clock_timestamp() WHERE name=%s",
                (name,),
            )
            return result
