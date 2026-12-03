"""Unit tests for WebsocketClient, AsyncWebsocketClient error paths."""

import asyncio
from typing import Any

import pytest
from _pytest.monkeypatch import MonkeyPatch
from pydantic import ValidationError

from homeassistant_api.asyncwebsocket import AsyncWebsocketClient
from homeassistant_api.errors import ReceivingError
from homeassistant_api.errors import ResponseError
from homeassistant_api.models import websocket as ws_models
from homeassistant_api.websocket import WebsocketClient


def make_sync_client() -> WebsocketClient:
    """Create a WebsocketClient without connecting."""
    return WebsocketClient("ws://localhost:8123/api/websocket", "fake_token")


def make_async_client() -> AsyncWebsocketClient:
    """Create an AsyncWebsocketClient without connecting."""
    return AsyncWebsocketClient("ws://localhost:8123/api/websocket", "fake_token")


def test_exit_without_connection() -> None:
    """Tests __exit__ raises AttributeError when used outside context manager."""
    client = make_sync_client()
    with pytest.raises(AttributeError):
        client.__exit__(None, None, None)


def test_send_without_connection() -> None:
    """Tests _send raises AttributeError when used outside context manager."""
    client = make_sync_client()
    with pytest.raises(AttributeError):
        client._send({"type": "test"})


def test_recv_without_connection() -> None:
    """Tests _recv raises AttributeError when used outside context manager."""
    client = make_sync_client()
    with pytest.raises(AttributeError):
        client._recv()


def test_handle_recv_message_without_id() -> None:
    """Tests handle_recv raises ReceivingError for messages missing an id."""
    client = make_sync_client()
    with pytest.raises(ReceivingError, match="without an id"):
        client.handle_recv({"type": "result", "success": True})


def test_parse_response_error_result() -> None:
    """Tests parse_response raises ResponseError for failed result messages."""
    client = make_sync_client()
    client._result_responses[1] = None
    with pytest.raises(ResponseError):
        client.parse_response(
            {
                "id": 1,
                "type": "result",
                "success": False,
                "error": {"code": "not_found", "message": "Entity not found"},
            },
        )


def test_parse_response_unexpected_type() -> None:
    """Tests parse_response raises ReceivingError for unknown message types."""
    client = make_sync_client()
    with pytest.raises(ReceivingError, match="unexpected message type"):
        client.parse_response({"id": 1, "type": "unknown_type"})


def test_authentication_phase_invalid_welcome(monkeypatch: MonkeyPatch) -> None:
    """Tests authentication_phase raises ResponseError on invalid welcome message."""
    client = make_sync_client()
    monkeypatch.setattr(client, "_recv", lambda: {"type": "not_auth_required"})
    with pytest.raises(
        ResponseError,
        match="Unexpected response during authentication",
    ):
        client.authentication_phase()


def test_authentication_phase_unexpected_auth_response(
    monkeypatch: MonkeyPatch,
) -> None:
    """Tests authentication_phase raises ResponseError when AuthOk.model_validate raises a non-ValidationError."""
    call_count = 0

    def fake_recv():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {"type": "auth_required", "ha_version": "2024.1.0"}
        return {"type": "auth_ok", "ha_version": "2024.1.0", "message": "unexpected"}

    client = make_sync_client()
    monkeypatch.setattr(client, "_recv", fake_recv)
    monkeypatch.setattr(client, "_send", lambda _: None)

    # Patch AuthOk.model_validate to raise a non-ValidationError exception

    def raise_runtime_error(*args: Any, **kwargs: Any):  # noqa: ARG001
        msg = "something went wrong"
        raise RuntimeError(msg)

    monkeypatch.setattr(ws_models.AuthOk, "model_validate", raise_runtime_error)

    with pytest.raises(
        ResponseError,
        match="Unexpected response during authentication",
    ):
        client.authentication_phase()


async def test_async_aexit_without_connection() -> None:
    """Tests __aexit__ raises AttributeError when used outside context manager."""
    client = make_async_client()
    with pytest.raises(AttributeError):
        await client.__aexit__(None, None, None)


async def test_async_send_without_connection() -> None:
    """Tests _async_send raises AttributeError when used outside context manager."""
    client = make_async_client()
    with pytest.raises(AttributeError):
        await client._async_send({"type": "test"})


async def test_async_recv_without_connection() -> None:
    """Tests _async_recv raises AttributeError when used outside context manager."""
    client = make_async_client()
    with pytest.raises(AttributeError):
        await client._async_recv()


async def test_async_authentication_phase_invalid_welcome(
    monkeypatch: MonkeyPatch,
) -> None:
    """Tests authentication_phase raises ResponseError on invalid welcome message."""
    client = make_async_client()

    async def fake_recv():
        return {"type": "not_auth_required"}

    monkeypatch.setattr(client, "_async_recv", fake_recv)
    with pytest.raises(
        ResponseError,
        match="Unexpected response during authentication",
    ):
        await client.authentication_phase()


