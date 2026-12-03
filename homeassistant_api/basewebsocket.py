import logging
import time
import urllib.parse as urlparse
from typing import Any
from typing import cast

from homeassistant_api.errors import ReceivingError
from homeassistant_api.errors import ResponseError
from homeassistant_api.models.websocket import ErrorResponse
from homeassistant_api.models.websocket import EventResponse
from homeassistant_api.models.websocket import ResultResponse

logger = logging.getLogger(__name__)


class BaseWebsocketClient:
    """Shared methods for Websocket clients."""

    api_url: str
    token: str
    max_size: int
    _id_counter: int

    def __init__(self, api_url: str, token: str, *, max_size: int = 2**24) -> None:
        parsed = urlparse.urlparse(api_url)
        if parsed.scheme not in {"ws", "wss", "http", "https"}:
            msg = f"Unknown scheme {parsed.scheme!r} in {api_url!r}"
            raise ValueError(msg)
        _scheme_map = {"ws": "ws", "wss": "wss", "http": "ws", "https": "wss"}
        self.api_url = urlparse.urlunparse(
            parsed._replace(scheme=_scheme_map[parsed.scheme]),
        )
        self.token = token.strip()
        self.max_size = max_size

        self._id_counter = 0

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.api_url!r})"

    def _request_id(self) -> int:
        """Get a unique id for a message."""
        self._id_counter += 1
        return self._id_counter

    def handle_recv(self, data: dict[str, Any]) -> None:
        """Handle a received message."""
        if "id" not in data:
            msg = "Received a message without an id outside the auth phase."
            raise ReceivingError(msg)
        self.parse_response(data)

    def parse_response(self, data: dict[str, Any]) -> None:
        """Parse a received message by type and hand it to the matching storage hook."""
        data_id = cast("int", data["id"])
        if data.get("type") == "pong":
            logger.info("Received pong message")
            self._store_pong(data_id, time.perf_counter_ns())
        elif data.get("type") == "result":
            logger.info("Received result message")
            if data.get("success"):
                self._store_result(data_id, ResultResponse.model_validate(data))
            else:
                error_resp = ErrorResponse.model_validate(data)
                msg = f"[{error_resp.error.code}] {error_resp.error.message}"
                raise ResponseError(msg)
        elif data.get("type") == "event":
            logger.info("Received event message %s", data["event"])
            self._store_event(data_id, EventResponse.model_validate(data))
        else:
            msg = f"Received unexpected message type: {data}"
            raise ReceivingError(msg)

    def _store_result(self, msg_id: int, response: ResultResponse) -> None:
        """Make a successful result available to whoever waits on ``msg_id``."""
        raise NotImplementedError

    def _store_event(self, msg_id: int, response: EventResponse) -> None:
        """Make an event available to whoever waits on subscription ``msg_id``."""
        raise NotImplementedError

    def _store_pong(self, msg_id: int, end_ns: int) -> None:
        """Complete the ping ``msg_id``, which the pong arrived for at ``end_ns``."""
        raise NotImplementedError
