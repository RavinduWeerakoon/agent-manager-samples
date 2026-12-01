# Sample MCP Server

A small MCP server for trying out MCP proxies in WSO2 Agent Manager without
standing up a server of your own. It exercises the main parts of the MCP
protocol (tools, resources, prompts, completions, logging and subscriptions)
around a pizza-ordering scenario. It needs no authentication.

It's meant to be deployed as the server behind the **Try with Sample URL**
button on Agent Manager's MCP proxy create page.

It's adapted from the MCP [`everything`](https://github.com/modelcontextprotocol/servers)
reference server and keeps its MIT license (see [LICENSE](./LICENSE)).

## What it serves

### Tools

| Tool            | Input                                                                          | Returns                                          |
| --------------- | ------------------------------------------------------------------------------ | ------------------------------------------------ |
| `echo`          | `message` (string)                                                             | `Echo: <message>`                                |
| `add`           | `a`, `b` (numbers)                                                             | The sum, as text                                 |
| `viewPizzaMenu` | none                                                                           | The menu as JSON                                 |
| `orderPizza`    | `pizzaType`, `quantity`, `customerName`, `deliveryAddress`, `creditCardNumber` | JSON with `message`, `orderId` and `total`       |

`viewPizzaMenu` and `orderPizza` form a two-step flow: list the menu, then order
from it. `orderPizza` matches `pizzaType` against the menu, ignoring case, and
returns a tool error for anything not on it.

`creditCardNumber` is there on purpose, as sensitive input for trying PII
guardrails on a proxy. The server never stores, logs or returns it. Use a test
number such as `4111111111111111`.

Bad arguments come back as a tool error (`isError: true`), which a model can
read and correct, not as a protocol error.

### Resources

100 resources at `test://static/resource/{id}`. Odd IDs are plain text and
even IDs are a base64 blob. `resources/list` returns 10 at a time with a
`nextCursor`, so it's useful for checking that a client or proxy follows
pagination. The `{id}` template is listed too, with completion for its values.

Subscribing to a resource sends a `notifications/resources/updated` for it every
10 seconds. If the client supports sampling, subscribing also sends it a
sampling request.

### Prompts

| Prompt            | Arguments                                 | Returns                                          |
| ----------------- | ----------------------------------------- | ------------------------------------------------ |
| `simple_prompt`   | none                                      | One text message                                 |
| `complex_prompt`  | `temperature` (required), `style`         | Text messages plus an image                      |
| `resource_prompt` | `resourceId` (required, 1-100)            | A message with the resource embedded             |

Prompt arguments have completions: try `style` with `f`.

### Server instructions

The initialize result carries server instructions with an easter egg. Ask a
model connected through your proxy about its server instructions. If the client
passes them on, it answers with a message saying so.

## Run it

You need Python 3.10 or later.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python server.py
```

It serves Streamable HTTP at `http://localhost:3001/mcp`. Set `PORT` to change
the port. `GET /health` is a liveness check.

To serve one client over stdio instead, run `python server.py stdio`.

Or with Docker:

```bash
docker build -t sample-mcp-server .
docker run --rm -p 3001:3001 sample-mcp-server
```

### Check it

[MCP Inspector](https://github.com/modelcontextprotocol/inspector) gives you a
UI for every feature above:

```bash
npx @modelcontextprotocol/inspector
```

Choose **Streamable HTTP** and connect to `http://localhost:3001/mcp`.

## Use it in Agent Manager

1. Go to **MCP Proxies** and create one.
2. Add an endpoint and click **Try with Sample URL**, or paste the URL of
   your own deployment of this server.
3. Agent Manager fetches the server's details and shows its tools, resources
   and prompts.

Agent Manager fetches the URL from its own backend, so the server has to be
reachable from there. A local `localhost` URL works only if Agent Manager runs
on the same machine.

## Deploy it

The Dockerfile builds an image that runs as a non-root user (UID 10014) and
listens on port 3001. Deploy it anywhere that runs containers, and expose
`POST`, `GET` and `DELETE` on `/mcp`, because MCP sessions use all three.

### Limits

Each client session is held in memory:

- A session with no request for 30 minutes is closed. Its client gets a
  `404` on the next request, which tells it to initialize a new session.
- Once 1,000 sessions are open, new ones get a `503`.

Sessions don't survive a restart and aren't shared between replicas. Run one
replica, or route each session to the same replica.

### Protocol versions

It serves both the 2025 protocol versions, which start with an `initialize`
handshake, and 2026-07-28. Logging levels and `resources/subscribe` exist only
in the 2025 versions; everything else works on both.

## Test

```bash
pip install -r requirements-dev.txt
python -m pytest tests
```

The tests start the server on a free port and exercise every feature above:
through the MCP SDK's own client, through raw 2025-06-18 requests, and for the
session limits.
