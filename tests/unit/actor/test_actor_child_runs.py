from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import warnings
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from apify_client._models import Run
from apify_client._resource_clients import RunClientAsync
from apify_client.errors import ApifyApiError, NotFoundError
from crawlee import service_locator
from crawlee.events import Event, EventAbortingData, EventPersistStateData

from ..._utils import poll_until_condition
from apify import Actor, Configuration, Webhook, _child_runs
from apify._actor import _ActorType
from apify._child_runs import (
    CHILD_RUNS_KEY,
    ChildRunClient,
    ChildRunRecord,
    ChildRunRegistry,
    checksum_request,
    checksum_run_options,
    name_key,
)
from apify._consts import ApifyEnvVars
from apify._webhook import to_client_representations
from apify.events import ApifyEventManager

if TYPE_CHECKING:
    from pytest_httpserver import HTTPServer

    from apify_client import ApifyClientAsync

    from ..conftest import ApifyClientAsyncPatcher
    from apify.storages import KeyValueStore


pytestmark = pytest.mark.filterwarnings('ignore:Child run features:UserWarning')


def make_run(run_id: str, status: str) -> Run:
    return Run.model_validate(
        {
            'id': run_id,
            'actId': 'actor_id',
            'userId': 'user_id',
            'startedAt': STARTED_AT,
            'status': status,
            'meta': {'origin': 'API'},
            'buildId': 'build_id',
            'defaultDatasetId': 'dataset_id',
            'defaultKeyValueStoreId': 'kvs_id',
            'defaultRequestQueueId': 'rq_id',
            'generalAccess': 'RESTRICTED',
            'stats': {'restartCount': 0, 'resurrectCount': 0, 'computeUnits': 0},
            'options': {'build': '', 'timeoutSecs': 44, 'memoryMbytes': 4096, 'diskMbytes': 16384},
        }
    )


STARTED_AT = '2024-08-08T12:12:44Z'


def stored_record(
    run_id: str,
    status: str,
    *,
    actor_id: str | None = 'some-actor',
    task_id: str | None = None,
    run_input: Any = None,
    options: dict[str, Any] | None = None,
    abort_with_parent: bool = False,
    last_redirected_log_at: str | None = None,
) -> dict[str, Any]:
    """Build the registry record of a named run as it is stored in the default KVS."""
    record = {
        'runId': run_id,
        'status': status,
        'abortWithParent': abort_with_parent,
        'checksum': checksum_request(actor_id=actor_id, task_id=task_id, run_input=run_input, options=options),
    }
    if last_redirected_log_at is not None:
        record['lastRedirectedLogAt'] = last_redirected_log_at
    return record


def stored_registry(
    named: dict[str, dict[str, Any]] | None = None, runs: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Build the registry value as it is stored in the default KVS, from named records and records by their key."""
    named_runs = {name_key(name): record for name, record in (named or {}).items()}
    return {'runs': {**named_runs, **(runs or {})}}


def registry_keys() -> list[str]:
    """Return the keys of the records in the child run registry of the active Actor, in recording order."""
    return list(Actor._child_run_registry._get_records())


async def named_child_runs() -> dict[str, ChildRunClient]:
    """Return the clients from `Actor.child_runs()` of the runs started with a run name, by that name."""
    child_runs = await Actor.child_runs()
    return {client.run_name: client for client in child_runs if client.run_name is not None}


@pytest.fixture
def apify_event_manager() -> ApifyEventManager:
    """Make the Actor use `ApifyEventManager`, which delivers `ABORTING` on the platform, without a websocket."""
    event_manager = ApifyEventManager(Configuration.get_global_configuration())
    service_locator.set_event_manager(event_manager)
    return event_manager


async def record_child_run(
    name: str,
    run_id: str,
    *,
    actor_id: str | None = 'some-actor',
    task_id: str | None = None,
    run_input: Any = None,
    options: dict[str, Any] | None = None,
    last_redirected_log_at: str | None = None,
) -> None:
    """Seed the registry the way an earlier process of this Actor run would have left it, and reload it like init."""
    kvs = await Actor.open_key_value_store()
    record = stored_record(
        run_id,
        'RUNNING',
        actor_id=actor_id,
        task_id=task_id,
        run_input=run_input,
        options=options,
        last_redirected_log_at=last_redirected_log_at,
    )
    await kvs.set_value(CHILD_RUNS_KEY, stored_registry({name: record}))
    await Actor._child_run_registry.load()


async def test_named_start_records_run_in_kvs(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named start persists the name -> run ID entry to the default KVS as soon as the run starts."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        run = await Actor.start('some-actor', run_name='scrape-eu')
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert run.id == 'new-run'
    assert stored == stored_registry({'scrape-eu': stored_record('new-run', 'READY')})


@pytest.mark.parametrize(
    ('method', 'resource'),
    [
        pytest.param('start', 'actor', id='start'),
        pytest.param('call', 'actor', id='call'),
        pytest.param('start_task', 'task', id='start-task'),
        pytest.param('call_task', 'task', id='call-task'),
    ],
)
async def test_unnamed_run_is_recorded_under_its_run_id(
    apify_client_async_patcher: ApifyClientAsyncPatcher, method: str, resource: str
) -> None:
    """A run started without a name is recorded under `run:<run ID>`, and a call records its final status."""
    apify_client_async_patcher.patch(resource, 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'SUCCEEDED'))

    async with Actor:
        kwargs = {'logger': None} if method.startswith('call') else {}
        await getattr(Actor, method)('some-id', **kwargs)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    status = 'SUCCEEDED' if method.startswith('call') else 'READY'
    assert stored == {'runs': {'run:new-run': {'runId': 'new-run', 'status': status, 'abortWithParent': False}}}


async def test_unnamed_runs_with_the_same_request_are_separate(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Two starts without a name start two runs, both listed in `Actor.child_runs()` in the order they were started."""
    runs = iter([make_run('first-run', 'READY'), make_run('second-run', 'READY')])
    apify_client_async_patcher.patch('actor', 'start', replacement_method=lambda *_args, **_kwargs: next(runs))

    async with Actor:
        await Actor.start('some-actor', {'q': 1})
        await Actor.start('some-actor', {'q': 1})
        run_ids = [client.resource_id for client in await Actor.child_runs()]
        keys = registry_keys()

    assert run_ids == ['first-run', 'second-run']
    assert keys == ['run:first-run', 'run:second-run']


@pytest.mark.parametrize(
    'status',
    [
        pytest.param('READY', id='ready'),
        pytest.param('RUNNING', id='running'),
        pytest.param('SUCCEEDED', id='succeeded'),
        pytest.param('FAILED', id='failed'),
        pytest.param('ABORTING', id='aborting'),
        pytest.param('ABORTED', id='aborted'),
        pytest.param('TIMING-OUT', id='timing-out'),
        pytest.param('TIMED-OUT', id='timed-out'),
    ],
)
async def test_named_start_returns_recorded_run_in_any_status(
    apify_client_async_patcher: ApifyClientAsyncPatcher, status: str
) -> None:
    """A recorded run is returned in the status it is in, without starting, resurrecting or waiting for a run."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', status))
    apify_client_async_patcher.patch('run', 'resurrect', return_value=make_run('old-run', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('old-run', 'SUCCEEDED'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.start('some-actor', run_name='scrape-eu')

    assert run.id == 'old-run'
    assert run.status == status
    assert apify_client_async_patcher.calls['actor']['start'] == []
    assert apify_client_async_patcher.calls['run']['resurrect'] == []
    assert apify_client_async_patcher.calls['run']['wait_for_finish'] == []


async def test_named_start_replaces_missing_run(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A recorded run that no longer exists is replaced by a new run under the same name, with a warning."""
    monkeypatch.setattr(_child_runs, '_NOT_FOUND_GRACE_SECS', 0)
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=None)

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.start('some-actor', run_name='scrape-eu')
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)
        child_runs = await named_child_runs()

    assert run.id == 'new-run'
    assert stored == stored_registry({'scrape-eu': stored_record('new-run', 'READY')})
    assert child_runs['scrape-eu'].resource_id == 'new-run'
    [warning] = [record for record in caplog.records if record.levelname == 'WARNING']
    assert 'Child run "name:scrape-eu" no longer exists' in warning.getMessage()
    assert warning.__dict__['run_id'] == 'old-run'


async def test_named_start_rejects_name_recorded_for_another_actor(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Reusing a name for a different Actor raises instead of attaching to the other Actor's run."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', actor_id='other-actor')
        with pytest.raises(ValueError, match='The run name "scrape-eu" was already used for a different Actor'):
            await Actor.start('some-actor', run_name='scrape-eu')

    assert apify_client_async_patcher.calls['actor']['start'] == []


async def test_named_start_rejects_name_recorded_for_task(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Reusing a task run's name for an Actor raises instead of attaching to the task's run."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', actor_id=None, task_id='some-task')
        with pytest.raises(ValueError, match='already used for a different Actor, task, input or run options'):
            await Actor.start('some-actor', run_name='scrape-eu')

    assert apify_client_async_patcher.calls['actor']['start'] == []


async def test_named_start_rejects_invalid_timeout_for_recorded_run(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """An invalid `timeout` raises a `ValueError` also when the call would return a recorded run."""
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        with pytest.raises(ValueError, match='Invalid timeout'):
            await Actor.start('some-actor', run_name='scrape-eu', timeout=60)  # ty: ignore[invalid-argument-type]


async def test_concurrent_named_starts_start_one_run(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """Concurrent starts under the same name start a single run and share it."""
    started = make_run('new-run', 'RUNNING')

    async def slow_start(*_args: Any, **_kwargs: Any) -> Run:
        await asyncio.sleep(0.05)
        return started

    apify_client_async_patcher.patch('actor', 'start', replacement_method=slow_start)
    apify_client_async_patcher.patch('run', 'get', return_value=started)

    async with Actor:
        runs = await asyncio.gather(*(Actor.start('some-actor', run_name='scrape-eu') for _ in range(3)))

    assert {run.id for run in runs} == {'new-run'}
    assert len(apify_client_async_patcher.calls['actor']['start']) == 1


async def test_concurrent_first_named_starts_share_one_registry(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent first named starts start a single run even when opening the default KVS yields to the event loop."""
    started = make_run('new-run', 'RUNNING')

    async def slow_start(*_args: Any, **_kwargs: Any) -> Run:
        await asyncio.sleep(0.05)
        return started

    apify_client_async_patcher.patch('actor', 'start', replacement_method=slow_start)
    apify_client_async_patcher.patch('run', 'get', return_value=started)
    open_key_value_store = _ActorType.open_key_value_store

    async def yielding_open_key_value_store(self: _ActorType, *args: Any, **kwargs: Any) -> KeyValueStore:
        # On the platform the default KVS is opened lazily through the API, so opening it suspends.
        await asyncio.sleep(0.01)
        return await open_key_value_store(self, *args, **kwargs)

    monkeypatch.setattr(_ActorType, 'open_key_value_store', yielding_open_key_value_store)

    # A fresh instance, since the registry binds the opener when the Actor is created.
    async with _ActorType() as actor:
        runs = await asyncio.gather(*(actor.start('some-actor', run_name='scrape-eu') for _ in range(3)))

    assert {run.id for run in runs} == {'new-run'}
    assert len(apify_client_async_patcher.calls['actor']['start']) == 1


async def test_named_call_waits_for_reattached_run(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named call waits for the reattached run, and streams the whole log of a run whose log was not redirected."""
    streamed_log = MagicMock(last_redirected_at=None)
    get_streamed_log = Mock(return_value=streamed_log)
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('old-run', 'SUCCEEDED'))
    apify_client_async_patcher.patch('run', 'get_status_message_watcher', return_value=MagicMock())
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=get_streamed_log)

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.call('some-actor', run_name='scrape-eu')

    assert run.status == 'SUCCEEDED'
    assert get_streamed_log.call_args.kwargs['since'] is None
    streamed_log.__aenter__.assert_awaited_once()


async def test_named_call_streams_new_run_log_from_start(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named call that starts a new run streams its log from the start."""
    get_streamed_log = Mock(return_value=MagicMock(last_redirected_at=None))
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'SUCCEEDED'))
    apify_client_async_patcher.patch('run', 'get_status_message_watcher', return_value=MagicMock())
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=get_streamed_log)

    async with Actor:
        run = await Actor.call('some-actor', run_name='scrape-eu')

    assert run.id == 'new-run'
    assert run.status == 'SUCCEEDED'
    assert get_streamed_log.call_args.kwargs['since'] is None
    assert apify_client_async_patcher.calls['actor']['call'] == []


@pytest.mark.parametrize(
    'status',
    [
        pytest.param('SUCCEEDED', id='succeeded'),
        pytest.param('FAILED', id='failed'),
        pytest.param('ABORTED', id='aborted'),
        pytest.param('TIMED-OUT', id='timed-out'),
    ],
)
async def test_named_call_returns_finished_run_without_waiting(
    apify_client_async_patcher: ApifyClientAsyncPatcher, status: str
) -> None:
    """A named call without a logger whose recorded run already finished returns it without waiting or streaming."""
    get_streamed_log = Mock(return_value=MagicMock(last_redirected_at=None))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', status))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=None)
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=get_streamed_log)

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.call('some-actor', run_name='scrape-eu', logger=None)

    assert run.id == 'old-run'
    assert run.status == status
    assert apify_client_async_patcher.calls['run']['wait_for_finish'] == []
    get_streamed_log.assert_not_called()


async def test_named_call_redirects_the_rest_of_a_finished_run_log(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named call whose recorded run finished redirects the part of its log that was not redirected yet."""
    streamed_log = MagicMock(last_redirected_at=datetime(2024, 8, 8, 12, 13, 5, tzinfo=UTC))
    get_streamed_log = Mock(return_value=streamed_log)
    log_client = Mock(get_as_bytes=AsyncMock(return_value=b'whole log'))
    monkeypatch.setattr(RunClientAsync, 'log', Mock(return_value=log_client))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'SUCCEEDED'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=None)
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=get_streamed_log)

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', last_redirected_log_at='2024-08-08T12:13:00.123Z')
        run = await Actor.call('some-actor', run_name='scrape-eu')
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert run.status == 'SUCCEEDED'
    assert get_streamed_log.call_args.kwargs['since'] == datetime(2024, 8, 8, 12, 13, 0, 124000, tzinfo=UTC)
    log_client.get_as_bytes.assert_awaited_once_with(raw=True)
    streamed_log._process_whole_log.assert_called_once_with(b'whole log')
    assert stored['runs'][name_key('scrape-eu')]['lastRedirectedLogAt'] == '2024-08-08T12:13:05.000Z'
    assert apify_client_async_patcher.calls['run']['wait_for_finish'] == []


async def test_named_call_returns_finished_run_when_its_log_redirect_fails(
    apify_client_async_patcher: ApifyClientAsyncPatcher, caplog: pytest.LogCaptureFixture
) -> None:
    """A named call whose recorded run finished returns it and records nothing when the log redirect fails."""
    get_streamed_log = Mock(side_effect=RuntimeError('API is down'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'SUCCEEDED'))
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=get_streamed_log)

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.call('some-actor', run_name='scrape-eu')
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert run.status == 'SUCCEEDED'
    assert 'Failed to redirect the log of the run' in caplog.text
    assert 'lastRedirectedLogAt' not in stored['runs'][name_key('scrape-eu')]


