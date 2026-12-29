from __future__ import annotations

import asyncio
import logging
import warnings
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from apify_client import ApifyClientAsync
from apify_client._models import Run
from apify_client._resource_clients import KeyValueStoreClientAsync
from crawlee.events._types import Event

from apify import Actor, Webhook
from apify._actor import _ActorType
from apify._consts import ApifyEnvVars

if TYPE_CHECKING:
    from ..conftest import ApifyClientAsyncPatcher


@pytest.fixture
def fake_actor_run() -> Run:
    return Run.model_validate(
        {
            'id': 'asdfasdf',
            'buildId': '3ads35',
            'buildNumber': '3.4.5',
            'actId': 'actor_id',
            'actorId': 'actor_id',
            'userId': 'user_id',
            'startedAt': '2024-08-08T12:12:44Z',
            'status': 'RUNNING',
            'meta': {'origin': 'API'},
            'containerUrl': 'http://0.0.0.0:3333',
            'defaultDatasetId': 'dhasdrfughaerguoi',
            'defaultKeyValueStoreId': 'asjkldhguiofg',
            'defaultRequestQueueId': 'lkjgklserjghios',
            'generalAccess': 'RESTRICTED',
            'stats': {
                'inputBodyLen': 0,
                'restartCount': 0,
                'resurrectCount': 0,
                'memAvgBytes': 0,
                'memMaxBytes': 0,
                'memCurrentBytes': 0,
                'cpuAvgUsage': 0,
                'cpuMaxUsage': 0,
                'cpuCurrentUsage': 0,
                'netRxBytes': 0,
                'netTxBytes': 0,
                'durationMillis': 3333,
                'runTimeSecs': 33,
                'metamorph': 0,
                'computeUnits': 4.33,
            },
            'options': {
                'build': '',
                'timeoutSecs': 44,
                'memoryMbytes': 4096,
                'diskMbytes': 16384,
            },
        }
    )


@pytest.fixture(autouse=True)
def run_waiting(apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run) -> SimpleNamespace:
    """Make waiting for a run and redirecting its log work without the API, as `Actor.call_task` does both.

    Returns the run that the wait ends with, and the mocks that stand in for `RunClientAsync.get_streamed_log` and
    `get_status_message_watcher`.
    """
    mocks = SimpleNamespace(
        finished_run=fake_actor_run.model_copy(update={'status': 'SUCCEEDED'}),
        get_streamed_log=Mock(return_value=MagicMock(last_redirected_at=None)),
        get_status_message_watcher=Mock(return_value=MagicMock()),
    )
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=mocks.finished_run)
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=mocks.get_streamed_log)
    apify_client_async_patcher.patch(
        'run', 'get_status_message_watcher', replacement_method=mocks.get_status_message_watcher
    )
    return mocks


async def test_new_client_config_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    token = 'my-token'
    monkeypatch.setenv(ApifyEnvVars.TOKEN, token)
    my_actor = _ActorType()
    await my_actor.init()

    client = my_actor.new_client()
    assert isinstance(client, ApifyClientAsync)
    assert client.token == token

    passed_token = 'my-passed-token'
    client_with_token = my_actor.new_client(token=passed_token)
    assert isinstance(client_with_token, ApifyClientAsync)
    assert client_with_token.token == passed_token

    await my_actor.exit()


async def test_new_client_uses_configured_api_public_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """`new_client` builds public URLs on the configured `api_public_base_url` host."""
    monkeypatch.setenv(ApifyEnvVars.API_BASE_URL, 'http://internal-api.example.com')
    monkeypatch.setenv(ApifyEnvVars.API_PUBLIC_BASE_URL, 'https://public-api.example.com')
    monkeypatch.setattr(KeyValueStoreClientAsync, 'get', AsyncMock(return_value=None))
    my_actor = _ActorType()
    await my_actor.init()

    client = my_actor.new_client()
    public_url = await client.key_value_store('store-id').get_record_public_url('key')
    assert public_url == 'https://public-api.example.com/v2/key-value-stores/store-id/records/key'

    client_with_override = my_actor.new_client(api_public_url='https://override.example.com')
    public_url = await client_with_override.key_value_store('store-id').get_record_public_url('key')
    assert public_url == 'https://override.example.com/v2/key-value-stores/store-id/records/key'

    await my_actor.exit()


