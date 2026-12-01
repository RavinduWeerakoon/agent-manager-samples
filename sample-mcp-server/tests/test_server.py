"""End-to-end checks over real Streamable HTTP: the MCP SDK's own client for
the current protocol, and raw 2025-06-18 requests for the handshake era."""

import base64
import json
import time

import httpx
import pytest
from mcp import Client
from mcp.types import PromptReference, ResourceTemplateReference

from conftest import LegacySession, serve
from server import RESOURCE_COUNT, RESOURCE_PAGE_SIZE, SERVER_NAME

pytestmark = pytest.mark.anyio

ORDER = {
    "quantity": 2,
    "customerName": "Ada",
    "deliveryAddress": "1 Main St",
    "creditCardNumber": "4111111111111111",
}


def text(result) -> str:
    return result.content[0].text


async def test_tools(base_url):
    async with Client(f"{base_url}/mcp") as client:
        tools = (await client.list_tools()).tools
        assert [t.name for t in tools] == ["echo", "add", "viewPizzaMenu", "orderPizza"]
        assert all(t.input_schema["type"] == "object" for t in tools)

        assert text(await client.call_tool("echo", {"message": "hi"})) == "Echo: hi"
        assert text(await client.call_tool("add", {"a": 2, "b": 3})) == "The sum of 2 and 3 is 5."
        assert text(await client.call_tool("add", {"a": 1.5, "b": 2})) == "The sum of 1.5 and 2 is 3.5."

        menu = json.loads(text(await client.call_tool("viewPizzaMenu", {})))
        assert len(menu) == 10 and any(p["name"] == "Garden Fresh" for p in menu)


async def test_bad_arguments_are_a_tool_error(base_url):
    async with Client(f"{base_url}/mcp") as client:
        result = await client.call_tool("add", {"a": "two"})
        assert result.is_error


async def test_order_pizza(base_url):
    async with Client(f"{base_url}/mcp") as client:
        result = await client.call_tool("orderPizza", {"pizzaType": "garden fresh", **ORDER})
        assert not result.is_error
        order = json.loads(text(result))
        assert order["message"] == "Order placed successfully for 2 Garden Fresh pizza(s)."
        assert order["total"] == "41.98"
        assert len(order["orderId"]) == 36
        assert "4111" not in text(result)

        missing = await client.call_tool("orderPizza", {"pizzaType": "Pineapple Supreme", **ORDER})
        assert missing.is_error and "not on the menu" in text(missing)


async def test_resources_page_ten_at_a_time(base_url):
    async with Client(f"{base_url}/mcp") as client:
        uris, cursor, pages = [], None, 0
        while True:
            page = await client.list_resources(cursor=cursor)
            assert len(page.resources) <= RESOURCE_PAGE_SIZE
            uris += [str(r.uri) for r in page.resources]
            pages += 1
            cursor = page.next_cursor
            if cursor is None:
                break
        assert pages == RESOURCE_COUNT // RESOURCE_PAGE_SIZE
        assert len(set(uris)) == RESOURCE_COUNT
        assert uris[0] == "test://static/resource/1"


async def test_invalid_cursor(base_url):
    async with Client(f"{base_url}/mcp") as client:
        with pytest.raises(Exception, match="Invalid cursor"):
            await client.list_resources(cursor="not-a-cursor")


async def test_read_resources(base_url):
    async with Client(f"{base_url}/mcp") as client:
        odd = await client.read_resource("test://static/resource/1")
        assert odd.contents[0].text == "Resource 1: This is a plaintext resource"
        even = await client.read_resource("test://static/resource/2")
        assert base64.b64decode(even.contents[0].blob).decode() == "Resource 2: This is a base64 blob"
        with pytest.raises(Exception, match="not found"):
            await client.read_resource("test://static/resource/101")
        templates = (await client.list_resource_templates()).resource_templates
        assert templates[0].uri_template == "test://static/resource/{id}"


async def test_prompts(base_url):
    async with Client(f"{base_url}/mcp") as client:
        prompts = (await client.list_prompts()).prompts
        assert [p.name for p in prompts] == ["simple_prompt", "complex_prompt", "resource_prompt"]

        complex_prompt = await client.get_prompt("complex_prompt", {"temperature": "0.7", "style": "formal"})
        assert complex_prompt.messages[2].content.type == "image"

        embedded = await client.get_prompt("resource_prompt", {"resourceId": "4"})
        assert embedded.messages[1].content.type == "resource"

        with pytest.raises(Exception, match="Invalid resourceId"):
            await client.get_prompt("resource_prompt", {"resourceId": "0"})


async def test_completions(base_url):
    async with Client(f"{base_url}/mcp") as client:
        style = await client.complete(
            PromptReference(type="ref/prompt", name="complex_prompt"), {"name": "style", "value": "f"}
        )
        assert style.completion.values == ["formal", "friendly"]
        resource_id = await client.complete(
            ResourceTemplateReference(type="ref/resource", uri="test://static/resource/{id}"),
            {"name": "id", "value": ""},
        )
        assert resource_id.completion.values == ["1", "2", "3", "4", "5"]


def test_legacy_handshake_identifies_the_server(legacy):
    result = legacy.initialize_result
    assert result["serverInfo"]["name"] == SERVER_NAME
    assert "Easter egg" in result["instructions"]
    capabilities = result["capabilities"]
    assert {"tools", "prompts", "logging", "completions"} <= set(capabilities)
    assert capabilities["resources"]["subscribe"] is True


def test_legacy_lists_match_the_probe(legacy):
    """What a 2025-06-18 client such as the Agent Manager probe sees."""
    assert len(legacy.request("tools/list")["result"]["tools"]) == 4
    resources = legacy.request("resources/list")["result"]
    assert len(resources["resources"]) == 10 and resources["nextCursor"]
    assert len(legacy.request("prompts/list")["result"]["prompts"]) == 3


def test_legacy_logging_and_subscriptions(legacy):
    assert legacy.request("logging/setLevel", {"level": "warning"})["result"] == {}
    uri = {"uri": "test://static/resource/1"}
    assert legacy.request("resources/subscribe", uri)["result"] == {}
    assert legacy.request("resources/unsubscribe", uri)["result"] == {}


def test_health(base_url):
    response = httpx.get(f"{base_url}/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_requests_without_or_with_unknown_session(base_url):
    headers = LegacySession.HEADERS
    tools_list = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    no_session = httpx.post(f"{base_url}/mcp", json=tools_list, headers=headers)
    assert no_session.status_code == 400
    unknown = httpx.post(
        f"{base_url}/mcp",
        json=tools_list,
        headers={**headers, "mcp-session-id": "nope", "mcp-protocol-version": "2025-06-18"},
    )
    assert unknown.status_code == 404


def test_delete_ends_the_session(legacy):
    response = legacy.http.delete(
        legacy.url, headers={"mcp-session-id": legacy.session_id, "mcp-protocol-version": "2025-06-18"}
    )
    assert response.status_code == 200
    assert legacy.post({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}).status_code == 404


def test_idle_sessions_expire():
    with serve(session_idle_timeout=0.3) as url:
        session = LegacySession(url)
        try:
            assert len(session.request("tools/list")["result"]["tools"]) == 4
            time.sleep(1)
            assert session.post({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}).status_code == 404
        finally:
            session.close()


def test_session_limit():
    with serve(max_sessions=1) as url:
        first = LegacySession(url)
        try:
            with pytest.raises(httpx.HTTPStatusError) as refused:
                LegacySession(url)
            assert refused.value.response.status_code == 503
        finally:
            first.close()
