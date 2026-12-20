from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest import mock
from unittest.mock import AsyncMock, Mock

import pytest
import websockets
import websockets.asyncio.server

from apify_client._models import Run
from crawlee.events._types import (
    Event,
    EventAbortingData,
    EventCrawlerStatusData,
    EventExitData,
    EventPersistStateData,
)

from ..._utils import poll_until_condition
from apify import Actor
from apify._actor import _ActorType
from apify._charging import ChargingManagerImplementation
from apify._child_runs import ChildRunRegistry
from apify._consts import EXIT_CODE_ERROR_USER_FUNCTION_THREW, ActorEnvVars, ApifyEnvVars

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from ..conftest import ApifyClientAsyncPatcher


@pytest.fixture(
    params=[
        pytest.param(('instance', 'manual'), id='instance-manual'),
        pytest.param(('instance', 'async_with'), id='instance-async-with'),
        pytest.param(('class', 'manual'), id='class-manual'),
        pytest.param(('class', 'async_with'), id='class-async-with'),
    ]
)
async def actor(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[_ActorType, None]:
    """Yield Actor instance or class in different initialization modes.

    - instance-manual: Actor() with manual init()/exit()
    - instance-async-with: Actor() used as async context manager
    - class-manual: Actor class with manual init()/exit()
    - class-async-with: Actor class used as async context manager

    Each Actor is properly initialized before yielding and cleaned up after.
    """
    scope, mode = request.param

    if scope == 'instance':
        if mode == 'manual':
            instance = Actor()
            await instance.init()
            yield instance
            await instance.exit()
        else:
            async with Actor() as instance:
                yield instance

    elif scope == 'class':
        if mode == 'manual':
            await Actor.init()
            yield Actor
            await Actor.exit()
        else:
            async with Actor:
                yield Actor

    else:
        raise ValueError(f'Unknown scope: {scope}')


async def test_actor_init_instance_manual() -> None:
    """Test that Actor instance can be properly initialized and cleaned up manually."""
    actor = Actor()
    await actor.init()
    assert actor._active is True
    await actor.exit()
    assert actor._active is False


async def test_actor_init_instance_async_with() -> None:
    """Test that Actor instance can be properly initialized and cleaned up using async context manager."""
    actor = Actor()
    async with actor:
        assert actor._active is True

    assert actor._active is False


async def test_actor_init_class_manual() -> None:
    """Test that Actor class can be properly initialized and cleaned up manually."""
    await Actor.init()
    assert Actor._active is True
    await Actor.exit()
    assert not Actor._active


async def test_actor_init_class_async_with() -> None:
    """Test that Actor class can be properly initialized and cleaned up using async context manager."""
    async with Actor:
        assert Actor._active is True

    assert not Actor._active


async def test_fail_properly_deinitializes_actor(actor: _ActorType) -> None:
    """Test that fail() method properly deinitializes the Actor."""
    assert actor._active
    await actor.fail()
    assert actor._active is False


@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason=(
        'On Python 3.11, `asyncio.wait_for` runs the awaited coroutine in a separate task, which defeats '
        "crawlee's own self-wait detection in `EventManager.wait_for_all_listeners_to_complete` and deadlocks."
    ),
)
async def test_exit_from_event_listener_completes_cleanup() -> None:
    """`Actor.exit()` called from an event listener runs cleanup instead of deadlocking into a RecursionError."""
    actor = Actor(exit_process=False)
    await actor.init()

    exit_returned = False

    async def on_aborting(_data: EventAbortingData) -> None:
        nonlocal exit_returned
        await actor.exit(event_listeners_timeout=timedelta(seconds=1))
        exit_returned = True

    actor.on(Event.ABORTING, on_aborting)
    actor.event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())

    await poll_until_condition(lambda: not actor._active, timeout=5, poll_interval=0.1)

    assert exit_returned, 'Actor.exit() never returned inside the listener (deadlocked).'
    assert actor._active is False
    assert actor.event_manager.active is False