async def test_call_actor(
    apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run, run_waiting: SimpleNamespace
) -> None:
    apify_client_async_patcher.patch('actor', 'start', return_value=fake_actor_run)
    actor_id = 'some-actor-id'

    async with Actor:
        run = await Actor.call(actor_id)

    assert run is run_waiting.finished_run
    [(start_args, start_kwargs)] = apify_client_async_patcher.calls['actor']['start']
    assert start_args[0].resource_id == actor_id
    assert start_kwargs['timeout'] == 'no_timeout'
    assert len(apify_client_async_patcher.calls['run']['wait_for_finish']) == 1


async def test_call_actor_task(
    apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run, run_waiting: SimpleNamespace
) -> None:
    apify_client_async_patcher.patch('task', 'start', return_value=fake_actor_run)
    task_id = 'some-task-id'

    async with Actor:
        run = await Actor.call_task(task_id)

    assert run is run_waiting.finished_run
    [(start_args, start_kwargs)] = apify_client_async_patcher.calls['task']['start']
    assert start_args[0].resource_id == task_id
    assert start_kwargs['timeout'] == 'no_timeout'
    assert len(apify_client_async_patcher.calls['run']['wait_for_finish']) == 1


async def test_call_actor_task_streams_run_log_by_default(
    apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run, run_waiting: SimpleNamespace
) -> None:
    """`Actor.call_task` redirects the log and the status messages of the run to the default logger."""
    apify_client_async_patcher.patch('task', 'start', return_value=fake_actor_run)

    async with Actor:
        await Actor.call_task('some-task-id')

    assert run_waiting.get_streamed_log.call_args.kwargs == {'to_logger': None, 'since': None}
    assert run_waiting.get_status_message_watcher.call_args.kwargs == {'to_logger': None}
    run_waiting.get_streamed_log.return_value.__aenter__.assert_awaited_once()
    run_waiting.get_status_message_watcher.return_value.__aenter__.assert_awaited_once()
    [(args, _)] = apify_client_async_patcher.calls['run']['wait_for_finish']
    assert args[0].resource_id == fake_actor_run.id


async def test_call_actor_task_streams_run_log_to_custom_logger(
    apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run, run_waiting: SimpleNamespace
) -> None:
    """`Actor.call_task` redirects the log of the run to the logger it is given."""
    custom_logger = logging.getLogger('custom')
    apify_client_async_patcher.patch('task', 'start', return_value=fake_actor_run)

    async with Actor:
        await Actor.call_task('some-task-id', logger=custom_logger)

    assert run_waiting.get_streamed_log.call_args.kwargs['to_logger'] is custom_logger
    assert run_waiting.get_status_message_watcher.call_args.kwargs['to_logger'] is custom_logger


async def test_call_actor_task_without_logger_only_waits(
    apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run, run_waiting: SimpleNamespace
) -> None:
    """`Actor.call_task` with `logger=None` waits for the run without redirecting its log or status messages."""
    apify_client_async_patcher.patch('task', 'start', return_value=fake_actor_run)

    async with Actor:
        run = await Actor.call_task('some-task-id', wait=timedelta(seconds=5), logger=None)

    assert run is run_waiting.finished_run
    run_waiting.get_streamed_log.assert_not_called()
    run_waiting.get_status_message_watcher.assert_not_called()
    [(_, kwargs)] = apify_client_async_patcher.calls['run']['wait_for_finish']
    assert kwargs == {'wait_duration': timedelta(seconds=5)}