async def test_concurrent_named_calls_redirect_a_finished_run_log_once(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent calls for one finished recorded run redirect the rest of its log only once."""
    get_streamed_log = Mock(return_value=MagicMock(last_redirected_at=None))
    log_requested = asyncio.Event()
    release_log = asyncio.Event()

    async def get_as_bytes(**_: Any) -> bytes:
        log_requested.set()
        await release_log.wait()
        return b'whole log'

    monkeypatch.setattr(RunClientAsync, 'log', Mock(return_value=Mock(get_as_bytes=get_as_bytes)))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'SUCCEEDED'))
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=get_streamed_log)

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        first_call = asyncio.create_task(Actor.call('some-actor', run_name='scrape-eu'))
        await log_requested.wait()
        # The first call still redirects the log, so the second one returns the run without redirecting it.
        second_run = await Actor.call('some-actor', run_name='scrape-eu')
        release_log.set()
        first_run = await first_call

    assert first_run.id == second_run.id == 'old-run'
    get_streamed_log.assert_called_once()


@pytest.mark.parametrize(
    'redirected_at',
    [
        pytest.param(datetime(2024, 8, 8, 12, 13, 0, 123000, tzinfo=UTC), id='equal-timestamp'),
        pytest.param(datetime(2024, 8, 8, 12, 12, 59, tzinfo=UTC), id='older-timestamp'),
    ],
)
async def test_recording_redirected_log_keeps_a_later_timestamp(redirected_at: datetime) -> None:
    """A timestamp of a redirected log message that is not later than the recorded one is not recorded."""
    async with Actor:
        await record_child_run('scrape-eu', 'old-run', last_redirected_log_at='2024-08-08T12:13:00.123Z')
        await Actor._child_run_registry.record_redirected_log(name_key('scrape-eu'), 'old-run', redirected_at)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert stored['runs'][name_key('scrape-eu')]['lastRedirectedLogAt'] == '2024-08-08T12:13:00.123Z'


@pytest.mark.parametrize(
    ('status', 'finished_status'),
    [
        pytest.param('ABORTING', 'ABORTED', id='aborting'),
        pytest.param('TIMING-OUT', 'TIMED-OUT', id='timing-out'),
    ],
)
async def test_named_call_waits_for_settling_run(
    apify_client_async_patcher: ApifyClientAsyncPatcher, status: str, finished_status: str
) -> None:
    """A named call whose recorded run is aborting or timing out waits for it and returns it finished."""
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', status))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('old-run', finished_status))
    apify_client_async_patcher.patch('run', 'resurrect', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.call('some-actor', run_name='scrape-eu', logger=None)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert run.status == finished_status
    assert stored['runs']['name:scrape-eu']['status'] == finished_status
    assert apify_client_async_patcher.calls['run']['resurrect'] == []


async def test_named_call_returns_active_run_when_wait_runs_out(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A named call whose `wait` runs out returns the run in its current status."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'RUNNING'))

    async with Actor:
        run = await Actor.call('some-actor', run_name='scrape-eu', wait=timedelta(seconds=1), logger=None)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert run.status == 'RUNNING'
    assert stored['runs']['name:scrape-eu']['status'] == 'RUNNING'
    [(_, kwargs)] = apify_client_async_patcher.calls['run']['wait_for_finish']
    assert kwargs['wait_duration'] == timedelta(seconds=1)


async def test_named_call_without_logger_only_waits(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named call with `logger=None` waits for the run without redirecting its log or status messages."""
    get_streamed_log = Mock(return_value=MagicMock(last_redirected_at=None))
    get_status_message_watcher = Mock(return_value=MagicMock())
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'SUCCEEDED'))
    apify_client_async_patcher.patch('run', 'get_status_message_watcher', replacement_method=get_status_message_watcher)
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=get_streamed_log)

    async with Actor:
        run = await Actor.call('some-actor', run_name='scrape-eu', logger=None)

    assert run.status == 'SUCCEEDED'
    assert len(apify_client_async_patcher.calls['run']['wait_for_finish']) == 1
    get_streamed_log.assert_not_called()
    get_status_message_watcher.assert_not_called()


@pytest.mark.parametrize(
    'record',
    [
        pytest.param({'runId': 'old-run'}, id='without-status'),
        pytest.param({'runId': 'old-run', 'status': 'RUNNING'}, id='without-abort-with-parent'),
    ],
)
async def test_init_rejects_malformed_registry(record: dict[str, Any]) -> None:
    """Init raises a `ValueError` naming the key when the registry in the default KVS is malformed, and tears down."""
    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'scrape-eu': record}))

    with pytest.raises(ValueError, match=CHILD_RUNS_KEY):
        await Actor.init()

    assert not Actor._active
    assert not Actor.event_manager.active


async def test_init_does_not_read_the_actor_child_runs_key() -> None:
    """A value under the `__ACTOR_CHILD_RUNS` key is not read as the registry."""
    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value('__ACTOR_CHILD_RUNS', {'scrape-eu': {'runId': 'old-run'}})

    async with Actor:
        child_runs = await Actor.child_runs()

    assert child_runs == []


