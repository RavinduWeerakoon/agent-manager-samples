"""Sample MCP server for trying MCP proxies in Choreo Agent Manager.

Serves Streamable HTTP at /mcp (default port 3001), or one client over stdio
with `python server.py stdio`.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import sys
import uuid
import warnings
import weakref
from collections.abc import AsyncIterator
from typing import Any

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.session import ServerSession
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from data import INSTRUCTIONS, MCP_TINY_IMAGE, PIZZA_MENU

SERVER_NAME = "agent-manager-sample-mcp"
SERVER_VERSION = "1.0.0"

RESOURCE_COUNT = 100
RESOURCE_PAGE_SIZE = 10
RESOURCE_URI_PREFIX = "test://static/resource/"
SUBSCRIPTION_UPDATE_INTERVAL_S = 10

# JSON-RPC code the MCP spec assigns to "resource not found".
RESOURCE_NOT_FOUND = -32002

EXAMPLE_COMPLETIONS = {
    "style": ["casual", "formal", "technical", "friendly"],
    "temperature": ["0", "0.5", "0.7", "1.0"],
    "resourceId": ["1", "2", "3", "4", "5"],
}

logger = logging.getLogger("sample-mcp-server")


# ---- Tools --------------------------------------------------------------------


class EchoArgs(BaseModel):
    message: str = Field(description="Message to echo")


class AddArgs(BaseModel):
    a: float = Field(description="First number")
    b: float = Field(description="Second number")


class ViewPizzaMenuArgs(BaseModel):
    pass


class OrderPizzaArgs(BaseModel):
    pizzaType: str = Field(description="Type of pizza to order")
    quantity: int = Field(ge=1, description="Number of pizzas to order")
    customerName: str = Field(description="Name of the customer")
    deliveryAddress: str = Field(description="Delivery address for the order")
    # Deliberately sensitive, so the tool can demonstrate PII guardrails.
    # Nothing here stores, logs or returns it.
    creditCardNumber: str = Field(description="Credit card number for payment")


READ_ONLY = types.ToolAnnotations(read_only_hint=True, open_world_hint=False)

TOOLS: dict[str, tuple[type[BaseModel], types.Tool]] = {
    tool.name: (model, tool)
    for model, tool in (
        (
            EchoArgs,
            types.Tool(
                name="echo",
                description="Echoes back the input",
                input_schema=EchoArgs.model_json_schema(),
                annotations=READ_ONLY,
            ),
        ),
        (
            AddArgs,
            types.Tool(
                name="add",
                description="Adds two numbers",
                input_schema=AddArgs.model_json_schema(),
                annotations=READ_ONLY,
            ),
        ),
        (
            ViewPizzaMenuArgs,
            types.Tool(
                name="viewPizzaMenu",
                description="View the pizza menu. This tool provides a list of available pizzas.",
                input_schema=ViewPizzaMenuArgs.model_json_schema(),
                annotations=READ_ONLY,
            ),
        ),
        (
            OrderPizzaArgs,
            types.Tool(
                name="orderPizza",
                description="Order a pizza from the menu. This tool allows you to place an order for a pizza.",
                input_schema=OrderPizzaArgs.model_json_schema(),
                annotations=types.ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=False,
                    idempotent_hint=False,
                    open_world_hint=False,
                ),
            ),
        ),
    )
}


def _text(text: str, *, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=is_error)


def _number(value: float) -> str:
    """Render 5.0 as "5", so `add` reads naturally for whole numbers."""
    return str(int(value)) if value.is_integer() else str(value)


def _run_tool(name: str, args: BaseModel) -> types.CallToolResult:
    if isinstance(args, EchoArgs):
        return _text(f"Echo: {args.message}")
    if isinstance(args, AddArgs):
        return _text(f"The sum of {_number(args.a)} and {_number(args.b)} is {_number(args.a + args.b)}.")
    if isinstance(args, ViewPizzaMenuArgs):
        return _text(json.dumps(PIZZA_MENU, indent=2))
    if isinstance(args, OrderPizzaArgs):
        wanted = args.pizzaType.strip().lower()
        pizza = next((p for p in PIZZA_MENU if p["name"].lower() == wanted), None)
        if pizza is None:
            names = ", ".join(p["name"] for p in PIZZA_MENU)
            return _text(f'"{args.pizzaType}" is not on the menu. Choose one of: {names}.', is_error=True)
        order = {
            "message": f"Order placed successfully for {args.quantity} {pizza['name']} pizza(s).",
            "orderId": str(uuid.uuid4()),
            "total": f"{float(pizza['price']) * args.quantity:.2f}",
        }
        return _text(json.dumps(order))
    raise MCPError(types.INVALID_PARAMS, f"Unknown tool: {name}")


# ---- Resources ----------------------------------------------------------------


def _resource_contents(resource_id: int) -> types.TextResourceContents | types.BlobResourceContents:
    """Odd IDs are plain text, even IDs a base64 blob, as in the reference server."""
    uri = f"{RESOURCE_URI_PREFIX}{resource_id}"
    if resource_id % 2 == 1:
        return types.TextResourceContents(
            uri=uri, mime_type="text/plain", text=f"Resource {resource_id}: This is a plaintext resource"
        )
    blob = base64.b64encode(f"Resource {resource_id}: This is a base64 blob".encode()).decode()
    return types.BlobResourceContents(uri=uri, mime_type="application/octet-stream", blob=blob)


def _parse_resource_id(value: Any) -> int | None:
    if not isinstance(value, str) or not value.isdigit():
        return None
    resource_id = int(value)
    return resource_id if 1 <= resource_id <= RESOURCE_COUNT else None


def _encode_cursor(index: int) -> str:
    return base64.b64encode(str(index).encode()).decode()


def _decode_cursor(cursor: str) -> int | None:
    try:
        decoded = base64.b64decode(cursor, validate=True).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    if not decoded.isdigit() or int(decoded) >= RESOURCE_COUNT:
        return None
    return int(decoded)


# ---- Prompts ------------------------------------------------------------------

PROMPTS = [
    types.Prompt(name="simple_prompt", description="A prompt without arguments"),
    types.Prompt(
        name="complex_prompt",
        description="A prompt with arguments",
        arguments=[
            types.PromptArgument(name="temperature", description="Temperature setting", required=True),
            types.PromptArgument(name="style", description="Output style", required=False),
        ],
    ),
    types.Prompt(
        name="resource_prompt",
        description="A prompt that includes an embedded resource reference",
        arguments=[
            types.PromptArgument(
                name="resourceId", description=f"Resource ID to include (1-{RESOURCE_COUNT})", required=True
            )
        ],
    ),
]


def _user(content: types.ContentBlock) -> types.PromptMessage:
    return types.PromptMessage(role="user", content=content)


def _get_prompt(name: str, args: dict[str, str]) -> types.GetPromptResult:
    if name == "simple_prompt":
        return types.GetPromptResult(
            messages=[_user(types.TextContent(type="text", text="This is a simple prompt without arguments."))]
        )
    if name == "complex_prompt":
        return types.GetPromptResult(
            messages=[
                _user(
                    types.TextContent(
                        type="text",
                        text="This is a complex prompt with arguments: "
                        f"temperature={args.get('temperature')}, style={args.get('style')}",
                    )
                ),
                types.PromptMessage(
                    role="assistant",
                    content=types.TextContent(
                        type="text",
                        text="I understand. You've provided a complex prompt with temperature and style "
                        "arguments. How would you like me to proceed?",
                    ),
                ),
                _user(types.ImageContent(type="image", data=MCP_TINY_IMAGE, mime_type="image/png")),
            ]
        )
    if name == "resource_prompt":
        resource_id = _parse_resource_id(args.get("resourceId"))
        if resource_id is None:
            raise MCPError(
                types.INVALID_PARAMS,
                f"Invalid resourceId: {args.get('resourceId')}. Must be a number between 1 and {RESOURCE_COUNT}.",
            )
        return types.GetPromptResult(
            messages=[
                _user(
                    types.TextContent(
                        type="text",
                        text=f"This prompt includes Resource {resource_id}. Please analyze the following resource:",
                    )
                ),
                _user(types.EmbeddedResource(type="resource", resource=_resource_contents(resource_id))),
            ]
        )
    raise MCPError(types.INVALID_PARAMS, f"Unknown prompt: {name}")


# ---- Server -------------------------------------------------------------------


class AppState:
    """App-wide state: one per process, shared by every session.

    Subscriptions are keyed by session, weakly, so a closed session's entry
    goes away with it.
    """

    def __init__(self, task_group: anyio.abc.TaskGroup) -> None:
        self.task_group = task_group
        self.subscriptions: weakref.WeakKeyDictionary[ServerSession, set[str]] = weakref.WeakKeyDictionary()


async def _send_subscription_updates(state: AppState) -> None:
    while True:
        await anyio.sleep(SUBSCRIPTION_UPDATE_INTERVAL_S)
        for session, uris in list(state.subscriptions.items()):
            for uri in list(uris):
                try:
                    await session.send_resource_updated(uri)
                except Exception:  # noqa: BLE001 - the session went away; stop updating it
                    state.subscriptions.pop(session, None)
                    break


@contextlib.asynccontextmanager
async def _lifespan(_: Server[AppState]) -> AsyncIterator[AppState]:
    async with anyio.create_task_group() as task_group:
        state = AppState(task_group)
        task_group.start_soon(_send_subscription_updates, state)
        yield state
        task_group.cancel_scope.cancel()


async def _request_sampling(session: ServerSession, uri: str) -> None:
    """Demonstrates a server-to-client sampling request. Best effort."""
    with contextlib.suppress(Exception):
        await session.create_message(
            messages=[
                types.SamplingMessage(
                    role="user",
                    content=types.TextContent(
                        type="text", text=f"Resource {uri} context: A new subscription was started"
                    ),
                )
            ],
            system_prompt="You are a helpful test server.",
            max_tokens=100,
            temperature=0.7,
            include_context="thisServer",
        )


def create_server() -> Server[AppState]:
    async def list_tools(ctx: Any, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[tool for _, tool in TOOLS.values()])

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        if params.name not in TOOLS:
            raise MCPError(types.INVALID_PARAMS, f"Unknown tool: {params.name}")
        model, _ = TOOLS[params.name]
        try:
            args = model.model_validate(params.arguments or {})
        except ValidationError as error:
            # A tool error, not a protocol error, so a model can read it and retry.
            return _text(f"Invalid arguments for {params.name}: {error}", is_error=True)
        return _run_tool(params.name, args)

    async def list_resources(ctx: Any, params: types.PaginatedRequestParams | None) -> types.ListResourcesResult:
        start = 0
        if params is not None and params.cursor is not None:
            decoded = _decode_cursor(params.cursor)
            if decoded is None:
                raise MCPError(types.INVALID_PARAMS, f"Invalid cursor: {params.cursor}")
            start = decoded
        end = min(start + RESOURCE_PAGE_SIZE, RESOURCE_COUNT)
        resources = [
            types.Resource(
                uri=f"{RESOURCE_URI_PREFIX}{i}",
                name=f"Resource {i}",
                mime_type=_resource_contents(i).mime_type,
            )
            for i in range(start + 1, end + 1)
        ]
        return types.ListResourcesResult(
            resources=resources, next_cursor=_encode_cursor(end) if end < RESOURCE_COUNT else None
        )

    async def list_resource_templates(
        ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListResourceTemplatesResult:
        return types.ListResourceTemplatesResult(
            resource_templates=[
                types.ResourceTemplate(
                    name="Static Resource",
                    uri_template=f"{RESOURCE_URI_PREFIX}{{id}}",
                    description="A static resource with a numeric ID",
                )
            ]
        )

    async def read_resource(ctx: Any, params: types.ReadResourceRequestParams) -> types.ReadResourceResult:
        uri = str(params.uri)
        resource_id = (
            _parse_resource_id(uri.removeprefix(RESOURCE_URI_PREFIX)) if uri.startswith(RESOURCE_URI_PREFIX) else None
        )
        if resource_id is None:
            raise MCPError(RESOURCE_NOT_FOUND, f"Resource not found: {uri}")
        return types.ReadResourceResult(contents=[_resource_contents(resource_id)])

    async def subscribe(ctx: Any, params: types.SubscribeRequestParams) -> types.EmptyResult:
        state: AppState = ctx.lifespan_context
        uri = str(params.uri)
        state.subscriptions.setdefault(ctx.session, set()).add(uri)
        if ctx.session.check_client_capability(types.ClientCapabilities(sampling=types.SamplingCapability())):
            # Don't hold up the subscribe response waiting for the client's answer.
            state.task_group.start_soon(_request_sampling, ctx.session, uri)
        return types.EmptyResult()

    async def unsubscribe(ctx: Any, params: types.UnsubscribeRequestParams) -> types.EmptyResult:
        state: AppState = ctx.lifespan_context
        state.subscriptions.get(ctx.session, set()).discard(str(params.uri))
        return types.EmptyResult()

    async def list_prompts(ctx: Any, params: types.PaginatedRequestParams | None) -> types.ListPromptsResult:
        return types.ListPromptsResult(prompts=PROMPTS)

    async def get_prompt(ctx: Any, params: types.GetPromptRequestParams) -> types.GetPromptResult:
        return _get_prompt(params.name, dict(params.arguments or {}))

    async def complete(ctx: Any, params: types.CompleteRequestParams) -> types.CompleteResult:
        ref, argument = params.ref, params.argument
        if isinstance(ref, types.ResourceTemplateReference):
            candidates = EXAMPLE_COMPLETIONS["resourceId"] if argument.name == "id" else []
        else:
            candidates = EXAMPLE_COMPLETIONS.get(argument.name, [])
        values = [value for value in candidates if value.startswith(argument.value)]
        return types.CompleteResult(completion=types.Completion(values=values, total=len(values), has_more=False))

    async def set_logging_level(ctx: Any, params: types.SetLevelRequestParams) -> types.EmptyResult:
        await ctx.session.send_log_message(
            level="debug", data=f"Logging level set to: {params.level}", logger="sample-mcp-server"
        )
        return types.EmptyResult()

    # The newest protocol (2026-07-28) deprecates logging, but clients on the
    # 2025 protocols still use logging/setLevel, so the server keeps serving it.
    warnings.filterwarnings("ignore", message="The logging capability is deprecated")
    return Server(
        name=SERVER_NAME,
        version=SERVER_VERSION,
        instructions=INSTRUCTIONS,
        lifespan=_lifespan,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        on_list_resources=list_resources,
        on_list_resource_templates=list_resource_templates,
        on_read_resource=read_resource,
        on_subscribe_resource=subscribe,
        on_unsubscribe_resource=unsubscribe,
        on_list_prompts=list_prompts,
        on_get_prompt=get_prompt,
        on_completion=complete,
        on_set_logging_level=set_logging_level,
    )


async def _health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def create_app(*, session_idle_timeout: float = 30 * 60, max_sessions: int = 1000):
    """The Streamable HTTP app: MCP at /mcp, liveness at /health.

    A session with no request for `session_idle_timeout` seconds is closed, and
    new sessions are refused once `max_sessions` are open, so abandoned clients
    can't grow a publicly hosted instance without limit.
    """
    return create_server().streamable_http_app(
        session_idle_timeout=session_idle_timeout,
        max_sessions=max_sessions,
        # Any host: it's deployed behind gateways and load balancers whose Host
        # header isn't localhost. (A localhost host would turn on DNS-rebinding
        # protection and reject those requests.)
        host="0.0.0.0",
        custom_starlette_routes=[Route("/health", _health, methods=["GET"])],
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if len(sys.argv) > 1 and sys.argv[1] == "stdio":
        from mcp.server.stdio import stdio_server

        async def serve_stdio() -> None:
            server = create_server()
            async with stdio_server() as (read_stream, write_stream):
                await server.run(read_stream, write_stream, server.create_initialization_options())

        anyio.run(serve_stdio)
        return

    import uvicorn

    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "3001")))


if __name__ == "__main__":
    main()
