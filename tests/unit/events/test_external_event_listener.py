from __future__ import annotations

import json
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, AsyncMock, Mock, call

import pytest
import websockets.asyncio.client
import websockets.exceptions

from ..._utils import poll_until_condition
from apify import Actor, Configuration, Event
from apify._consts import ActorEnvVars
from apify.events import ExternalEventClient, ExternalEventListener, ExternalEventMessage

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

TOKEN = 'test-token'


@pytest.fixture
async def listener() -> AsyncGenerator[ExternalEventListener]:
    """An external event listener on a free local port, which is not started yet."""
    listener = ExternalEventListener(configuration=Configuration(), token=TOKEN, host='127.0.0.1', port=0)
    yield listener
    await listener.stop()


async def send_event(listener: ExternalEventListener, message: Any, *, token: str = TOKEN) -> dict[str, Any]:
    """Send one message to the listener and return its answer."""
    url = f'ws://127.0.0.1:{listener.port}{ExternalEventListener.PATH}'
    headers = {'Authorization': f'Bearer {token}'}

    async with websockets.asyncio.client.connect(url, additional_headers=headers) as websocket:
        welcome_message = json.loads(await websocket.recv())
        assert set(welcome_message) == {'clientId'}

        await websocket.send(json.dumps(message))
        return json.loads(await websocket.recv())


async def test_event_is_passed_to_its_listeners(listener: ExternalEventListener) -> None:
    """A received event calls the async and the sync listeners of its name with the event data and the client ID."""
    async_listener = AsyncMock()
    sync_listener = Mock()
    other_listener = AsyncMock()
    listener.on('pause', async_listener)
    listener.on('pause', sync_listener)
    listener.on('resume', other_listener)
    await listener.start()

    response = await send_event(listener, {'name': 'pause', 'data': {'reason': 'rate limited'}})
    await listener.wait_for_all_listeners_to_complete()

    assert response == {'accepted': True}
    async_listener.assert_awaited_once_with({'reason': 'rate limited'}, ANY)
    sync_listener.assert_called_once_with({'reason': 'rate limited'}, ANY)
    other_listener.assert_not_awaited()


async def test_listener_without_parameters_is_called(listener: ExternalEventListener) -> None:
    """A listener that takes no parameters is called without the event data."""
    calls = Mock()

    async def listener_without_parameters() -> None:
        calls()

    listener.on('pause', listener_without_parameters)
    await listener.start()

    await send_event(listener, {'name': 'pause'})
    await listener.wait_for_all_listeners_to_complete()

    calls.assert_called_once_with()


async def test_on_starts_the_server(listener: ExternalEventListener) -> None:
    """Registering the first listener starts the websocket server in the background."""
    assert not listener.is_started

    listener.on('pause', AsyncMock())
    await listener.start()

    assert listener.is_started
    assert await send_event(listener, {'name': 'pause'}) == {'accepted': True}


async def test_removed_listener_is_not_called(listener: ExternalEventListener) -> None:
    """An event whose only listener was removed is refused."""
    removed_listener = AsyncMock()
    listener.on('pause', removed_listener)
    listener.off('pause', removed_listener)
    await listener.start()

    response = await send_event(listener, {'name': 'pause'})

    assert response['accepted'] is False
    removed_listener.assert_not_awaited()


@pytest.mark.parametrize(
    'message',
    [
        pytest.param({'name': 'unknown'}, id='event without a listener'),
        pytest.param({'name': Event.MIGRATING.value}, id='platform event'),
        pytest.param({'data': 1}, id='missing name'),
        pytest.param('pause', id='not an object'),
    ],
)
async def test_invalid_message_is_refused(listener: ExternalEventListener, message: Any) -> None:
    """A message that no listener can handle is answered with an error and the connection stays usable."""
    pause_listener = AsyncMock()
    listener.on('pause', pause_listener)
    await listener.start()

    response = await send_event(listener, message)

    assert response['accepted'] is False
    assert response['error']
    pause_listener.assert_not_awaited()


async def test_connection_without_valid_token_is_refused(listener: ExternalEventListener) -> None:
    """A sender with a wrong token gets HTTP 401 instead of a websocket connection."""
    await listener.start()

    with pytest.raises(websockets.exceptions.InvalidStatus) as exc_info:
        await send_event(listener, {'name': 'pause'}, token='wrong-token')

    assert exc_info.value.response.status_code == HTTPStatus.UNAUTHORIZED