async def test_named_call_task_records_run_in_kvs(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named task call starts the task, records the run under the task ID, and waits for it."""
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'SUCCEEDED'))

    async with Actor:
        run = await Actor.call_task('some-task', run_name='scrape-eu', logger=None)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert run.status == 'SUCCEEDED'
    assert stored == stored_registry(
        {'scrape-eu': stored_record('new-run', 'SUCCEEDED', actor_id=None, task_id='some-task')}
    )
    assert apify_client_async_patcher.calls['task']['call'] == []


async def test_named_call_task_waits_for_reattached_run(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named task call waits for the recorded running run without starting the task again."""
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('old-run', 'SUCCEEDED'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', actor_id=None, task_id='some-task')
        run = await Actor.call_task('some-task', run_name='scrape-eu', logger=None)

    assert run.id == 'old-run'
    assert run.status == 'SUCCEEDED'
    assert apify_client_async_patcher.calls['task']['start'] == []


@pytest.mark.parametrize(
    ('last_redirected_log_at', 'since'),
    [
        pytest.param(None, None, id='new-run'),
        pytest.param(
            '2024-08-08T12:13:00.123Z',
            datetime(2024, 8, 8, 12, 13, 0, 124000, tzinfo=UTC),
            id='reattached-run-with-redirected-log',
        ),
    ],
)
async def test_named_call_task_streams_run_log(
    apify_client_async_patcher: ApifyClientAsyncPatcher, *, last_redirected_log_at: str | None, since: datetime | None
) -> None:
    """A named task call streams the whole log of a new run, and a reattached run's log after the redirected part."""
    streamed_log = MagicMock(last_redirected_at=None)
    get_streamed_log = Mock(return_value=streamed_log)
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('some-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('some-run', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('some-run', 'SUCCEEDED'))
    apify_client_async_patcher.patch('run', 'get_status_message_watcher', return_value=MagicMock())
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=get_streamed_log)

    async with Actor:
        if last_redirected_log_at is not None:
            await record_child_run(
                'scrape-eu',
                'some-run',
                actor_id=None,
                task_id='some-task',
                last_redirected_log_at=last_redirected_log_at,
            )
        run = await Actor.call_task('some-task', run_name='scrape-eu')

    assert run.status == 'SUCCEEDED'
    assert get_streamed_log.call_args.kwargs['since'] == since
    streamed_log.__aenter__.assert_awaited_once()


async def test_call_records_last_redirected_log_timestamp(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A call records the timestamp of the last redirected log message with the run once the redirect ends."""
    streamed_log = MagicMock(last_redirected_at=datetime(2024, 8, 8, 12, 13, 0, 123000, tzinfo=UTC))
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'get_status_message_watcher', return_value=MagicMock())
    apify_client_async_patcher.patch('run', 'get_streamed_log', return_value=streamed_log)

    async with Actor:
        await Actor.call('some-actor', run_name='scrape-eu', wait=timedelta(seconds=1))
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert stored['runs'][name_key('scrape-eu')]['lastRedirectedLogAt'] == '2024-08-08T12:13:00.123Z'


async def test_call_records_last_redirected_log_timestamp_on_persist_state(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A call in progress records the timestamp of the last redirected log message at a `PERSIST_STATE` event."""
    streamed_log = MagicMock(last_redirected_at=datetime(2024, 8, 8, 12, 13, 0, 123000, tzinfo=UTC))
    redirect_started = asyncio.Event()
    streamed_log.__aenter__.side_effect = lambda *_: redirect_started.set()
    run_finished = asyncio.Event()

    async def wait_for_finish(*_: Any, **__: Any) -> Run:
        await run_finished.wait()
        return make_run('new-run', 'SUCCEEDED')

    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', replacement_method=wait_for_finish)
    apify_client_async_patcher.patch('run', 'get_status_message_watcher', return_value=MagicMock())
    apify_client_async_patcher.patch('run', 'get_streamed_log', return_value=streamed_log)

    async with Actor:
        call = asyncio.create_task(Actor.call('some-actor', run_name='scrape-eu'))
        try:
            await redirect_started.wait()
            Actor.event_manager.emit(event=Event.PERSIST_STATE, event_data=EventPersistStateData(is_migrating=True))
            await Actor.event_manager.wait_for_all_listeners_to_complete()
            kvs = await Actor.open_key_value_store()
            stored = await kvs.get_value(CHILD_RUNS_KEY)
        finally:
            run_finished.set()
            await call

    assert stored['runs'][name_key('scrape-eu')]['lastRedirectedLogAt'] == '2024-08-08T12:13:00.123Z'


async def test_record_without_redirected_log_stores_no_timestamp(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A run whose log was not redirected is stored without the timestamp of the last redirected log message."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        await Actor.start('some-actor', run_name='scrape-eu')
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert 'lastRedirectedLogAt' not in stored['runs'][name_key('scrape-eu')]


@pytest.mark.parametrize(
    ('method', 'resource'),
    [
        pytest.param('call', 'actor', id='call'),
        pytest.param('call_task', 'task', id='call-task'),
    ],
)
async def test_concurrent_named_calls_redirect_the_run_log_once(
    apify_client_async_patcher: ApifyClientAsyncPatcher, method: str, resource: str
) -> None:
    """Concurrent calls under one name share one run, and only one of them redirects its log."""
    get_streamed_log = Mock(return_value=MagicMock(last_redirected_at=None))
    call_count = 3
    # The run finishes only once all calls wait for it, so the first redirect is still active when the other calls reach
    # `_wait_for_run`.
    all_calls_waiting = asyncio.Barrier(call_count)

    async def wait_for_finish(*_args: Any, **_kwargs: Any) -> Run:
        await asyncio.wait_for(all_calls_waiting.wait(), timeout=10)
        return make_run('new-run', 'SUCCEEDED')

    apify_client_async_patcher.patch(resource, 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('new-run', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', replacement_method=wait_for_finish)
    apify_client_async_patcher.patch('run', 'get_status_message_watcher', return_value=MagicMock())
    apify_client_async_patcher.patch('run', 'get_streamed_log', replacement_method=get_streamed_log)

    async with Actor:
        calls = [getattr(Actor, method)('some-id', run_name='scrape-eu') for _ in range(call_count)]
        runs = await asyncio.gather(*calls)

    assert {run.status for run in runs} == {'SUCCEEDED'}
    assert len(apify_client_async_patcher.calls[resource]['start']) == 1
    assert get_streamed_log.call_count == 1


async def test_named_call_task_returns_aborted_run(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named task call whose recorded run was aborted returns it without resurrecting it."""
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'ABORTED'))
    apify_client_async_patcher.patch('run', 'resurrect', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', actor_id=None, task_id='some-task')
        run = await Actor.call_task('some-task', run_name='scrape-eu', logger=None)

    assert run.id == 'old-run'
    assert run.status == 'ABORTED'
    assert apify_client_async_patcher.calls['task']['start'] == []
    assert apify_client_async_patcher.calls['run']['resurrect'] == []


async def test_named_call_task_rejects_name_recorded_for_actor(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Reusing an Actor run's name for a task raises instead of attaching to the Actor's run."""
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        with pytest.raises(ValueError, match='already used for a different Actor, task, input or run options'):
            await Actor.call_task('some-task', run_name='scrape-eu', logger=None)

    assert apify_client_async_patcher.calls['task']['start'] == []


async def test_named_runs_forward_max_items_to_start(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """Named `start`, `call` and `call_task` pass `max_items` to the started run."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-task-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'SUCCEEDED'))

    async with Actor:
        await Actor.start('some-actor', run_name='started', max_items=10)
        await Actor.call('some-actor', run_name='called', max_items=20, logger=None)
        await Actor.call_task('some-task', run_name='task-called', max_items=30, logger=None)

    assert [kwargs['max_items'] for _, kwargs in apify_client_async_patcher.calls['actor']['start']] == [10, 20]
    [(_, task_kwargs)] = apify_client_async_patcher.calls['task']['start']
    assert task_kwargs['max_items'] == 30


async def test_named_start_warns_about_max_items_once(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named start with `max_items` warns about the deprecated option once, pointing at the caller."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        with pytest.warns(FutureWarning, match='max_items') as warnings:
            await Actor.start('some-actor', run_name='scrape-eu', max_items=10)

    future_warnings = [warning for warning in warnings if warning.category is FutureWarning]
    assert [warning.filename for warning in future_warnings] == [__file__]


async def test_named_start_task_records_run_in_kvs(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named task start records the run under the task ID without waiting for it."""
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        run = await Actor.start_task('some-task', run_name='scrape-eu')
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert run.id == 'new-run'
    assert stored == stored_registry(
        {'scrape-eu': stored_record('new-run', 'READY', actor_id=None, task_id='some-task')}
    )
    assert apify_client_async_patcher.calls['run']['wait_for_finish'] == []


async def test_named_start_task_reuses_recorded_run(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named task start returns the recorded running run without starting the task again."""
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', actor_id=None, task_id='some-task')
        run = await Actor.start_task('some-task', run_name='scrape-eu')

    assert run.id == 'old-run'
    assert apify_client_async_patcher.calls['task']['start'] == []


async def test_name_lock_is_dropped_after_named_start(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """The per-key lock is released from the registry once no named start holds it."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with _ActorType() as actor:
        await actor.start('some-actor', run_name='scrape-eu')
        assert len(actor._child_run_registry._key_locks) == 0


async def test_named_start_retries_recorded_run_not_found_yet(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A recorded run the API briefly reports as missing is looked up again and reattached, not replaced."""
    get_run = Mock(side_effect=[None, make_run('old-run', 'RUNNING')])
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', replacement_method=get_run)

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.start('some-actor', run_name='scrape-eu')

    assert run.id == 'old-run'
    assert get_run.call_count == 2
    assert apify_client_async_patcher.calls['actor']['start'] == []


@pytest.mark.parametrize(
    'status',
    [
        pytest.param('RUNNING', id='running'),
        pytest.param('SUCCEEDED', id='succeeded'),
        pytest.param('FAILED', id='failed'),
        pytest.param('ABORTED', id='aborted'),
    ],
)
async def test_named_start_rejects_name_recorded_with_other_input(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    status: str,
) -> None:
    """Reusing a name with a different input raises, whatever the status of the recorded run."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', status))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', run_input={'since': '2025-01-01'})
        with pytest.raises(ValueError, match='already used for a different Actor, task, input or run options'):
            await Actor.start('some-actor', {'since': '2026-01-01'}, run_name='scrape-eu')

    assert apify_client_async_patcher.calls['actor']['start'] == []
    assert apify_client_async_patcher.calls['run']['get'] == []


@pytest.mark.parametrize(
    ('recorded_options', 'call_options'),
    [
        pytest.param({}, {'build': 'beta'}, id='option-added'),
        pytest.param({'build': 'latest'}, {'build': 'beta'}, id='option-changed'),
        pytest.param({'forcePermissionLevel': 'FULL_PERMISSIONS'}, {}, id='option-removed'),
    ],
)
async def test_named_start_rejects_name_recorded_with_other_options(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    recorded_options: dict[str, Any],
    call_options: dict[str, Any],
) -> None:
    """Reusing a name with different run options raises."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', options=recorded_options)
        with pytest.raises(ValueError, match='already used for a different Actor, task, input or run options'):
            await Actor.start('some-actor', run_name='scrape-eu', **call_options)

    assert apify_client_async_patcher.calls['actor']['start'] == []


async def test_named_start_reuses_run_recorded_with_same_options(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A call with the recorded checked run options returns the recorded run, whatever its other run options."""
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'SUCCEEDED'))
    recorded_options = {
        'build': 'beta',
        'forcePermissionLevel': 'LIMITED_PERMISSIONS',
        'webhooks': [{'eventTypes': ['ACTOR.RUN.SUCCEEDED'], 'requestUrl': 'https://example.com/hook'}],
    }

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', options=recorded_options)
        run = await Actor.call(
            'some-actor',
            run_name='scrape-eu',
            build='beta',
            force_permission_level='LIMITED_PERMISSIONS',
            max_total_charge_usd=Decimal('1.50'),
            memory_mbytes=2048,
            restart_on_error=True,
            timeout=timedelta(seconds=90),
            webhooks=[Webhook(event_types=['ACTOR.RUN.SUCCEEDED'], request_url='https://example.com/hook')],
            token='other-token',
            wait=timedelta(seconds=5),
        )

    assert run.id == 'old-run'


async def test_named_start_ignores_input_key_order(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """An input equal to the recorded one up to key order reattaches to the recorded run."""
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run', run_input={'a': 1, 'nested': {'x': 1, 'y': 2}})
        run = await Actor.start('some-actor', {'nested': {'y': 2, 'x': 1}, 'a': 1}, run_name='scrape-eu')

    assert run.id == 'old-run'


@pytest.mark.parametrize(
    ('request_kwargs', 'expected'),
    [
        pytest.param(
            {
                'actor_id': 'some-actor',
                'task_id': None,
                'run_input': {
                    'urls': ['https://example.com'],
                    'maxPages': 10,
                    'nested': {'z': True, 'a': None},
                    'name': 'Žluťoučký',
                },
            },
            '79f4451cdbbc9bce11e153be41fe35ab3b0e64d1a0122cf7fafe897b6dfbab63',
            id='actor-with-input',
        ),
        pytest.param(
            {'actor_id': None, 'task_id': 'some-task', 'run_input': None},
            '141ee5857ab4cc98bc2cb9db49accebb94a84a44633abfc94a0ae2e80ad3c2cc',
            id='task-without-input',
        ),
    ],
)
def test_checksum_matches_js_sdk(request_kwargs: dict[str, Any], expected: str) -> None:
    """The request checksum equals the one the JS SDK computes for the same Actor or task and input."""
    assert checksum_request(**request_kwargs) == expected


def test_checksum_hashes_canonical_json_of_the_request() -> None:
    """The checksum is the SHA-256 of the request as canonical JSON, with sorted keys and no whitespace."""
    checksum = checksum_request(
        actor_id='some-actor',
        run_input={'b': [1.0, 2.5, 1e21, 1e-7], 'a': '\u00e9"\n'},
        options={'timeout': 60, 'memory': 256},
    )
    canonical = (
        '{"id":"some-actor","input":{"a":"\u00e9\\"\\n","b":[1,2.5,1e+21,1e-7]},'
        '"options":{"memory":256,"timeout":60},"type":"actor"}'
    )

    assert checksum == hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.parametrize(
    ('run_input', 'canonical_input'),
    [
        pytest.param({'n': 0.0}, '{"n":0}', id='zero'),
        pytest.param({'n': -0.5}, '{"n":-0.5}', id='negative-fraction'),
        pytest.param({'n': 0.001}, '{"n":0.001}', id='small-fraction'),
        pytest.param({'n': -12}, '{"n":-12}', id='negative-integer'),
        pytest.param({'on': False, 'off': None}, '{"off":null,"on":false}', id='false-and-null'),
        pytest.param(
            {'\ufb33': 1, '\U0001f600': 2}, '{"\U0001f600":2,"\ufb33":1}', id='keys-sorted-by-utf-16-code-units'
        ),
    ],
)
def test_checksum_serializes_json_values_canonically(run_input: Any, canonical_input: str) -> None:
    """The checksum writes numbers, literals and object keys the way RFC 8785 defines."""
    canonical = f'{{"id":"some-actor","input":{canonical_input},"type":"actor"}}'

    assert (
        checksum_request(actor_id='some-actor', run_input=run_input) == hashlib.sha256(canonical.encode()).hexdigest()
    )


def test_checksum_accepts_an_empty_content_type() -> None:
    """An empty content type counts as not set, the same as in the client."""
    assert checksum_request(actor_id='some-actor', run_input={'a': 1}, content_type='') == checksum_request(
        actor_id='some-actor', run_input={'a': 1}
    )


@pytest.mark.parametrize(
    ('first_input', 'second_input'),
    [
        pytest.param({'count': 1}, {'count': 1.0}, id='integer-and-equal-float'),
        pytest.param({'a': 1, 'b': 2}, {'b': 2, 'a': 1}, id='key-order'),
        pytest.param({'price': Decimal('1.50')}, {'price': '1.50'}, id='value-sent-as-string'),
    ],
)
def test_checksum_is_equal_for_inputs_sent_as_the_same_json(first_input: Any, second_input: Any) -> None:
    """Two inputs that the client sends as the same JSON document have the same checksum."""
    first = checksum_request(actor_id='some-actor', run_input=first_input)
    second = checksum_request(actor_id='some-actor', run_input=second_input)

    assert first == second


JSON_SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.floats(allow_nan=False, allow_infinity=False),
    st.integers(),
    st.text(),
)


@given(value=st.floats(allow_nan=False, allow_infinity=False))
def test_canonical_number_reads_back_as_the_same_float(value: float) -> None:
    """Any finite float is written with digits that parse back to the same float."""
    assert float(_child_runs._canonical_number(value)) == value


# Floats are left out: canonical JSON writes a float such as `1e20` without a fraction, so it reads back as an `int`.
@given(
    value=st.recursive(
        st.none() | st.booleans() | st.integers() | st.text(),
        lambda children: st.lists(children, max_size=5) | st.dictionaries(st.text(), children, max_size=5),
        max_leaves=20,
    )
)
def test_canonical_json_reads_back_as_the_same_value(value: Any) -> None:
    """A JSON value without floats, with integers of any size, parses back from its canonical JSON to an equal value."""
    assert json.loads(_child_runs._canonical_json(value)) == value


@given(data=st.data(), items=st.dictionaries(st.text(), JSON_SCALARS, max_size=8))
def test_checksum_does_not_depend_on_key_order(data: st.DataObject, items: dict[str, Any]) -> None:
    """Inputs with the same keys and values in any order have the same checksum."""
    shuffled = dict(data.draw(st.permutations(list(items.items()))))

    assert checksum_request(actor_id='some-actor', run_input=shuffled) == checksum_request(
        actor_id='some-actor', run_input=items
    )


def test_checksum_differs_for_actor_and_task_with_the_same_id() -> None:
    """An Actor and a task with the same ID have different checksums."""
    assert checksum_request(actor_id='some-id') != checksum_request(task_id='some-id')


def test_checksum_ignores_json_content_type_and_empty_options() -> None:
    """A JSON content type and no run options leave the checksum as it is without them."""
    plain = checksum_request(actor_id='some-actor', run_input={'a': 1})
    with_content_type = checksum_request(
        actor_id='some-actor', run_input={'a': 1}, content_type='application/json; charset=utf-8', options={}
    )

    assert plain == with_content_type


@pytest.mark.parametrize(
    ('run_input', 'content_type'),
    [
        pytest.param('{"a": 1}', None, id='string'),
        pytest.param(b'{"a": 1}', None, id='bytes'),
        pytest.param(io.BytesIO(b'{"a": 1}'), None, id='stream'),
        pytest.param(iter([b'{"a": ', b'1}']), None, id='iterator-of-chunks'),
        pytest.param({'a': 1}, 'text/plain', id='other-content-type'),
        pytest.param('{"a": 1', 'application/json', id='string-with-invalid-json'),
    ],
)
def test_checksum_leaves_out_input_not_sent_as_json(
    run_input: Any, content_type: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    """An input that the client does not serialize to JSON is left out of the checksum, with a warning."""
    checksum = checksum_request(
        actor_id='some-actor', run_input=run_input, content_type=content_type, run_name='scrape-eu'
    )

    assert checksum == checksum_request(actor_id='some-actor')
    assert 'The input of child run "scrape-eu" is not JSON' in caplog.text


@pytest.mark.parametrize(
    'content_type',
    [
        pytest.param('text/plain', id='text'),
        pytest.param('application/octet-stream', id='binary'),
    ],
)
@pytest.mark.parametrize(
    'require_json_input',
    [
        pytest.param(False, id='explicit-run-name'),
        pytest.param(True, id='implicit-run-name'),
    ],
)
def test_checksum_leaves_out_missing_input_whatever_its_content_type(
    *, content_type: str, require_json_input: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A missing input is left out of the checksum without a warning, also under a content type that is not JSON."""
    checksum = checksum_request(
        actor_id='some-actor', content_type=content_type, run_name='scrape-eu', require_json_input=require_json_input
    )

    assert checksum == checksum_request(actor_id='some-actor')
    assert 'is not JSON' not in caplog.text


@pytest.mark.parametrize(
    'run_input',
    [
        pytest.param('{"b": 2, "a": 1}', id='string'),
        pytest.param(b'{"b": 2, "a": 1}', id='bytes'),
    ],
)
def test_checksum_parses_input_sent_as_json_text(run_input: str | bytes) -> None:
    """A string or bytes input with a JSON content type has the checksum of the JSON document it holds."""
    checksum = checksum_request(actor_id='some-actor', run_input=run_input, content_type='application/json')

    assert checksum == checksum_request(actor_id='some-actor', run_input={'a': 1, 'b': 2})


def test_checksum_run_options_use_the_api_names_and_values() -> None:
    """The hashed run options carry the names and values of the API, and the options that are not set are left out."""
    options = checksum_run_options(
        build='beta',
        force_permission_level='FULL_PERMISSIONS',
        webhooks=to_client_representations(
            [Webhook(event_types=['ACTOR.RUN.FAILED'], request_url='https://example.com/hook')]
        ),
    )

    assert options == {
        'build': 'beta',
        'forcePermissionLevel': 'FULL_PERMISSIONS',
        'webhooks': [{'eventTypes': ['ACTOR.RUN.FAILED'], 'requestUrl': 'https://example.com/hook'}],
    }
    assert checksum_run_options() == {}


async def test_named_start_returns_recorded_run_for_input_not_sent_as_json(
    apify_client_async_patcher: ApifyClientAsyncPatcher, caplog: pytest.LogCaptureFixture
) -> None:
    """A named start with an input that is not sent as JSON returns the recorded run without checking the input."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.start('some-actor', 'plain text', run_name='scrape-eu')

    assert run.id == 'old-run'
    assert apify_client_async_patcher.calls['actor']['start'] == []
    assert 'was not checked against the recorded run' in caplog.text


async def test_reattached_run_status_is_recorded(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """Reattaching to a recorded run stores its current status."""
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'SUCCEEDED'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        await Actor.start('some-actor', run_name='scrape-eu')
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert stored == stored_registry({'scrape-eu': stored_record('old-run', 'SUCCEEDED')})


async def test_named_call_records_finished_status(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named call stores the status of the run once it finishes."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'FAILED'))

    async with Actor:
        await Actor.call('some-actor', run_name='scrape-eu', logger=None)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert stored == stored_registry({'scrape-eu': stored_record('new-run', 'FAILED')})


async def test_child_runs_is_empty_without_child_runs() -> None:
    """`Actor.child_runs()` is empty when no child run was started."""
    async with Actor:
        assert await Actor.child_runs() == []


async def test_child_runs_requires_initialized_actor() -> None:
    """`Actor.child_runs()` raises outside of the Actor context."""
    with pytest.raises(RuntimeError, match='not active'):
        await Actor.child_runs()


async def test_child_runs_includes_runs_recorded_before_init() -> None:
    """Init loads the runs recorded by an earlier process, so `Actor.child_runs()` has a client for each of them."""
    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(
            CHILD_RUNS_KEY,
            stored_registry(
                {
                    'scrape-eu': stored_record('eu-run', 'RUNNING'),
                    'scrape-us': stored_record('us-run', 'FAILED', actor_id=None, task_id='some-task'),
                },
                runs={'run:other-run': {'runId': 'other-run', 'status': 'SUCCEEDED', 'abortWithParent': False}},
            ),
        )

    async with Actor:
        child_runs = await Actor.child_runs()
        keys = registry_keys()

    assert [client.resource_id for client in child_runs] == ['eu-run', 'us-run', 'other-run']
    assert [client.run_name for client in child_runs] == ['scrape-eu', 'scrape-us', None]
    assert keys == ['name:scrape-eu', 'name:scrape-us', 'run:other-run']


async def test_child_runs_includes_run_started_in_this_process(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A run started by a named start shows up in `Actor.child_runs()` right away, with its `abort_with_parent`."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('new-run', 'ABORTING'))

    async with Actor:
        await Actor.start('some-actor', run_name='scrape-eu', abort_with_parent=True)
        [client] = await Actor.child_runs()
        records = dict(Actor._child_run_registry._get_records())

    assert client.resource_id == 'new-run'
    assert client.abort_with_parent is True
    assert records == {
        name_key('scrape-eu'): ChildRunRecord(
            run_id='new-run',
            status='READY',
            checksum=checksum_request(actor_id='some-actor'),
            abort_with_parent=True,
        )
    }


async def test_child_run_client_calls_the_api_for_its_run(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A client from `Actor.child_runs()` is a `RunClientAsync` for the run, with the settings of the API client."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('new-run', 'SUCCEEDED'))

    async with Actor:
        await Actor.start('some-actor')
        [client] = await Actor.child_runs()
        run = await client.get()
        default_http_client = Actor.apify_client._http_client

    assert isinstance(client, RunClientAsync)
    assert client._http_client is default_http_client
    assert run is not None
    assert run.status == 'SUCCEEDED'
    [((get_client,), _)] = apify_client_async_patcher.calls['run']['get']
    assert get_client is client
    assert client.resource_id == 'new-run'


async def test_child_run_client_abort_with_parent_is_read_only(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """The `abort_with_parent` property of a client from `Actor.child_runs()` cannot be set."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        await Actor.start('some-actor')
        [client] = await Actor.child_runs()

    with pytest.raises(AttributeError):
        client.abort_with_parent = True  # ty: ignore[invalid-assignment]
    assert client.abort_with_parent is False


async def test_child_runs_uses_client_of_named_start(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run started with a custom token gets a client with that token, a run recorded earlier the default one."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('custom-run', 'READY'))
    new_client = _ActorType.new_client
    clients_by_token: dict[str | None, ApifyClientAsync] = {}

    def recording_new_client(self: _ActorType, **kwargs: Any) -> ApifyClientAsync:
        client = new_client(self, **kwargs)
        clients_by_token[kwargs.get('token')] = client
        return client

    monkeypatch.setattr(_ActorType, 'new_client', recording_new_client)

    async with Actor:
        await record_child_run('recorded', 'recorded-run')
        await Actor.start('some-actor', run_name='custom', token='custom-token')
        child_runs = await named_child_runs()
        default_http_client = Actor.apify_client._http_client

    custom_http_client = clients_by_token['custom-token']._http_client
    assert custom_http_client is not default_http_client
    assert child_runs['custom']._http_client is custom_http_client
    assert child_runs['recorded']._http_client is default_http_client


async def test_child_runs_keeps_client_of_name_after_rejected_reuse(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A name reuse rejected for a different input leaves `Actor.child_runs()` with the original client."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('new-run', 'RUNNING'))

    async with Actor:
        await Actor.start('some-actor', {'since': '2025-01-01'}, run_name='scrape-eu')
        with pytest.raises(ValueError, match='already used for a different Actor, task, input or run options'):
            await Actor.start('some-actor', {'since': '2026-01-01'}, run_name='scrape-eu', token='other-token')
        child_runs = await named_child_runs()
        default_http_client = Actor.apify_client._http_client

    assert child_runs['scrape-eu']._http_client is default_http_client


async def test_child_runs_keeps_client_of_name_after_failed_lookup(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A named start whose lookup of the recorded run fails leaves `Actor.child_runs()` with the original client."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', replacement_method=Mock(side_effect=RuntimeError('forbidden')))

    async with Actor:
        await Actor.start('some-actor', run_name='scrape-eu')
        with pytest.raises(RuntimeError, match='forbidden'):
            await Actor.start('some-actor', run_name='scrape-eu', token='other-token')
        child_runs = await named_child_runs()
        default_http_client = Actor.apify_client._http_client

    assert child_runs['scrape-eu']._http_client is default_http_client


@pytest.mark.parametrize(
    'method',
    [
        pytest.param('start', id='start'),
        pytest.param('call', id='call'),
        pytest.param('start_task', id='start-task'),
        pytest.param('call_task', id='call-task'),
    ],
)
async def test_abort_with_parent_rejects_custom_token(
    apify_client_async_patcher: ApifyClientAsyncPatcher, method: str
) -> None:
    """`abort_with_parent` with a custom `token` raises before any run is started, since tokens are not stored."""
    for resource in ('actor', 'task'):
        apify_client_async_patcher.patch(resource, 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        with pytest.raises(ValueError, match='custom `token`'):
            await getattr(Actor, method)('some-id', abort_with_parent=True, token='other-token')

    for resource in ('actor', 'task'):
        assert apify_client_async_patcher.calls[resource]['start'] == []


async def test_named_start_records_abort_with_parent(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A named start with `abort_with_parent` records the flag with the run."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('new-run', 'ABORTING'))

    async with Actor:
        await Actor.start('some-actor', run_name='scrape-eu', abort_with_parent=True)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert stored['runs']['name:scrape-eu']['abortWithParent'] is True


async def test_named_call_task_records_abort_with_parent(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A named task call with `abort_with_parent` records the flag with the run."""
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'SUCCEEDED'))

    async with Actor:
        await Actor.call_task('some-task', run_name='scrape-eu', abort_with_parent=True, logger=None)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert stored['runs']['name:scrape-eu']['abortWithParent'] is True


async def test_reattach_replaces_recorded_abort_with_parent(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Reattaching under a name records the `abort_with_parent` value of the latest call."""
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('old-run', 'ABORTING'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        await Actor.start('some-actor', run_name='scrape-eu', abort_with_parent=True)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert stored['runs']['name:scrape-eu']['runId'] == 'old-run'
    assert stored['runs']['name:scrape-eu']['abortWithParent'] is True


async def test_aborting_event_aborts_marked_child_runs(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    caplog: pytest.LogCaptureFixture,
    apify_event_manager: ApifyEventManager,
) -> None:
    """On `ABORTING`, each child run marked `abort_with_parent` gets one graceful abort request and no status lookup."""
    aborted_runs = {
        'running-run': make_run('running-run', 'ABORTING'),
        'ready-run': make_run('ready-run', 'ABORTED'),
        'finished-run': make_run('finished-run', 'SUCCEEDED'),
    }

    async def abort_run(run_client: Any, *_args: Any, **_kwargs: Any) -> Run:
        return aborted_runs[run_client.resource_id]

    apify_client_async_patcher.patch('run', 'get', return_value=None)
    apify_client_async_patcher.patch('run', 'abort', replacement_method=abort_run)
    caplog.set_level('INFO')

    async with Actor:
        kvs = await Actor.open_key_value_store()
        records = {
            name: stored_record(run_id, 'RUNNING', abort_with_parent=marked)
            for name, run_id, marked in [
                ('running', 'running-run', True),
                ('ready', 'ready-run', True),
                ('finished', 'finished-run', True),
                ('unmarked', 'unmarked-run', False),
            ]
        }
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry(records))
        await Actor._child_run_registry.load()
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()

    aborts = apify_client_async_patcher.calls['run']['abort']
    assert sorted(args[0].resource_id for args, _ in aborts) == ['finished-run', 'ready-run', 'running-run']
    assert all(kwargs == {'gracefully': True} for _, kwargs in aborts)
    assert apify_client_async_patcher.calls['run']['get'] == []
    assert 'Aborted child run "name:running" with the parent' in caplog.text
    assert 'Aborted child run "name:ready" with the parent' in caplog.text
    assert 'Aborted child run "finished"' not in caplog.text


async def test_aborting_event_skips_a_child_run_that_no_longer_exists(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    caplog: pytest.LogCaptureFixture,
    apify_event_manager: ApifyEventManager,
) -> None:
    """A marked child run the API no longer knows is not reported as a failed abort."""
    not_found = NotFoundError(Mock(status_code=404, json=Mock(return_value={})), 1, method='POST')
    apify_client_async_patcher.patch('run', 'abort', replacement_method=Mock(side_effect=not_found))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        record = stored_record('gone-run', 'RUNNING', abort_with_parent=True)
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'gone': record}))
        await Actor._child_run_registry.load()
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()

    assert len(apify_client_async_patcher.calls['run']['abort']) == 1
    assert 'Failed to abort child run' not in caplog.text


async def test_failed_child_run_abort_does_not_stop_others(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    caplog: pytest.LogCaptureFixture,
    apify_event_manager: ApifyEventManager,
) -> None:
    """A child run that fails to abort is logged, and the other marked child runs are still aborted."""

    async def abort_run(run_client: Any, *_args: Any, **_kwargs: Any) -> Run:
        if run_client.resource_id == 'broken-run':
            raise RuntimeError('abort failed')
        return make_run(run_client.resource_id, 'ABORTING')

    apify_client_async_patcher.patch('run', 'abort', replacement_method=abort_run)

    async with Actor:
        kvs = await Actor.open_key_value_store()
        records = {
            name: stored_record(f'{name}-run', 'RUNNING', abort_with_parent=True) for name in ['broken', 'healthy']
        }
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry(records))
        await Actor._child_run_registry.load()
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()

    aborts = apify_client_async_patcher.calls['run']['abort']
    assert sorted(args[0].resource_id for args, _ in aborts) == ['broken-run', 'healthy-run']
    assert 'Failed to abort child run "name:broken"' in caplog.text
    assert 'Aborted child run "name:healthy" with the parent' in caplog.text


async def test_child_run_is_aborted_with_the_client_it_was_started_with() -> None:
    """A child run started with its own client is aborted with that client, not the default one."""
    default_client = Mock()
    child_client = Mock()
    child_client.run.return_value.abort = AsyncMock(return_value=make_run('new-run', 'ABORTING'))

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        await registry.find_or_start(
            name_key('scrape-eu'),
            checksum='checksum',
            client=child_client,
            start_run=AsyncMock(return_value=make_run('new-run', 'READY')),
            abort_with_parent=True,
        )
        await registry.abort_runs_with_parent(default_client)

    child_client.run.return_value.abort.assert_awaited_once_with(gracefully=True)
    default_client.run.assert_not_called()


async def test_rejected_named_start_keeps_the_client_used_to_abort() -> None:
    """A named start rejected for another Actor does not change the client its recorded run is aborted with."""
    default_client = Mock()
    default_client.run.return_value.abort = AsyncMock(return_value=make_run('old-run', 'ABORTING'))
    other_client = Mock()
    other_client.run.return_value.get = AsyncMock(return_value=make_run('old-run', 'RUNNING'))
    other_client.run.return_value.abort = AsyncMock()

    async with Actor:
        kvs = await Actor.open_key_value_store()
        record = stored_record('old-run', 'RUNNING', abort_with_parent=True)
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'scrape-eu': record}))
        registry = ChildRunRegistry()
        await registry.load()
        with pytest.raises(ValueError, match='already used for a different Actor, task, input or run options'):
            await registry.find_or_start(
                name_key('scrape-eu'),
                checksum='other-checksum',
                client=other_client,
                start_run=AsyncMock(),
            )
        await registry.abort_runs_with_parent(default_client)

    default_client.run.return_value.abort.assert_awaited_once_with(gracefully=True)
    other_client.run.return_value.abort.assert_not_awaited()


async def test_aborting_waits_for_a_named_start_in_flight() -> None:
    """A named start in flight when the parent is aborted has its run aborted once the run is recorded."""
    client = Mock()
    client.run.return_value.abort = AsyncMock(return_value=make_run('new-run', 'ABORTING'))
    started = asyncio.Event()
    release = asyncio.Event()

    async def start_run() -> Run:
        started.set()
        await release.wait()
        return make_run('new-run', 'READY')

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        start_task = asyncio.create_task(
            registry.find_or_start(
                name_key('scrape-eu'),
                checksum='checksum',
                client=client,
                start_run=start_run,
                abort_with_parent=True,
            )
        )
        await started.wait()
        abort_task = asyncio.create_task(registry.abort_runs_with_parent(client))
        await asyncio.sleep(0)
        assert not abort_task.done()
        release.set()
        await asyncio.gather(start_task, abort_task)

    client.run.return_value.abort.assert_awaited_once_with(gracefully=True)


async def test_aborting_waits_for_an_unnamed_start_in_flight() -> None:
    """An unnamed marked start in flight when the parent is aborted has its run aborted once the run is recorded."""
    client = Mock()
    client.run.return_value.abort = AsyncMock(return_value=make_run('new-run', 'ABORTING'))
    started = asyncio.Event()
    release = asyncio.Event()

    async def start_run() -> Run:
        started.set()
        await release.wait()
        return make_run('new-run', 'READY')

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        start_task = asyncio.create_task(registry.start(client=client, start_run=start_run, abort_with_parent=True))
        await started.wait()
        abort_task = asyncio.create_task(registry.abort_runs_with_parent(client))
        await asyncio.sleep(0)
        assert not abort_task.done()
        release.set()
        await asyncio.gather(start_task, abort_task)

    client.run.return_value.abort.assert_awaited_once_with(gracefully=True)


async def test_abort_that_outlives_a_reset_aborts_no_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """An abort still waiting for a start after `reset_abort` does not abort the runs started after the reset."""
    monkeypatch.setattr(_child_runs, 'ABORT_WITH_PARENT_TIMEOUT_SECS', 0.1)
    client = Mock()
    client.run.return_value.abort = AsyncMock(return_value=make_run('new-run', 'ABORTING'))
    started = asyncio.Event()
    release = asyncio.Event()

    async def start_slow_run() -> Run:
        started.set()
        await release.wait()
        return make_run('slow-run', 'READY')

    async def start_new_run() -> Run:
        return make_run('new-run', 'READY')

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        slow_start = asyncio.create_task(
            registry.start(client=client, start_run=start_slow_run, abort_with_parent=True)
        )
        await started.wait()
        await registry.abort_runs_with_parent(client)
        registry.reset_abort()
        await registry.start(client=client, start_run=start_new_run, abort_with_parent=True)
        release.set()
        await slow_start
        assert registry._abort_requests_task is not None
        await registry._abort_requests_task

    client.run.return_value.abort.assert_not_awaited()


async def test_aborting_does_not_wait_for_an_unmarked_start_in_flight(caplog: pytest.LogCaptureFixture) -> None:
    """A start in flight without `abort_with_parent` does not hold up the abort of the child runs."""
    client = Mock()
    started = asyncio.Event()
    release = asyncio.Event()

    async def start_run() -> Run:
        started.set()
        await release.wait()
        return make_run('new-run', 'READY')

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        start_task = asyncio.create_task(registry.start(client=client, start_run=start_run))
        await started.wait()
        await asyncio.wait_for(registry.abort_runs_with_parent(client), timeout=5)
        release.set()
        await start_task

    assert 'Stopped waiting' not in caplog.text


async def test_named_start_queued_behind_a_start_in_flight_returns_its_run_once_aborting() -> None:
    """A named start waiting on its name while the parent is aborted gets the run in flight, which is aborted."""
    client = Mock()
    client.run.return_value.abort = AsyncMock(return_value=make_run('new-run', 'ABORTING'))
    client.run.return_value.get = AsyncMock(return_value=make_run('new-run', 'ABORTING'))
    started = asyncio.Event()
    release = asyncio.Event()

    async def start_run() -> Run:
        started.set()
        await release.wait()
        return make_run('new-run', 'READY')

    queued_start_run = AsyncMock()

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        key = name_key('scrape-eu')
        options: dict[str, Any] = {'checksum': 'checksum', 'client': client, 'abort_with_parent': True}
        first_start = asyncio.create_task(registry.find_or_start(key, start_run=start_run, **options))
        await started.wait()
        queued_start = asyncio.create_task(registry.find_or_start(key, start_run=queued_start_run, **options))
        await asyncio.sleep(0)
        abort_task = asyncio.create_task(registry.abort_runs_with_parent(client))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first_start, abort_task)
        run = await queued_start

    assert run.id == 'new-run'
    queued_start_run.assert_not_awaited()
    client.run.return_value.abort.assert_awaited_once_with(gracefully=True)


@pytest.mark.parametrize(
    ('method', 'resource'),
    [
        pytest.param('start', 'actor', id='start'),
        pytest.param('call', 'actor', id='call'),
        pytest.param('start_task', 'task', id='start-task'),
        pytest.param('call_task', 'task', id='call-task'),
    ],
)
async def test_named_start_with_abort_with_parent_raises_once_aborting(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    apify_event_manager: ApifyEventManager,
    method: str,
    resource: str,
) -> None:
    """After `ABORTING`, a new named start with `abort_with_parent` raises and starts no run."""
    apify_client_async_patcher.patch(resource, 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()
        with pytest.raises(RuntimeError, match='Child run "scrape-eu" with `abort_with_parent` was not started'):
            await getattr(Actor, method)('some-id', run_name='scrape-eu', abort_with_parent=True)
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert apify_client_async_patcher.calls[resource]['start'] == []
    assert stored is None


async def test_named_call_once_aborting_returns_the_aborted_child(
    apify_client_async_patcher: ApifyClientAsyncPatcher, apify_event_manager: ApifyEventManager
) -> None:
    """After `ABORTING`, a named call under a recorded name returns the aborted child without starting a run."""
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('old-run', 'ABORTING'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'ABORTED'))
    apify_client_async_patcher.patch('run', 'resurrect', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        record = stored_record('old-run', 'RUNNING', abort_with_parent=True)
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'scrape-eu': record}))
        await Actor._child_run_registry.load()
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()
        run = await Actor.call('some-actor', run_name='scrape-eu', abort_with_parent=True)

    assert run.status == 'ABORTED'
    assert len(apify_client_async_patcher.calls['run']['abort']) == 1
    assert apify_client_async_patcher.calls['run']['resurrect'] == []
    assert apify_client_async_patcher.calls['actor']['start'] == []


async def test_named_start_without_abort_with_parent_is_not_blocked_once_aborting(
    apify_client_async_patcher: ApifyClientAsyncPatcher, apify_event_manager: ApifyEventManager
) -> None:
    """After `ABORTING`, a named start without `abort_with_parent` still starts its run."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()
        run = await Actor.start('some-actor', run_name='scrape-eu')

    assert run.id == 'new-run'


async def test_exit_removes_the_aborting_listener(
    apify_client_async_patcher: ApifyClientAsyncPatcher, apify_event_manager: ApifyEventManager
) -> None:
    """After the Actor exits, an `ABORTING` event on a still-active event manager aborts no more child runs."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('new-run', 'ABORTING'))

    async with apify_event_manager:
        async with Actor:
            await Actor.start('some-actor', run_name='scrape-eu', abort_with_parent=True)
        aborts_on_exit = len(apify_client_async_patcher.calls['run']['abort'])
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()

    assert aborts_on_exit == 1
    assert len(apify_client_async_patcher.calls['run']['abort']) == 1


async def test_removing_all_aborting_listeners_keeps_aborting_child_runs(
    apify_client_async_patcher: ApifyClientAsyncPatcher, apify_event_manager: ApifyEventManager
) -> None:
    """Removing all `ABORTING` listeners from the event manager still aborts child runs marked `abort_with_parent`."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('new-run', 'ABORTING'))

    async with Actor:
        await Actor.start('some-actor', run_name='scrape-eu', abort_with_parent=True)
        apify_event_manager.off(event=Event.ABORTING)
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()

    assert len(apify_client_async_patcher.calls['run']['abort']) == 1


@pytest.mark.parametrize(
    'method_name',
    [
        pytest.param('start', id='start'),
        pytest.param('call', id='call'),
        pytest.param('start_task', id='start-task'),
        pytest.param('call_task', id='call-task'),
    ],
)
async def test_named_run_warns_experimental(
    apify_client_async_patcher: ApifyClientAsyncPatcher, method_name: str
) -> None:
    """A run started with `run_name` warns that named child runs are experimental, pointing at the caller."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'SUCCEEDED'))

    async with Actor:
        method = getattr(Actor, method_name)
        target = 'some-task' if method_name.endswith('_task') else 'some-actor'
        kwargs = {'logger': None} if method_name in {'call', 'call_task'} else {}
        with pytest.warns(UserWarning, match='experimental') as warnings:
            await method(target, run_name='scrape-eu', **kwargs)

    # Only the user warnings count: a `ResourceWarning` from an object of an earlier test can be collected here.
    assert [warning.filename for warning in warnings if issubclass(warning.category, UserWarning)] == [__file__]


async def test_unnamed_start_does_not_warn_experimental(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A run started without `run_name` emits no experimental warning."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            await Actor.start('some-actor')


@pytest.mark.parametrize(
    'method_name',
    [
        pytest.param('start', id='start'),
        pytest.param('call', id='call'),
        pytest.param('start_task', id='start-task'),
        pytest.param('call_task', id='call-task'),
    ],
)
async def test_implicit_run_name_warns_experimental(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch, method_name: str
) -> None:
    """With `auto_memoize_child_runs`, a run started without `run_name` warns that child runs are experimental."""
    monkeypatch.setenv('APIFY_AUTO_MEMOIZE_CHILD_RUNS', 'true')
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'SUCCEEDED'))

    async with Actor:
        method = getattr(Actor, method_name)
        target = 'some-task' if method_name.endswith('_task') else 'some-actor'
        kwargs = {'logger': None} if method_name in {'call', 'call_task'} else {}
        with pytest.warns(UserWarning, match='experimental') as warnings:
            await method(target, {'q': 1}, **kwargs)

    # Only the user warnings count: a `ResourceWarning` from an object of an earlier test can be collected here.
    assert [warning.filename for warning in warnings if issubclass(warning.category, UserWarning)] == [__file__]


async def test_child_runs_warns_experimental() -> None:
    """Calling `Actor.child_runs()` warns that child run features are experimental, pointing at the caller."""
    async with Actor:
        with pytest.warns(UserWarning, match='experimental') as warnings:
            await Actor.child_runs()

    # Only the user warnings count: a `ResourceWarning` from an object of an earlier test can be collected here.
    assert [warning.filename for warning in warnings if issubclass(warning.category, UserWarning)] == [__file__]


async def test_experimental_warning_is_emitted_once(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """Using several child run features, also from different lines, emits a single experimental warning."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        with pytest.warns(UserWarning, match='experimental'):
            await Actor.child_runs()

        with warnings.catch_warnings():
            warnings.simplefilter('error', UserWarning)
            await Actor.start('some-actor', run_name='scrape-eu')
            await Actor.start('some-actor', run_name='scrape-us')


async def test_aborting_event_before_the_registry_is_loaded_waits_for_it() -> None:
    """An abort of the child runs that starts before the registry is loaded aborts the recorded runs after the load."""
    client = Mock()
    client.run.return_value.abort = AsyncMock(return_value=make_run('old-run', 'ABORTING'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        record = stored_record('old-run', 'RUNNING', abort_with_parent=True)
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'scrape-eu': record}))
        registry = ChildRunRegistry()
        abort_task = asyncio.create_task(registry.abort_runs_with_parent(client))
        await asyncio.sleep(0.05)
        assert not abort_task.done()
        await registry.load()
        await asyncio.wait_for(abort_task, timeout=1)

    client.run.return_value.abort.assert_awaited_once_with(gracefully=True)


@pytest.mark.parametrize(
    'stored',
    [
        pytest.param([], id='empty-list'),
        pytest.param('', id='empty-string'),
        pytest.param(0, id='zero'),
    ],
)
async def test_init_rejects_registry_of_another_json_type(stored: Any) -> None:
    """Init raises a `ValueError` for a registry value that is not a JSON object, also when the value is falsy."""
    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored)

    with pytest.raises(ValueError, match=CHILD_RUNS_KEY):
        await Actor.init()


async def test_failed_load_releases_an_abort_of_child_runs_that_waits_for_it() -> None:
    """An abort of the child runs that waits for the registry returns when the load fails, and aborts nothing."""
    client = Mock()
    client.run.return_value.abort = AsyncMock()

    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'scrape-eu': {'runId': 'old-run'}}))
        registry = ChildRunRegistry()
        abort_task = asyncio.create_task(registry.abort_runs_with_parent(client))
        await asyncio.sleep(0)
        with pytest.raises(ValueError, match=CHILD_RUNS_KEY):
            await registry.load()
        await asyncio.wait_for(abort_task, timeout=1)

    client.run.return_value.abort.assert_not_awaited()


async def test_abort_of_child_runs_stops_waiting_for_a_load_that_never_happens() -> None:
    """An abort of the child runs that waits for the registry returns when the Actor gives up loading it."""
    client = Mock()

    async with Actor:
        registry = ChildRunRegistry()
        abort_task = asyncio.create_task(registry.abort_runs_with_parent(client))
        await asyncio.sleep(0)
        registry.stop_waiting_for_load()
        await asyncio.wait_for(abort_task, timeout=1)

    client.run.assert_not_called()


async def test_tracking_off_starts_runs_without_recording_them(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """With `track_child_runs=False`, a start neither reads nor writes the registry."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor(track_child_runs=False):
        run = await Actor.start('some-actor')
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert run.id == 'new-run'
    assert stored is None


@pytest.mark.parametrize(
    'run_name',
    [
        pytest.param('', id='empty'),
        pytest.param('a' * 64, id='too-long'),
        pytest.param('scrape.eu', id='dot'),
        pytest.param('scrape eu', id='space'),
        pytest.param('scrape/eu', id='slash'),
        pytest.param('scrape:eu', id='colon'),
        pytest.param('scrape\n', id='trailing-newline'),
        pytest.param('scrape-\u00e9u', id='non-ascii-letter'),
    ],
)
@pytest.mark.parametrize(
    ('method', 'resource'),
    [
        pytest.param('start', 'actor', id='start'),
        pytest.param('call', 'actor', id='call'),
        pytest.param('start_task', 'task', id='start-task'),
        pytest.param('call_task', 'task', id='call-task'),
    ],
)
async def test_invalid_run_name_is_rejected(
    apify_client_async_patcher: ApifyClientAsyncPatcher, method: str, resource: str, run_name: str
) -> None:
    """A `run_name` outside 1 to 63 ASCII letters, digits, hyphens or underscores raises and starts no run."""
    apify_client_async_patcher.patch(resource, 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        with pytest.raises(ValueError, match='`run_name` must have 1 to 63'):
            await getattr(Actor, method)('some-id', run_name=run_name)

    assert apify_client_async_patcher.calls[resource]['start'] == []


@pytest.mark.parametrize(
    'run_name',
    [
        pytest.param('a', id='one-character'),
        pytest.param('a' * 63, id='63-characters'),
        pytest.param('Scrape_EU-2', id='letters-digits-hyphen-underscore'),
    ],
)
async def test_valid_run_name_is_accepted(apify_client_async_patcher: ApifyClientAsyncPatcher, run_name: str) -> None:
    """A `run_name` of 1 to 63 ASCII letters, digits, hyphens or underscores starts a run recorded under that name."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        await Actor.start('some-actor', run_name=run_name)
        keys = registry_keys()

    assert keys == [name_key(run_name)]


@pytest.mark.parametrize(
    'kwargs',
    [
        pytest.param({'run_name': 'scrape-eu'}, id='run-name'),
        pytest.param({'run_name': 'scrape-eu', 'abort_with_parent': True}, id='abort-with-parent'),
    ],
)
async def test_tracking_off_rejects_child_run_options(
    apify_client_async_patcher: ApifyClientAsyncPatcher, kwargs: dict[str, Any]
) -> None:
    """With child run tracking off, `run_name` and `abort_with_parent` raise a `ValueError` and start no run."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor(track_child_runs=False):
        with pytest.raises(ValueError, match='child run tracking'):
            await Actor.start('some-actor', **kwargs)

    assert apify_client_async_patcher.calls['actor']['start'] == []


async def test_tracking_off_child_runs_raises() -> None:
    """With child run tracking off, `Actor.child_runs()` raises a `RuntimeError`."""
    async with Actor(track_child_runs=False):
        with pytest.raises(RuntimeError, match='child run tracking is turned off'):
            await Actor.child_runs()


@pytest.mark.parametrize(
    ('disable_warning', 'expected_warnings'),
    [
        pytest.param(False, 1, id='warning-on'),
        pytest.param(True, 0, id='warning-muted'),
    ],
)
async def test_excessive_child_runs_warning(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    disable_warning: bool,
    expected_warnings: int,
) -> None:
    """Once the registry holds more records than the threshold, one warning is logged, unless it is muted."""
    monkeypatch.setattr(_child_runs, 'EXCESSIVE_CHILD_RUNS_THRESHOLD', 2)
    runs = iter([make_run(f'run-{index}', 'READY') for index in range(4)])
    apify_client_async_patcher.patch('actor', 'start', replacement_method=lambda *_args, **_kwargs: next(runs))

    async with Actor(disable_excessive_child_run_warning=disable_warning):
        for _ in range(4):
            await Actor.start('some-actor')

    assert caplog.text.count('Too many child runs (3)') == expected_warnings
    assert 'Too many child runs (4)' not in caplog.text


async def test_registry_keeps_unknown_kinds_fields_and_members(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Records of unknown kinds, unknown record fields and unknown top-level members survive a rewrite, also as null."""
    unknown_record = {'runId': 'other-run', 'status': 'RUNNING', 'abortWithParent': False, 'extra': 1, 'meta': None}
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, {'runs': {'future:x': unknown_record}, 'version': 2, 'notes': None})

    async with Actor:
        keys = registry_keys()
        await Actor.start('some-actor')
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert keys == ['future:x']
    assert stored == {
        'runs': {
            'future:x': unknown_record,
            'run:new-run': {'runId': 'new-run', 'status': 'READY', 'abortWithParent': False},
        },
        'version': 2,
        'notes': None,
    }


async def test_status_update_keeps_concurrent_record_change() -> None:
    """A status update that waits for a registry write in progress keeps a change of the record made meanwhile."""
    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        registry = Actor._child_run_registry
        key = name_key('scrape-eu')

        async with registry._lock:
            update = asyncio.create_task(registry.update(key, make_run('old-run', 'SUCCEEDED')))
            await asyncio.sleep(0)
            records = registry._get_records()
            records[key] = records[key].model_copy(update={'abort_with_parent': True})
        await update

        record = registry._get_records()[key]

    assert record.status == 'SUCCEEDED'
    assert record.abort_with_parent is True


async def test_implicit_run_name_returns_run_of_identical_call(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `auto_memoize_child_runs`, an identical call without a name returns the run recorded for the first one."""
    monkeypatch.setenv('APIFY_AUTO_MEMOIZE_CHILD_RUNS', 'true')
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('new-run', 'RUNNING'))

    async with Actor:
        first = await Actor.start('some-actor', {'q': 1}, build='beta')
        second = await Actor.start('some-actor', {'q': 1}, build='beta', memory_mbytes=2048)
        keys = registry_keys()

    checksum = checksum_request(actor_id='some-actor', run_input={'q': 1}, options={'build': 'beta'})
    assert first.id == second.id == 'new-run'
    assert len(apify_client_async_patcher.calls['actor']['start']) == 1
    assert keys == [f'implicit:{checksum[:63]}']


@pytest.mark.parametrize(
    'second_call',
    [
        pytest.param({'run_input': {'q': 2}}, id='different-input'),
        pytest.param({'run_input': {'q': 1}, 'build': 'beta'}, id='different-build'),
        pytest.param({'run_input': {'q': 1}, 'run_name': 'second'}, id='explicit-run-name'),
    ],
)
async def test_implicit_run_name_starts_new_run_for_different_call(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch, second_call: dict[str, Any]
) -> None:
    """With `auto_memoize_child_runs`, a call with another request or with an explicit run name starts a new run."""
    monkeypatch.setenv('APIFY_AUTO_MEMOIZE_CHILD_RUNS', 'true')
    start = Mock(side_effect=[make_run('first-run', 'READY'), make_run('second-run', 'READY')])
    apify_client_async_patcher.patch('actor', 'start', replacement_method=start)

    async with Actor:
        first = await Actor.start('some-actor', {'q': 1})
        second = await Actor.start('some-actor', **second_call)

    assert (first.id, second.id) == ('first-run', 'second-run')


@pytest.mark.parametrize(
    ('run_input', 'content_type'),
    [
        pytest.param('plain text', None, id='string'),
        pytest.param({'q': 1}, 'text/plain', id='other-content-type'),
    ],
)
async def test_implicit_run_name_rejects_input_not_sent_as_json(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    run_input: Any,
    content_type: str | None,
) -> None:
    """With `auto_memoize_child_runs`, a call without a name and with an input that is not JSON raises a `TypeError`."""
    monkeypatch.setenv('APIFY_AUTO_MEMOIZE_CHILD_RUNS', 'true')
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        with pytest.raises(TypeError, match='implicit run name needs a JSON input'):
            await Actor.start('some-actor', run_input, content_type=content_type)

    assert apify_client_async_patcher.calls['actor']['start'] == []


async def test_implicit_run_name_resolves_run_recorded_by_earlier_process(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run recorded under an implicit run name by an earlier process is returned by an identical call."""
    monkeypatch.setenv('APIFY_AUTO_MEMOIZE_CHILD_RUNS', 'true')
    checksum = checksum_request(actor_id='some-actor', run_input={'q': 1})
    record = {'runId': 'old-run', 'status': 'RUNNING', 'abortWithParent': False, 'checksum': checksum}
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'SUCCEEDED'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry(runs={f'implicit:{checksum[:63]}': record}))

    async with Actor:
        run = await Actor.start('some-actor', {'q': 1})

    assert run.id == 'old-run'
    assert run.status == 'SUCCEEDED'
    assert apify_client_async_patcher.calls['actor']['start'] == []


async def test_implicit_run_name_of_task_call_waits_for_recorded_run(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task call recorded under an implicit run name by an earlier process is waited for by an identical call."""
    monkeypatch.setenv('APIFY_AUTO_MEMOIZE_CHILD_RUNS', 'true')
    checksum = checksum_request(task_id='some-task', run_input={'q': 1})
    record = {'runId': 'old-run', 'status': 'RUNNING', 'abortWithParent': False, 'checksum': checksum}
    apify_client_async_patcher.patch('task', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('old-run', 'SUCCEEDED'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry(runs={f'implicit:{checksum[:63]}': record}))

    async with Actor:
        run = await Actor.call_task('some-task', {'q': 1}, logger=None)

    assert run is not None
    assert run.id == 'old-run'
    assert run.status == 'SUCCEEDED'
    assert apify_client_async_patcher.calls['task']['start'] == []


async def test_auto_memoize_without_tracking_fails_init(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turning `auto_memoize_child_runs` on with child run tracking off makes the Actor start fail."""
    monkeypatch.setenv('APIFY_AUTO_MEMOIZE_CHILD_RUNS', 'true')

    with pytest.raises(ValueError, match='auto_memoize_child_runs'):
        await Actor(track_child_runs=False).init()


async def test_unnamed_run_with_abort_with_parent_is_aborted_on_aborting(
    apify_client_async_patcher: ApifyClientAsyncPatcher, apify_event_manager: ApifyEventManager
) -> None:
    """A run started without a name and with `abort_with_parent` is recorded with the flag and aborted on `ABORTING`."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('new-run', 'ABORTING'))

    async with Actor:
        await Actor.start('some-actor', abort_with_parent=True)
        [child_run] = await Actor.child_runs()
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()
        with pytest.raises(RuntimeError, match=r'^A child run with `abort_with_parent` was not started'):
            await Actor.start('some-actor', abort_with_parent=True)

    assert child_run.abort_with_parent is True
    assert len(apify_client_async_patcher.calls['run']['abort']) == 1
    assert len(apify_client_async_patcher.calls['actor']['start']) == 1


@pytest.mark.parametrize(
    'exit_kind',
    [
        pytest.param('exit', id='exit'),
        pytest.param('fail', id='fail'),
        pytest.param('exit with non-zero code', id='exit-with-non-zero-code'),
        pytest.param('exception', id='exception'),
    ],
)
async def test_exit_aborts_marked_child_runs(
    apify_client_async_patcher: ApifyClientAsyncPatcher, exit_kind: str
) -> None:
    """Every exit of the parent aborts the marked child runs, also without the `ABORTING` event."""
    runs = iter([make_run('marked-run', 'READY'), make_run('other-run', 'READY')])
    apify_client_async_patcher.patch('actor', 'start', replacement_method=lambda *_args, **_kwargs: next(runs))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('marked-run', 'ABORTING'))

    actor = Actor(exit_process=False)
    await actor.init()
    await actor.start('some-actor', abort_with_parent=True)
    await actor.start('some-actor')
    if exit_kind == 'exit':
        await actor.exit()
    elif exit_kind == 'fail':
        await actor.fail()
    elif exit_kind == 'exit with non-zero code':
        await actor.exit(exit_code=3)
    else:
        await actor.__aexit__(RuntimeError, RuntimeError('boom'), None)

    [(abort_args, abort_kwargs)] = apify_client_async_patcher.calls['run']['abort']
    assert abort_args[0].resource_id == 'marked-run'
    assert abort_kwargs == {'gracefully': True}


@pytest.mark.parametrize(
    'method',
    [
        pytest.param('reboot', id='reboot'),
        pytest.param('metamorph', id='metamorph'),
    ],
)
async def test_exit_after_reboot_or_metamorph_keeps_marked_child_runs(
    apify_client_async_patcher: ApifyClientAsyncPatcher, method: str
) -> None:
    """The exit after a reboot or metamorph does not abort the marked child runs, since the run goes on."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('marked-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('marked-run', 'ABORTING'))
    apify_client_async_patcher.patch('run', method, return_value=None)

    actor = Actor(exit_process=False)
    await actor.init()
    await actor.start('some-actor', abort_with_parent=True)
    actor.configuration.is_at_home = True
    actor.configuration.actor_run_id = 'parent-run'
    if method == 'reboot':
        await actor.reboot(custom_after_sleep=timedelta(0))
    else:
        await actor.metamorph('other-actor', custom_after_sleep=timedelta(0))
    await actor.exit()

    assert len(apify_client_async_patcher.calls['run'][method]) == 1
    assert apify_client_async_patcher.calls['run']['abort'] == []


async def test_actor_entered_again_after_exit_starts_and_aborts_marked_child_runs(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """After an exit, the Actor entered again in the same process starts marked runs, and its next exit aborts them."""
    runs = iter([make_run('first-run', 'READY'), make_run('second-run', 'READY')])
    apify_client_async_patcher.patch('actor', 'start', replacement_method=lambda *_args, **_kwargs: next(runs))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('first-run', 'ABORTING'))

    async with Actor:
        await Actor.start('some-actor', abort_with_parent=True)

    async with Actor:
        await Actor.start('some-actor', abort_with_parent=True)

    aborted_run_ids = [args[0].resource_id for args, _ in apify_client_async_patcher.calls['run']['abort']]
    assert aborted_run_ids == ['first-run', 'first-run', 'second-run']


async def test_abort_records_the_returned_status(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """The status returned by the abort is recorded, so a later exit does not abort a run that already finished."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('marked-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('marked-run', 'ABORTED'))

    async with Actor:
        await Actor.start('some-actor', abort_with_parent=True)

    async with Actor:
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)

    assert stored['runs']['run:marked-run']['status'] == 'ABORTED'
    assert len(apify_client_async_patcher.calls['run']['abort']) == 1


async def test_abort_skips_runs_with_terminal_recorded_status(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Only the marked runs whose recorded status is active get an abort request."""
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('running-run', 'ABORTING'))
    records = {
        'run:running-run': {'runId': 'running-run', 'status': 'RUNNING', 'abortWithParent': True},
        'run:done-run': {'runId': 'done-run', 'status': 'SUCCEEDED', 'abortWithParent': True},
    }

    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry(runs=records))

    actor = Actor(exit_process=False)
    await actor.init()
    await actor.fail()

    [(abort_args, _)] = apify_client_async_patcher.calls['run']['abort']
    assert abort_args[0].resource_id == 'running-run'


async def test_aborting_and_failing_abort_child_runs_once(
    apify_client_async_patcher: ApifyClientAsyncPatcher, apify_event_manager: ApifyEventManager
) -> None:
    """The `ABORTING` event and the exit that follows it send one abort request per child run."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('new-run', 'ABORTING'))

    actor = Actor(exit_process=False)
    await actor.init()
    await actor.start('some-actor', abort_with_parent=True)
    apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
    await apify_event_manager.wait_for_all_listeners_to_complete()
    await actor.fail()

    assert len(apify_client_async_patcher.calls['run']['abort']) == 1


async def test_exit_stops_waiting_for_slow_child_run_abort(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exit waits for the abort of the child runs only up to the time limit, then logs a warning."""
    monkeypatch.setattr(_child_runs, 'ABORT_WITH_PARENT_TIMEOUT_SECS', 0.1)
    never_finishes = asyncio.Event()

    async def abort(*_args: Any, **_kwargs: Any) -> Run:
        await never_finishes.wait()
        return make_run('new-run', 'ABORTING')

    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', replacement_method=abort)

    actor = Actor(exit_process=False)
    await actor.init()
    await actor.start('some-actor', abort_with_parent=True)
    await asyncio.wait_for(actor.fail(), timeout=10)

    assert 'Stopped waiting for the child runs to be aborted with the parent' in caplog.text


async def test_aborting_and_exit_share_one_wait_for_slow_child_run_abort(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    apify_event_manager: ApifyEventManager,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The `ABORTING` event and the exit after it share one time limit for the abort, so it is logged once."""
    monkeypatch.setattr(_child_runs, 'ABORT_WITH_PARENT_TIMEOUT_SECS', 0.1)
    never_finishes = asyncio.Event()

    async def abort(*_args: Any, **_kwargs: Any) -> Run:
        await never_finishes.wait()
        return make_run('new-run', 'ABORTING')

    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'abort', replacement_method=abort)

    actor = Actor(exit_process=False)
    await actor.init()
    await actor.start('some-actor', abort_with_parent=True)
    apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
    await apify_event_manager.wait_for_all_listeners_to_complete()
    await asyncio.wait_for(actor.fail(), timeout=10)

    assert caplog.text.count('Stopped waiting for the child runs to be aborted with the parent') == 1


@pytest.mark.parametrize(
    ('call_value', 'recorded_value'),
    [
        pytest.param(None, True, id='none-keeps'),
        pytest.param(False, False, id='false-replaces'),
    ],
)
async def test_named_call_abort_with_parent_none_keeps_recorded_value(
    apify_client_async_patcher: ApifyClientAsyncPatcher, *, call_value: bool | None, recorded_value: bool
) -> None:
    """A named call returning a recorded run keeps its `abortWithParent` with `None` and replaces it otherwise."""
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'abort', return_value=make_run('old-run', 'ABORTING'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        record = stored_record('old-run', 'RUNNING', abort_with_parent=True)
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'scrape-eu': record}))
        await Actor._child_run_registry.load()
        await Actor.start('some-actor', run_name='scrape-eu', abort_with_parent=call_value)
        [child_run] = await Actor.child_runs()

    assert child_run.abort_with_parent is recorded_value


async def test_named_call_with_abort_with_parent_does_not_return_recorded_run_while_aborting(
    apify_client_async_patcher: ApifyClientAsyncPatcher, apify_event_manager: ApifyEventManager
) -> None:
    """Once the child runs are being aborted, a named call marking a recorded run with `abort_with_parent` raises."""
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'RUNNING'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        record = stored_record('old-run', 'RUNNING', abort_with_parent=False)
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'scrape-eu': record}))
        await Actor._child_run_registry.load()
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()
        with pytest.raises(RuntimeError, match='was not returned, since this Actor run is being aborted'):
            await Actor.start('some-actor', run_name='scrape-eu', abort_with_parent=True)
        [child_run] = await Actor.child_runs()

    assert child_run.abort_with_parent is False
    assert apify_client_async_patcher.calls['run']['abort'] == []


async def test_named_call_with_abort_with_parent_returns_finished_recorded_run_while_aborting(
    apify_client_async_patcher: ApifyClientAsyncPatcher, apify_event_manager: ApifyEventManager
) -> None:
    """Once the child runs are being aborted, a named call with `abort_with_parent` returns a finished recorded run."""
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'SUCCEEDED'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        record = stored_record('old-run', 'SUCCEEDED', abort_with_parent=False)
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'scrape-eu': record}))
        await Actor._child_run_registry.load()
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()
        run = await Actor.start('some-actor', run_name='scrape-eu', abort_with_parent=True)

    assert run.id == 'old-run'
    assert apify_client_async_patcher.calls['run']['abort'] == []


@pytest.mark.parametrize(
    ('method', 'args'),
    [
        pytest.param('reboot', (), id='reboot'),
        pytest.param('metamorph', ('target-actor',), id='metamorph'),
    ],
)
async def test_reboot_and_metamorph_wait_for_starts_in_flight(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    args: tuple[str, ...],
) -> None:
    """A reboot or metamorph is requested only after a child run start in flight is recorded."""
    events = list[str]()
    started = asyncio.Event()
    release = asyncio.Event()

    async def start_run(*_args: Any, **_kwargs: Any) -> Run:
        started.set()
        await release.wait()
        events.append('started')
        return make_run('new-run', 'READY')

    async def end_process(*_args: Any, **_kwargs: Any) -> None:
        kvs = await Actor.open_key_value_store()
        stored = await kvs.get_value(CHILD_RUNS_KEY)
        recorded = sorted((stored or {}).get('runs', {}))
        events.append(f'{method} with {recorded}')

    apify_client_async_patcher.patch('actor', 'start', replacement_method=start_run)
    apify_client_async_patcher.patch('run', method, replacement_method=end_process)

    async with Actor:
        # Only the check in the method sees the platform, so the storages stay local.
        monkeypatch.setattr(_ActorType, 'is_at_home', lambda _self: True)
        Actor.configuration.actor_run_id = 'some-run-id'
        start_task = asyncio.create_task(Actor.start('some-actor', run_name='scrape-eu'))
        await started.wait()
        end_task = asyncio.create_task(getattr(Actor, method)(*args, custom_after_sleep=timedelta(0)))
        await asyncio.sleep(0.05)
        assert events == []
        release.set()
        await asyncio.gather(start_task, end_task)

    assert events == ['started', f"{method} with ['name:scrape-eu']"]


async def test_reboot_stops_waiting_for_starts_in_flight_after_the_time_limit(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reboot goes ahead with a warning when a child run start in flight does not finish in time."""
    monkeypatch.setattr(_child_runs, 'STARTS_IN_FLIGHT_TIMEOUT_SECS', 0.05)
    started = asyncio.Event()
    release = asyncio.Event()

    async def start_run(*_args: Any, **_kwargs: Any) -> Run:
        started.set()
        await release.wait()
        return make_run('new-run', 'READY')

    apify_client_async_patcher.patch('actor', 'start', replacement_method=start_run)
    apify_client_async_patcher.patch('run', 'reboot', return_value=None)

    async with Actor:
        # Only the check in the method sees the platform, so the storages stay local.
        monkeypatch.setattr(_ActorType, 'is_at_home', lambda _self: True)
        Actor.configuration.actor_run_id = 'some-run-id'
        start_task = asyncio.create_task(Actor.start('some-actor', run_name='scrape-eu'))
        await started.wait()
        await Actor.reboot(custom_after_sleep=timedelta(0))
        release.set()
        await start_task

    assert len(apify_client_async_patcher.calls['run']['reboot']) == 1
    assert 'Child run starts in flight did not finish' in caplog.text


async def test_reboot_does_not_wait_without_starts_in_flight(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reboot is requested right away when every started child run is recorded."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'reboot', return_value=None)

    async with Actor:
        # Only the check in the method sees the platform, so the storages stay local.
        monkeypatch.setattr(_ActorType, 'is_at_home', lambda _self: True)
        Actor.configuration.actor_run_id = 'some-run-id'
        await Actor.start('some-actor', run_name='scrape-eu')
        await asyncio.wait_for(Actor.reboot(custom_after_sleep=timedelta(0)), timeout=1)

    assert len(apify_client_async_patcher.calls['run']['reboot']) == 1


async def test_wait_for_starts_in_flight_covers_a_start_sent_right_after_another_is_recorded() -> None:
    """The wait before a reboot lasts until no start is in flight, also when one start follows another at once."""
    client = Mock()
    release_first = asyncio.Event()
    release_second = asyncio.Event()

    async def start_first() -> Run:
        await release_first.wait()
        return make_run('first-run', 'READY')

    async def start_second() -> Run:
        await release_second.wait()
        return make_run('second-run', 'READY')

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()

        async def start_both() -> None:
            await registry.find_or_start(name_key('first'), checksum='checksum', client=client, start_run=start_first)
            await registry.find_or_start(name_key('second'), checksum='checksum', client=client, start_run=start_second)

        starts = asyncio.create_task(start_both())
        await asyncio.sleep(0)
        waiter = asyncio.create_task(registry.wait_for_starts_in_flight())
        await asyncio.sleep(0)
        release_first.set()
        await asyncio.sleep(0.05)
        assert not waiter.done()
        release_second.set()
        await asyncio.wait_for(asyncio.gather(starts, waiter), timeout=1)
        keys = list(registry._get_records())

    assert keys == [name_key('first'), name_key('second')]


async def test_failed_start_does_not_count_as_a_start_in_flight() -> None:
    """A start request that fails does not make a later reboot wait."""
    client = Mock()

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        with pytest.raises(RuntimeError, match='start failed'):
            await registry.find_or_start(
                name_key('scrape-eu'),
                checksum='checksum',
                client=client,
                start_run=AsyncMock(side_effect=RuntimeError('start failed')),
            )
        await asyncio.wait_for(registry.wait_for_starts_in_flight(), timeout=1)


async def test_paused_starts_send_no_request_until_they_are_resumed() -> None:
    """A start made after the parent began to reboot or metamorph sends its request only when starts are resumed."""
    client = Mock()
    start_run = AsyncMock(return_value=make_run('new-run', 'READY'))

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        registry.pause_starts()
        start = asyncio.create_task(
            registry.find_or_start(name_key('scrape-eu'), checksum='checksum', client=client, start_run=start_run)
        )
        await asyncio.sleep(0.05)
        start_run.assert_not_awaited()
        await asyncio.wait_for(registry.wait_for_starts_in_flight(), timeout=1)
        registry.resume_starts()
        run = await asyncio.wait_for(start, timeout=1)

    assert run.id == 'new-run'


async def test_start_released_by_resume_waits_again_when_starts_are_paused_again() -> None:
    """A start released by `resume_starts` sends no request when the starts are paused again before it runs."""
    client = Mock()
    start_run = AsyncMock(return_value=make_run('new-run', 'READY'))

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        registry.pause_starts()
        start = asyncio.create_task(
            registry.find_or_start(name_key('scrape-eu'), checksum='checksum', client=client, start_run=start_run)
        )
        await asyncio.sleep(0.05)
        registry.resume_starts()
        registry.pause_starts()
        await asyncio.sleep(0.05)
        start_run.assert_not_awaited()
        registry.resume_starts()
        await asyncio.wait_for(start, timeout=1)

    start_run.assert_awaited_once()


async def test_starts_stay_paused_until_every_pause_is_resumed() -> None:
    """A failed metamorph does not release the starts while a reboot still holds them back."""
    client = Mock()
    start_run = AsyncMock(return_value=make_run('new-run', 'READY'))

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        registry.pause_starts()
        registry.pause_starts()
        start = asyncio.create_task(
            registry.find_or_start(name_key('scrape-eu'), checksum='checksum', client=client, start_run=start_run)
        )
        registry.resume_starts()
        await asyncio.sleep(0.05)
        start_run.assert_not_awaited()
        registry.resume_starts()
        await asyncio.wait_for(start, timeout=1)

    start_run.assert_awaited_once()


async def test_reboot_cancelled_before_it_pauses_the_starts_keeps_another_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reboot that ends before it pauses the starts does not release the starts that a metamorph holds back."""
    listener_started = asyncio.Event()

    async def slow_listener(_data: Any) -> None:
        listener_started.set()
        await asyncio.sleep(10)

    async with Actor:
        # Only the check in the method sees the platform, so the storages stay local.
        monkeypatch.setattr(_ActorType, 'is_at_home', lambda _self: True)
        Actor.configuration.actor_run_id = 'some-run-id'
        Actor.on(Event.MIGRATING, slow_listener)
        Actor._child_run_registry.pause_starts()
        reboot = asyncio.create_task(Actor.reboot(custom_after_sleep=timedelta(0)))
        await listener_started.wait()
        reboot.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reboot
        is_paused = not Actor._child_run_registry._starts_allowed.is_set()
        Actor._child_run_registry.resume_starts()

    assert is_paused


async def test_start_held_back_until_the_abort_began_is_not_sent() -> None:
    """A start with `abort_with_parent` that a reboot held back raises once released, if the abort began meanwhile."""
    client = Mock()
    start_run = AsyncMock(return_value=make_run('new-run', 'READY'))

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        registry.pause_starts()
        start = asyncio.create_task(
            registry.find_or_start(
                name_key('scrape-eu'),
                checksum='checksum',
                client=client,
                start_run=start_run,
                abort_with_parent=True,
            )
        )
        await asyncio.sleep(0.05)
        abort = asyncio.create_task(registry.abort_runs_with_parent(client))
        await asyncio.sleep(0)
        registry.resume_starts()
        with pytest.raises(RuntimeError, match='was not started, since this Actor run is being aborted'):
            await asyncio.wait_for(start, timeout=1)
        await asyncio.wait_for(abort, timeout=1)
        registry.reset_abort()

    start_run.assert_not_awaited()


@pytest.mark.parametrize(
    ('method', 'args'),
    [
        pytest.param('reboot', (), id='reboot'),
        pytest.param('metamorph', ('target-actor',), id='metamorph'),
    ],
)
async def test_failed_reboot_or_metamorph_resumes_child_run_starts(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    args: tuple[str, ...],
) -> None:
    """A reboot or metamorph request that fails lets the child run starts go out again."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', method, replacement_method=Mock(side_effect=RuntimeError('request failed')))

    async with Actor:
        # Only the check in the method sees the platform, so the storages stay local.
        monkeypatch.setattr(_ActorType, 'is_at_home', lambda _self: True)
        Actor.configuration.actor_run_id = 'some-run-id'
        with pytest.raises(RuntimeError, match='request failed'):
            await getattr(Actor, method)(*args, custom_after_sleep=timedelta(0))
        run = await asyncio.wait_for(Actor.start('some-actor', run_name='scrape-eu'), timeout=1)

    assert run.id == 'new-run'


async def test_close_rejects_a_start_held_back_by_a_pause() -> None:
    """A start that a reboot or metamorph holds back raises once the parent exits, and sends no request."""
    client = Mock()
    start_run = AsyncMock(return_value=make_run('new-run', 'READY'))

    async with Actor:
        registry = ChildRunRegistry()
        await registry.load()
        registry.pause_starts()
        start = asyncio.create_task(
            registry.find_or_start(name_key('scrape-eu'), checksum='checksum', client=client, start_run=start_run)
        )
        await asyncio.sleep(0.05)
        registry.close()
        with pytest.raises(RuntimeError, match='this Actor is exiting'):
            await asyncio.wait_for(start, timeout=1)

    start_run.assert_not_awaited()


async def test_exit_waits_for_start_in_flight_and_then_rejects_new_starts(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exit waits until a child run start in flight is recorded, and rejects the starts made after its listeners."""
    started = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    async def start_run(*_args: Any, **_kwargs: Any) -> Run:
        started.set()
        await release.wait()
        return make_run('new-run', 'READY')

    apify_client_async_patcher.patch('actor', 'start', replacement_method=start_run)

    actor = Actor(exit_process=False)
    await actor.init()
    registry = actor._child_run_registry
    close_registry = registry.close

    def close() -> None:
        close_registry()
        closed.set()

    monkeypatch.setattr(registry, 'close', Mock(side_effect=close))
    start_task = asyncio.create_task(actor.start('some-actor'))
    await started.wait()
    exit_task = asyncio.create_task(actor.exit())
    await asyncio.wait_for(closed.wait(), timeout=1)
    with pytest.raises(RuntimeError, match='this Actor is exiting'):
        await actor.start('some-actor')
    assert not exit_task.done()
    release.set()
    await asyncio.wait_for(asyncio.gather(start_task, exit_task), timeout=1)

    async with Actor:
        keys = registry_keys()

    assert keys == ['run:new-run']


async def test_exit_listener_can_start_a_child_run(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """A child run started from an `EXIT` listener is started and recorded."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('exit-run', 'READY'))

    async def start_on_exit(_data: Any) -> None:
        await Actor.start('some-actor')

    async with Actor:
        Actor.on(Event.EXIT, start_on_exit)

    async with Actor:
        keys = registry_keys()

    assert keys == ['run:exit-run']


def patch_start(patcher: ApifyClientAsyncPatcher) -> None:
    """Patch the start request to start a run named after the `name` field of its input."""
    start = Mock(side_effect=lambda *_args, run_input, **_kwargs: make_run(f'{run_input["name"]}-run', 'READY'))
    patcher.patch('actor', 'start', replacement_method=start)


def started_names(patcher: ApifyClientAsyncPatcher) -> list[str]:
    """Return the `name` field of the input of each start request, in request order."""
    return [kwargs['run_input']['name'] for _args, kwargs in patcher.calls['actor']['start']]


async def test_concurrency_limit_waits_for_a_run_to_finish(apify_client_async_patcher: ApifyClientAsyncPatcher) -> None:
    """At the limit, a start waits until a recorded run finishes."""
    patch_start(apify_client_async_patcher)

    async with Actor(max_concurrent_child_runs=1):
        await Actor.start('some-actor', {'name': 'first'})
        second = asyncio.create_task(Actor.start('some-actor', {'name': 'second'}))
        await asyncio.sleep(0.05)
        assert not second.done()
        await Actor._child_run_registry.update('run:first-run', make_run('first-run', 'SUCCEEDED'))
        await asyncio.wait_for(second, timeout=1)

    assert started_names(apify_client_async_patcher) == ['first', 'second']


async def test_concurrency_limit_admits_waiting_calls_in_arrival_order(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """Calls waiting for the limit start their runs in the order in which they reach the limit."""
    patch_start(apify_client_async_patcher)

    async with Actor(max_concurrent_child_runs=1):
        await Actor.start('some-actor', {'name': 'first'})
        waiting = []
        for name in ('second', 'third', 'fourth'):
            waiting.append(asyncio.create_task(Actor.start('some-actor', {'name': name})))
            await asyncio.sleep(0)
        for previous in ('first', 'second', 'third'):
            await asyncio.sleep(0.02)
            await Actor._child_run_registry.update(f'run:{previous}-run', make_run(f'{previous}-run', 'SUCCEEDED'))
        await asyncio.wait_for(asyncio.gather(*waiting), timeout=1)

    assert started_names(apify_client_async_patcher) == ['first', 'second', 'third', 'fourth']


async def test_concurrency_limit_rejects_waiting_call_once_aborting(
    apify_client_async_patcher: ApifyClientAsyncPatcher, apify_event_manager: ApifyEventManager
) -> None:
    """Once the parent is being aborted, a call waiting for the limit raises a `RuntimeError` and starts no run."""
    patch_start(apify_client_async_patcher)
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('first-run', 'RUNNING'))

    async with Actor(max_concurrent_child_runs=1):
        await Actor.start('some-actor', {'name': 'first'})
        second = asyncio.create_task(Actor.start('some-actor', {'name': 'second'}))
        await asyncio.sleep(0.05)
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        await apify_event_manager.wait_for_all_listeners_to_complete()
        with pytest.raises(RuntimeError, match='limit of 1 concurrent child runs'):
            await asyncio.wait_for(second, timeout=1)

    assert started_names(apify_client_async_patcher) == ['first']


async def test_concurrency_limit_does_not_hold_back_a_recorded_named_run(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """At the limit, a named call that returns its recorded run does not wait."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('new-run', 'RUNNING'))

    async with Actor(max_concurrent_child_runs=1):
        first = await Actor.start('some-actor', run_name='scrape-eu')
        second = await asyncio.wait_for(Actor.start('some-actor', run_name='scrape-eu'), timeout=1)

    assert first.id == second.id
    assert len(apify_client_async_patcher.calls['actor']['start']) == 1


@pytest.mark.parametrize(
    ('fetched_status', 'expected_order'),
    [
        pytest.param('SUCCEEDED', ['new'], id='recorded-run-finished'),
        pytest.param(None, ['new'], id='recorded-run-missing'),
    ],
)
async def test_concurrency_limit_fetches_runs_recorded_by_earlier_process(
    apify_client_async_patcher: ApifyClientAsyncPatcher, fetched_status: str | None, expected_order: list[str]
) -> None:
    """An active status loaded from an earlier process is fetched again before it counts toward the limit."""
    patch_start(apify_client_async_patcher)
    fetched_run = make_run('old-run', fetched_status) if fetched_status else None
    apify_client_async_patcher.patch('run', 'get', return_value=fetched_run)

    async with Actor:
        kvs = await Actor.open_key_value_store()
        records = {'run:old-run': {'runId': 'old-run', 'status': 'RUNNING', 'abortWithParent': False}}
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry(runs=records))

    async with Actor(max_concurrent_child_runs=1):
        await asyncio.wait_for(Actor.start('some-actor', {'name': 'new'}), timeout=1)

    assert started_names(apify_client_async_patcher) == expected_order
    assert len(apify_client_async_patcher.calls['run']['get']) == 1


async def seed_earlier_process_run() -> None:
    """Record an active run the way an earlier process of this Actor run would have left it."""
    async with Actor:
        kvs = await Actor.open_key_value_store()
        records = {'run:old-run': {'runId': 'old-run', 'status': 'RUNNING', 'abortWithParent': False}}
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry(runs=records))


def api_error(status_code: int) -> ApifyApiError:
    """Build the error that the API client raises for a response with `status_code`."""
    return ApifyApiError(Mock(status_code=status_code, text='', json=Mock(return_value={})), 1)


@pytest.mark.parametrize(
    'status_code',
    [
        pytest.param(401, id='unauthorized'),
        pytest.param(403, id='forbidden'),
    ],
)
async def test_concurrency_limit_does_not_count_a_run_the_client_may_not_read(
    apify_client_async_patcher: ApifyClientAsyncPatcher, status_code: int
) -> None:
    """A recorded run whose fetch fails with 401 or 403, e.g. one started with another token, does not count."""
    patch_start(apify_client_async_patcher)
    apify_client_async_patcher.patch('run', 'get', replacement_method=Mock(side_effect=api_error(status_code)))
    await seed_earlier_process_run()

    async with Actor(max_concurrent_child_runs=1):
        await asyncio.wait_for(Actor.start('some-actor', {'name': 'new'}), timeout=1)

    assert started_names(apify_client_async_patcher) == ['new']


async def test_concurrency_limit_counts_a_run_whose_fetch_fails(
    apify_client_async_patcher: ApifyClientAsyncPatcher, caplog: pytest.LogCaptureFixture
) -> None:
    """A recorded run whose fetch fails with another error keeps counting toward the limit, with a warning."""
    patch_start(apify_client_async_patcher)
    apify_client_async_patcher.patch('run', 'get', replacement_method=Mock(side_effect=api_error(500)))
    await seed_earlier_process_run()
    warning = 'Failed to fetch child run "run:old-run" for the concurrency limit'

    async with Actor(max_concurrent_child_runs=1):
        start = asyncio.create_task(Actor.start('some-actor', {'name': 'new'}))
        # The start decides whether to wait only after the fetch fails, which the warning marks.
        await poll_until_condition(lambda: warning in caplog.text, timeout=5, poll_interval=0.01)
        finished, _ = await asyncio.wait({start}, timeout=0.1)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start

    assert warning in caplog.text
    assert not finished
    assert started_names(apify_client_async_patcher) == []


async def test_concurrency_limit_fetches_stale_status_of_a_run(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiting call fetches a run whose active status got stale, and starts once the run turns out finished."""
    monkeypatch.setattr(_child_runs, 'STATUS_MAX_AGE_SECS', 0.05)
    patch_start(apify_client_async_patcher)
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('first-run', 'SUCCEEDED'))

    async with Actor(max_concurrent_child_runs=1):
        await Actor.start('some-actor', {'name': 'first'})
        await asyncio.wait_for(Actor.start('some-actor', {'name': 'second'}), timeout=1)
        [first, second] = Actor._child_run_registry._get_records().values()

    assert started_names(apify_client_async_patcher) == ['first', 'second']
    assert first.status == 'SUCCEEDED'
    assert second.status == 'READY'


async def test_concurrency_limit_counts_a_missing_run_again_once_the_api_returns_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded run that the API once did not return counts toward the limit again once a later fetch returns it."""
    monkeypatch.setattr(_child_runs, 'STATUS_MAX_AGE_SECS', 0.05)
    client = Mock()
    client.run.return_value.get = AsyncMock(side_effect=[None, *[make_run('old-run', 'RUNNING')] * 100])
    start_run = AsyncMock(side_effect=[make_run('first-run', 'RUNNING'), make_run('second-run', 'RUNNING')])

    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'old': stored_record('old-run', 'RUNNING')}))
        registry = ChildRunRegistry(max_concurrent_runs=1, default_client=lambda: client)
        await registry.load()
        first = registry.find_or_start(name_key('first'), checksum='first', client=client, start_run=start_run)
        await asyncio.wait_for(first, timeout=1)
        await registry.update(name_key('first'), make_run('first-run', 'SUCCEEDED'))
        await asyncio.sleep(0.1)
        second = asyncio.create_task(
            registry.find_or_start(name_key('second'), checksum='second', client=client, start_run=start_run)
        )
        await asyncio.sleep(0.2)
        second.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await second

    assert start_run.await_count == 1


async def test_concurrency_limit_starts_a_waiting_call_when_a_missing_run_is_missing_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded run that the API still does not return at a later fetch lets a waiting call start."""
    monkeypatch.setattr(_child_runs, 'STATUS_MAX_AGE_SECS', 0.05)
    client = Mock()
    client.run.return_value.get = AsyncMock(return_value=None)
    start_run = AsyncMock(side_effect=[make_run('first-run', 'SUCCEEDED'), make_run('second-run', 'RUNNING')])

    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'old': stored_record('old-run', 'RUNNING')}))
        registry = ChildRunRegistry(max_concurrent_runs=1, default_client=lambda: client)
        await registry.load()
        first = registry.find_or_start(name_key('first'), checksum='first', client=client, start_run=start_run)
        await asyncio.wait_for(first, timeout=1)
        await asyncio.sleep(0.1)
        second = registry.find_or_start(name_key('second'), checksum='second', client=client, start_run=start_run)
        await asyncio.wait_for(second, timeout=1)

    assert start_run.await_count == 2


async def test_concurrency_limit_starts_a_waiting_call_when_a_run_finishes_during_the_refresh() -> None:
    """A run that finishes while a waiting call fetches stale statuses lets the call start at once."""
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def get_stale_run() -> Run:
        fetch_started.set()
        await release_fetch.wait()
        return make_run('old-run', 'RUNNING')

    client = Mock()
    client.run.return_value.get = AsyncMock(side_effect=get_stale_run)
    start_run = AsyncMock(side_effect=[make_run('first-run', 'RUNNING'), make_run('second-run', 'READY')])

    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'old': stored_record('old-run', 'RUNNING')}))
        registry = ChildRunRegistry(max_concurrent_runs=2, default_client=lambda: client)
        await registry.load()
        await registry.find_or_start(name_key('first'), checksum='first', client=client, start_run=start_run)
        second = asyncio.create_task(
            registry.find_or_start(name_key('second'), checksum='second', client=client, start_run=start_run)
        )
        await fetch_started.wait()
        await registry.update(name_key('first'), make_run('first-run', 'SUCCEEDED'))
        release_fetch.set()
        run = await asyncio.wait_for(second, timeout=1)

    assert run.id == 'second-run'


async def test_concurrency_limit_does_not_hold_back_the_abort_with_a_slow_status_fetch() -> None:
    """The abort stops a waiting call's slow status fetch, so the calls marked `abort_with_parent` raise right away."""
    fetch_started = asyncio.Event()
    never_answered = asyncio.Event()

    async def get_stale_run() -> Run:
        fetch_started.set()
        await never_answered.wait()
        return make_run('old-run', 'RUNNING')

    client = Mock()
    client.run.return_value.get = AsyncMock(side_effect=get_stale_run)
    start_run = AsyncMock(return_value=make_run('new-run', 'READY'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry({'old': stored_record('old-run', 'RUNNING')}))
        registry = ChildRunRegistry(max_concurrent_runs=1, default_client=lambda: client)
        await registry.load()
        calls = [
            asyncio.create_task(
                registry.find_or_start(
                    name_key(name), checksum=name, client=client, start_run=start_run, abort_with_parent=True
                )
            )
            for name in ('first', 'second')
        ]
        await fetch_started.wait()
        await asyncio.wait_for(registry.abort_runs_with_parent(client), timeout=1)
        results = await asyncio.wait_for(asyncio.gather(*calls, return_exceptions=True), timeout=1)
        registry.reset_abort()

    assert [type(result) for result in results] == [RuntimeError, RuntimeError]
    assert client.run.return_value.get.await_count == 1
    start_run.assert_not_awaited()


async def test_concurrency_limit_writes_the_refreshed_statuses_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """The statuses that one refresh finds changed are stored with a single write of the registry."""
    runs = {'first-run': make_run('first-run', 'SUCCEEDED'), 'second-run': make_run('second-run', 'SUCCEEDED')}
    client = Mock()
    client.run.side_effect = lambda run_id: Mock(get=AsyncMock(return_value=runs[run_id]))
    start_run = AsyncMock(return_value=make_run('new-run', 'READY'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        records = {'first': stored_record('first-run', 'RUNNING'), 'second': stored_record('second-run', 'RUNNING')}
        await kvs.set_value(CHILD_RUNS_KEY, stored_registry(records))
        registry = ChildRunRegistry(max_concurrent_runs=2, default_client=lambda: client)
        await registry.load()
        set_value = AsyncMock(wraps=kvs.set_value)
        monkeypatch.setattr(kvs, 'set_value', set_value)
        await asyncio.wait_for(
            registry.find_or_start(name_key('new'), checksum='new', client=client, start_run=start_run), timeout=1
        )

    statuses = [
        [record['status'] for record in call.args[1]['runs'].values()]
        for call in set_value.await_args_list
        if call.args[0] == CHILD_RUNS_KEY
    ]
    assert statuses == [['SUCCEEDED', 'SUCCEEDED'], ['SUCCEEDED', 'SUCCEEDED', 'READY']]


@pytest.mark.parametrize(
    'call_before_reboot',
    [
        pytest.param(True, id='waiting-before-reboot'),
        pytest.param(False, id='made-after-reboot'),
    ],
)
async def test_concurrency_limit_rejects_waiting_call_on_exit_after_reboot(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    *,
    call_before_reboot: bool,
) -> None:
    """After a reboot, which skips the abort on exit, a call that waits for the concurrency limit raises on exit."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('run-1', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('run-1', 'RUNNING'))
    apify_client_async_patcher.patch('run', 'reboot', return_value=None)

    actor = Actor(exit_process=False, max_concurrent_child_runs=1)
    await actor.init()
    # Only the check in the method sees the platform, so the storages stay local.
    monkeypatch.setattr(_ActorType, 'is_at_home', lambda _self: True)
    actor.configuration.actor_run_id = 'some-run-id'
    await actor.start('some-actor')
    if call_before_reboot:
        waiting = asyncio.create_task(actor.start('some-actor'))
        await asyncio.sleep(0.05)
        await actor.reboot(custom_after_sleep=timedelta(0))
    else:
        await actor.reboot(custom_after_sleep=timedelta(0))
        waiting = asyncio.create_task(actor.start('some-actor'))
        await asyncio.sleep(0.05)
    await asyncio.wait_for(actor.exit(), timeout=5)

    with pytest.raises(RuntimeError, match='was not started, since this Actor is exiting'):
        await asyncio.wait_for(waiting, timeout=1)
    assert len(apify_client_async_patcher.calls['actor']['start']) == 1


@pytest.mark.parametrize(
    'value',
    [
        pytest.param(0, id='zero'),
        pytest.param(-1, id='negative'),
        pytest.param(True, id='bool'),
        pytest.param(1.5, id='float'),
    ],
)
def test_concurrency_limit_rejects_invalid_value(value: Any) -> None:
    """`max_concurrent_child_runs` must be a positive integer."""
    with pytest.raises(ValueError, match='must be a positive integer'):
        Actor(max_concurrent_child_runs=value)


def test_concurrency_limit_needs_tracking() -> None:
    """`max_concurrent_child_runs` with child run tracking off raises a `ValueError`."""
    with pytest.raises(ValueError, match='needs child run tracking'):
        Actor(track_child_runs=False, max_concurrent_child_runs=2)


def make_resource_limit_error(error_type: str = 'actor-memory-limit-exceeded') -> ApifyApiError:
    """Build the error the API rejects a run start with while the account lacks resources for the run."""
    payload = {'error': {'type': error_type, 'message': 'Not enough resources'}}
    response = Mock(status_code=402, text='', json=Mock(return_value=payload))
    return ApifyApiError(response, 1, method='POST')


@pytest.mark.parametrize(
    ('method', 'resource'),
    [
        pytest.param('start', 'actor', id='start'),
        pytest.param('start_task', 'task', id='start-task'),
    ],
)
async def test_untracked_start_retries_with_the_time_left_at_each_attempt(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch, *, method: str, resource: str
) -> None:
    """With tracking off, a start with `wait_for_resources` is retried, and `inherit` is resolved at each attempt."""
    monkeypatch.setattr(_child_runs, 'WAIT_FOR_RESOURCES_COOLDOWN_SECS', 0.01)
    start_run = Mock(side_effect=[make_resource_limit_error(), make_run('new-run', 'READY')])
    apify_client_async_patcher.patch(resource, 'start', replacement_method=start_run)
    remaining_time = Mock(side_effect=[timedelta(minutes=10), timedelta(minutes=4)])

    async with Actor(track_child_runs=False):
        monkeypatch.setattr(Actor, '_get_remaining_time', remaining_time)
        run = await getattr(Actor, method)('some-id', timeout='inherit', wait_for_resources=True)

    assert run.id == 'new-run'
    run_timeouts = [call.kwargs['run_timeout'] for call in start_run.call_args_list]
    assert run_timeouts == [timedelta(minutes=10), timedelta(minutes=4)]
    assert all('wait_for_resources' not in call.kwargs for call in start_run.call_args_list)


@pytest.mark.parametrize(
    ('method', 'resource', 'run_name'),
    [
        pytest.param('start', 'actor', None, id='start'),
        pytest.param('call', 'actor', 'scrape-eu', id='named-call'),
        pytest.param('start_task', 'task', 'scrape-eu', id='named-start-task'),
        pytest.param('call_task', 'task', None, id='call-task'),
    ],
)
@pytest.mark.parametrize(
    'error_type',
    [
        pytest.param('actor-memory-limit-exceeded', id='memory-limit'),
        pytest.param('concurrent-runs-limit-exceeded', id='concurrent-runs-limit'),
    ],
)
async def test_tracked_start_retries_while_the_account_lacks_resources(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    *,
    method: str,
    resource: str,
    run_name: str | None,
    error_type: str,
) -> None:
    """A tracked start with `wait_for_resources` is retried after the API rejects it for the account limits."""
    monkeypatch.setattr(_child_runs, 'WAIT_FOR_RESOURCES_COOLDOWN_SECS', 0.01)
    rejection = make_resource_limit_error(error_type)
    start_run = Mock(side_effect=[rejection, rejection, make_run('new-run', 'READY')])
    apify_client_async_patcher.patch(resource, 'start', replacement_method=start_run)
    apify_client_async_patcher.patch('run', 'wait_for_finish', return_value=make_run('new-run', 'SUCCEEDED'))
    kwargs = {'logger': None} if method.startswith('call') else {}

    async with Actor:
        run = await getattr(Actor, method)('some-id', run_name=run_name, wait_for_resources=True, **kwargs)
        [child_run] = await Actor.child_runs()

    assert run.id == 'new-run'
    assert start_run.call_count == 3
    assert all('wait_for_resources' not in call.kwargs for call in start_run.call_args_list)
    assert child_run.resource_id == 'new-run'


@pytest.mark.filterwarnings('ignore:Streaming a request body:UserWarning')
@pytest.mark.parametrize(
    ('run_input', 'expected_bodies'),
    [
        pytest.param(io.BytesIO(b'{"a": 1}'), [b'{"a": 1}', b'{"a": 1}'], id='seekable-stream'),
        pytest.param(iter([b'{"a": 1}']), [b'{"a": 1}'], id='generator'),
    ],
)
async def test_tracked_start_sends_the_whole_streamed_input_at_every_attempt(
    httpserver: HTTPServer, monkeypatch: pytest.MonkeyPatch, run_input: Any, expected_bodies: list[bytes]
) -> None:
    """A retried start sends a seekable streamed input whole again, and a used-up input only once without a retry."""
    monkeypatch.setattr(_child_runs, 'WAIT_FOR_RESOURCES_COOLDOWN_SECS', 0.01)
    monkeypatch.setenv(ApifyEnvVars.API_BASE_URL, httpserver.url_for('/').removesuffix('/'))
    rejection = {'error': {'type': 'actor-memory-limit-exceeded', 'message': 'Not enough resources'}}
    run = make_run('new-run', 'READY').model_dump(by_alias=True, mode='json')
    httpserver.expect_ordered_request('/v2/actors/some-actor/runs', method='POST').respond_with_json(rejection, 402)
    httpserver.expect_ordered_request('/v2/actors/some-actor/runs', method='POST').respond_with_json({'data': run}, 201)

    async with Actor:
        with contextlib.suppress(ApifyApiError):
            await Actor.start(
                'some-actor', run_input, content_type='application/json', wait_for_resources=timedelta(seconds=5)
            )

    assert [request.get_data() for request, _ in httpserver.log] == expected_bodies


@pytest.mark.parametrize(
    ('wait_for_resources', 'error'),
    [
        pytest.param(False, make_resource_limit_error(), id='resources-not-waited-for'),
        pytest.param(True, RuntimeError('other error'), id='other-error'),
        pytest.param(True, make_resource_limit_error('actor-not-found'), id='other-api-error'),
    ],
)
async def test_tracked_start_does_not_retry_other_failures(
    apify_client_async_patcher: ApifyClientAsyncPatcher, *, wait_for_resources: bool, error: Exception
) -> None:
    """A tracked start raises right away without `wait_for_resources`, or for an error that is not about resources."""
    start_run = Mock(side_effect=error)
    apify_client_async_patcher.patch('actor', 'start', replacement_method=start_run)

    async with Actor:
        with pytest.raises(type(error)):
            await Actor.start('some-actor', wait_for_resources=wait_for_resources)
        child_runs = await Actor.child_runs()

    assert start_run.call_count == 1
    assert child_runs == []


async def test_tracked_start_stops_waiting_for_resources_after_the_given_time(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tracked start with a `timedelta` raises the last error once that time passed."""
    monkeypatch.setattr(_child_runs, 'WAIT_FOR_RESOURCES_COOLDOWN_SECS', 0.005)
    start_run = Mock(side_effect=make_resource_limit_error())
    apify_client_async_patcher.patch('actor', 'start', replacement_method=start_run)

    async with Actor:
        with pytest.raises(ApifyApiError, match='Not enough resources'):
            await asyncio.wait_for(
                Actor.start('some-actor', wait_for_resources=timedelta(milliseconds=200)),
                timeout=5,
            )

    assert start_run.call_count >= 2


async def test_tracked_start_counts_the_time_for_resources_from_the_first_rejection(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait for the concurrency limit does not use up the time a start may retry for account resources."""
    monkeypatch.setattr(_child_runs, 'WAIT_FOR_RESOURCES_COOLDOWN_SECS', 0.01)
    start_run = Mock(
        side_effect=[make_run('first-run', 'RUNNING'), make_resource_limit_error(), make_run('second-run', 'READY')]
    )
    apify_client_async_patcher.patch('actor', 'start', replacement_method=start_run)

    async with Actor(max_concurrent_child_runs=1):
        await Actor.start('some-actor')
        second = asyncio.create_task(Actor.start('some-actor', wait_for_resources=timedelta(milliseconds=100)))
        await asyncio.sleep(0.2)
        await Actor._child_run_registry.update('run:first-run', make_run('first-run', 'SUCCEEDED'))
        run = await asyncio.wait_for(second, timeout=1)

    assert run.id == 'second-run'
    assert start_run.call_count == 3


async def test_wait_for_resources_does_nothing_for_a_recorded_run(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A call with `wait_for_resources` under a recorded name returns the recorded run and starts nothing."""
    apify_client_async_patcher.patch('actor', 'start', replacement_method=Mock(side_effect=make_resource_limit_error()))
    apify_client_async_patcher.patch('run', 'get', return_value=make_run('old-run', 'FAILED'))

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.start('some-actor', run_name='scrape-eu', wait_for_resources=True)

    assert run.id == 'old-run'
    assert apify_client_async_patcher.calls['actor']['start'] == []


@pytest.mark.parametrize('abort_with_parent', [pytest.param(False, id='unmarked'), pytest.param(True, id='marked')])
async def test_start_waiting_for_resources_raises_once_aborting(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    apify_event_manager: ApifyEventManager,
    *,
    abort_with_parent: bool,
) -> None:
    """After `ABORTING`, a tracked start that waits for resources raises, starts no run and does not hold the abort."""
    start_run = Mock(side_effect=make_resource_limit_error())
    apify_client_async_patcher.patch('actor', 'start', replacement_method=start_run)

    async with Actor:
        waiting_start = asyncio.create_task(
            Actor.start('some-actor', abort_with_parent=abort_with_parent, wait_for_resources=True)
        )
        await asyncio.sleep(0.05)
        apify_event_manager.emit(event=Event.ABORTING, event_data=EventAbortingData())
        with pytest.raises(RuntimeError, match='the account lacks the resources for the run'):
            await asyncio.wait_for(waiting_start, timeout=1)
        await asyncio.wait_for(apify_event_manager.wait_for_all_listeners_to_complete(), timeout=1)
        child_runs = await Actor.child_runs()

    assert start_run.call_count == 1
    assert child_runs == []


async def test_start_waiting_for_resources_raises_when_the_actor_exits(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A tracked start that waits for resources raises once the Actor exits."""
    start_run = Mock(side_effect=make_resource_limit_error())
    apify_client_async_patcher.patch('actor', 'start', replacement_method=start_run)

    async with Actor:
        waiting_start = asyncio.create_task(Actor.start('some-actor', wait_for_resources=True))
        await asyncio.sleep(0.05)

    with pytest.raises(RuntimeError, match='is being aborted or is exiting'):
        await asyncio.wait_for(waiting_start, timeout=1)
    assert start_run.call_count == 1


async def test_close_stops_a_start_that_waits_for_resources() -> None:
    """Closing the registry at a reboot or metamorph exit makes a start that waits for resources raise at once."""
    client = Mock()
    start_run = AsyncMock(side_effect=make_resource_limit_error())

    async with Actor:
        registry = ChildRunRegistry(max_concurrent_runs=None, default_client=lambda: client)
        await registry.load()
        start = asyncio.create_task(registry.start(client=client, start_run=start_run, wait_for_resources=True))
        await asyncio.sleep(0.05)
        registry.close()
        with pytest.raises(RuntimeError, match='since this Actor is exiting'):
            await asyncio.wait_for(start, timeout=1)

    assert start_run.await_count == 1


async def test_reboot_does_not_wait_for_a_start_that_waits_for_resources(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reboot is requested right away when the only start in progress waits for account resources."""
    apify_client_async_patcher.patch('actor', 'start', replacement_method=Mock(side_effect=make_resource_limit_error()))
    apify_client_async_patcher.patch('run', 'reboot', return_value=None)

    async with Actor:
        # Only the check in the method sees the platform, so the storages stay local.
        monkeypatch.setattr(_ActorType, 'is_at_home', lambda _self: True)
        Actor.configuration.actor_run_id = 'some-run-id'
        waiting_start = asyncio.create_task(Actor.start('some-actor', wait_for_resources=True))
        await asyncio.sleep(0.05)
        await asyncio.wait_for(Actor.reboot(custom_after_sleep=timedelta(0)), timeout=1)
        waiting_start.cancel()
        await asyncio.gather(waiting_start, return_exceptions=True)

    assert len(apify_client_async_patcher.calls['run']['reboot']) == 1


async def test_inherited_timeout_is_resolved_when_the_start_request_goes_out(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that waits for the concurrency limit gives the child the time left when its start request goes out."""
    patch_start(apify_client_async_patcher)
    remaining_time = Mock(return_value=timedelta(minutes=10))

    async with Actor(max_concurrent_child_runs=1):
        monkeypatch.setattr(Actor, '_get_remaining_time', remaining_time)
        await Actor.start('some-actor', {'name': 'first'}, timeout='inherit')
        second = asyncio.create_task(Actor.start('some-actor', {'name': 'second'}, timeout='inherit'))
        await asyncio.sleep(0.05)
        remaining_time.return_value = timedelta(minutes=4)
        await Actor._child_run_registry.update('run:first-run', make_run('first-run', 'SUCCEEDED'))
        await asyncio.wait_for(second, timeout=1)

    run_timeouts = [kwargs['run_timeout'] for _, kwargs in apify_client_async_patcher.calls['actor']['start']]
    assert run_timeouts == [timedelta(minutes=10), timedelta(minutes=4)]


async def test_failed_registry_store_does_not_fail_the_start(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A start whose record the key-value store fails to store returns the started run and logs the failure."""
    apify_client_async_patcher.patch('actor', 'start', return_value=make_run('new-run', 'READY'))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        monkeypatch.setattr(kvs, 'set_value', AsyncMock(side_effect=RuntimeError('storage is down')))
        run = await Actor.start('some-actor')
        keys = registry_keys()

    assert run.id == 'new-run'
    assert keys == ['run:new-run']
    assert 'Failed to store the child run registry' in caplog.text


async def test_reattach_keeps_status_recorded_during_lookup(
    apify_client_async_patcher: ApifyClientAsyncPatcher,
) -> None:
    """A status recorded while a named start looks up the recorded run is not replaced by the looked-up status."""

    async def get_run(*_args: Any, **_kwargs: Any) -> Run:
        await Actor._child_run_registry.update(name_key('scrape-eu'), make_run('old-run', 'SUCCEEDED'))
        return make_run('old-run', 'RUNNING')

    apify_client_async_patcher.patch('run', 'get', replacement_method=get_run)

    async with Actor:
        await record_child_run('scrape-eu', 'old-run')
        run = await Actor.start('some-actor', run_name='scrape-eu', abort_with_parent=True)
        record = Actor._child_run_registry._get_records()[name_key('scrape-eu')]

    assert run.status == 'RUNNING'
    assert record.status == 'SUCCEEDED'
    assert record.abort_with_parent is True


async def test_changes_during_a_registry_write_are_written_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """The records stored while a registry write is in progress are written together, in one more write."""
    async with Actor:
        registry = Actor._child_run_registry
        kvs = await Actor.open_key_value_store()
        set_value = AsyncMock(wraps=kvs.set_value)
        monkeypatch.setattr(kvs, 'set_value', set_value)
        runs = [make_run(f'run-{index}', 'READY') for index in range(5)]
        starts = [registry.start(client=Actor.apify_client, start_run=AsyncMock(return_value=run)) for run in runs]
        await asyncio.gather(*starts)

    written_keys = [list(call.args[1]['runs']) for call in set_value.call_args_list]
    assert written_keys == [['run:run-0'], [f'run:run-{index}' for index in range(5)]]


async def test_next_change_stores_the_record_of_a_failed_store_again(
    apify_client_async_patcher: ApifyClientAsyncPatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a failed store, the next change stores the registry with the record of the failed store."""
    set_value = AsyncMock(side_effect=[RuntimeError('storage is down'), None])
    runs = iter([make_run('first-run', 'READY'), make_run('second-run', 'READY')])
    apify_client_async_patcher.patch('actor', 'start', replacement_method=lambda *_args, **_kwargs: next(runs))

    async with Actor:
        kvs = await Actor.open_key_value_store()
        monkeypatch.setattr(kvs, 'set_value', set_value)
        await Actor.start('some-actor')
        await Actor.start('some-actor')

    stored_keys = [list(call.args[1]['runs']) for call in set_value.await_args_list]
    assert stored_keys == [['run:first-run'], ['run:first-run', 'run:second-run']]
