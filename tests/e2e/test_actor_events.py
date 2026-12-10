from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING

from .._utils import poll_until_condition
from apify import Actor
from apify.events import ExternalEventClient, ExternalEventMessage

if TYPE_CHECKING:
    from apify_client import ApifyClientAsync

    from .conftest import MakeActorFunction, RunActorFunction


async def test_emit_and_capture_interval_events(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
) -> None:
    async def main() -> None:
        # TC003 - TYPE_CHECKING section is problematic for our integration tests.
        import os
        from collections.abc import Callable  # noqa: TC003
        from datetime import datetime
        from typing import Any

        from crawlee.events._types import Event, EventSystemInfoData

        from apify import ActorEventTypes
        from apify._consts import ApifyEnvVars

        os.environ[ApifyEnvVars.PERSIST_STATE_INTERVAL_MILLIS] = '900'

        was_system_info_emitted = False
        system_infos = list[EventSystemInfoData]()

        def on_event(event_type: ActorEventTypes) -> Callable:
            async def log_event(data: Any) -> None:
                nonlocal was_system_info_emitted
                nonlocal system_infos
                print(f'Got actor event ({event_type=}, {data=})')
                await Actor.push_data({'event_type': event_type, 'data': data})
                if event_type == 'systemInfo':
                    was_system_info_emitted = True
                    system_infos.append(data)

            return log_event

        async with Actor:
            Actor.on(Event.SYSTEM_INFO, on_event('systemInfo'))
            Actor.on(Event.PERSIST_STATE, on_event('persistState'))
            await asyncio.sleep(3)

            # The SYSTEM_INFO event sometimes takes a while to appear, let's wait for it for a while longer.
            for _ in range(20):
                if was_system_info_emitted:
                    break
                await asyncio.sleep(1)

            # Check that parsing datetimes works correctly.
            # Check `createdAt` is a datetime (so it's the same locally and on platform).
            assert isinstance(system_infos[0].cpu_info.created_at, datetime)

    actor = await make_actor(label='actor-interval-events', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'

    dataset_items_page = await actor.last_run().dataset().list_items()
    persist_state_events = [item for item in dataset_items_page.items if item['event_type'] == 'persistState']
    system_info_events = [item for item in dataset_items_page.items if item['event_type'] == 'systemInfo']
    assert len(persist_state_events) > 2
    assert len(system_info_events) > 0


async def test_event_listener_can_be_removed_successfully(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
) -> None:
    async def main() -> None:
        import os

        from crawlee.events._types import Event

        from apify._consts import ApifyEnvVars

        os.environ[ApifyEnvVars.PERSIST_STATE_INTERVAL_MILLIS] = '100'

        # `removed_count` is bumped by the listener we later remove. `total_count` is bumped by a
        # reference listener that stays subscribed the whole time and acts as a heartbeat, letting the
        # test wait for real events instead of guessing wall-clock durations. Both listeners are async
        # so they run on the event loop and can drive `heartbeat` safely.
        removed_count = 0
        total_count = 0
        heartbeat = asyncio.Event()

        async def removed_listener() -> None:
            nonlocal removed_count
            removed_count += 1

        async def reference_listener() -> None:
            nonlocal total_count
            total_count += 1
            heartbeat.set()

        async def wait_for_events(n: int) -> None:
            """Block until the reference listener has observed at least `n` more events."""
            target = total_count + n
            while total_count < target:
                heartbeat.clear()
                if total_count >= target:
                    return
                await heartbeat.wait()

        async with Actor:
            Actor.on(Event.PERSIST_STATE, removed_listener)
            Actor.on(Event.PERSIST_STATE, reference_listener)

            # Both listeners are live: wait until the one we will remove has demonstrably received events.
            while removed_count < 2:
                await wait_for_events(1)

            Actor.off(Event.PERSIST_STATE, removed_listener)

            # One more event cycle flushes any invocation dispatched just before `off`, then snapshot.
            await wait_for_events(1)
            count_after_off = removed_count

            # Over several further event cycles, the removed listener must not be called again.
            await wait_for_events(5)
            assert removed_count == count_after_off

    actor = await make_actor(label='actor-off-event', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'


async def test_events_websocket_shutdown_is_clean(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
) -> None:
    """Test that a run using the platform events websocket exits without an async generator shutdown error."""

    async def main() -> None:
        from crawlee.crawlers import ParselCrawler, ParselCrawlingContext

        # Real crawler load is needed: it leaves an unclosed iterator's finalizer in flight at loop teardown.
        async with Actor:
            assert Actor.configuration.actor_events_ws_url, 'The run must use the platform events websocket.'

            crawler = ParselCrawler(max_crawl_depth=2)

            @crawler.router.default_handler
            async def handler(context: ParselCrawlingContext) -> None:
                await context.push_data({'url': context.request.url})
                await context.enqueue_links()

            await crawler.run(['http://localhost:8080/'])

    actor = await make_actor(label='actor-events-shutdown', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'

    # The log assertions below are negative, so confirm the crawl that drives them actually ran.
    dataset_items_page = await actor.last_run().dataset().list_items()
    assert dataset_items_page.count > 1

    run_log = await actor.last_run().log().get()
    assert run_log is not None
    assert 'error occurred during closing of asynchronous generator' not in run_log
    assert 'asynchronous generator is already running' not in run_log


async def test_aborting_event_on_graceful_abort(
    make_actor: MakeActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A graceful abort from the API reaches the `ABORTING` listener before the platform stops the run."""

    async def main() -> None:
        from crawlee.events._types import Event

        async def on_aborting() -> None:
            await Actor.set_value('ABORTING_RECEIVED', {'received': True})

        async with Actor:
            Actor.on(Event.ABORTING, on_aborting)
            Actor.log.info('Waiting for the abort')
            await asyncio.sleep(300)

    actor = await make_actor(label='actor-aborting-event', main_func=main)
    run = await actor.start()
    run_client = apify_client_async.run(run.id)

    # Abort the run only once the listener is registered. The container startup time is highly variable, so poll the
    # log with a growing interval.
    log_client = run_client.log()
    log = await poll_until_condition(
        log_client.get,
        lambda log: bool(log and 'Waiting for the abort' in log),
        timeout=300,
        poll_interval=2,
        backoff_factor=1.2,
    )
    assert log is not None
    assert 'Waiting for the abort' in log, f'The run did not start waiting in time:\n{log}'

    await run_client.abort(gracefully=True)
    run_result = await run_client.wait_for_finish(wait_duration=timedelta(seconds=600))
    assert run_result is not None
    assert run_result.status == 'ABORTED'

    record = await run_client.key_value_store().get_record('ABORTING_RECEIVED')
    assert record is not None, 'The ABORTING listener was not called.'
    assert record['value'] == {'received': True}


async def test_migrating_listeners_run_before_reboot(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
) -> None:
    """`Actor.reboot()` calls the `MIGRATING` listeners and the `PERSIST_STATE` listeners with `is_migrating=True`."""

    async def main() -> None:
        from crawlee.events._types import Event, EventPersistStateData

        async def on_migrating() -> None:
            await Actor.set_value('MIGRATING_RECEIVED', {'received': True})

        async def on_persist_state(data: EventPersistStateData) -> None:
            if data.is_migrating:
                await Actor.set_value('PERSIST_STATE_MIGRATING', {'received': True})

        async with Actor:
            run = await Actor.apify_client.run(Actor.configuration.actor_run_id or '').get()
            assert run is not None, 'The Actor could not read its own run.'

            if run.stats.reboot_count == 0:
                Actor.on(Event.MIGRATING, on_migrating)
                Actor.on(Event.PERSIST_STATE, on_persist_state)
                await Actor.reboot()

    actor = await make_actor(label='actor-migrating-event', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'
    assert run_result.stats.reboot_count == 1

    kvs = actor.last_run().key_value_store()
    for key in ('MIGRATING_RECEIVED', 'PERSIST_STATE_MIGRATING'):
        record = await kvs.get_record(key)
        assert record is not None, f'The listener did not write {key}.'
        assert record['value'] == {'received': True}


async def test_external_events_are_received_over_websocket(
    make_actor: MakeActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """Custom events sent to a run by `ExternalEventClient` reach its `Actor.on` listeners, and it can answer them."""

    async def main() -> None:
        from typing import Any

        received_count = 0

        async def print_event(data: Any, client_id: str) -> None:
            nonlocal received_count
            received_count += 1
            print(f'Received external event: {data}', flush=True)

            # Answer with data only the Actor knows, so the client provably gets it from the run.
            reply = {
                'received': data,
                'received_count': received_count,
                'run_id': Actor.configuration.actor_run_id,
                'client_id': client_id,
            }
            Actor.external_event_listener.emit('reply', reply, to=client_id)

        async with Actor:
            Actor.on('message', print_event)
            await Actor.external_event_listener.start()
            Actor.log.info('Waiting for external events')
            await asyncio.sleep(300)

    actor = await make_actor(label='actor-external-events', main_func=main)
    run = await actor.start()
    run_client = apify_client_async.run(run.id)
    log_client = run_client.log()

    # Send the events only once the websocket server runs. The container startup time is highly variable, so poll the
    # log with a growing interval.
    log = await poll_until_condition(
        log_client.get,
        lambda log: bool(log and 'Waiting for external events' in log),
        timeout=300,
        poll_interval=2,
        backoff_factor=1.2,
    )
    assert log is not None
    assert 'Waiting for external events' in log, f'The run did not start waiting in time:\n{log}'

    event_texts = ['first custom event', 'second custom event', 'third custom event']
    replies = list[ExternalEventMessage]()

    async with await ExternalEventClient.for_run(run.id, apify_client=apify_client_async) as client:
        client_id = client.id
        for event_text in event_texts:
            await client.send('message', event_text)
            replies.append(await client.receive())

    assert [reply.name for reply in replies] == ['reply', 'reply', 'reply']
    assert [reply.data['received'] for reply in replies] == event_texts
    assert [reply.data['received_count'] for reply in replies] == [1, 2, 3]
    assert [reply.data['run_id'] for reply in replies] == [run.id, run.id, run.id]
    assert [reply.data['client_id'] for reply in replies] == [client_id, client_id, client_id]

    await run_client.abort()
    run_result = await run_client.wait_for_finish(wait_duration=timedelta(seconds=600))
    assert run_result is not None
    assert run_result.status == 'ABORTED'

    # The last log lines of an aborted run can take a moment to show up in the stored log.
    log = await poll_until_condition(
        log_client.get,
        lambda log: bool(log and all(event_text in log for event_text in event_texts)),
        timeout=60,
        poll_interval=2,
    )
    assert log is not None
    for event_text in event_texts:
        assert f'Received external event: {event_text}' in log


async def test_parent_and_child_run_exchange_external_events(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A parent run sends external events to the child run it started and receives the child's answers."""

    async def main() -> None:
        from typing import Any

        import websockets.exceptions

        from apify.events import ExternalEventClient

        async def run_child() -> None:
            finished = asyncio.Event()

            async def process_task(number: int, client_id: str) -> None:
                print(f'Child received task: {number}', flush=True)
                result = {
                    'number': number,
                    'squared': number * number,
                    'child_run_id': Actor.configuration.actor_run_id,
                }
                Actor.external_event_listener.emit('result', result, to=client_id)

            async def finish(_data: Any) -> None:
                print('Child received finish', flush=True)
                finished.set()

            Actor.on('task', process_task)
            Actor.on('finish', finish)
            await asyncio.wait_for(finished.wait(), timeout=300)

        async def connect_to_child(child_run_id: str) -> ExternalEventClient:
            # The child's container takes a while to start, and only then it stores the token and opens the port.
            for _ in range(60):
                try:
                    client = await ExternalEventClient.for_run(child_run_id, apify_client=Actor.apify_client)
                    await client.connect()
                except (RuntimeError, OSError, websockets.exceptions.WebSocketException) as exc:
                    Actor.log.info(f'The child run is not ready for external events yet: {exc}')
                    await asyncio.sleep(5)
                else:
                    return client

            raise RuntimeError('The child run did not start its external event listener in time.')

        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await run_child()
                return

            actor_id = Actor.configuration.actor_id or ''
            child_run = await Actor.start(actor_id=actor_id, run_input={'is_child': True})
            client = await connect_to_child(child_run.id)
            results = []

            async with client:
                for number in [2, 3, 4]:
                    await client.send('task', number)
                    result = await client.receive()
                    print(f'Parent received {result.name}: {result.data}', flush=True)
                    results.append(result.data)

                await client.send('finish')

            await Actor.push_data({'child_run_id': child_run.id, 'results': results})
            finished_child_run = await Actor.apify_client.run(child_run.id).wait_for_finish()
            assert finished_child_run is not None, 'finished_child_run is None'
            assert finished_child_run.status == 'SUCCEEDED', f'child run status={finished_child_run.status}'

    actor = await make_actor(label='actor-external-events-child', main_func=main)
    parent_run = await run_actor(actor)

    assert parent_run.status == 'SUCCEEDED'

    dataset_items_page = await apify_client_async.dataset(parent_run.default_dataset_id).list_items()
    assert len(dataset_items_page.items) == 1
    child_run_id = dataset_items_page.items[0]['child_run_id']
    assert child_run_id != parent_run.id

    # What the parent received from the child.
    assert dataset_items_page.items[0]['results'] == [
        {'number': 2, 'squared': 4, 'child_run_id': child_run_id},
        {'number': 3, 'squared': 9, 'child_run_id': child_run_id},
        {'number': 4, 'squared': 16, 'child_run_id': child_run_id},
    ]

    # What the child received from the parent.
    child_log = await apify_client_async.run(child_run_id).log().get()
    assert child_log is not None
    for number in [2, 3, 4]:
        assert f'Child received task: {number}' in child_log
    assert 'Child received finish' in child_log