async def test_failed_charging_manager_init_does_not_leak_event_manager() -> None:
    """Test that a failure in the charging manager's `__aenter__` also exits the already-entered event manager."""
    actor = Actor()
    with (
        mock.patch.object(ChargingManagerImplementation, '__aenter__', side_effect=RuntimeError('Charging failed')),
        pytest.raises(RuntimeError, match='Charging failed'),
    ):
        await actor.init()

    assert actor._active is False
    assert actor.event_manager.active is False


async def test_actor_handles_exceptions_and_cleans_up_properly() -> None:
    """Test that Actor properly cleans up when an exception occurs in the async context manager."""
    actor = None

    with contextlib.suppress(Exception):
        async with Actor() as actor:
            assert actor._active
            raise Exception('Failed')  # noqa: TRY002

    assert actor is not None
    assert actor._active is False


async def test_double_init_raises_runtime_error(actor: _ActorType) -> None:
    """Test that attempting to initialize an already initialized Actor raises RuntimeError."""
    assert actor._active
    with pytest.raises(RuntimeError):
        await actor.init()


async def test_exit_without_init_raises_runtime_error() -> None:
    """Test that calling exit() on an uninitialized Actor raises RuntimeError."""
    with pytest.raises(RuntimeError):
        await Actor.exit()

    with pytest.raises(RuntimeError):
        await Actor().exit()


async def test_fail_without_init_raises_runtime_error() -> None:
    """Test that calling fail() on an uninitialized Actor raises RuntimeError."""
    with pytest.raises(RuntimeError):
        await Actor.fail()

    with pytest.raises(RuntimeError):
        await Actor().fail()