async def test_async_authentication_phase_unexpected_auth_response(
    monkeypatch: MonkeyPatch,
) -> None:
    """Tests authentication_phase raises ResponseError when AuthOk.model_validate raises a non-ValidationError."""
    call_count = 0

    async def fake_recv():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {"type": "auth_required", "ha_version": "2024.1.0"}
        return {"type": "auth_ok", "ha_version": "2024.1.0", "message": "unexpected"}

    client = make_async_client()
    monkeypatch.setattr(client, "_async_recv", fake_recv)

    async def fake_send(data: Any):
        pass

    monkeypatch.setattr(client, "_async_send", fake_send)

    def raise_runtime_error(*args: Any, **kwargs: Any) -> None:  # noqa: ARG001
        msg = "something went wrong"
        raise RuntimeError(msg)

    monkeypatch.setattr(ws_models.AuthOk, "model_validate", raise_runtime_error)

    with pytest.raises(
        ResponseError,
        match="Unexpected response during authentication",
    ):
        await client.authentication_phase()


# ── AsyncWebsocketClient dispatch: per-request inboxes ──────────────────────


def make_async_client_with_replies(
    monkeypatch: MonkeyPatch,
    replies: dict[str, list[dict[str, Any]]],
) -> AsyncWebsocketClient:
    """
    Create an AsyncWebsocketClient whose sends are answered immediately.

    Each sent message of a type in ``replies`` gets those messages dispatched,
    with its id filled in, before ``_async_send`` returns: the fastest a reply
    can possibly arrive from the reader task.
    """
    client = make_async_client()

    async def fake_send(data: dict[str, Any]) -> None:
        for reply in replies.get(data["type"], []):
            client._dispatch({**reply, "id": data["id"]})

    monkeypatch.setattr(client, "_async_send", fake_send)
    return client


RESULT_OK = {"type": "result", "success": True, "result": None}
TEMPLATE_EVENT = {"type": "event", "event": {"result": "on", "listeners": {}}}


async def test_async_reply_before_send_returns(monkeypatch: MonkeyPatch) -> None:
    """A reply dispatched before send() returns still reaches its caller."""
    client = make_async_client_with_replies(monkeypatch, {"get_config": [RESULT_OK]})
    msg_id = await client.send("get_config")
    resp = await client.recv_result(msg_id)
    assert resp.id == msg_id
    assert msg_id not in client._inboxes  # single-shot request is released


async def test_async_ping_reply_before_send_returns(monkeypatch: MonkeyPatch) -> None:
    """A pong dispatched before send() returns completes the ping."""
    client = make_async_client_with_replies(monkeypatch, {"ping": [{"type": "pong"}]})
    pong = await client.recv_ping(await client.send("ping"))
    assert pong.end is not None
    assert pong.end >= pong.start
    assert not client._inboxes
    assert not client._ping_starts


async def test_async_streaming_keeps_inbox_until_unsubscribe(
    monkeypatch: MonkeyPatch,
) -> None:
    """A subscription receives its result, then events, until unsubscribed."""
    client = make_async_client_with_replies(
        monkeypatch,
        {
            "render_template": [RESULT_OK, TEMPLATE_EVENT],
            "unsubscribe_events": [RESULT_OK],
        },
    )
    msg_id = await client.send("render_template", template="{{ 1 }}")
    await client.recv_result(msg_id)
    event = await client.recv_event(msg_id)
    assert event.id == msg_id
    assert msg_id in client._inboxes
    await client._async_unsubscribe(msg_id)
    assert not client._inboxes
    assert not client._streaming_ids


async def test_async_responses_route_by_id(monkeypatch: MonkeyPatch) -> None:
    """Each waiter gets only its own response, whatever order they arrive in."""
    client = make_async_client_with_replies(monkeypatch, {})
    first = await client.send("get_config")
    second = await client.send("get_states")
    waiters = [asyncio.create_task(client.recv_result(i)) for i in (first, second)]
    await asyncio.sleep(0)
    client._dispatch({**RESULT_OK, "id": second, "result": "second"})
    client._dispatch({**RESULT_OK, "id": first, "result": "first"})
    results = [r.result for r in await asyncio.gather(*waiters)]
    assert results == ["first", "second"]


async def test_async_failed_result_raises_for_its_owner_only(
    monkeypatch: MonkeyPatch,
) -> None:
    """A failed result raises in its own waiter and leaves other waiters alone."""
    client = make_async_client_with_replies(monkeypatch, {})
    failing = await client.send("get_config")
    other = await client.send("get_states")
    client._dispatch(
        {
            "id": failing,
            "type": "result",
            "success": False,
            "error": {"code": "not_found", "message": "nope"},
        },
    )
    with pytest.raises(ResponseError, match="not_found"):
        await client.recv(failing)
    assert failing not in client._inboxes
    assert other in client._inboxes
    assert client._fatal_error is None


