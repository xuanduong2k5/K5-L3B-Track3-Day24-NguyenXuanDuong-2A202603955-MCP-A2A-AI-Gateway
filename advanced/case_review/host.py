from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.routing import Route

from .server import UI_URI, create_server

server = create_server()


async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool(name, arguments)
        if result.is_error:
            raise ValueError("MCP tool rejected the request")
        if result.structured_content is None:
            raise ValueError("MCP tool returned no structured content")
        return result.model_dump(by_alias=True, exclude_none=True)


async def index(request: Request) -> FileResponse:
    return FileResponse(Path(__file__).parent / "host.html")


async def resource(request: Request) -> HTMLResponse:
    async with Client(server) as client:
        result = await client.read_resource(UI_URI)
        return HTMLResponse(result.contents[0].text)


async def cases(request: Request) -> JSONResponse:
    result = await call_tool("list_cases", {})
    return JSONResponse(result["structuredContent"])


async def tool(request: Request) -> JSONResponse:
    origin = request.headers.get("origin")
    if origin and origin != str(request.base_url).rstrip("/"):
        return JSONResponse({"error": "Origin not allowed"}, status_code=403)
    try:
        data = await request.json()
        name = data["name"]
        arguments = data["arguments"]
        if name not in {"review_case", "flag_case"} or not isinstance(arguments, dict):
            raise ValueError("Tool not permitted")
        result = await call_tool(name, arguments)
        return JSONResponse(result)
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"error": "Invalid tool request"}, status_code=400)


app = Starlette(
    routes=[
        Route("/", index),
        Route("/resource", resource),
        Route("/api/cases", cases),
        Route("/api/tool", tool, methods=["POST"]),
    ]
)
