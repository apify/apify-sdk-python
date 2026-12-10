from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING

from apify import Actor
from apify._child_runs import CHILD_RUNS_KEY

if TYPE_CHECKING:
    from apify_client import ApifyClientAsync

    from .conftest import MakeActorFunction, RunActorFunction


async def test_named_child_run_is_reattached_after_reboot(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
) -> None:
    """A named child run started before a reboot is listed after it and reattached by a named call."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(20)
                return

            actor_id = Actor.configuration.actor_id or ''
            child_run_id = await Actor.get_value('child_run_id')

            if child_run_id is None:
                run = await Actor.start(actor_id=actor_id, run_input={'is_child': True}, run_name='child')
                await Actor.set_value('child_run_id', run.id)
                await Actor.reboot()
                return

            run_ids = [client.resource_id for client in await Actor.child_runs()]
            assert run_ids == [child_run_id], f'run_ids={run_ids}, child_run_id={child_run_id}'

            run = await Actor.call(actor_id=actor_id, run_input={'is_child': True}, run_name='child')
            assert run is not None, 'run is None'
            assert run.id == child_run_id, f'run.id={run.id}, child_run_id={child_run_id}'
            assert run.status == 'SUCCEEDED', f'run.status={run.status}'

    actor = await make_actor(label='child-run-reattach', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'
    # The parent run and the one child run it reattached to.
    assert (await actor.runs().list()).total == 2


async def test_named_aborted_child_run_is_returned_aborted_after_reboot(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
) -> None:
    """A named child run aborted before a reboot is returned `ABORTED` by a named start after it."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(300)
                return

            actor_id = Actor.configuration.actor_id or ''
            child_run_id = await Actor.get_value('child_run_id')

            if child_run_id is None:
                run = await Actor.start(actor_id=actor_id, run_input={'is_child': True}, run_name='child')
                await Actor.set_value('child_run_id', run.id)
                run_client = Actor.apify_client.run(run.id)
                await run_client.abort()
                aborted_run = await run_client.wait_for_finish()
                assert aborted_run is not None, 'aborted_run is None'
                assert aborted_run.status == 'ABORTED', f'aborted_run.status={aborted_run.status}'
                await Actor.reboot()
                return

            run = await Actor.start(actor_id=actor_id, run_input={'is_child': True}, run_name='child')
            assert run.id == child_run_id, f'run.id={run.id}, child_run_id={child_run_id}'
            assert run.status == 'ABORTED', f'run.status={run.status}'

    actor = await make_actor(label='child-run-aborted', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'
    # The parent run and the one child run it started.
    assert (await actor.runs().list()).total == 2


async def test_named_child_run_is_aborted_with_parent(
    make_actor: MakeActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A named child run started with `abort_with_parent` is aborted when the parent is gracefully aborted."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(300)
                return

            actor_id = Actor.configuration.actor_id or ''
            await Actor.start(actor_id=actor_id, run_input={'is_child': True}, run_name='child', abort_with_parent=True)
            await asyncio.sleep(300)

    actor = await make_actor(label='child-run-abort-with-parent', main_func=main)
    parent_run = await actor.start()
    parent_kvs = apify_client_async.key_value_store(parent_run.default_key_value_store_id)

    # Wait for the parent to record the child run.
    for _ in range(60):
        if record := await parent_kvs.get_record(CHILD_RUNS_KEY):
            break
        await asyncio.sleep(2)
    else:
        raise AssertionError('The parent run did not record the child run in time.')

    child_run_id = record['value']['runs']['name:child']['runId']
    parent_run_client = apify_client_async.run(parent_run.id)
    await parent_run_client.abort(gracefully=True)
    await parent_run_client.wait_for_finish(wait_duration=timedelta(seconds=120))

    child_run = await apify_client_async.run(child_run_id).wait_for_finish(wait_duration=timedelta(seconds=120))
    assert child_run is not None
    assert child_run.status == 'ABORTED'


async def test_child_run_log_redirect_continues_after_resurrection(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A resurrected parent redirects each log line of its child run exactly once, also the ones it was not up for."""
    line_count = 10

    async def main() -> None:
        import contextlib
        import logging
        import sys

        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                for number in range(1, 11):
                    Actor.log.info(f'child-line-{number:02d}')
                    await asyncio.sleep(1)
                return

            actor_id = Actor.configuration.actor_id or ''
            is_resurrected = bool(await Actor.child_runs())

            redirect_logger = logging.getLogger('child-run-log')
            redirect_logger.setLevel(logging.INFO)
            redirect_logger.addHandler(logging.StreamHandler(sys.stdout))
            call_coroutine = Actor.call(
                actor_id=actor_id, run_input={'is_child': True}, run_name='child', logger=redirect_logger
            )
            call = asyncio.create_task(call_coroutine)

            class StopCallOnChildLine(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    if 'child-line-' in record.getMessage():
                        call.cancel()

            # The first process of the parent finishes once it redirected the first log line of the child run.
            if not is_resurrected:
                redirect_logger.addHandler(StopCallOnChildLine())
            with contextlib.suppress(asyncio.CancelledError):
                await call

    actor = await make_actor(label='child-run-log-resurrect', main_func=main)
    stopped_run = await run_actor(actor)
    assert stopped_run.status == 'SUCCEEDED'
    parent_run_client = apify_client_async.run(stopped_run.id)
    log_before_resurrection = await parent_run_client.log().get() or ''
    assert 'child-line-01' in log_before_resurrection
    # The parent finished before the child run logged its last line.
    assert f'child-line-{line_count:02d}' not in log_before_resurrection

    # The child run goes on, and nothing redirects its log.
    await asyncio.sleep(line_count)

    await parent_run_client.resurrect()
    resurrected_run = await parent_run_client.wait_for_finish(wait_duration=timedelta(seconds=300))
    assert resurrected_run is not None
    assert resurrected_run.status == 'SUCCEEDED'

    parent_log = await parent_run_client.log().get() or ''
    line_counts = {number: parent_log.count(f'child-line-{number:02d}') for number in range(1, line_count + 1)}
    assert line_counts == dict.fromkeys(range(1, line_count + 1), 1), parent_log
