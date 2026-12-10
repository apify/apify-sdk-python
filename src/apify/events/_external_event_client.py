from __future__ import annotations

import asyncio
import contextlib
import json
from collections import deque
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

import websockets.asyncio.client
import websockets.exceptions

from apify._utils import docs_group
from apify.events._external_event_listener import (
    EXTERNAL_EVENTS_TOKEN_KEY,
    ExternalEventListener,
    ExternalEventMessage,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from types import TracebackType

    from apify_client import ApifyClientAsync


@docs_group('Event managers')
class ExternalEventClient:
    """Sends custom events to a running Actor and receives the events the Actor emits back, over a websocket.

    It is the counterpart of `ExternalEventListener`, meant to be used outside of the Actor run it talks to:

    ```python
    async with await ExternalEventClient.for_run(run_id, apify_client=apify_client) as client:
        await client.send('pause', {'reason': 'rate limited'})

        async for event in client:
            print(event.name, event.data)
    ```

    Events are not buffered on the Actor's side: those sent or emitted while the client is not connected are lost.
    """

    def __init__(self, url: str, *, token: str) -> None:
        """Initialize a new instance.

        Args:
            url: The websocket URL of the external event listener of the Actor run, see `ExternalEventListener.url`.
            token: The token of the Actor run's external event listener.
        """
        self._url = url
        self._token = token

        self._id: str | None = None
        self._websocket: websockets.asyncio.client.ClientConnection | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()

        self._pending_answers: deque[asyncio.Future[dict[str, Any]]] = deque()
        """Futures of the sent events that wait for their answer. The listener answers in the order of sending."""

        self._received_events: asyncio.Queue[ExternalEventMessage | None] = asyncio.Queue()
        """Events emitted by the Actor that `receive` has not returned yet; `None` marks the closed connection."""

    @classmethod
    async def for_run(cls, run_id: str, *, apify_client: ApifyClientAsync) -> Self:
        """Create a client for the external event listener of an Actor run on the Apify platform.

        It takes the URL from the run and the token from the run's default key-value store, so the API token of
        `apify_client` needs access to both.

        Args:
            run_id: ID of the Actor run to communicate with.
            apify_client: The Apify API client to look the run up with.

        Raises:
            RuntimeError: If the run does not exist, or its external event listener has not started yet.
        """
        run_client = apify_client.run(run_id)

        run = await run_client.get()
        if run is None:
            raise RuntimeError(f'Actor run "{run_id}" was not found.')
        if run.container_url is None:
            raise RuntimeError(f'Actor run "{run_id}" has no container URL.')

        token_record = await run_client.key_value_store().get_record(EXTERNAL_EVENTS_TOKEN_KEY)
        if token_record is None:
            raise RuntimeError(f'Actor run "{run_id}" has not started its external event listener (yet).')

        container_url = urlsplit(str(run.container_url))
        scheme = 'wss' if container_url.scheme == 'https' else 'ws'
        url = f'{scheme}://{container_url.netloc}{ExternalEventListener.PATH}'

        return cls(url, token=token_record['value'])

    @property
    def id(self) -> str:
        """The ID the Actor run assigned to this connection. The Actor uses it to send an event to this client only.

        A new connection gets a new ID.
        """
        if self._id is None:
            raise ConnectionError('The external event client is not connected.')
        return self._id

    async def __aenter__(self) -> Self:
        """Connect to the external event listener of the Actor run."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: TracebackType | None,
    ) -> None:
        """Close the connection."""
        await self.close()

    async def connect(self) -> None:
        """Connect to the external event listener of the Actor run."""
        if self._websocket is not None:
            return

        headers = {'Authorization': f'Bearer {self._token}'}
        self._websocket = await websockets.asyncio.client.connect(self._url, additional_headers=headers)

        # The listener sends the ID of the connection first, before any answer or event.
        try:
            welcome_message = json.loads(await self._websocket.recv())
            self._id = welcome_message['clientId']
        except BaseException:
            await self._websocket.close()
            self._websocket = None
            raise

        self._read_task = asyncio.create_task(self._read_messages(self._websocket), name='Task-external-event-client')

    async def close(self) -> None:
        """Close the connection."""
        websocket = self._websocket
        read_task = self._read_task
        self._websocket = None
        self._read_task = None
        self._id = None

        if websocket is not None:
            await websocket.close()

        if read_task is not None:
            await read_task

    async def send(self, event_name: str, data: Any = None) -> None:
        """Send an event to the Actor run and wait until its external event listener accepts it.

        Args:
            event_name: The name of the event.
            data: The event payload, any JSON-serializable value.

        Raises:
            RuntimeError: If the Actor refused the event, e.g. because it has no listener for it.
            ConnectionError: If the client is not connected, or the connection got closed before the answer.
        """
        if self._websocket is None:
            raise ConnectionError('The external event client is not connected.')

        message = json.dumps({'name': event_name, 'data': data})
        answer_future = asyncio.get_running_loop().create_future()

        # The answers carry no ID, so the order of the pending futures has to match the order of the sent messages.
        async with self._send_lock:
            self._pending_answers.append(answer_future)
            try:
                await self._websocket.send(message)
            except websockets.exceptions.ConnectionClosed as exc:
                with contextlib.suppress(ValueError):
                    self._pending_answers.remove(answer_future)
                raise ConnectionError('The connection to the Actor run is closed.') from exc

        answer = await answer_future
        if not answer.get('accepted'):
            raise RuntimeError(f'The Actor run refused the "{event_name}" event: {answer.get("error")}')

    async def receive(self) -> ExternalEventMessage:
        """Wait for the next event emitted by the Actor run.

        Raises:
            ConnectionError: If the connection is closed and all the events received before were returned.
        """
        event = await self._received_events.get()

        if event is None:
            # Keep the mark in the queue for the next calls.
            self._received_events.put_nowait(None)
            raise ConnectionError('The connection to the Actor run is closed.')

        return event

    async def __aiter__(self) -> AsyncIterator[ExternalEventMessage]:
        """Iterate over the events emitted by the Actor run, until the connection closes."""
        while True:
            try:
                yield await self.receive()
            except ConnectionError:
                return

    async def _read_messages(self, websocket: websockets.asyncio.client.ClientConnection) -> None:
        """Pass the answers to the waiting `send` calls and queue the emitted events for `receive`."""
        try:
            with contextlib.suppress(websockets.exceptions.ConnectionClosed):
                async for raw_message in websocket:
                    message = json.loads(raw_message)

                    if 'accepted' in message:
                        if self._pending_answers:
                            self._pending_answers.popleft().set_result(message)
                    else:
                        self._received_events.put_nowait(ExternalEventMessage.model_validate(message))
        finally:
            while self._pending_answers:
                answer_future = self._pending_answers.popleft()
                if not answer_future.done():
                    answer_future.set_exception(ConnectionError('The connection to the Actor run is closed.'))

            self._received_events.put_nowait(None)
