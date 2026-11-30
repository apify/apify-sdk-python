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
    apify_client_async: ApifyClientAsync,
) -> None:
    """A named call cut off by a reboot of the parent reattaches to the child run and continues its log redirect."""
    child_line_count = 75

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                for index in range(actor_input['line_count']):
                    Actor.log.info('child-line-%02d', index)
                    await asyncio.sleep(1)
                return

            async def reboot_during_call() -> None:
                await asyncio.sleep(30)
                Actor.log.info('parent-rebooting')
                await Actor.reboot()

            # The reboot stands in for a migration of the parent while it waits for the child. Only the first attempt
            # of the parent has no child run recorded.
            reboot_task = None if Actor.child_runs else asyncio.create_task(reboot_during_call())

            actor_id = Actor.configuration.actor_id or ''
            child_input = {'is_child': True, 'line_count': actor_input['line_count']}
            run = await Actor.call(actor_id=actor_id, run_input=child_input, run_name='child')

            assert reboot_task is None, 'The call finished before the parent rebooted.'
            assert run.status == 'SUCCEEDED', f'run.status={run.status}'
            assert Actor.child_runs['child'].resource_id == run.id, f'child_runs={Actor.child_runs}'

    actor = await make_actor(label='child-run-reattach', main_func=main)
    run_result = await run_actor(actor, run_input={'line_count': child_line_count})

    assert run_result.status == 'SUCCEEDED'
    # The parent run and the one child run it reattached to.
    assert (await actor.runs().list()).total == 2

    parent_log = await apify_client_async.run(run_result.id).log().get()
    assert parent_log is not None
    log_before_reboot, _, _ = parent_log.partition('parent-rebooting')
    child_lines = [f'child-line-{index:02d}' for index in range(child_line_count)]

    missing_lines = [line for line in child_lines if line not in parent_log]
    assert missing_lines == []

    # A line redirected while the parent was shutting down can be redirected again, an earlier one cannot.
    lines_before_reboot = [line for line in child_lines if line in log_before_reboot]
    assert lines_before_reboot != []
    repeated_lines = [line for line in lines_before_reboot if parent_log.count(line) > 1]
    assert repeated_lines == []


async def test_named_aborted_child_run_is_resurrected_after_reboot(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
) -> None:
    """A named child run aborted before a reboot is resurrected by a named start after it."""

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
            try:
                assert run.id == child_run_id, f'run.id={run.id}, child_run_id={child_run_id}'
                assert run.status in {'READY', 'RUNNING'}, f'run.status={run.status}'
            finally:
                await Actor.apify_client.run(run.id).abort()

    actor = await make_actor(label='child-run-resurrect', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'
    # The parent run and the one child run it resurrected.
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

    child_run_id = record['value']['child']['runId']
    parent_run_client = apify_client_async.run(parent_run.id)
    await parent_run_client.abort(gracefully=True)
    await parent_run_client.wait_for_finish(wait_duration=timedelta(seconds=120))

    child_run = await apify_client_async.run(child_run_id).wait_for_finish(wait_duration=timedelta(seconds=120))
    assert child_run is not None
    assert child_run.status == 'ABORTED'