async def test_call_actor_task_waits_for_the_run_when_the_log_redirect_fails(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    run_waiting: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`Actor.call_task` still waits for the started run when the redirect of its log cannot be set up."""
    run_waiting.get_streamed_log.side_effect = RuntimeError('API is down')
    apify_client_async_patcher.patch('task', 'start', return_value=fake_actor_run)

    async with Actor:
        run = await Actor.call_task('some-task-id')

    assert run is run_waiting.finished_run
    assert len(apify_client_async_patcher.calls['run']['wait_for_finish']) == 1
    assert 'Failed to redirect the log of the run' in caplog.text


async def test_start_actor_task(apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run) -> None:
    """`Actor.start_task` starts the task through the client's `task.start` and returns the run."""
    apify_client_async_patcher.patch('task', 'start', return_value=fake_actor_run)
    task_id = 'some-task-id'

    async with Actor:
        run = await Actor.start_task(task_id, {'foo': 'bar'})

    assert run is fake_actor_run
    calls = apify_client_async_patcher.calls['task']['start']
    assert len(calls) == 1
    assert calls[0][0][0].resource_id == task_id
    assert calls[0][1]['task_input'] == {'foo': 'bar'}


async def test_start_actor(apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run) -> None:
    apify_client_async_patcher.patch('actor', 'start', return_value=fake_actor_run)
    actor_id = 'some-id'

    async with Actor:
        await Actor.start(actor_id)

    assert len(apify_client_async_patcher.calls['actor']['start']) == 1
    assert apify_client_async_patcher.calls['actor']['start'][0][0][0].resource_id == actor_id


@pytest.mark.parametrize(
    ('client_resource', 'client_method', 'sdk_method'),
    [
        pytest.param('actor', 'start', 'start', id='start'),
        pytest.param('actor', 'start', 'call', id='call'),
        pytest.param('task', 'start', 'start_task', id='start-task'),
        pytest.param('task', 'start', 'call_task', id='call-task'),
    ],
)
@pytest.mark.usefixtures('run_waiting')
async def test_max_items_forwarded_to_client(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    client_resource: str,
    client_method: str,
    sdk_method: str,
) -> None:
    """`max_items` passed to any of the run-starting helpers reaches the API client."""
    apify_client_async_patcher.patch(client_resource, client_method, return_value=fake_actor_run)

    async with Actor:
        with pytest.warns(FutureWarning):
            await getattr(Actor, sdk_method)('some-id', max_items=42)

    assert apify_client_async_patcher.calls[client_resource][client_method][0][1]['max_items'] == 42


@pytest.mark.parametrize(
    ('client_resource', 'client_method', 'sdk_method'),
    [
        pytest.param('actor', 'start', 'start', id='start'),
        pytest.param('actor', 'start', 'call', id='call'),
        pytest.param('task', 'start', 'start_task', id='start-task'),
        pytest.param('task', 'start', 'call_task', id='call-task'),
        pytest.param('run', 'resurrect', 'resurrect', id='resurrect'),
    ],
)
@pytest.mark.usefixtures('run_waiting')
async def test_max_items_warns_deprecated(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    client_resource: str,
    client_method: str,
    sdk_method: str,
) -> None:
    """Passing `max_items` emits a `FutureWarning` that recommends `max_total_charge_usd` and points at the caller."""
    apify_client_async_patcher.patch(client_resource, client_method, return_value=fake_actor_run)

    async with Actor:
        with pytest.warns(FutureWarning, match='`max_total_charge_usd`') as record:
            await getattr(Actor, sdk_method)('some-id', max_items=42)

    # The garbage collector can emit unrelated warnings, e.g. a `ResourceWarning`, inside the block.
    future_warnings = [warning for warning in record if warning.category is FutureWarning]
    assert len(future_warnings) == 1
    assert future_warnings[0].filename == __file__


@pytest.mark.parametrize(
    ('client_resource', 'client_method', 'sdk_method'),
    [
        pytest.param('actor', 'start', 'start', id='start'),
        pytest.param('actor', 'start', 'call', id='call'),
        pytest.param('task', 'start', 'start_task', id='start-task'),
        pytest.param('task', 'start', 'call_task', id='call-task'),
        pytest.param('run', 'resurrect', 'resurrect', id='resurrect'),
    ],
)
@pytest.mark.usefixtures('run_waiting')
async def test_no_max_items_warning_without_max_items(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    client_resource: str,
    client_method: str,
    sdk_method: str,
) -> None:
    """The `max_items` deprecation warning is not emitted when `max_items` is not passed."""
    apify_client_async_patcher.patch(client_resource, client_method, return_value=fake_actor_run)

    async with Actor:
        with warnings.catch_warnings():
            warnings.simplefilter('error', FutureWarning)
            await getattr(Actor, sdk_method)('some-id')


@pytest.mark.parametrize(
    ('client_resource', 'client_method', 'sdk_method'),
    [
        pytest.param('actor', 'start', 'start', id='start'),
        pytest.param('actor', 'start', 'call', id='call'),
        pytest.param('task', 'start', 'start_task', id='start-task'),
        pytest.param('task', 'start', 'call_task', id='call-task'),
    ],
)
@pytest.mark.usefixtures('run_waiting')
async def test_max_total_charge_usd_forwarded_to_client(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    client_resource: str,
    client_method: str,
    sdk_method: str,
) -> None:
    """`max_total_charge_usd` passed to any of the run-starting helpers reaches the API client."""
    apify_client_async_patcher.patch(client_resource, client_method, return_value=fake_actor_run)

    async with Actor:
        await getattr(Actor, sdk_method)('some-id', max_total_charge_usd=Decimal('2.5'))

    kwargs = apify_client_async_patcher.calls[client_resource][client_method][0][1]
    assert kwargs['max_total_charge_usd'] == Decimal('2.5')


async def test_abort_actor_run(apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run) -> None:
    apify_client_async_patcher.patch('run', 'abort', return_value=fake_actor_run)
    run_id = 'some-run-id'

    async with Actor:
        await Actor.abort(run_id)

    assert len(apify_client_async_patcher.calls['run']['abort']) == 1
    assert apify_client_async_patcher.calls['run']['abort'][0][0][0].resource_id == run_id


async def test_resurrect_actor_run(apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run) -> None:
    """`Actor.resurrect` forwards the run ID and all options to the run client's `resurrect`."""
    apify_client_async_patcher.patch('run', 'resurrect', return_value=fake_actor_run)
    run_id = 'some-run-id'

    async with Actor:
        with pytest.warns(FutureWarning):
            run = await Actor.resurrect(
                run_id,
                build='beta',
                memory_mbytes=1024,
                timeout=timedelta(seconds=120),
                max_items=100,
                max_total_charge_usd=Decimal('2.5'),
                restart_on_error=True,
            )

    assert run is fake_actor_run
    calls = apify_client_async_patcher.calls['run']['resurrect']
    assert len(calls) == 1
    assert calls[0][0][0].resource_id == run_id
    assert calls[0][1] == {
        'build': 'beta',
        'memory_mbytes': 1024,
        'run_timeout': timedelta(seconds=120),
        'max_items': 100,
        'max_total_charge_usd': Decimal('2.5'),
        'restart_on_error': True,
    }


async def test_resurrect_with_inherited_timeout(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """`Actor.resurrect` with `timeout='inherit'` passes the remaining Actor time, clamped to 1 second when overdue."""
    apify_client_async_patcher.patch('run', 'resurrect', return_value=Mock())

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.timeout_at = datetime.now(tz=UTC) - timedelta(minutes=5)
        await Actor.resurrect('some-run-id', timeout='inherit')

    assert apify_client_async_patcher.calls['run']['resurrect'][0][1]['run_timeout'] == timedelta(seconds=1)


async def test_resurrect_with_invalid_timeout(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """`Actor.resurrect` raises `ValueError` for an invalid timeout without calling the API."""
    apify_client_async_patcher.patch('run', 'resurrect', return_value=Mock())

    async with Actor:
        with pytest.raises(ValueError, match='Invalid timeout'):
            await Actor.resurrect('some-run-id', timeout='invalid')  # ty: ignore[invalid-argument-type]

    assert 'resurrect' not in apify_client_async_patcher.calls['run']


# NOTE: The following methods are properly tested using integrations tests.


async def test_metamorph_fails_locally(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level('WARNING')
    async with Actor:
        await Actor.metamorph('random-id')

    matching = [r for r in caplog.records if 'Actor.metamorph()' in r.message]
    assert len(matching) == 1
    assert matching[0].levelname == 'WARNING'
    assert 'only supported when running on the Apify platform' in matching[0].message


async def test_reboot_fails_locally(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level('WARNING')
    async with Actor:
        await Actor.reboot()

    matching = [r for r in caplog.records if 'Actor.reboot()' in r.message]
    assert len(matching) == 1
    assert matching[0].levelname == 'WARNING'
    assert 'only supported when running on the Apify platform' in matching[0].message


async def test_add_webhook_fails_locally(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level('WARNING')
    async with Actor:
        await Actor.add_webhook(
            Webhook(
                event_types=['ACTOR.BUILD.ABORTED'],
                request_url='https://example.com',
            )
        )

    matching = [r for r in caplog.records if 'Actor.add_webhook()' in r.message]
    assert len(matching) == 1
    assert matching[0].levelname == 'WARNING'
    assert 'only supported when running on the Apify platform' in matching[0].message


async def test_add_webhook_idempotency_key_warns_deprecated() -> None:
    """Passing `idempotency_key` emits a `DeprecationWarning` that points at the caller."""
    webhook = Webhook(event_types=['ACTOR.BUILD.ABORTED'], request_url='https://example.com')
    async with Actor:
        with pytest.warns(DeprecationWarning, match='`idempotency_key`') as record:
            await Actor.add_webhook(webhook, idempotency_key='some-key')

    # The garbage collector can emit unrelated warnings, e.g. a `ResourceWarning`, inside the block.
    deprecation_warnings = [warning for warning in record if warning.category is DeprecationWarning]
    assert len(deprecation_warnings) == 1
    assert deprecation_warnings[0].filename == __file__


async def test_set_status_message_locally(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level('INFO')
    async with Actor:
        await Actor.set_status_message('test-status-message')

    matching_records = [record for record in caplog.records if 'test-status-message' in record.message]
    assert len(matching_records) == 1
    assert matching_records[0].levelname == 'INFO'
    assert '[Status message]: test-status-message' in matching_records[0].message


async def test_set_status_message_returns_updated_run(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
) -> None:
    """`Actor.set_status_message` on the platform updates the run and returns it."""
    apify_client_async_patcher.patch('run', 'update', return_value=fake_actor_run)

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'
        run = await Actor.set_status_message('almost there', is_terminal=True)

    assert run is fake_actor_run
    update_kwargs = apify_client_async_patcher.calls['run']['update'][0][1]
    assert update_kwargs == {'status_message': 'almost there', 'is_status_message_terminal': True}


async def test_set_status_message_warns_when_update_fails(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`Actor.set_status_message` logs a warning and returns `None` when the run update raises."""

    def failing_update(*_args: object, **_kwargs: object) -> Run:
        raise RuntimeError('Boom')

    apify_client_async_patcher.patch('run', 'update', replacement_method=failing_update)

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'
        run = await Actor.set_status_message('almost there')

    assert run is None
    matching_records = [record for record in caplog.records if 'Failed to set status message' in record.message]
    assert len(matching_records) == 1
    assert matching_records[0].levelname == 'WARNING'
    assert matching_records[0].message == 'Failed to set status message for Actor run with ID "some-run-id": Boom'


async def test_set_status_message_warns_when_update_times_out(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`Actor.set_status_message` logs a warning and returns `None` when the run update does not finish in time."""

    async def hanging_update(*_args: object, **_kwargs: object) -> Run:
        await asyncio.Event().wait()
        raise AssertionError('unreachable')

    apify_client_async_patcher.patch('run', 'update', replacement_method=hanging_update)
    monkeypatch.setattr('apify._actor.STATUS_MESSAGE_UPDATE_TIMEOUT', timedelta(milliseconds=10))

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'
        run = await Actor.set_status_message('almost there')

    assert run is None
    matching_records = [record for record in caplog.records if 'Failed to set status message' in record.message]
    assert len(matching_records) == 1
    assert matching_records[0].levelname == 'WARNING'
    assert matching_records[0].message == (
        'Failed to set status message for Actor run with ID "some-run-id": the update timed out after 0.01s.'
    )


async def test_set_terminal_status_message_locally(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level('INFO')
    async with Actor:
        await Actor.fail(status_message='test-terminal-message')

    matching_records = [record for record in caplog.records if 'test-terminal-message' in record.message]
    assert len(matching_records) == 1
    assert matching_records[0].levelname == 'INFO'
    assert '[Terminal status message]: test-terminal-message' in matching_records[0].message


async def test_push_data_with_empty_data() -> None:
    """Test that push_data returns result with `charged_count` 0 when data is empty."""
    async with Actor:
        result = await Actor.push_data([])
        assert result.charged_count == 0

        result = await Actor.push_data({})
        assert result.charged_count == 0


async def test_off_removes_event_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that Actor.off() removes an event listener."""
    monkeypatch.setenv(ApifyEnvVars.PERSIST_STATE_INTERVAL_MILLIS, '50')
    called = False

    async def listener(_data: object) -> None:
        nonlocal called
        called = True

    async with Actor:
        Actor.on(Event.PERSIST_STATE, listener)
        Actor.off(Event.PERSIST_STATE, listener)
        # Wait long enough for at least one PERSIST_STATE event to fire
        await asyncio.sleep(0.2)
        # Verify the listener was NOT called because it was removed
        assert called is False


_ACTOR_REMOTE_METHODS = [
    pytest.param('actor', 'start', 'start', 'some-actor-id', id='start'),
    pytest.param('actor', 'start', 'call', 'some-actor-id', id='call'),
    pytest.param('task', 'start', 'start_task', 'some-task-id', id='start-task'),
    pytest.param('task', 'start', 'call_task', 'some-task-id', id='call-task'),
]


@pytest.mark.parametrize(('client_resource', 'client_method', 'actor_method_name', 'entity_id'), _ACTOR_REMOTE_METHODS)
@pytest.mark.usefixtures('run_waiting')
async def test_remote_method_with_webhooks(
    *,
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    client_resource: str,
    client_method: str,
    actor_method_name: str,
    entity_id: str,
) -> None:
    """Test that start/call/start_task/call_task correctly serialize webhooks."""
    apify_client_async_patcher.patch(client_resource, client_method, return_value=fake_actor_run)

    async with Actor:
        actor_method = getattr(Actor, actor_method_name)
        await actor_method(
            entity_id,
            webhooks=[Webhook(event_types=['ACTOR.RUN.SUCCEEDED'], request_url='https://example.com')],
        )

    calls = apify_client_async_patcher.calls[client_resource][client_method]
    assert len(calls) == 1
    _, kwargs = calls[0][0], calls[0][1]
    assert 'webhooks' in kwargs
    assert kwargs['webhooks'] is not None


@pytest.mark.parametrize(('client_resource', 'client_method', 'actor_method_name', 'entity_id'), _ACTOR_REMOTE_METHODS)
@pytest.mark.usefixtures('run_waiting')
async def test_remote_method_with_timedelta_timeout(
    *,
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    client_resource: str,
    client_method: str,
    actor_method_name: str,
    entity_id: str,
) -> None:
    """Test that start/call/start_task/call_task accept a timedelta timeout."""
    apify_client_async_patcher.patch(client_resource, client_method, return_value=fake_actor_run)

    async with Actor:
        actor_method = getattr(Actor, actor_method_name)
        await actor_method(entity_id, timeout=timedelta(seconds=120))

    calls = apify_client_async_patcher.calls[client_resource][client_method]
    assert len(calls) == 1
    _, kwargs = calls[0][0], calls[0][1]
    assert kwargs.get('run_timeout') == timedelta(seconds=120)


@pytest.mark.parametrize(('client_resource', 'client_method', 'actor_method_name', 'entity_id'), _ACTOR_REMOTE_METHODS)
async def test_remote_method_with_invalid_timeout(
    *,
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    client_resource: str,
    client_method: str,
    actor_method_name: str,
    entity_id: str,
) -> None:
    """Test that start/call/start_task/call_task raise ValueError for invalid timeout."""
    apify_client_async_patcher.patch(client_resource, client_method, return_value=fake_actor_run)

    async with Actor:
        actor_method = getattr(Actor, actor_method_name)
        with pytest.raises(ValueError, match='Invalid timeout'):
            await actor_method(entity_id, timeout='invalid')


async def test_abort_with_status_message(
    apify_client_async_patcher: ApifyClientAsyncPatcher, fake_actor_run: Run
) -> None:
    """Test that abort() updates status message before aborting."""
    apify_client_async_patcher.patch('run', 'update', return_value=fake_actor_run)
    apify_client_async_patcher.patch('run', 'abort', return_value=fake_actor_run)

    async with Actor:
        await Actor.abort('run-id', status_message='Aborting due to error')

    assert len(apify_client_async_patcher.calls['run']['update']) == 1
    assert len(apify_client_async_patcher.calls['run']['abort']) == 1


async def test_get_remaining_time_warns_when_not_at_home(caplog: pytest.LogCaptureFixture) -> None:
    """Test that _get_remaining_time logs warning when not at home."""
    caplog.set_level('WARNING')
    async with Actor:
        # Actor is not at home, so _get_remaining_time should return None and log warning
        result = Actor._get_remaining_time()
        assert result is None
    assert any('inherit' in msg for msg in caplog.messages)


async def test_get_remaining_time_clamps_negative_to_one() -> None:
    """Test that _get_remaining_time returns 1 second instead of a negative value when timeout is in the past."""
    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.timeout_at = datetime.now(tz=UTC) - timedelta(minutes=5)

        result = Actor._get_remaining_time()
        assert result is not None
        assert result == timedelta(seconds=1)


async def test_get_remaining_time_returns_positive_when_timeout_in_future() -> None:
    """Test that _get_remaining_time returns a positive timedelta when timeout is in the future."""
    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.timeout_at = datetime.now(tz=UTC) + timedelta(minutes=5)

        result = Actor._get_remaining_time()
        assert result is not None
        assert result > timedelta(0)
        assert result <= timedelta(minutes=5)


@pytest.mark.parametrize('method_name', [pytest.param('start', id='start'), pytest.param('call', id='call')])
@pytest.mark.usefixtures('run_waiting')
async def test_actor_start_and_call_skipped_when_no_inherited_time_remains(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    method_name: str,
) -> None:
    """Test that Actor.start/Actor.call with `timeout='inherit'` is skipped when the run is past its timeout."""
    apify_client_async_patcher.patch('actor', 'start', return_value=fake_actor_run)

    # Child run tracking would write to the platform storage once the Actor pretends to be at home.
    async with Actor(track_child_runs=False):
        Actor.configuration.is_at_home = True
        Actor.configuration.timeout_at = datetime.now(tz=UTC) - timedelta(minutes=5)
        await getattr(Actor, method_name)('some-actor-id', timeout='inherit')

    assert len(apify_client_async_patcher.calls['actor']['start']) == 1
    assert apify_client_async_patcher.calls['actor']['start'][0][1]['run_timeout'] == timedelta(seconds=1)


@pytest.mark.parametrize(
    ('client_method', 'actor_method_name'),
    [
        pytest.param('start', 'start_task', id='start-task'),
        pytest.param('start', 'call_task', id='call-task'),
    ],
)
@pytest.mark.usefixtures('run_waiting')
async def test_actor_task_methods_skipped_when_no_inherited_time_remains(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    fake_actor_run: Run,
    client_method: str,
    actor_method_name: str,
) -> None:
    """Test that start_task/call_task with `timeout='inherit'` is skipped when the run is past its timeout."""
    apify_client_async_patcher.patch('task', client_method, return_value=fake_actor_run)

    # Child run tracking would write to the platform storage once the Actor pretends to be at home.
    async with Actor(track_child_runs=False):
        Actor.configuration.is_at_home = True
        Actor.configuration.timeout_at = datetime.now(tz=UTC) - timedelta(minutes=5)
        await getattr(Actor, actor_method_name)('some-task-id', timeout='inherit')

    assert len(apify_client_async_patcher.calls['task'][client_method]) == 1
    assert apify_client_async_patcher.calls['task'][client_method][0][1]['run_timeout'] == timedelta(seconds=1)


async def test_reboot_runs_all_listeners_even_when_one_fails(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that a failing pre-reboot event listener does not prevent other listeners from running.

    Directly injects raw async callables into the event manager's _listeners_to_wrappers
    to simulate exceptions escaping the wrapper layer (the scenario return_exceptions=True guards against).
    """
    apify_client_async_patcher.patch('run', 'reboot', return_value=None)

    persist_state_called = False
    migrating_called = False

    async def failing_listener(*_args: object) -> None:
        raise RuntimeError('persist_state listener error')

    async def successful_persist_state_listener(*_args: object) -> None:
        nonlocal persist_state_called
        persist_state_called = True

    async def successful_migrating_listener(*_args: object) -> None:
        nonlocal migrating_called
        migrating_called = True

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'

        # Inject raw listeners directly into the event manager's internal structure,
        # bypassing crawlee's wrapper that would catch exceptions on its own.
        listeners_map = Actor.event_manager._listeners_to_wrappers
        listeners_map[Event.PERSIST_STATE] = {
            failing_listener: [failing_listener],
            successful_persist_state_listener: [successful_persist_state_listener],
        }
        listeners_map[Event.MIGRATING] = {
            successful_migrating_listener: [successful_migrating_listener],
        }

        with caplog.at_level(logging.ERROR):
            await Actor.reboot(custom_after_sleep=timedelta(milliseconds=1))

    # All listeners ran despite the failure in one of them.
    assert persist_state_called
    assert migrating_called

    # The exception was logged.
    assert any('A pre-reboot event listener failed' in r.message for r in caplog.records)

    # The reboot API call was still made.
    assert len(apify_client_async_patcher.calls['run']['reboot']) == 1


async def test_reboot_proceeds_when_event_listener_exceeds_timeout(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that a hanging pre-reboot event listener does not block reboot beyond the timeout."""
    apify_client_async_patcher.patch('run', 'reboot', return_value=None)

    release_listener = asyncio.Event()

    async def hanging_listener(*_args: object) -> None:
        await release_listener.wait()

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'

        listeners_map = Actor.event_manager._listeners_to_wrappers
        listeners_map[Event.PERSIST_STATE] = {hanging_listener: [hanging_listener]}

        with caplog.at_level(logging.WARNING):
            await Actor.reboot(
                event_listeners_timeout=timedelta(milliseconds=50),
                custom_after_sleep=timedelta(milliseconds=1),
            )

        # Let the listener finish, so that exiting the context does not wait it out.
        release_listener.set()

    # The timeout was honored and logged.
    assert any('Pre-reboot event listeners did not finish within timeout' in r.message for r in caplog.records)

    # The reboot API call proceeded despite the hanging listener.
    assert len(apify_client_async_patcher.calls['run']['reboot']) == 1


async def test_reboot_waits_for_slow_persist_state_listener(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that a `PERSIST_STATE` listener that takes 10 seconds finishes before the reboot request."""
    reboot_mock = AsyncMock()
    apify_client_async_patcher.patch('run', 'reboot', replacement_method=reboot_mock)

    loop = asyncio.get_running_loop()
    real_time = loop.time
    clock_offset = 0.0
    monkeypatch.setattr(loop, 'time', lambda: real_time() + clock_offset)

    persisted = Mock()

    async def slow_persist_state_listener(*_args: object) -> None:
        nonlocal clock_offset
        # A slow key-value store write: the loop clock moves 10 seconds before the write completes.
        clock_offset += 10
        await asyncio.sleep(0.01)
        persisted()

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'

        listeners_map = Actor.event_manager._listeners_to_wrappers
        listeners_map[Event.PERSIST_STATE] = {slow_persist_state_listener: [slow_persist_state_listener]}

        reboot_mock.side_effect = lambda *_args, **_kwargs: persisted.assert_called_once()
        await Actor.reboot(custom_after_sleep=timedelta(0))

    reboot_mock.assert_awaited_once()


async def test_metamorph_with_zero_custom_after_sleep_does_not_sleep(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Test that an explicit `custom_after_sleep=timedelta(0)` is not replaced by the default sleep duration."""
    apify_client_async_patcher.patch('run', 'metamorph', return_value=None)

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'

        with patch('asyncio.sleep', new=AsyncMock()) as sleep_mock:
            await Actor.metamorph('target-actor-id', custom_after_sleep=timedelta(0))

        sleep_mock.assert_not_awaited()

    assert len(apify_client_async_patcher.calls['run']['metamorph']) == 1


async def test_reboot_with_zero_custom_after_sleep_does_not_sleep(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Test that an explicit `custom_after_sleep=timedelta(0)` is not replaced by the default sleep duration."""
    apify_client_async_patcher.patch('run', 'reboot', return_value=None)

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'

        with patch('asyncio.sleep', new=AsyncMock()) as sleep_mock:
            await Actor.reboot(custom_after_sleep=timedelta(0))

        sleep_mock.assert_not_awaited()

    assert len(apify_client_async_patcher.calls['run']['reboot']) == 1


async def test_reboot_can_be_retried_after_failed_attempt(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Test that a failed reboot API call does not permanently disable subsequent reboot attempts."""
    attempts = 0

    async def reboot_failing_once(*_args: object, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError('Reboot API error')

    apify_client_async_patcher.patch('run', 'reboot', replacement_method=reboot_failing_once)

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'

        with pytest.raises(RuntimeError, match='Reboot API error'):
            await Actor.reboot(custom_after_sleep=timedelta(milliseconds=1))

        # The retry must reach the API again instead of being silently skipped.
        await Actor.reboot(custom_after_sleep=timedelta(milliseconds=1))

    assert len(apify_client_async_patcher.calls['run']['reboot']) == 2


async def test_reboot_can_be_retried_after_cancelled_attempt(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Test that a cancelled reboot attempt does not permanently disable subsequent reboot attempts."""
    attempts = 0
    first_attempt_started = asyncio.Event()

    async def reboot_hanging_once(*_args: object, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            first_attempt_started.set()
            await asyncio.sleep(60)

    apify_client_async_patcher.patch('run', 'reboot', replacement_method=reboot_hanging_once)

    async with Actor:
        Actor.configuration.is_at_home = True
        Actor.configuration.actor_run_id = 'some-run-id'

        reboot_task = asyncio.create_task(Actor.reboot(custom_after_sleep=timedelta(milliseconds=1)))
        await first_attempt_started.wait()
        reboot_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reboot_task

        # The retry must reach the API again instead of being silently skipped.
        await Actor.reboot(custom_after_sleep=timedelta(milliseconds=1))

    assert len(apify_client_async_patcher.calls['run']['reboot']) == 2