async def test_token_is_accepted_in_query_parameter(listener: ExternalEventListener) -> None:
    """A sender that cannot set headers authenticates itself with the `token` query parameter."""
    listener.on('pause', AsyncMock())
    await listener.start()
    url = f'ws://127.0.0.1:{listener.port}{ExternalEventListener.PATH}?token={TOKEN}'

    async with websockets.asyncio.client.connect(url) as websocket:
        await websocket.recv()
        await websocket.send(json.dumps({'name': 'pause'}))
        response = json.loads(await websocket.recv())

    assert response == {'accepted': True}


async def test_connection_to_other_path_is_refused(listener: ExternalEventListener) -> None:
    """Only the events path accepts websocket connections."""
    await listener.start()
    url = f'ws://127.0.0.1:{listener.port}/other?token={TOKEN}'

    with pytest.raises(websockets.exceptions.InvalidStatus) as exc_info:
        await websockets.asyncio.client.connect(url)

    assert exc_info.value.response.status_code == HTTPStatus.NOT_FOUND


def test_platform_event_name_cannot_be_registered() -> None:
    """A platform event name is not accepted as an external event name."""
    listener = ExternalEventListener(configuration=Configuration(), token=TOKEN)

    with pytest.raises(ValueError, match='platform event'):
        listener.on(Event.MIGRATING.value, Mock())


def test_url_is_derived_from_web_server_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The public events URL is the websocket form of the Actor run's web server URL."""
    monkeypatch.setenv(ActorEnvVars.WEB_SERVER_URL, 'https://abc123.runs.apify.net')
    listener = ExternalEventListener(configuration=Configuration(), token=TOKEN)

    assert listener.url == 'wss://abc123.runs.apify.net/events'


async def test_actor_starts_no_server_by_default() -> None:
    """An Actor that registers no external event listener runs no websocket server."""
    async with Actor(exit_process=False) as actor:
        actor.on(Event.PERSIST_STATE, AsyncMock())

        assert actor._external_event_listener is None


