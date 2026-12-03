from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import TYPE_CHECKING
from typing import Any

from niquests import AsyncSession
from pydantic import ValidationError
from typing_extensions import Self

from homeassistant_api.basewebsocket import BaseWebsocketClient
from homeassistant_api.errors import ReceivingError
from homeassistant_api.errors import ResponseError
from homeassistant_api.errors import UnauthorizedError
from homeassistant_api.models import AsyncDomain
from homeassistant_api.models import AsyncEntity
from homeassistant_api.models import AsyncGroup
from homeassistant_api.models import ConfigEntry
from homeassistant_api.models import ConfigEntryEvent
from homeassistant_api.models import ConfigSubEntry
from homeassistant_api.models import History
from homeassistant_api.models import State
from homeassistant_api.models.config_entries import DisableEnableResult
from homeassistant_api.models.config_entries import FlowResult
from homeassistant_api.models.entity_registry import EntityRegistryEntry
from homeassistant_api.models.entity_registry import EntityRegistryEntryExtended
from homeassistant_api.models.entity_registry import EntityRegistryUpdateParams
from homeassistant_api.models.entity_registry import EntityRegistryUpdateResult
from homeassistant_api.models.states import Context
from homeassistant_api.models.websocket import AuthInvalid
from homeassistant_api.models.websocket import AuthOk
from homeassistant_api.models.websocket import AuthRequired
from homeassistant_api.models.websocket import EventResponse
from homeassistant_api.models.websocket import FiredEvent
from homeassistant_api.models.websocket import FiredTrigger
from homeassistant_api.models.websocket import PingResponse
from homeassistant_api.models.websocket import ResultResponse
from homeassistant_api.models.websocket import TemplateEvent
from homeassistant_api.utils import prepare_entity_id

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from collections.abc import Generator
    from datetime import datetime
    from types import TracebackType

    from urllib3.contrib.webextensions._async.protocol import AsyncExtensionFromHTTP

logger = logging.getLogger(__name__)

# What the reader task can hand to a waiting recv(): a response, or the error to raise.
_Inbound = ResultResponse | EventResponse | PingResponse | BaseException

# Commands whose id keeps receiving events after its result, until unsubscribed.
_STREAMING_COMMANDS = frozenset(
    {
        "config_entries/subscribe",
        "render_template",
        "subscribe_events",
        "subscribe_trigger",
    },
)


