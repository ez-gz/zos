"""Browser fixture using the production session cookie and module reverse proxy."""

import asyncio
import secrets
import socket
import sys

import uvicorn
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from zos.web.admin_auth import AdminSessionManager
from zos.web.module_proxy import proxy_module_ui_request


async def serve(fd, ui_port):
    sock = socket.socket(fileno=fd)
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    sessions = AdminSessionManager(signing_key=secrets.token_bytes(32), secure_cookie=False)

    class FixtureModule:
        async def get_module(self, slug):
            return {"principal_id": "test-owner", "ui_url": f"http://127.0.0.1:{ui_port}"}

        async def get_module_secret(self, slug, *, principal_id):
            return "fixture"

    async def login(req):
        response = PlainTextResponse("Fixture owner")
        sessions.set_cookie(response, sessions.create_session()[1])
        return response

    async def proxy(req):
        if not sessions.read_session(req):
            return PlainTextResponse("Signed owner session required", 403)
        return await proxy_module_ui_request(
            req,
            slug="apps",
            subpath=req.path_params["path"],
            module_manager=FixtureModule(),
            base_url=base,
        )

    app = Starlette(
        routes=[
            Route("/login", login),
            Route("/admin/m/apps/{path:path}", proxy, methods=["GET", "POST"]),
        ]
    )
    await uvicorn.Server(uvicorn.Config(app, log_level="warning")).serve(sockets=[sock])


if __name__ == "__main__":
    asyncio.run(serve(int(sys.argv[1]), int(sys.argv[2])))
