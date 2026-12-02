"""The tools, through the SDK's in-memory client, and the bearer-token wrapper.

    uv run pytest
"""
from __future__ import annotations

import mcp_types as types
import pytest
from mcp import Client

import server

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def answering(*answers):
    """An elicitation callback that gives the answers in order and records the requests."""
    queue = list(answers)
    seen = []

    async def callback(context, params):
        seen.append(params)
        action, content = queue.pop(0)
        return types.ElicitResult(action=action, content=content)

    callback.seen = seen
    return callback


async def call(name, arguments, callback=None):
    async with Client(server.server, elicitation_callback=callback) as client:
        result = await client.call_tool(name, arguments)
    assert not result.is_error, result
    return result.content[0].text


async def test_lists_the_three_tools():
    async with Client(server.server) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
    assert names == {"echo", "book_table", "link_account"}


async def test_echo():
    assert await call("echo", {"text": "hello"}) == "hello"


DETAILS = {"booking_date": "2026-12-24", "party_size": 4, "seating": "indoor"}


async def test_booking_accepted_and_confirmed():
    cb = answering(("accept", DETAILS), ("accept", {"confirm": True}))
    text = await call("book_table", {"restaurant": "Luna"}, cb)
    assert text.startswith("Booked Luna on 2026-12-24 for 4 guests (indoor).")
    assert "Booking details for Luna" in cb.seen[0].message
    assert "Book Luna on 2026-12-24" in cb.seen[1].message


async def test_booking_details_declined():
    text = await call("book_table", {"restaurant": "Luna"}, answering(("decline", None)))
    assert text == "Booking at Luna not made: user declined the details form."


async def test_booking_not_confirmed():
    cb = answering(("accept", DETAILS), ("accept", {"confirm": False}))
    assert await call("book_table", {"restaurant": "Luna"}, cb) == "Booking at Luna not made: user chose not to confirm."


async def test_booking_confirmation_cancelled():
    cb = answering(("accept", DETAILS), ("cancel", None))
    assert await call("book_table", {"restaurant": "Luna"}, cb) == "Booking at Luna not made: user cancelled the confirmation."


async def test_link_account_sends_a_url():
    cb = answering(("accept", None))
    text = await call("link_account", {"service": "GitHub"}, cb)
    assert text.startswith("GitHub account linked")
    assert cb.seen[0].url.startswith("https://example.com/connect/GitHub?state=")


# ---------------------------------------------------------------- BearerAuth


async def _invoke(app, headers):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app({"type": "http", "method": "POST", "path": "/mcp", "headers": headers}, receive, send)
    return sent


async def test_bearer_auth_refuses_a_missing_or_wrong_token():
    async def inner(scope, receive, send):  # pragma: no cover - must not be reached
        raise AssertionError("request reached the app")

    app = server.BearerAuth(inner, "s3cret")
    for headers in ([], [(b"authorization", b"Bearer wrong")]):
        sent = await _invoke(app, headers)
        assert sent[0]["status"] == 401
        assert (b"www-authenticate", b'Bearer realm="mcp"') in sent[0]["headers"]


async def test_bearer_auth_passes_the_right_token_through():
    reached = []

    async def inner(scope, receive, send):
        reached.append(scope["path"])

    await _invoke(server.BearerAuth(inner, "s3cret"), [(b"authorization", b"Bearer s3cret")])
    assert reached == ["/mcp"]


def test_create_app_wraps_only_with_a_token():
    assert not isinstance(server.create_app(), server.BearerAuth)
    assert isinstance(server.create_app("0.0.0.0", "t", ["mcp.example.com"]), server.BearerAuth)