async def test_async_fatal_error_reaches_every_waiter(
    monkeypatch: MonkeyPatch,
) -> None:
    """A connection-level error fails pending and later recv() calls."""
    client = make_async_client_with_replies(monkeypatch, {})
    ids = [await client.send("get_config"), await client.send("get_states")]
    waiters = [asyncio.create_task(client.recv(i)) for i in ids]
    await asyncio.sleep(0)
    client._dispatch({"type": "result", "success": True})  # no id: protocol error
    for waiter in waiters:
        with pytest.raises(ReceivingError, match="without an id"):
            await waiter
    with pytest.raises(ReceivingError, match="without an id"):
        await client.recv(ids[0])


async def test_async_message_for_unknown_id_is_dropped(
    monkeypatch: MonkeyPatch,
) -> None:
    """A late event for a cancelled subscription is dropped, not stored."""
    client = make_async_client_with_replies(monkeypatch, {})
    client._dispatch({**TEMPLATE_EVENT, "id": 99})
    assert not client._inboxes
    assert client._fatal_error is None


async def test_async_recv_unknown_id_raises() -> None:
    """recv() for an id with no pending request raises instead of hanging."""
    client = make_async_client()
    with pytest.raises(ReceivingError, match="No pending request"):
        await client.recv(42)


async def test_async_cancelled_recv_releases_request(monkeypatch: MonkeyPatch) -> None:
    """A recv() cancelled by a timeout releases its request's state."""
    client = make_async_client_with_replies(monkeypatch, {})
    msg_id = await client.send("ping")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await client.recv_ping(msg_id)
    assert not client._inboxes
    assert not client._ping_starts


async def test_async_cancelled_recv_keeps_subscription(
    monkeypatch: MonkeyPatch,
) -> None:
    """A cancelled recv() on a subscription leaves it for unsubscribe to release."""
    client = make_async_client_with_replies(monkeypatch, {})
    msg_id = await client.send("subscribe_events")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await client.recv(msg_id)
    assert msg_id in client._inboxes


async def test_async_aexit_fails_pending_recv(monkeypatch: MonkeyPatch) -> None:
    """Closing the client wakes pending recv() calls instead of leaving them hanging."""

    class FakeWs:
        async def next_payload(self) -> None:
            await asyncio.Event().wait()  # no message ever arrives

        async def close(self) -> None:
            pass

    class FakeSession:
        async def __aexit__(self, *args: object) -> None:
            pass

    client = make_async_client_with_replies(monkeypatch, {})
    client._ws = FakeWs()  # type: ignore[assignment]
    client._session = FakeSession()  # type: ignore[assignment]
    client._reader_task = asyncio.create_task(client._reader_loop())
    msg_id = await client.send("get_config")
    waiter = asyncio.create_task(client.recv(msg_id))
    await asyncio.sleep(0)
    await client.__aexit__(None, None, None)
    with pytest.raises(ReceivingError, match="client closed"):
        await waiter


async def test_async_reader_stops_after_fatal_message(monkeypatch: MonkeyPatch) -> None:
    """The reader stops at a connection-fatal message instead of reading on."""
    messages = [{"type": "result", "success": True}, {**RESULT_OK, "id": 1}]
    client = make_async_client()

    async def fake_recv() -> dict[str, Any]:
        return messages.pop(0)

    monkeypatch.setattr(client, "_async_recv", fake_recv)
    await client._reader_loop()
    assert isinstance(client._fatal_error, ReceivingError)
    assert len(messages) == 1  # the message after the fatal one was never read


async def test_async_listen_body_error_releases_subscription(
    monkeypatch: MonkeyPatch,
) -> None:
    """If a listen_events body raises, the subscription's state is released."""
    client = make_async_client_with_replies(
        monkeypatch,
        {"subscribe_events": [RESULT_OK]},
    )

    async def listen_and_fail() -> None:
        async with client.listen_events("test_event"):
            msg = "boom"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="boom"):
        await listen_and_fail()
    assert not client._inboxes
    assert not client._streaming_ids


async def test_async_bad_event_keeps_subscription(monkeypatch: MonkeyPatch) -> None:
    """A malformed event raises once; the subscription keeps receiving."""
    client = make_async_client_with_replies(monkeypatch, {"subscribe_trigger": []})
    msg_id = await client.send("subscribe_trigger")
    client._dispatch({"id": msg_id, "type": "event", "event": "not an event"})
    client._dispatch({**TEMPLATE_EVENT, "id": msg_id})
    with pytest.raises(ValidationError):
        await client.recv(msg_id)
    event = await client.recv_event(msg_id)
    assert event.id == msg_id
    assert msg_id in client._inboxes


async def test_async_failed_send_releases_request(monkeypatch: MonkeyPatch) -> None:
    """If sending the payload fails, no state is kept for the request."""
    client = make_async_client()

    async def failing_send(data: dict[str, Any]) -> None:  # noqa: ARG001
        msg = "socket gone"
        raise ConnectionError(msg)

    monkeypatch.setattr(client, "_async_send", failing_send)
    with pytest.raises(ConnectionError, match="socket gone"):
        await client.send("ping")
    assert not client._inboxes
    assert not client._ping_starts
