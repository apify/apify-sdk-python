from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import json
from collections import defaultdict
from http import HTTPStatus
from logging import getLogger
from typing import TYPE_CHECKING, Any, Self, cast
from urllib.parse import parse_qs, urlsplit, urlunsplit

import websockets.asyncio.server
import websockets.exceptions
from pydantic import BaseModel, ValidationError

from crawlee.events._types import Event

from apify._utils import docs_group

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import TracebackType

    from websockets.http11 import Request, Response

    from crawlee.events._types import EventListener

    from apify._configuration import Configuration

logger = getLogger(__name__)

_RESERVED_EVENT_NAMES = frozenset(event.value for event in Event)
"""Names of the platform and framework events, which only the event manager emits."""

EXTERNAL_EVENTS_TOKEN_KEY = 'APIFY_EXTERNAL_EVENTS_TOKEN'
"""Key of the default key-value store record in which an Actor keeps the token of its external event listener."""


@docs_group('Events')
class ExternalEventMessage(BaseModel):
    """A message with one external event, as sent over the websocket in either direction."""

    name: str
    """The event name."""

    data: Any = None
    """The event payload, any JSON value."""


@docs_group('Event managers')
class ExternalEventListener:
    """Receives custom events sent to the Actor run from the outside, over a websocket.

    It runs a websocket server on the Actor's web server port, so the events are sent to the public URL of the Actor
    run. A sender connects to `url`, authenticating itself with the token in the `Authorization: Bearer <token>`
    header or the `token` query parameter, and sends one JSON text message per event:

    ```json
    {"name": "pause", "data": {"reason": "rate limited"}}
    ```

    The server answers each message with `{"accepted": true}`, or with `{"accepted": false, "error": "..."}` when
    the message is malformed or no listener is registered for the event. Events the Actor emits with `emit` are sent
    to all connected senders as messages of the same shape. `ExternalEventClient` implements the sender's side.

    The server starts on the first `on` call, or explicitly with `start` or by entering the listener as an async
    context manager. It occupies the Actor's web server port, so it can't be combined with another server on it.
    Events sent while the Actor is restarting (e.g. during a migration) are lost.

    In an Actor, use `Actor.on` with a custom event name, or `Actor.external_event_listener`.
    """

    PATH = '/events'
    """The URL path on which the websocket server accepts connections."""

    def __init__(
        self,
        *,
        configuration: Configuration,
        token: str | Callable[[], Awaitable[str]],
        host: str | None = None,
        port: int | None = None,
    ) -> None:
        """Initialize a new instance.

        Args:
            configuration: The Actor configuration, which provides the web server port and URL.
            token: The secret a sender has to present, or an async function that returns it, called when the server
                starts.
            host: The network interface to listen on. By default, the server listens on all of them.
            port: The port to listen on. Defaults to the web server port from the configuration.
        """
        self._configuration = configuration
        self._token_source = token
        self._host = host
        self._requested_port = configuration.web_server_port if port is None else port

        self._token: str | None = None
        self._server: websockets.asyncio.server.Server | None = None
        self._start_task: asyncio.Task[None] | None = None
        self._listeners: defaultdict[str, list[EventListener[Any]]] = defaultdict(list)
        self._listener_tasks: set[asyncio.Task[None]] = set()

    @property
    def url(self) -> str:
        """The public websocket URL to which the events for this Actor run are sent."""
        web_server_url = urlsplit(self._configuration.web_server_url)
        scheme = 'wss' if web_server_url.scheme == 'https' else 'ws'
        return urlunsplit((scheme, web_server_url.netloc, self.PATH, '', ''))

    @property
    def port(self) -> int:
        """The port the server listens on."""
        if self._server is None:
            raise RuntimeError('The external event listener is not started.')
        socket = next(iter(self._server.sockets))
        return socket.getsockname()[1]

    @property
    def is_started(self) -> bool:
        """Whether the websocket server is running."""
        return self._server is not None

    async def __aenter__(self) -> Self:
        """Start the websocket server."""
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: TracebackType | None,
    ) -> None:
        """Stop the websocket server."""
        await self.stop()

    def on(self, event_name: str, listener: EventListener[Any]) -> EventListener[Any]:
        """Add a listener of an external event, and start the websocket server unless it runs already.

        The server is started in the background. Call `start` to wait for it and to get the error if it fails.

        Args:
            event_name: The name of the external event to listen for.
            listener: The function to be called with the event data when the event is received (can be async).

        Raises:
            ValueError: If the name belongs to a platform event.
        """
        if isinstance(event_name, Event) or event_name in _RESERVED_EVENT_NAMES:
            raise ValueError(f'"{event_name}" is a platform event, so it cannot be used as an external event name.')

        self._listeners[event_name].append(listener)
        self._start_in_background()
        return listener

    def off(self, event_name: str, listener: EventListener[Any] | None = None) -> None:
        """Remove a listener, or all listeners, of an external event. The websocket server keeps running.

        Args:
            event_name: The name of the external event.
            listener: The listener to remove. If not passed, all listeners of the event are removed.
        """
        if listener is None:
            self._listeners.pop(event_name, None)
            return

        with contextlib.suppress(ValueError):
            self._listeners[event_name].remove(listener)

    def emit(self, event_name: str, data: Any = None) -> None:
        """Send an event to all the currently connected clients. With no client connected, the event is lost.

        Args:
            event_name: The name of the event.
            data: The event payload, any JSON-serializable value.

        Raises:
            ValueError: If the name belongs to a platform event.
        """
        if isinstance(event_name, Event) or event_name in _RESERVED_EVENT_NAMES:
            raise ValueError(f'"{event_name}" is a platform event, so it cannot be used as an external event name.')

        if self._server is None:
            return

        message = json.dumps({'name': event_name, 'data': data})
        websockets.asyncio.server.broadcast(self._server.connections, message)

    async def start(self) -> None:
        """Start the websocket server, unless it runs already.

        Raises:
            RuntimeError: If the server cannot listen on the port.
        """
        start_task = self._start_in_background()
        if start_task is not None:
            await asyncio.shield(start_task)

    async def stop(self) -> None:
        """Stop the websocket server, close its connections, and wait for the running listeners to finish."""
        start_task = self._start_task
        self._start_task = None

        if start_task is not None and not start_task.done():
            start_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await start_task

        server = self._server
        self._server = None

        if server is not None:
            server.close()
            await server.wait_closed()

        await self.wait_for_all_listeners_to_complete()

    async def wait_for_all_listeners_to_complete(self) -> None:
        """Wait until the listeners called for the events received so far finish."""
        while self._listener_tasks:
            await asyncio.gather(*self._listener_tasks, return_exceptions=True)

    def _start_in_background(self) -> asyncio.Task[None] | None:
        """Make sure the task starting the server exists; return it, or `None` outside of an event loop."""
        if self._start_task is not None:
            return self._start_task

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None

        self._start_task = asyncio.create_task(self._start(), name='Task-start-external-event-listener')
        self._start_task.add_done_callback(self._log_start_failure)
        return self._start_task

    @staticmethod
    def _log_start_failure(start_task: asyncio.Task[None]) -> None:
        if start_task.cancelled():
            return

        exception = start_task.exception()
        if exception is not None:
            logger.error('Failed to start the external event listener', exc_info=exception)

    async def _start(self) -> None:
        if isinstance(self._token_source, str):
            self._token = self._token_source
        else:
            self._token = await self._token_source()

        try:
            self._server = await websockets.asyncio.server.serve(
                self._handle_connection,
                self._host,
                self._requested_port,
                process_request=self._process_request,
            )
        except OSError as exc:
            raise RuntimeError(
                f'The external event listener cannot listen on port {self._requested_port}. It needs the web server '
                'port of the Actor for itself, so it cannot be combined with another server running on that port.'
            ) from exc

        logger.info('External event listener started', extra={'url': self.url, 'port': self.port})

    def _process_request(
        self,
        connection: websockets.asyncio.server.ServerConnection,
        request: Request,
    ) -> Response | None:
        """Refuse a connection to another path or without the valid token, before the websocket handshake."""
        request_url = urlsplit(request.path)

        if request_url.path != self.PATH:
            return connection.respond(HTTPStatus.NOT_FOUND, 'Not found\n')

        presented_token = self._get_presented_token(request, request_url.query)
        expected_token = self._token or ''

        if not presented_token or not hmac.compare_digest(presented_token.encode(), expected_token.encode()):
            return connection.respond(HTTPStatus.UNAUTHORIZED, 'Invalid or missing token\n')

        return None

    @staticmethod
    def _get_presented_token(request: Request, query: str) -> str | None:
        authorization = request.headers.get('Authorization')
        if authorization is not None:
            scheme, _, credentials = authorization.partition(' ')
            if scheme.lower() == 'bearer':
                return credentials.strip()

        # A browser cannot set headers of a websocket handshake, so the token is accepted in the URL too.
        query_tokens = parse_qs(query).get('token')
        if query_tokens:
            return query_tokens[0]

        return None

    async def _handle_connection(self, connection: websockets.asyncio.server.ServerConnection) -> None:
        with contextlib.suppress(websockets.exceptions.ConnectionClosed):
            async for raw_message in connection:
                response = self._handle_message(raw_message)
                await connection.send(json.dumps(response))

    def _handle_message(self, raw_message: str | bytes) -> dict[str, Any]:
        """Call the listeners of the event in the message; return the answer for the sender."""
        try:
            message = ExternalEventMessage.model_validate_json(raw_message)
        except ValidationError:
            return {'accepted': False, 'error': 'The message is not a JSON object with a string "name".'}

        if message.name in _RESERVED_EVENT_NAMES:
            return {'accepted': False, 'error': f'"{message.name}" is a platform event.'}

        listeners = list(self._listeners.get(message.name, []))
        if not listeners:
            return {'accepted': False, 'error': f'No listener is registered for the "{message.name}" event.'}

        for listener in listeners:
            task_name = f'Task-external-event-{message.name}'
            listener_task = asyncio.create_task(self._call_listener(message, listener), name=task_name)
            self._listener_tasks.add(listener_task)
            listener_task.add_done_callback(self._listener_tasks.discard)

        return {'accepted': True}

    @staticmethod
    async def _call_listener(message: ExternalEventMessage, listener: EventListener[Any]) -> None:
        takes_event_data = len(inspect.signature(listener).parameters) > 0
        listener_args = (message.data,) if takes_event_data else ()
        listener_function = cast('Callable[..., Any]', listener)

        try:
            if inspect.iscoroutinefunction(listener_function):
                await listener_function(*listener_args)
            else:
                # A blocking listener must not stall the event loop, which serves the websocket connections.
                await asyncio.to_thread(listener_function, *listener_args)
        except Exception:
            logger.exception('Exception in the listener of an external event', extra={'event_name': message.name})
