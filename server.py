"""A Streamable HTTP MCP server starter for Teltaq: plain tools, form elicitation and URL elicitation.

Run locally:   python server.py                       (http://127.0.0.1:8765/mcp)
Run in Docker: docker build -t mcp-sample . && docker run -p 8765:8765 -e MCP_TOKEN=... mcp-sample

Tools
-----
* ``echo``         plain tool, no elicitation.
* ``book_table``   asks for booking details in a form, then for a yes / no confirmation;
                   answers differently for accept, decline and cancel.
* ``link_account`` URL-mode elicitation: the user opens a link, then presses Done.

Settings (environment variables)
--------------------------------
* ``MCP_TOKEN``          when set, every request needs ``Authorization: Bearer <MCP_TOKEN>``.
                         Set it whenever the server is reachable from the internet.
* ``MCP_ALLOWED_HOSTS``  comma-separated ``Host`` values to accept when bound to a public
                         interface, e.g. ``mcp.example.com,mcp.example.com:443``.
* ``PORT``               port to listen on (default 8765; most hosting platforms set it).

``book_table`` uses the SDK's resolver API (``Resolve`` + ``Elicit``), which works whichever
protocol version the client negotiates. ``link_account`` builds the URL-mode request itself,
because the resolver renders form mode only.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import os
import sys
import uuid
from datetime import date
from typing import Annotated, Any, Awaitable, Callable, Literal, MutableMapping, Optional

from mcp.server.mcpserver import (
    AcceptedElicitation,
    Context,
    Elicit,
    ElicitationResult,
    MCPServer,
)
from mcp.server.mcpserver.resolve import Resolve
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ElicitRequest, ElicitRequestURLParams, InputRequiredResult
from pydantic import BaseModel, Field

server = MCPServer(
    "teltaq-mcp-http-sample",
    instructions="A sample server: echo text, book a restaurant table (asks the user for details), link an account.",
)


# ---------------------------------------------------------------- echo


@server.tool()
async def echo(text: str) -> str:
    """Echo the given text back unchanged."""
    return text


# ---------------------------------------------------------------- book_table


class BookingDetails(BaseModel):
    booking_date: date = Field(description="Date of the booking (YYYY-MM-DD)")
    party_size: int = Field(ge=1, le=12, description="Number of guests (1-12)")
    seating: Literal["indoor", "outdoor", "bar"] = Field(description="Seating preference")
    notes: Optional[str] = Field(default=None, max_length=200, description="Anything else?")


class Confirmation(BaseModel):
    confirm: bool = Field(description="Confirm this booking?")


_PAST = {"decline": "declined", "cancel": "cancelled"}


def ask_details(restaurant: str) -> Elicit[BookingDetails]:
    return Elicit(f"Booking details for {restaurant}", BookingDetails)


def ask_confirm(
    restaurant: str,
    details: Annotated[ElicitationResult[BookingDetails], Resolve(ask_details)],
) -> Elicit[Confirmation] | Confirmation:
    # Ask for confirmation only once the details were given; a declined or cancelled
    # details form skips it (the tool reports why).
    if not isinstance(details, AcceptedElicitation):
        return Confirmation(confirm=False)
    d = details.data
    return Elicit(f"Book {restaurant} on {d.booking_date} for {d.party_size} ({d.seating})?", Confirmation)


@server.tool()
async def book_table(
    restaurant: str,
    details: Annotated[ElicitationResult[BookingDetails], Resolve(ask_details)],
    confirmation: Annotated[ElicitationResult[Confirmation], Resolve(ask_confirm)],
) -> str:
    """Book a table at a restaurant. Asks the user for date, party size and seating."""
    if not isinstance(details, AcceptedElicitation):
        return f"Booking at {restaurant} not made: user {_PAST[details.action]} the details form."
    if not isinstance(confirmation, AcceptedElicitation):
        return f"Booking at {restaurant} not made: user {_PAST[confirmation.action]} the confirmation."
    if not confirmation.data.confirm:
        return f"Booking at {restaurant} not made: user chose not to confirm."
    d = details.data
    ref = uuid.uuid4().hex[:8].upper()
    notes = f" Notes: {d.notes}." if d.notes else ""
    return f"Booked {restaurant} on {d.booking_date} for {d.party_size} guests ({d.seating}). Reference {ref}.{notes}"


# ---------------------------------------------------------------- link_account


_LINK_KEY = "link"


def _link_url(service: str, elicitation_id: str) -> str:
    # A real server would send the user to its own authorisation page here.
    return f"https://example.com/connect/{service}?state={elicitation_id}"


def _link_outcome(service: str, elicitation_id: str, action: str) -> str:
    if action == "accept":
        return f"{service} account linked (elicitation {elicitation_id})."
    return f"{service} account not linked: user {_PAST.get(action, action)}."


@server.tool()
async def link_account(service: str, ctx: Context) -> str | InputRequiredResult:
    """Link a third-party account by sending the user to an authorisation page."""
    message = f"Open the link to connect your {service} account, then click Done."

    # Older protocol versions: a request in the middle of the call.
    if (ctx.protocol_version or "") < "2026-07-28":
        elicitation_id = uuid.uuid4().hex
        result = await ctx.elicit_url(message, url=_link_url(service, elicitation_id), elicitation_id=elicitation_id)
        return _link_outcome(service, elicitation_id, result.action)

    # 2026-07-28 and later: return InputRequiredResult; the client calls again with the answer,
    # and the elicitation id comes back in request_state.
    responses = ctx.input_responses or {}
    if ctx.request_state and _LINK_KEY in responses:
        response = responses[_LINK_KEY]
        return _link_outcome(service, ctx.request_state, getattr(response, "action", "cancel"))

    elicitation_id = uuid.uuid4().hex
    return InputRequiredResult(
        input_requests={
            _LINK_KEY: ElicitRequest(
                params=ElicitRequestURLParams(message=message, url=_link_url(service, elicitation_id), elicitation_id=elicitation_id)
            )
        },
        request_state=elicitation_id,
    )


# ---------------------------------------------------------------- HTTP app

ASGIApp = Callable[[MutableMapping[str, Any], Callable[[], Awaitable[Any]], Callable[[Any], Awaitable[None]]], Awaitable[None]]


class BearerAuth:
    """ASGI middleware: refuse HTTP requests without ``Authorization: Bearer <token>``."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            given = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"application/json"), (b"www-authenticate", b'Bearer realm="mcp"')]})
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
        await self.app(scope, receive, send)


LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def create_app(host: str = "127.0.0.1", token: Optional[str] = None, allowed_hosts: Optional[list[str]] = None) -> ASGIApp:
    """The Starlette app the SDK builds for Streamable HTTP at ``/mcp``, with optional bearer auth."""
    security = None
    if host not in LOCAL_HOSTS:
        # Bound to a public interface: the SDK's DNS-rebinding guard only accepts local Host
        # headers, so list the public names, or switch the guard off when none are given.
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=bool(allowed_hosts),
            allowed_hosts=allowed_hosts or [],
            allowed_origins=[],
        )
    app: ASGIApp = server.streamable_http_app(host=host, transport_security=security)
    return BearerAuth(app, token) if token else app


def main() -> None:
    import anyio
    import uvicorn

    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to accept connections from other machines")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    args = parser.parse_args()

    token = os.environ.get("MCP_TOKEN") or None
    allowed = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if args.host not in LOCAL_HOSTS and not token:
        print("Warning: listening on a public interface without MCP_TOKEN; anyone who can reach it can call the tools.",
              file=sys.stderr)

    app = create_app(args.host, token, allowed)
    print(f"MCP sample server on http://{args.host}:{args.port}/mcp  (auth: {'bearer token' if token else 'none'})")

    # On Windows the default Proactor loop logs a noisy ConnectionResetError whenever a client
    # drops a streamed response early; the selector loop closes those sockets quietly.
    backend_options = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="info", proxy_headers=True)
    anyio.run(uvicorn.Server(config).serve, backend_options=backend_options)


if __name__ == "__main__":
    main()