async def test_actor_on_with_custom_event_name_receives_external_events(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Actor.on` with a custom name starts the listener, which requires the token kept in the default KVS."""
    monkeypatch.setenv(ActorEnvVars.WEB_SERVER_PORT, '0')
    pause_listener = AsyncMock()

    async with Actor(exit_process=False) as actor:
        actor.on('pause', pause_listener)
        external_event_listener = actor.external_event_listener
        await external_event_listener.start()
        token = await actor.get_value('APIFY_EXTERNAL_EVENTS_TOKEN')

        response = await send_event(external_event_listener, {'name': 'pause', 'data': 5}, token=token)
        await external_event_listener.wait_for_all_listeners_to_complete()

        with pytest.raises(websockets.exceptions.InvalidStatus):
            await send_event(external_event_listener, {'name': 'pause'}, token='wrong-token')

    assert response == {'accepted': True}
    pause_listener.assert_awaited_once_with(5, ANY)
    assert not external_event_listener.is_started


@pytest.fixture
async def client(listener: ExternalEventListener) -> AsyncGenerator[ExternalEventClient]:
    """An external event client connected to the started listener."""
    await listener.start()
    url = f'ws://127.0.0.1:{listener.port}{ExternalEventListener.PATH}'

    async with ExternalEventClient(url, token=TOKEN) as client:
        yield client


async def test_client_sends_events(listener: ExternalEventListener, client: ExternalEventClient) -> None:
    """Events sent by the client reach the listeners in the Actor."""
    pause_listener = AsyncMock()
    listener.on('pause', pause_listener)

    await client.send('pause', {'reason': 'rate limited'})
    await client.send('pause')
    await listener.wait_for_all_listeners_to_complete()

    assert pause_listener.await_args_list == [call({'reason': 'rate limited'}, client.id), call(None, client.id)]


async def test_client_send_raises_when_event_is_refused(client: ExternalEventClient) -> None:
    """Sending an event the Actor has no listener for raises an error with the reason."""
    with pytest.raises(RuntimeError, match='No listener is registered'):
        await client.send('unknown')


async def test_client_receives_emitted_events(listener: ExternalEventListener, client: ExternalEventClient) -> None:
    """Events emitted by the Actor are received by the connected client, apart from the answers to its own events."""
    listener.on('pause', AsyncMock())

    listener.emit('progress', {'done': 1})
    await client.send('pause')
    listener.emit('progress', {'done': 2})

    assert await client.receive() == ExternalEventMessage(name='progress', data={'done': 1})
    assert await client.receive() == ExternalEventMessage(name='progress', data={'done': 2})


async def test_client_iteration_ends_when_listener_stops(
    listener: ExternalEventListener,
    client: ExternalEventClient,
) -> None:
    """Iterating over the client yields the received events and ends once the Actor closes the connection."""
    listener.emit('progress', 1)
    # Wait for the event to arrive, so that the stopped listener does not close the connection before it.
    first_event = await client.receive()
    await listener.stop()

    remaining_events = [event async for event in client]

    assert first_event.data == 1
    assert remaining_events == []
    with pytest.raises(ConnectionError):
        await client.send('pause')


def test_emit_refuses_platform_event_name() -> None:
    """A platform event name cannot be emitted as an external event."""
    listener = ExternalEventListener(configuration=Configuration(), token=TOKEN)

    with pytest.raises(ValueError, match='platform event'):
        listener.emit(Event.MIGRATING.value)


async def test_client_for_run_uses_container_url_and_stored_token() -> None:
    """`for_run` builds the websocket URL from the run's container URL and reads the token from its default KVS."""
    run_client = Mock()
    run_client.get = AsyncMock(return_value=Mock(container_url='https://abc123.runs.apify.net'))
    run_client.key_value_store.return_value.get_record = AsyncMock(return_value={'value': TOKEN})
    apify_client = Mock()
    apify_client.run.return_value = run_client

    client = await ExternalEventClient.for_run('run-id', apify_client=apify_client)

    apify_client.run.assert_called_once_with('run-id')
    run_client.key_value_store.return_value.get_record.assert_awaited_once_with('APIFY_EXTERNAL_EVENTS_TOKEN')
    assert client._url == 'wss://abc123.runs.apify.net/events'
    assert client._token == TOKEN


async def test_client_for_run_raises_without_stored_token() -> None:
    """`for_run` fails for a run that has not started its external event listener."""
    run_client = Mock()
    run_client.get = AsyncMock(return_value=Mock(container_url='https://abc123.runs.apify.net'))
    run_client.key_value_store.return_value.get_record = AsyncMock(return_value=None)
    apify_client = Mock()
    apify_client.run.return_value = run_client

    with pytest.raises(RuntimeError, match='has not started its external event listener'):
        await ExternalEventClient.for_run('run-id', apify_client=apify_client)


async def test_listener_with_one_parameter_gets_only_event_data(
    listener: ExternalEventListener,
    client: ExternalEventClient,
) -> None:
    """A listener that takes one parameter is called with the event data, without the client ID."""
    calls = Mock()

    async def listener_with_one_parameter(data: Any) -> None:
        calls(data)

    listener.on('pause', listener_with_one_parameter)

    await client.send('pause', 5)
    await listener.wait_for_all_listeners_to_complete()

    calls.assert_called_once_with(5)


async def test_each_client_gets_its_own_id(listener: ExternalEventListener, client: ExternalEventClient) -> None:
    """The listener assigns a different ID to every connection and lists the connected ones."""
    url = f'ws://127.0.0.1:{listener.port}{ExternalEventListener.PATH}'

    async with ExternalEventClient(url, token=TOKEN) as other_client:
        assert other_client.id != client.id
        assert sorted(listener.client_ids) == sorted([client.id, other_client.id])
        other_client_id = other_client.id

    await poll_until_condition(lambda: listener.client_ids, lambda client_ids: other_client_id not in client_ids)
    assert listener.client_ids == [client.id]


async def test_emit_to_client_id_reaches_only_that_client(
    listener: ExternalEventListener,
    client: ExternalEventClient,
) -> None:
    """An event emitted to one client ID is not sent to the other connected clients."""
    url = f'ws://127.0.0.1:{listener.port}{ExternalEventListener.PATH}'

    async with ExternalEventClient(url, token=TOKEN) as other_client:
        listener.emit('progress', 'for the other client', to=other_client.id)
        listener.emit('progress', 'for the first client', to=[client.id])
        listener.emit('progress', 'for a disconnected client', to='unknown-id')
        listener.emit('progress', 'for all')

        assert [(await client.receive()).data for _ in range(2)] == ['for the first client', 'for all']
        assert [(await other_client.receive()).data for _ in range(2)] == ['for the other client', 'for all']


async def test_listener_can_answer_the_sender_only(
    listener: ExternalEventListener,
    client: ExternalEventClient,
) -> None:
    """A listener that emits to the client ID it was called with answers only the client that sent the event."""
    url = f'ws://127.0.0.1:{listener.port}{ExternalEventListener.PATH}'

    async def answer(data: Any, client_id: str) -> None:
        listener.emit('answer', data, to=client_id)

    listener.on('question', answer)

    async with ExternalEventClient(url, token=TOKEN) as other_client:
        await other_client.send('question', 'from the other client')
        await client.send('question', 'from the first client')

        assert (await client.receive()).data == 'from the first client'
        assert (await other_client.receive()).data == 'from the other client'