class AsyncWebsocketClient(BaseWebsocketClient):
    _session: AsyncSession
    _ws: AsyncExtensionFromHTTP
    _reader_task: asyncio.Task[None]

    def __init__(
        self,
        api_url: str,
        token: str,
        *,
        max_size: int = 2**24,
        session: AsyncSession | None = None,
    ) -> None:
        super().__init__(api_url, token, max_size=max_size)
        self._session = session if session is not None else AsyncSession()
        # One inbox per pending request id. The reader task puts each response
        # (or the error for it) in its owner's inbox, so a message only wakes
        # the task waiting on that id.
        self._inboxes: dict[int, asyncio.Queue[_Inbound]] = {}
        self._streaming_ids: set[int] = set()
        self._ping_starts: dict[int, int] = {}
        self._fatal_error: BaseException | None = None

    async def __aenter__(self) -> Self:
        # Start clean if this instance is re-entered after an earlier connection.
        self._inboxes.clear()
        self._streaming_ids.clear()
        self._ping_starts.clear()
        self._fatal_error = None
        await self._session.__aenter__()
        resp = await self._session.get(self.api_url)
        resp.raise_for_status()
        if resp.extension is None:
            msg = "Server did not upgrade to WebSocket"
            raise ReceivingError(msg)
        self._ws = resp.extension
        # Authenticate before starting the reader task: these messages have no "id"
        # and aren't dispatched through it, so nothing else may read the socket yet.
        okay = await self.authentication_phase()
        logger.info("Authenticated with Home Assistant (%s)", okay.ha_version)
        self._reader_task = asyncio.create_task(self._reader_loop())
        await self.supported_features_phase()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._reader_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._reader_task
        if self._fatal_error is None:
            # Nothing will be read any more: wake every pending recv() instead of
            # leaving it waiting forever.
            self._fail_all(ReceivingError("WebSocket client closed"))
        await self._ws.close()
        del self._ws
        await self._session.__aexit__(exc_type, exc_value, traceback)

    async def _reader_loop(self) -> None:
        """
        Continuously read messages off the socket and dispatch them by id.

        This is the only task allowed to touch the socket directly, so reads can
        never interleave or starve a waiting `recv()` call.
        """
        while True:
            try:
                data = await self._async_recv()
            except Exception as e:  # noqa: BLE001
                # No message id is available yet, so there's no single owner to
                # blame this on: the connection is dead for every pending recv().
                self._fail_all(e)
                return
            self._dispatch(data)
            if self._fatal_error is not None:
                return  # a protocol error in that message: the connection is unusable

    def _dispatch(self, data: dict[str, Any]) -> None:
        """Hand a received message to `handle_recv`, routing any failure to its owner."""
        try:
            self.handle_recv(data)
        except Exception as e:  # noqa: BLE001
            data_id = data.get("id")
            if not isinstance(data_id, int):
                self._fail_all(e)
            elif (inbox := self._inboxes.get(data_id)) is not None:
                # The message carried its own id, so only the caller waiting
                # on that id needs to see the failure.
                inbox.put_nowait(e)
            else:
                logger.warning(
                    "Dropping error for unknown message id %s: %s",
                    data_id,
                    e,
                )

    def _fail_all(self, error: BaseException) -> None:
        """Fail every pending recv(), and every later one, with a connection-level error."""
        self._fatal_error = error
        for inbox in self._inboxes.values():
            inbox.put_nowait(error)

    def _deliver(self, msg_id: int, item: _Inbound) -> None:
        """Put a response in the inbox of the request it answers."""
        inbox = self._inboxes.get(msg_id)
        if inbox is None:
            # e.g. an event still in flight when its subscription was cancelled
            logger.debug("Dropping message for id %s with no pending request", msg_id)
            return
        inbox.put_nowait(item)

    def _forget(self, msg_id: int) -> None:
        """Release everything held for a request that will get no more responses."""
        self._inboxes.pop(msg_id, None)
        self._streaming_ids.discard(msg_id)
        self._ping_starts.pop(msg_id, None)

    @contextlib.contextmanager
    def _released_on_error(self, subscription_id: int) -> Generator[None, None, None]:
        """
        Release a subscription's state if the ``listen_*`` body raises or is cancelled.

        Unsubscribing is skipped then, since the connection may be the problem;
        events still in flight for the id are dropped.
        """
        try:
            yield
        except BaseException:
            self._forget(subscription_id)
            raise

    def _store_result(self, msg_id: int, response: ResultResponse) -> None:
        self._deliver(msg_id, response)

    def _store_event(self, msg_id: int, response: EventResponse) -> None:
        self._deliver(msg_id, response)

    def _store_pong(self, msg_id: int, end_ns: int) -> None:
        start = self._ping_starts.pop(msg_id, None)
        if start is None:
            logger.debug("Dropping pong for unknown ping id %s", msg_id)
            return
        self._deliver(
            msg_id,
            PingResponse(start=start, end=end_ns, id=msg_id, type="pong"),
        )

    async def _async_send(self, data: dict[str, Any]) -> None:
        """Send a message to the websocket server."""
        if data.get("type") != "auth":
            logger.debug(f"Sending message: {data}")
        await self._ws.send_payload(json.dumps(data))

    async def _async_recv(self) -> dict[str, Any]:
        """Receive a complete JSON message from the websocket server, buffering fragments."""
        buf = ""
        while True:
            chunk = await self._ws.next_payload()
            if chunk is None:
                msg = "WebSocket connection closed"
                raise ReceivingError(msg)
            buf += chunk if isinstance(chunk, str) else chunk.decode()
            try:
                r = json.loads(buf)
            except json.JSONDecodeError:  # pragma: no cover
                continue
            logger.debug("Received message: %s", buf)
            if not isinstance(r, dict):
                msg = f"Expected dict, got {type(r).__name__}"
                raise TypeError(msg)
            return r

    async def send(self, msg_type: str, *, include_id: bool = True, **data: Any) -> int:
        """
        Send a command message to the websocket server and wait for a "result" response.

        Returns the id of the message sent.
        """
        if include_id:  # auth messages don't have an id
            data["id"] = self._request_id()

        data["type"] = msg_type
        if "id" not in data:
            await self._async_send(data)
            return -1  # non-command messages don't have an id

        msg_id = data["id"]
        if not isinstance(msg_id, int):
            msg = f"Expected int for message id, got {type(msg_id)}"
            raise TypeError(msg)
        # Register before sending: the reader task can dispatch the reply
        # before send_payload() returns.
        self._inboxes[msg_id] = asyncio.Queue()
        if msg_type in _STREAMING_COMMANDS:
            self._streaming_ids.add(msg_id)
        if msg_type == "ping":
            self._ping_starts[msg_id] = time.perf_counter_ns()
        try:
            await self._async_send(data)
        except BaseException:
            self._forget(msg_id)
            raise
        return msg_id

    async def recv(
        self,
        msg_id: int,
    ) -> EventResponse | ResultResponse | PingResponse | None:
        """Receive a response to a message from the websocket server."""
        inbox = self._inboxes.get(msg_id)
        if inbox is None:
            if self._fatal_error is not None:
                raise self._fatal_error
            msg = f"No pending request with id {msg_id}"
            raise ReceivingError(msg)
        if inbox.empty() and self._fatal_error is not None:
            raise self._fatal_error

        try:
            item = await inbox.get()
        except asyncio.CancelledError:
            # e.g. a timeout around ping_latency(): nobody will read this reply.
            # Subscriptions are released by unsubscribing instead.
            if msg_id not in self._streaming_ids:
                self._forget(msg_id)
            raise
        streaming = msg_id in self._streaming_ids
        if isinstance(item, BaseException):
            # A failed result ends the request; a bad event doesn't end a subscription.
            if item is not self._fatal_error and (
                not streaming or isinstance(item, ResponseError)
            ):
                self._forget(msg_id)
            raise item
        if not streaming and isinstance(item, ResultResponse | PingResponse):
            self._forget(msg_id)  # single-shot request: nothing else will arrive
        return item

    async def recv_result(self, msg_id: int) -> ResultResponse:
        """Receive a ResultResponse, raising TypeError if the response is not a ResultResponse."""
        resp = await self.recv(msg_id)
        if not isinstance(resp, ResultResponse):
            msg = f"Expected ResultResponse, got {type(resp).__name__}"
            raise TypeError(msg)
        return resp

    async def recv_result_dict(self, msg_id: int) -> dict[str, Any]:
        """Receive a ResultResponse and return its result as a dict."""
        resp = await self.recv_result(msg_id)
        if not isinstance(resp.result, dict):
            msg = f"Expected dict result, got {type(resp.result).__name__}"
            raise TypeError(msg)
        return resp.result

    async def recv_result_list(self, msg_id: int) -> list[dict[str, Any]]:
        """Receive a ResultResponse and return its result as a list."""
        resp = await self.recv_result(msg_id)
        if not isinstance(resp.result, list):
            msg = f"Expected list result, got {type(resp.result).__name__}"
            raise TypeError(msg)
        return resp.result

    async def recv_event(self, msg_id: int) -> EventResponse:
        """Receive an EventResponse, raising TypeError if the response is not an EventResponse."""
        resp = await self.recv(msg_id)
        if not isinstance(resp, EventResponse):
            msg = f"Expected EventResponse, got {type(resp).__name__}"
            raise TypeError(msg)
        return resp

    async def recv_ping(self, msg_id: int) -> PingResponse:
        """Receive a PingResponse, raising TypeError if the response is not a PingResponse."""
        resp = await self.recv(msg_id)
        if not isinstance(resp, PingResponse):
            msg = f"Expected PingResponse, got {type(resp).__name__}"
            raise TypeError(msg)
        return resp

    async def authentication_phase(self) -> AuthOk:
        """Authenticate with the websocket server."""
        # Capture the first message from the server saying we need to authenticate
        try:
            welcome = AuthRequired.model_validate(await self._async_recv())
            logger.debug(f"Received welcome message: {welcome}")
        except ValidationError as e:
            msg = "Unexpected response during authentication"
            raise ResponseError(msg) from e

        # Send our authentication token
        await self.send("auth", access_token=self.token, include_id=False)
        logger.debug("Sent auth message")

        # Check the response
        resp = await self._async_recv()
        try:
            return AuthOk.model_validate(resp)
        except ValidationError:
            try:
                error_resp = AuthInvalid.model_validate(resp)
                raise UnauthorizedError(error_resp.message) from None
            except ValidationError:
                msg = f"Unexpected response during authentication: {resp}"
                raise ResponseError(msg) from None
        except Exception as e:
            msg = f"Unexpected response during authentication: {resp}"
            raise ResponseError(msg) from e

    async def supported_features_phase(self) -> None:
        """Get the supported features from the websocket server."""
        resp = await self.recv_result(
            await self.send(
                "supported_features",
                features={
                    # "coalesce_messages": 42, # including this key sets it to True  # noqa: ERA001
                },
            ),
        )
        if resp.result is not None:
            msg = "Expected None result for unsubscribe"
            raise ValueError(msg)

    async def ping_latency(self) -> float:
        """Get the latency (in milliseconds) of the connection by sending a ping message."""
        pong = await self.recv_ping(await self.send("ping"))
        if pong.end is None:
            msg = "Pong response missing end timestamp"
            raise ValueError(msg)
        return (pong.end - pong.start) / 1_000_000

    async def get_rendered_template(self, template: str) -> str:
        """
        Renders a Jinja2 template with Home Assistant context data.
        See https://www.home-assistant.io/docs/configuration/templating.

        Sends command :code:`{"type": "render_template", ...}`.
        """
        msg_id = await self.send(
            "render_template",
            template=template,
            report_errors=True,
        )
        await self.recv_result(msg_id)
        second = await self.recv_event(msg_id)
        await self._async_unsubscribe(msg_id)
        if not isinstance(second.event, TemplateEvent):
            msg = f"Expected TemplateEvent, got {type(second.event).__name__}"
            raise TypeError(msg)
        return str(second.event.result)

    async def get_config(self) -> dict[str, Any]:
        """
        Returns the configuration of Home Assistant.

        Sends command :code:`{"type": "get_config", ...}`.
        """
        return await self.recv_result_dict(await self.send("get_config"))

    async def get_states(self) -> tuple[State, ...]:
        """
        Gets the states of all entities within Home Assistant.

        Sends command :code:`{"type": "get_states", ...}`.
        """
        return tuple(
            State.from_json(state)
            for state in await self.recv_result_list(await self.send("get_states"))
        )

    async def get_state(  # pylint: disable=duplicate-code
        self,
        *,
        entity_id: str | None = None,
        group_id: str | None = None,
        slug: str | None = None,
    ) -> State:
        """
        Fetches the state of the entity specified.

        Note: The WebSocket API has no single-entity state command, so this fetches all states and filters.

        Sends command :code:`{"type": "get_states", ...}`.
        """
        entity_id = prepare_entity_id(
            group_id=group_id,
            slug=slug,
            entity_id=entity_id,
        )

        for state in await self.get_states():
            if state.entity_id == entity_id:
                return state
        msg = f"Entity {entity_id} not found!"
        raise ValueError(msg)

    async def get_entities(self) -> dict[str, AsyncGroup]:
        """
        Fetches all entities from the Websocket API and returns them as a dictionary of :py:class:`AsyncGroup`'s.
        For example :code:`light.living_room` would be in the group :code:`light` (i.e. :code:`get_entities()["light"].living_room`).
        """
        entities: dict[str, AsyncGroup] = {}
        for state in await self.get_states():
            group_id, entity_slug = state.entity_id.split(".")
            if group_id not in entities:
                entities[group_id] = AsyncGroup(
                    group_id=group_id,
                    client=self,
                )
            entities[group_id]._add_entity(entity_slug, state)  # noqa: SLF001
        return entities

    async def get_entity(
        self,
        group_id: str | None = None,
        slug: str | None = None,
        entity_id: str | None = None,
    ) -> AsyncEntity | None:
        """
        Returns an :py:class:`AsyncEntity` model for an :code:`entity_id`.

        Note: The WebSocket API has no single-entity state command, so this fetches all states and filters.
        """
        if group_id is not None and slug is not None:
            state = await self.get_state(group_id=group_id, slug=slug)
        elif entity_id is not None:
            state = await self.get_state(entity_id=entity_id)
        else:
            help_msg = (
                "Use keyword arguments to pass entity_id. "
                "Or you can pass the group_id and slug instead"
            )
            msg = f"Neither group_id and slug or entity_id provided. {help_msg}"
            raise ValueError(msg)
        split_group_id, split_slug = state.entity_id.split(".")
        group = AsyncGroup(
            group_id=split_group_id,
            client=self,
        )
        group._add_entity(split_slug, state)  # noqa: SLF001
        return group.get_entity(split_slug)

    async def set_state(self, state: State) -> State:
        """Not supported over WebSocket. Use the REST :py:class:`AsyncClient` instead."""
        msg = "set_state is not supported over the WebSocket API. Use the REST AsyncClient."
        raise NotImplementedError(msg)

    async def get_entity_histories(
        self,
        entities: tuple[AsyncEntity, ...] | None = None,  # noqa: ARG002
        start_timestamp: datetime | None = None,  # noqa: ARG002
        end_timestamp: datetime | None = None,  # noqa: ARG002
        significant_changes_only: bool = False,  # noqa: ARG002
    ) -> AsyncGenerator[History, None]:
        """Not supported over WebSocket. Use the REST :py:class:`AsyncClient` instead."""
        msg = "get_entity_histories is not supported over the WebSocket API. Use the REST AsyncClient."
        raise NotImplementedError(msg)
        yield  # unreachable: makes this a true AsyncGenerator for type checkers  # type: ignore[unreachable]

    async def get_domains(self) -> dict[str, AsyncDomain]:
        """
        Fetches all service :py:class:`AsyncDomain`'s from the API.

        Sends command :code:`{"type": "get_services", ...}`.
        """
        result = await self.recv_result_dict(await self.send("get_services"))
        domains = (
            AsyncDomain.from_json_with_client(
                {"domain": item[0], "services": item[1]},
                client=self,
            )
            for item in result.items()
        )
        return {domain.domain_id: domain for domain in domains}

    async def get_domain(self, domain_id: str) -> AsyncDomain | None:
        """
        Fetches all :py:class:`AsyncService`'s under a particular service :py:class:`AsyncDomain`.

        Note: The WebSocket API has no single-domain command, so this fetches all domains and filters.
        """
        return (await self.get_domains()).get(domain_id)

    async def trigger_service(
        self,
        domain: str,
        service: str,
        **service_data: Any,
    ) -> None:
        """
        Trigger a service (that doesn't return a response).

        Sends command :code:`{"type": "call_service", ...}`.

        Note: Unlike the REST API, the WebSocket API does not return changed states.
        Subscribe to ``state_changed`` events via :py:meth:`listen_events` to track changes.
        """
        params = {
            "domain": domain,
            "service": service,
            "service_data": service_data,
            "return_response": False,
        }

        result = await self.recv_result_dict(
            await self.send("call_service", include_id=True, **params),
        )

        # TODO: handle result["context"] ?

        if result.get("response") is not None:
            msg = "Unexpected response from service without response support"
            raise ValueError(msg)

    async def trigger_service_with_response(
        self,
        domain: str,
        service: str,
        **service_data: Any,
    ) -> dict[str, Any]:
        """
        Trigger a service (that returns a response) and return the response.

        Sends command :code:`{"type": "call_service", ...}`.

        Note: Unlike the REST API, the WebSocket API does not return changed states,
        only the service response data. Subscribe to ``state_changed`` events via
        :py:meth:`listen_events` to track changes.
        """
        params = {
            "domain": domain,
            "service": service,
            "service_data": service_data,
            "return_response": True,
        }

        result = await self.recv_result_dict(
            await self.send("call_service", include_id=True, **params),
        )

        return result["response"]

    @contextlib.asynccontextmanager
    async def listen_events(
        self,
        event_type: str | None = None,
    ) -> AsyncGenerator[AsyncGenerator[FiredEvent | FiredTrigger, None], None]:
        """
        Listen for all events of a certain type.

        For example, to listen for all events of type :code:`test_event`:

        .. code-block:: python

            async with ws_client.listen_events("test_event") as events:
                async for i, event in zip(range(2), events):  # to only wait for two events to be received
                    print(event)
        """
        subscription = await self._async_subscribe_events(event_type)
        with self._released_on_error(subscription):
            yield self._async_wait_for(subscription)
        await self._async_unsubscribe(subscription)

    async def _async_subscribe_events(self, event_type: str | None) -> int:
        """
        Subscribe to all events of a certain type.


        Sends command :code:`{"type": "subscribe_events", ...}`.
        """
        params = {"event_type": event_type} if event_type else {}
        return (
            await self.recv_result(
                await self.send("subscribe_events", include_id=True, **params),
            )
        ).id

    @contextlib.asynccontextmanager
    async def listen_trigger(
        self,
        trigger: str,
        **trigger_fields: Any,
    ) -> AsyncGenerator[AsyncGenerator[dict[str, Any], None], None]:
        """
        Listen to a Home Assistant trigger.
        Allows additional trigger keyword parameters with :code:`**kwargs` (i.e. passing :code:`tag_id=...` for NFC tag triggers).

        For example, in Home Assistant Automations we can subscribe to a state trigger for a light entity with YAML:

        .. code-block:: yaml

            triggers:
            # ...
            - trigger: state
              entity_id: light.kitchen

        To subscribe to that same state trigger with :py:class:`AsyncWebsocketClient` instead

        .. code-block:: python

            async with ws_client.listen_trigger("state", entity_id="light.kitchen") as trigger:
                async for event in trigger:  # will iterate until we manually break out of the loop
                    print(event)
                    if <some_condition>:
                        break
                # exiting the context manager unsubscribes from the trigger

        Woohoo! We can now listen to triggers in Python code!
        """
        subscription = await self._async_subscribe_trigger(trigger, **trigger_fields)
        with self._released_on_error(subscription):
            yield (
                fired_trigger.variables
                async for fired_trigger in self._async_wait_for(subscription)
                if isinstance(fired_trigger, FiredTrigger)
            )
        await self._async_unsubscribe(subscription)

    async def _async_subscribe_trigger(
        self,
        trigger: str,
        **trigger_fields: Any,
    ) -> int:
        """
        Return the subscription id of the trigger we subscribe to.

        Sends command :code:`{"type": "subscribe_trigger", ...}`.
        """
        return (
            await self.recv_result(
                await self.send(
                    "subscribe_trigger",
                    trigger={"platform": trigger, **trigger_fields},
                ),
            )
        ).id

    async def _async_wait_for(
        self,
        subscription_id: int,
    ) -> AsyncGenerator[FiredEvent | FiredTrigger, None]:
        """
        An iterator that waits for events of a certain type.
        """
        while True:
            event_resp = await self.recv_event(subscription_id)
            # TODO: DISCUSS Change of behavior here. before anything received would get yielded
            if isinstance(event_resp.event, FiredEvent | FiredTrigger):
                yield event_resp.event

    async def _async_unsubscribe(self, subcription_id: int) -> None:
        """
        Unsubscribe from all events of a certain type.

        Sends command :code:`{"type": "unsubscribe_events", ...}`.
        """
        try:
            resp = await self.recv_result(
                await self.send("unsubscribe_events", subscription=subcription_id),
            )
            if resp.result is not None:
                msg = "Expected None result for unsubscribe"
                raise ValueError(msg)
        finally:
            self._forget(subcription_id)

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Get all config entries.

        Sends command :code:`{"type": "config_entries/get", ...}`.
        """
        return tuple(
            ConfigEntry.from_json(entry)
            for entry in await self.recv_result_list(
                await self.send("config_entries/get"),
            )
        )

    async def disable_config_entry(self, entry_id: str) -> DisableEnableResult:
        """
        Disable a config entry.

        Sends command :code:`{"type": "config_entries/disable", ...}`.
        """
        result = await self.recv_result_dict(
            await self.send(
                "config_entries/disable",
                entry_id=entry_id,
                disabled_by="user",
            ),
        )
        return DisableEnableResult.from_json(result)

    async def enable_config_entry(self, entry_id: str) -> DisableEnableResult:
        """
        Enable a config entry.

        Sends command :code:`{"type": "config_entries/disable", ...}`.
        """
        result = await self.recv_result_dict(
            await self.send(
                "config_entries/disable",
                entry_id=entry_id,
                disabled_by=None,
            ),
        )
        return DisableEnableResult.from_json(result)

    async def ignore_config_flow(self, flow_id: str, title: str) -> None:
        """
        Ignore a config flow.

        Sends command :code:`{"type": "config_entries/ignore_flow", ...}`.
        """
        await self.recv(
            await self.send(
                "config_entries/ignore_flow",
                flow_id=flow_id,
                title=title,
            ),
        )

    async def get_nonuser_flows_in_progress(self) -> tuple[FlowResult, ...]:
        """
        Get non-user config flows in progress.

        Sends command :code:`{"type": "config_entries/flow/progress", ...}`.
        """
        return tuple(
            FlowResult.from_json(flow)
            for flow in await self.recv_result_list(
                await self.send("config_entries/flow/progress"),
            )
        )

    async def get_entry_subentries(self, entry_id: str) -> tuple[ConfigSubEntry, ...]:
        """
        Get subentries for a config entry.

        Sends command :code:`{"type": "config_entries/subentries/list", ...}`.
        """
        return tuple(
            ConfigSubEntry.from_json(subentry)
            for subentry in await self.recv_result_list(
                await self.send("config_entries/subentries/list", entry_id=entry_id),
            )
        )

    async def delete_entry_subentry(self, entry_id: str, subentry_id: str) -> None:
        """
        Delete a subentry from a config entry.

        Sends command :code:`{"type": "config_entries/subentries/delete", ...}`.
        """
        await self.recv(
            await self.send(
                "config_entries/subentries/delete",
                entry_id=entry_id,
                subentry_id=subentry_id,
            ),
        )

    # ── Entity Registry ─────────────────────────────────────────

    async def list_entity_registry(self) -> tuple[EntityRegistryEntry, ...]:
        """
        List all entity registry entries.

        Sends command :code:`{"type": "config/entity_registry/list", ...}`.
        """
        return tuple(
            EntityRegistryEntry.from_json(entry)
            for entry in await self.recv_result_list(
                await self.send("config/entity_registry/list"),
            )
        )

    async def get_entity_registry_entry(
        self,
        entity_id: str,
    ) -> EntityRegistryEntryExtended:
        """
        Get a single entity registry entry.

        Sends command :code:`{"type": "config/entity_registry/get", ...}`.
        """
        result = await self.recv_result_dict(
            await self.send("config/entity_registry/get", entity_id=entity_id),
        )
        return EntityRegistryEntryExtended.from_json(result)

    async def update_entity_registry_entry(
        self,
        parameters: EntityRegistryUpdateParams,
    ) -> EntityRegistryUpdateResult:
        """
        Update an entity registry entry.

        Sends command :code:`{"type": "config/entity_registry/update", ...}`.
        """
        result = await self.recv_result_dict(
            await self.send(
                "config/entity_registry/update",
                **parameters,
            ),
        )
        return EntityRegistryUpdateResult.from_json(result)

    async def remove_entity_registry_entry(self, entity_id: str) -> None:
        """
        Remove an entity from the entity registry.

        Sends command :code:`{"type": "config/entity_registry/remove", ...}`.
        """
        await self.recv(
            await self.send("config/entity_registry/remove", entity_id=entity_id),
        )

    @contextlib.asynccontextmanager
    async def listen_config_entries(
        self,
    ) -> AsyncGenerator[AsyncGenerator[list[ConfigEntryEvent], None], None]:
        """
        Listen for config entry changes.

        Sends command :code:`{"type": "config_entries/subscribe", ...}`.
        """
        subscription = (
            await self.recv_result(await self.send("config_entries/subscribe"))
        ).id
        with self._released_on_error(subscription):
            yield self._async_wait_for_config_entries(subscription)
        await self._async_unsubscribe(subscription)

    async def _async_wait_for_config_entries(
        self,
        subscription_id: int,
    ) -> AsyncGenerator[list[ConfigEntryEvent], None]:
        """An async iterator that waits for config entry events."""
        while True:
            event_resp = await self.recv_event(subscription_id)
            if isinstance(event_resp.event, list):
                yield [ConfigEntryEvent.from_json(entry) for entry in event_resp.event]

    async def fire_event(self, event_type: str, **event_data: Any) -> Context:
        """
        Fires a given event_type within Home Assistant.

        Sends command :code:`{"type": "fire_event", ...}`.
        """
        params: dict[str, Any] = {"event_type": event_type}
        if event_data:
            params["event_data"] = event_data
        result = await self.recv_result_dict(
            await self.send("fire_event", include_id=True, **params),
        )
        return Context.from_json(result["context"])