async def test_reboot_in_local_environment_logs_warning_message(
    actor: _ActorType,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that reboot() logs a warning when not running on the Apify platform."""
    await actor.reboot()

    # Check that the warning message was logged
    assert 'Actor.reboot() is only supported when running on the Apify platform.' in caplog.text


async def test_exit_sets_custom_exit_code_and_status_message(actor: _ActorType) -> None:
    """Test that exit() properly sets custom exit code and status message."""
    await actor.exit(exit_code=42, status_message='Exiting with code 42')
    assert actor.exit_code == 42
    assert actor.status_message == 'Exiting with code 42'


async def test_fail_sets_custom_exit_code_and_status_message(actor: _ActorType) -> None:
    """Test that fail() properly sets custom exit code and status message."""
    await actor.fail(exit_code=99, status_message='Failing with code 99')
    assert actor.exit_code == 99
    assert actor.status_message == 'Failing with code 99'


async def test_unhandled_exception_sets_error_exit_code() -> None:
    """Test that unhandled exceptions in context manager set the error exit code."""
    actor = Actor(exit_process=False)
    with pytest.raises(RuntimeError):
        async with actor:
            raise RuntimeError('Test error')

    assert actor.exit_code == EXIT_CODE_ERROR_USER_FUNCTION_THREW


async def test_fail_respects_explicit_exit_code_with_exception(actor: _ActorType) -> None:
    """fail(exit_code=X, exception=e) must honor the requested exit code, not override it with the error code."""
    await actor.fail(exit_code=42, exception=ValueError('boom'))
    assert actor.exit_code == 42


@pytest.mark.parametrize(
    ('system_exit', 'expected_code'),
    [
        pytest.param(SystemExit(5), 5, id='nonzero'),
        pytest.param(SystemExit(), 0, id='no-code'),
    ],
)
async def test_system_exit_in_block_preserves_exit_code(system_exit: SystemExit, expected_code: int) -> None:
    """sys.exit(n) inside the Actor block must propagate its own code, not the user-function-threw code."""
    actor = Actor(exit_process=False)
    with pytest.raises(SystemExit):
        async with actor:
            raise system_exit

    assert actor.exit_code == expected_code


async def test_keyboard_interrupt_propagates_unchanged(caplog: pytest.LogCaptureFixture) -> None:
    """Ctrl+C must propagate as KeyboardInterrupt, not become a logged failure with the error exit code."""
    actor = Actor(exit_process=True)
    with pytest.raises(KeyboardInterrupt):
        async with actor:
            raise KeyboardInterrupt

    assert actor.exit_code != EXIT_CODE_ERROR_USER_FUNCTION_THREW
    assert not [r for r in caplog.records if r.msg == 'Actor failed with an exception']


async def test_cancelled_error_propagates_unchanged(caplog: pytest.LogCaptureFixture) -> None:
    """asyncio.CancelledError must propagate (cancellation contract), not be swallowed as an Actor failure."""
    actor = Actor(exit_process=True)
    with pytest.raises(asyncio.CancelledError):
        async with actor:
            raise asyncio.CancelledError

    assert actor.exit_code != EXIT_CODE_ERROR_USER_FUNCTION_THREW
    assert not [r for r in caplog.records if r.msg == 'Actor failed with an exception']


# The autouse `_isolate_test_environment` fixture forces the `exit_process` default to False so a clean
# context exit does not call `sys.exit()`. Capture the genuine detector at import time and call it
# directly so these tests exercise the real logic rather than the test-environment override.
_detect_default_exit_process = _ActorType._get_default_exit_process


def test_default_exit_process_true_when_scrapy_importable_but_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """`scrapy` merely being importable must not disable `exit_process`."""
    from apify.scrapy import _detection

    monkeypatch.setattr(_detection, '_running_in_scrapy', False)
    monkeypatch.delenv('SCRAPY_SETTINGS_MODULE', raising=False)
    actor = Actor(exit_process=False)
    assert _detect_default_exit_process(actor) is True


def test_default_exit_process_false_when_running_under_scrapy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real Scrapy run (the runner flag is set) disables `exit_process` by default."""
    from apify.scrapy import _detection

    monkeypatch.setattr(_detection, '_running_in_scrapy', True)
    actor = Actor(exit_process=False)
    assert _detect_default_exit_process(actor) is False


async def test_actor_stops_periodic_events_after_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that periodic events (PERSIST_STATE and SYSTEM_INFO) stop emitting after Actor exits."""
    monkeypatch.setenv(ApifyEnvVars.SYSTEM_INFO_INTERVAL_MILLIS, '100')
    monkeypatch.setenv(ApifyEnvVars.PERSIST_STATE_INTERVAL_MILLIS, '100')
    on_persist = []
    on_system_info = []

    def on_event(event_type: Event) -> Callable:
        nonlocal on_persist
        nonlocal on_system_info
        if event_type == Event.PERSIST_STATE:
            return on_persist.append
        if event_type == Event.SYSTEM_INFO:
            return on_system_info.append
        return print

    actor = Actor()
    async with actor:
        assert actor._active
        actor.on(Event.PERSIST_STATE, on_event(Event.PERSIST_STATE))
        actor.on(Event.SYSTEM_INFO, on_event(Event.SYSTEM_INFO))
        # Wait until both periodic events are emitted at least once (the emit interval is 100 ms).
        await poll_until_condition(lambda: bool(on_persist) and bool(on_system_info), poll_interval=0.05)

    on_persist_count = len(on_persist)
    on_system_info_count = len(on_system_info)
    assert on_persist_count != 0
    assert on_system_info_count != 0

    # Check if events stopped emitting.
    await asyncio.sleep(0.2)
    assert on_persist_count == len(on_persist)
    assert on_system_info_count == len(on_system_info)


async def test_actor_emits_exit_event_on_exit() -> None:
    """The Actor emits `EXIT` once on exit and waits for its listeners before exit returns."""
    on_exit = Mock()

    async def listener(data: EventExitData) -> None:
        await asyncio.sleep(0.1)
        on_exit(data)

    actor = Actor(exit_process=False)
    async with actor:
        actor.on(Event.EXIT, listener)

    on_exit.assert_called_once()
    assert isinstance(on_exit.call_args.args[0], EventExitData)


async def test_actor_handles_migrating_event_correctly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that Actor handles MIGRATING events correctly by emitting PERSIST_STATE."""
    # This should test whether when you get a MIGRATING event,
    # the Actor automatically emits the PERSIST_STATE event with data `{'isMigrating': True}`
    monkeypatch.setenv(ApifyEnvVars.IS_AT_HOME, '1')
    monkeypatch.setenv(ActorEnvVars.RUN_ID, 'asdf')
    # Init reads the child run registry from the default KVS, which on the platform needs a token.
    monkeypatch.setattr(ChildRunRegistry, 'load', AsyncMock(return_value={}))

    persist_state_events_data = []

    def log_persist_state(data: Any) -> None:
        nonlocal persist_state_events_data
        persist_state_events_data.append(data)

    async def handler(websocket: websockets.asyncio.server.ServerConnection) -> None:
        await websocket.wait_closed()

    async with websockets.asyncio.server.serve(handler, host='localhost') as ws_server:
        port: int = ws_server.sockets[0].getsockname()[1]
        monkeypatch.setenv(ActorEnvVars.EVENTS_WEBSOCKET_URL, f'ws://localhost:{port}')

        mock_run_client = Mock()
        mock_run_client.run.return_value.get = AsyncMock(
            side_effect=lambda: Run.model_validate(
                {
                    'id': 'asdf',
                    'actId': 'asdf',
                    'userId': 'adsf',
                    'startedAt': datetime.now(UTC).isoformat(),
                    'status': 'RUNNING',
                    'meta': {'origin': 'DEVELOPMENT'},
                    'buildId': 'hjkl',
                    'defaultDatasetId': 'hjkl',
                    'defaultKeyValueStoreId': 'hjkl',
                    'defaultRequestQueueId': 'hjkl',
                    'containerUrl': 'https://hjkl',
                    'buildNumber': '0.0.1',
                    'generalAccess': 'RESTRICTED',
                    'stats': {
                        'restartCount': 0,
                        'resurrectCount': 0,
                        'computeUnits': 1,
                    },
                    'options': {
                        'build': 'asdf',
                        'timeoutSecs': 4,
                        'memoryMbytes': 1024,
                        'diskMbytes': 1024,
                    },
                }
            )
        )

        with mock.patch.object(Actor, 'new_client', return_value=mock_run_client):
            async with Actor:
                Actor.on(Event.PERSIST_STATE, log_persist_state)
                await asyncio.sleep(2)

                for socket in ws_server.connections:
                    await socket.send(
                        json.dumps(
                            {
                                'name': 'migrating',
                                'data': {
                                    'isMigrating': True,
                                },
                            }
                        )
                    )

                await asyncio.sleep(1)

    # It is enough to check the persist state event we send manually and the crawler final one.
    assert len(persist_state_events_data) >= 2

    # Expect last event to be is_migrating=False (persistence event on exiting EventManager)
    assert persist_state_events_data.pop() == EventPersistStateData(is_migrating=False)
    # Expect second last event to be is_migrating=True (emitted on MIGRATING event)
    assert persist_state_events_data.pop() == EventPersistStateData(is_migrating=True)

    # Check if all the other events are regular persist state events
    for event_data in persist_state_events_data:
        assert event_data == EventPersistStateData(is_migrating=False)


async def test_actor_fail_prevents_further_execution(caplog: pytest.LogCaptureFixture) -> None:
    """Test that calling Actor.fail() prevents further code execution in the Actor context."""
    caplog.set_level(logging.INFO)
    try:
        # Explicitly set exit_process=True since in Pytest env it defaults to False.
        async with Actor(exit_process=True) as actor:
            await actor.fail(exit_code=2, exception=Exception('abc'), status_message='cde')
            raise RuntimeError('This should not trigger')
    except SystemExit:
        fail_records = [r for r in caplog.records if r.msg == 'Actor failed with an exception']
        assert len(fail_records) == 1
        assert fail_records[0].levelno == logging.ERROR
        assert fail_records[0].exc_text == 'Exception: abc'

        exit_records = [r for r in caplog.records if r.msg == 'Exiting Actor']
        assert len(exit_records) == 1
        assert exit_records[0].levelno == logging.INFO

        status_records = [r for r in caplog.records if r.getMessage() == '[Terminal status message]: cde']
        assert len(status_records) == 1
        assert status_records[0].levelno == logging.INFO


async def test_failing_terminal_status_message_does_not_abort_exit(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing terminal status message must be logged and must not skip the rest of the cleanup nor the exit code."""
    set_status_message = AsyncMock(side_effect=RuntimeError('Status update failed'))
    charging_manager_exit = AsyncMock()
    save_actor_state = AsyncMock()
    monkeypatch.setattr(_ActorType, 'set_status_message', set_status_message)
    monkeypatch.setattr(ChargingManagerImplementation, '__aexit__', charging_manager_exit)
    monkeypatch.setattr(_ActorType, '_save_actor_state', save_actor_state)

    # Explicitly set exit_process=True since in Pytest env it defaults to False.
    actor = Actor(exit_process=True)
    await actor.init()

    with pytest.raises(SystemExit) as exc_info:
        await actor.exit(exit_code=7, status_message='Done')

    # The mock replaces a class attribute, so it is not bound and does not receive `self`.
    set_status_message.assert_called_once_with('Done', is_terminal=True)
    assert [r for r in caplog.records if r.msg == 'Failed to set terminal status message']
    assert exc_info.value.code == 7
    assert actor.event_manager.active is False
    charging_manager_exit.assert_called_once()
    save_actor_state.assert_called_once()


def set_up_platform_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ApifyEnvVars.IS_AT_HOME, '1')
    monkeypatch.setenv(ActorEnvVars.RUN_ID, 'test-run-id')
    # On the platform, init fetches the run for the charging manager and reads the child run registry from the API.
    monkeypatch.setattr(ChargingManagerImplementation, '__aenter__', AsyncMock())
    monkeypatch.setattr(ChargingManagerImplementation, '__aexit__', AsyncMock())
    monkeypatch.setattr(ChildRunRegistry, 'load', AsyncMock(return_value={}))


@pytest.mark.parametrize(
    ('is_at_home', 'expected_calls'),
    [
        pytest.param(True, [mock.call('Crawled 1/2 pages')], id='on-platform'),
        pytest.param(False, [], id='locally'),
    ],
)
async def test_crawler_status_is_forwarded_to_run_status_message(
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_at_home: bool,
    expected_calls: list[Any],
) -> None:
    """A `CRAWLER_STATUS` event sets the run status message on the platform and does nothing locally."""
    if is_at_home:
        set_up_platform_env(monkeypatch)
    set_status_message = AsyncMock()
    monkeypatch.setattr(_ActorType, 'set_status_message', set_status_message)

    async with Actor() as actor:
        actor.event_manager.emit(
            event=Event.CRAWLER_STATUS,
            event_data=EventCrawlerStatusData(message='Crawled 1/2 pages', crawler_id=1),
        )
        await actor.event_manager.wait_for_all_listeners_to_complete()
        assert set_status_message.call_args_list == expected_calls


async def test_failed_crawler_status_forwarding_logs_warning(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure to set a forwarded crawler status message is logged as a warning and does not propagate."""
    set_up_platform_env(monkeypatch)
    monkeypatch.setattr(_ActorType, 'set_status_message', AsyncMock(side_effect=RuntimeError('Update failed')))

    async with Actor() as actor:
        actor.event_manager.emit(
            event=Event.CRAWLER_STATUS,
            event_data=EventCrawlerStatusData(message='Crawled 1/2 pages', crawler_id=1),
        )
        await actor.event_manager.wait_for_all_listeners_to_complete()

    records = [r for r in caplog.records if r.msg == 'Failed to forward the crawler status message to the Actor run']
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING


async def test_slow_crawler_status_forwarding_times_out(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forwarded crawler status update that exceeds the timeout is abandoned with a warning."""
    set_up_platform_env(monkeypatch)
    monkeypatch.setattr('apify._actor.STATUS_MESSAGE_UPDATE_TIMEOUT', timedelta(milliseconds=10))

    async def hanging_update(*_args: object, **_kwargs: object) -> None:
        await asyncio.sleep(60)

    apify_client_async_patcher.patch('run', 'update', replacement_method=hanging_update)

    async with Actor() as actor:
        actor.event_manager.emit(
            event=Event.CRAWLER_STATUS,
            event_data=EventCrawlerStatusData(message='Crawled 1/2 pages', crawler_id=1),
        )
        await asyncio.wait_for(actor.event_manager.wait_for_all_listeners_to_complete(), timeout=5)

    records = [r for r in caplog.records if r.msg.startswith('Failed to set status message')]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING


async def test_crawler_status_does_not_follow_terminal_status_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """A crawler status message emitted right before exit does not overwrite the terminal status message."""
    set_up_platform_env(monkeypatch)
    set_status_message = AsyncMock()
    monkeypatch.setattr(_ActorType, 'set_status_message', set_status_message)

    actor = Actor()
    await actor.init()

    # The listener task only starts at the first `await` inside `exit()`, after the Actor began exiting.
    actor.event_manager.emit(
        event=Event.CRAWLER_STATUS,
        event_data=EventCrawlerStatusData(message='Crawled 1/2 pages', crawler_id=1),
    )
    await actor.exit(status_message='Done')

    assert set_status_message.call_args_list == [mock.call('Done', is_terminal=True)]


async def test_terminal_status_message_waits_for_in_flight_crawler_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """The terminal status message is sent only after a crawler status update already in flight completes."""
    set_up_platform_env(monkeypatch)
    updates = Mock()
    forwarding_started = asyncio.Event()

    async def set_status_message(_self: Any, status_message: str, *, is_terminal: bool | None = None) -> None:
        updates.start(status_message)
        if not is_terminal:
            forwarding_started.set()
            await asyncio.sleep(0.05)
        updates.end(status_message)

    monkeypatch.setattr(_ActorType, 'set_status_message', set_status_message)

    actor = Actor()
    await actor.init()
    actor.event_manager.emit(
        event=Event.CRAWLER_STATUS,
        event_data=EventCrawlerStatusData(message='Crawled 1/2 pages', crawler_id=1),
    )
    await forwarding_started.wait()
    await actor.exit(status_message='Done')

    assert updates.mock_calls == [
        mock.call.start('Crawled 1/2 pages'),
        mock.call.end('Crawled 1/2 pages'),
        mock.call.start('Done'),
        mock.call.end('Done'),
    ]


@pytest.mark.parametrize(
    ('first_with_call', 'second_with_call'),
    [
        pytest.param(False, False, id='both-without-call'),
        pytest.param(False, True, id='first-without-call'),
        pytest.param(True, False, id='second-without-call'),
        pytest.param(True, True, id='both-with-call'),
    ],
)
async def test_actor_sequential_contexts(*, first_with_call: bool, second_with_call: bool) -> None:
    """Test that Actor and Actor() can be used in two sequential async context manager blocks."""
    mock = AsyncMock()
    async with Actor(exit_process=False) if first_with_call else Actor as actor:
        await mock()
        assert actor._active is True

    # After exiting the context, new Actor instance can be created without conflicts.
    async with Actor() if second_with_call else Actor as actor:
        await mock()
        assert actor._active is True

    # The mock should have been called twice, once in each context.
    assert mock.call_count == 2


@pytest.mark.parametrize(
    ('param_name', 'value'),
    [
        pytest.param('exit_code', 1, id='exit-code'),
        pytest.param('status_message', 'done', id='status-message'),
    ],
)
@pytest.mark.parametrize(
    'via_instance',
    [
        pytest.param(False, id='class'),
        pytest.param(True, id='instance'),
    ],
)
def test_actor_constructor_rejects_exit_code_and_status_message(
    *,
    via_instance: bool,
    param_name: str,
    value: Any,
) -> None:
    """Actor constructor and instance call reject `exit_code` and `status_message`."""
    with pytest.raises(TypeError, match=f"unexpected keyword argument '{param_name}'"):
        if via_instance:
            _ActorType()(**{param_name: value})
        else:
            _ActorType(**{param_name: value})
