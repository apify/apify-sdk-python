from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import os
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from apify_client.errors import ApifyApiError

from .._utils import generate_unique_resource_name, poll_until_condition
from .conftest import _API_URL_ENV_VAR
from apify import Actor
from apify._child_runs import CHILD_RUNS_KEY, TERMINAL_RUN_STATUSES
from apify._consts import ApifyEnvVars

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from apify_client import ApifyClientAsync

    from .conftest import MakeActorFunction, RunActorFunction


async def wait_for_first_child_run_id(apify_client_async: ApifyClientAsync, run_id: str) -> str:
    """Wait until the run with the given ID records a child run, and return the ID of that child run.

    The wait stops early when the run finishes, since a finished run records no more child runs.
    """
    run_client = apify_client_async.run(run_id)

    async def get_status_and_registry() -> tuple[str | None, dict | None]:
        # The status is read first, so a run that finished after recording a child run has the record in the result.
        run = await run_client.get()
        registry_record = await run_client.key_value_store().get_record(CHILD_RUNS_KEY)
        return (run.status if run else None), registry_record

    status, registry_record = await poll_until_condition(
        get_status_and_registry,
        lambda state: bool(state[1] and state[1]['value']['runs']) or state[0] in TERMINAL_RUN_STATUSES,
        timeout=300,
        poll_interval=2,
        backoff_factor=1.2,
    )
    records = registry_record['value']['runs'] if registry_record else {}
    assert records, f'The run {run_id} did not record a child run (status {status}).'
    first_record = next(iter(records.values()))
    return first_record['runId']


async def abort_run_and_child_runs(apify_client_async: ApifyClientAsync, run_id: str) -> None:
    """Abort the run with the given ID and the child runs it recorded, recursively, where they are still active.

    The tests call this in their cleanup, so that a failed test does not leave its runs sleeping until their timeout.
    """
    run_client = apify_client_async.run(run_id)
    run = await run_client.get()
    if run is None:
        return
    if run.status not in TERMINAL_RUN_STATUSES:
        # The run can finish between the fetch and the abort.
        with contextlib.suppress(ApifyApiError):
            await run_client.abort()
    registry_record = await run_client.key_value_store().get_record(CHILD_RUNS_KEY)
    records = registry_record['value']['runs'].values() if registry_record else []
    await asyncio.gather(*(abort_run_and_child_runs(apify_client_async, record['runId']) for record in records))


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

    try:
        child_run_id = await wait_for_first_child_run_id(apify_client_async, parent_run.id)
        parent_run_client = apify_client_async.run(parent_run.id)
        await parent_run_client.abort(gracefully=True)
        await parent_run_client.wait_for_finish(wait_duration=timedelta(seconds=120))

        child_run = await apify_client_async.run(child_run_id).wait_for_finish(wait_duration=timedelta(seconds=120))
        assert child_run is not None
        assert child_run.status == 'ABORTED'
    finally:
        await abort_run_and_child_runs(apify_client_async, parent_run.id)


async def test_unnamed_child_runs_are_listed_after_reboot(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """Unnamed child runs are recorded under their run IDs, listed after a reboot, and not reused by a later call."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(5)
                return

            actor_id = Actor.configuration.actor_id or ''
            child_run_ids = await Actor.get_value('child_run_ids')

            if child_run_ids is None:
                first_run = await Actor.start(actor_id=actor_id, run_input={'is_child': True})
                second_run = await Actor.start(actor_id=actor_id, run_input={'is_child': True})
                assert first_run.id != second_run.id, f'first_run.id={first_run.id}, second_run.id={second_run.id}'
                await Actor.set_value('child_run_ids', [first_run.id, second_run.id])
                await Actor.reboot()
                return

            child_runs = await Actor.child_runs()
            run_ids = [client.resource_id for client in child_runs]
            assert run_ids == child_run_ids, f'run_ids={run_ids}, child_run_ids={child_run_ids}'
            run_names = [client.run_name for client in child_runs]
            assert run_names == [None, None], f'run_names={run_names}'

            third_run = await Actor.call(actor_id=actor_id, run_input={'is_child': True})
            assert third_run.id not in child_run_ids, f'third_run.id={third_run.id}, child_run_ids={child_run_ids}'
            assert third_run.status == 'SUCCEEDED', f'third_run.status={third_run.status}'
            await Actor.set_value('child_run_ids', [*child_run_ids, third_run.id])

    actor = await make_actor(label='child-run-unnamed', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'
    assert run_result.stats.reboot_count == 1

    parent_kvs = apify_client_async.key_value_store(run_result.default_key_value_store_id)
    child_run_ids_record = await parent_kvs.get_record('child_run_ids')
    registry_record = await parent_kvs.get_record(CHILD_RUNS_KEY)
    assert child_run_ids_record is not None
    assert registry_record is not None

    child_run_ids = child_run_ids_record['value']
    records = registry_record['value']['runs']
    assert list(records) == [f'run:{run_id}' for run_id in child_run_ids]
    for run_id in child_run_ids:
        record = records[f'run:{run_id}']
        assert record['runId'] == run_id
        assert record['abortWithParent'] is False
        assert 'checksum' not in record
    # `Actor.call` records the status it waited for.
    assert records[f'run:{child_run_ids[2]}']['status'] == 'SUCCEEDED'

    # The parent run and its three child runs.
    assert (await actor.runs().list()).total == 4


async def test_implicit_run_name_resolves_identical_call_after_reboot(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """With `auto_memoize_child_runs`, an identical call resolves to one run, also after a reboot of the parent."""

    async def main() -> None:
        from apify import Configuration

        async with Actor(configuration=Configuration(auto_memoize_child_runs=True)):
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(5)
                return

            actor_id = Actor.configuration.actor_id or ''
            first_run_id = await Actor.get_value('first_run_id')

            if first_run_id is None:
                first_run = await Actor.start(actor_id=actor_id, run_input={'is_child': True, 'query': 1})
                # The same input with another key order is the same JSON document.
                same_run = await Actor.start(actor_id=actor_id, run_input={'query': 1, 'is_child': True})
                assert same_run.id == first_run.id, f'same_run.id={same_run.id}, first_run.id={first_run.id}'

                other_input_run = await Actor.start(actor_id=actor_id, run_input={'is_child': True, 'query': 2})
                assert other_input_run.id != first_run.id, f'other_input_run.id={other_input_run.id}'

                named_run = await Actor.start(
                    actor_id=actor_id, run_input={'is_child': True, 'query': 1}, run_name='explicit'
                )
                assert named_run.id not in {first_run.id, other_input_run.id}, f'named_run.id={named_run.id}'

                await Actor.set_value('first_run_id', first_run.id)
                await Actor.reboot()
                return

            run = await Actor.call(actor_id=actor_id, run_input={'is_child': True, 'query': 1})
            assert run.id == first_run_id, f'run.id={run.id}, first_run_id={first_run_id}'
            assert run.status == 'SUCCEEDED', f'run.status={run.status}'

    actor = await make_actor(label='child-run-implicit', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'
    assert run_result.stats.reboot_count == 1

    registry_record = await apify_client_async.key_value_store(run_result.default_key_value_store_id).get_record(
        CHILD_RUNS_KEY
    )
    assert registry_record is not None
    records = registry_record['value']['runs']
    implicit_keys = [key for key in records if key.startswith('implicit:')]
    assert len(implicit_keys) == 2
    for key in implicit_keys:
        assert key == f'implicit:{records[key]["checksum"][:63]}'
    assert 'name:explicit' in records
    assert len(records) == 3

    # The parent run and its three child runs.
    assert (await actor.runs().list()).total == 4


async def test_marked_child_run_is_aborted_when_parent_exits(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A marked child run is aborted on every kind of parent exit, and an unmarked one keeps running."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(300)
                return

            actor_id = Actor.configuration.actor_id or ''
            await Actor.start(
                actor_id=actor_id, run_input={'is_child': True}, run_name='marked', abort_with_parent=True
            )
            await Actor.start(actor_id=actor_id, run_input={'is_child': True}, run_name='unmarked')

            exit_mode = actor_input.get('exit_mode')
            if exit_mode == 'fail':
                await Actor.fail()
            elif exit_mode == 'exception':
                raise RuntimeError('The parent run fails on purpose.')

    actor = await make_actor(label='child-run-exit-abort', main_func=main)

    # One build serves every exit mode, and the parent runs go in parallel.
    expected_parent_statuses = {'exit': 'SUCCEEDED', 'fail': 'FAILED', 'exception': 'FAILED'}
    # A parent run that fails to finish must not skip the cleanup of the other parent runs.
    run_results = await asyncio.gather(
        *(run_actor(actor, run_input={'exit_mode': exit_mode}) for exit_mode in expected_parent_statuses),
        return_exceptions=True,
    )
    finished_runs = [run_result for run_result in run_results if not isinstance(run_result, BaseException)]

    try:
        for exit_mode, run_result in zip(expected_parent_statuses, run_results, strict=True):
            if isinstance(run_result, BaseException):
                raise run_result
            expected_parent_status = expected_parent_statuses[exit_mode]
            assert run_result.status == expected_parent_status, f'{exit_mode}: run_result.status={run_result.status}'

            parent_kvs = apify_client_async.key_value_store(run_result.default_key_value_store_id)
            registry_record = await parent_kvs.get_record(CHILD_RUNS_KEY)
            assert registry_record is not None, f'{exit_mode}: registry_record is None'
            marked_record = registry_record['value']['runs']['name:marked']
            unmarked_record = registry_record['value']['runs']['name:unmarked']

            # The parent records the status returned by the abort request.
            assert marked_record['status'] in {'ABORTING', 'ABORTED'}, f'{exit_mode}: {marked_record["status"]}'

            marked_run = await apify_client_async.run(marked_record['runId']).wait_for_finish(
                wait_duration=timedelta(seconds=120)
            )
            assert marked_run is not None, f'{exit_mode}: marked_run is None'
            assert marked_run.status == 'ABORTED', f'{exit_mode}: marked_run.status={marked_run.status}'

            unmarked_run = await apify_client_async.run(unmarked_record['runId']).get()
            assert unmarked_run is not None, f'{exit_mode}: unmarked_run is None'
            assert unmarked_run.status in {'READY', 'RUNNING'}, (
                f'{exit_mode}: unmarked_run.status={unmarked_run.status}'
            )
    finally:
        await asyncio.gather(*(abort_run_and_child_runs(apify_client_async, run.id) for run in finished_runs))


async def test_child_run_recorded_before_reboot_is_aborted_with_parent(
    make_actor: MakeActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A marked child run keeps running through a reboot of the parent and is aborted with the parent after it."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(300)
                return

            actor_id = Actor.configuration.actor_id or ''
            child_run_id = await Actor.get_value('child_run_id')

            if child_run_id is None:
                run = await Actor.start(
                    actor_id=actor_id, run_input={'is_child': True}, run_name='child', abort_with_parent=True
                )
                await Actor.set_value('child_run_id', run.id)
                await Actor.reboot()
                return

            child_runs = await Actor.child_runs()
            run_ids = [client.resource_id for client in child_runs]
            assert run_ids == [child_run_id], f'run_ids={run_ids}, child_run_id={child_run_id}'
            assert child_runs[0].abort_with_parent is True, f'abort_with_parent={child_runs[0].abort_with_parent}'

            # The exit of the process that requested the reboot does not abort the child run.
            child_run = await child_runs[0].get()
            assert child_run is not None, 'child_run is None'
            assert child_run.status in {'READY', 'RUNNING'}, f'child_run.status={child_run.status}'

            Actor.log.info('Waiting for the abort')
            await asyncio.sleep(300)

    actor = await make_actor(label='child-run-reboot-abort', main_func=main)
    parent_run = await actor.start()
    parent_run_client = apify_client_async.run(parent_run.id)

    async def get_status_and_log() -> tuple[str | None, str | None]:
        # The status is read first, so a run that finished after logging the message has it in the result.
        run = await parent_run_client.get()
        log = await parent_run_client.log().get()
        return (run.status if run else None), log

    try:
        # The wait stops early when the parent run finishes, e.g. after a failed assertion.
        status, log = await poll_until_condition(
            get_status_and_log,
            lambda state: bool(state[1] and 'Waiting for the abort' in state[1]) or state[0] in TERMINAL_RUN_STATUSES,
            timeout=300,
            poll_interval=2,
            backoff_factor=1.2,
        )
        assert log is not None, f'The parent run has no log (status {status}).'
        assert 'Waiting for the abort' in log, f'The parent run did not start waiting (status {status}):\n{log}'

        await parent_run_client.abort(gracefully=True)
        parent_run_result = await parent_run_client.wait_for_finish(wait_duration=timedelta(seconds=120))
        assert parent_run_result is not None
        assert parent_run_result.status == 'ABORTED'
        assert parent_run_result.stats.reboot_count == 1

        child_run_id_record = await parent_run_client.key_value_store().get_record('child_run_id')
        assert child_run_id_record is not None
        child_run = await apify_client_async.run(child_run_id_record['value']).wait_for_finish(
            wait_duration=timedelta(seconds=120)
        )
        assert child_run is not None
        assert child_run.status == 'ABORTED'
    finally:
        await abort_run_and_child_runs(apify_client_async, parent_run.id)


async def test_abort_with_parent_propagates_to_grandchild_run(
    make_actor: MakeActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A graceful abort of the parent aborts its marked child, which then aborts its own marked child."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            depth = actor_input.get('depth', 0)
            if depth < 2:
                actor_id = Actor.configuration.actor_id or ''
                await Actor.start(actor_id=actor_id, run_input={'depth': depth + 1}, abort_with_parent=True)
            await asyncio.sleep(300)

    actor = await make_actor(label='child-run-abort-tree', main_func=main)
    parent_run = await actor.start()
    parent_run_client = apify_client_async.run(parent_run.id)

    try:
        child_run_id = await wait_for_first_child_run_id(apify_client_async, parent_run.id)
        grandchild_run_id = await wait_for_first_child_run_id(apify_client_async, child_run_id)

        await parent_run_client.abort(gracefully=True)
        parent_run_result = await parent_run_client.wait_for_finish(wait_duration=timedelta(seconds=120))
        assert parent_run_result is not None
        assert parent_run_result.status == 'ABORTED'

        for run_id in (child_run_id, grandchild_run_id):
            run = await apify_client_async.run(run_id).wait_for_finish(wait_duration=timedelta(seconds=120))
            assert run is not None
            assert run.status == 'ABORTED', f'Run {run_id} is {run.status}.'
    finally:
        await abort_run_and_child_runs(apify_client_async, parent_run.id)


async def test_concurrency_limit_holds_back_child_runs_across_reboot(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """With `max_concurrent_child_runs=1`, a start waits for a child run from before the reboot and for the others."""

    async def main() -> None:
        async with Actor(max_concurrent_child_runs=1):
            actor_input = (await Actor.get_input()) or {}
            sleep_secs = actor_input.get('sleep_secs')
            if sleep_secs is not None:
                await asyncio.sleep(sleep_secs)
                return

            actor_id = Actor.configuration.actor_id or ''

            if await Actor.get_value('is_rebooted') is None:
                await Actor.start(actor_id=actor_id, run_input={'sleep_secs': 60})
                await Actor.set_value('is_rebooted', value=True)
                await Actor.reboot()
                return

            # The limit holds back the new starts only while the run from before the reboot is still active.
            (first_child_run,) = await Actor.child_runs()
            first_run = await first_child_run.get()
            assert first_run is not None, 'first_run is None'
            assert first_run.status in {'READY', 'RUNNING'}, f'first_run.status={first_run.status}'

            await asyncio.gather(
                Actor.start(actor_id=actor_id, run_input={'sleep_secs': 5}),
                Actor.start(actor_id=actor_id, run_input={'sleep_secs': 5}),
            )

    actor = await make_actor(label='child-run-limit', main_func=main)
    run_result = await run_actor(actor)

    assert run_result.status == 'SUCCEEDED'
    assert run_result.stats.reboot_count == 1

    registry_record = await apify_client_async.key_value_store(run_result.default_key_value_store_id).get_record(
        CHILD_RUNS_KEY
    )
    assert registry_record is not None
    records = registry_record['value']['runs']
    assert len(records) == 3

    child_runs = []
    for record in records.values():
        child_run = await apify_client_async.run(record['runId']).wait_for_finish(wait_duration=timedelta(seconds=120))
        assert child_run is not None
        assert child_run.status == 'SUCCEEDED'
        child_runs.append(child_run)

    child_runs.sort(key=lambda run: run.started_at)
    for earlier_run, later_run in itertools.pairwise(child_runs):
        assert earlier_run.finished_at is not None
        assert later_run.started_at >= earlier_run.finished_at, (
            f'Run {later_run.id} started at {later_run.started_at}, before run {earlier_run.id} finished at '
            f'{earlier_run.finished_at}.'
        )


async def test_named_child_run_aborted_on_exit_is_returned_after_resurrection(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A resurrected parent gets its child runs back, and a named start returns the child aborted on exit `ABORTED`."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(300)
                return

            actor_id = Actor.configuration.actor_id or ''
            child_run_id = await Actor.get_value('child_run_id')

            if child_run_id is None:
                run = await Actor.start(
                    actor_id=actor_id, run_input={'is_child': True}, run_name='child', abort_with_parent=True
                )
                await Actor.set_value('child_run_id', run.id)
                return

            child_runs = await Actor.child_runs()
            run_ids = [client.resource_id for client in child_runs]
            assert run_ids == [child_run_id], f'run_ids={run_ids}, child_run_id={child_run_id}'

            run = await Actor.start(actor_id=actor_id, run_input={'is_child': True}, run_name='child')
            assert run.id == child_run_id, f'run.id={run.id}, child_run_id={child_run_id}'
            assert run.status == 'ABORTED', f'run.status={run.status}'
            await Actor.set_value('is_resurrected', value=True)

    actor = await make_actor(label='child-run-resurrect', main_func=main)
    run_result = await run_actor(actor)

    try:
        assert run_result.status == 'SUCCEEDED'

        parent_run_client = apify_client_async.run(run_result.id)
        parent_kvs = parent_run_client.key_value_store()
        child_run_id_record = await parent_kvs.get_record('child_run_id')
        assert child_run_id_record is not None
        child_run_client = apify_client_async.run(child_run_id_record['value'])

        child_run = await child_run_client.wait_for_finish(wait_duration=timedelta(seconds=120))
        assert child_run is not None
        assert child_run.status == 'ABORTED'

        await parent_run_client.resurrect()
        resurrected_run = await parent_run_client.wait_for_finish(wait_duration=timedelta(seconds=600))
        assert resurrected_run is not None
        assert resurrected_run.status == 'SUCCEEDED'

        is_resurrected_record = await parent_kvs.get_record('is_resurrected')
        assert is_resurrected_record is not None
        assert is_resurrected_record['value'] is True

        # The SDK does not resurrect the aborted child run.
        child_run = await child_run_client.get()
        assert child_run is not None
        assert child_run.status == 'ABORTED'
        # The parent run and the one child run it started.
        assert (await actor.runs().list()).total == 2
    finally:
        await abort_run_and_child_runs(apify_client_async, run_result.id)


async def test_named_call_replaces_deleted_child_run(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A named call whose recorded child run was deleted starts a new run and records it under the same name."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                return

            actor_id = Actor.configuration.actor_id or ''
            first_run = await Actor.call(actor_id=actor_id, run_input={'is_child': True}, run_name='child')
            assert first_run.status == 'SUCCEEDED', f'first_run.status={first_run.status}'

            first_run_client = Actor.apify_client.run(first_run.id)
            await first_run_client.delete()
            for _ in range(30):
                if await first_run_client.get() is None:
                    break
                await asyncio.sleep(2)
            else:
                raise AssertionError(f'The deleted run {first_run.id} is still returned by the API.')

            second_run = await Actor.call(actor_id=actor_id, run_input={'is_child': True}, run_name='child')
            assert second_run.id != first_run.id, f'second_run.id={second_run.id}, first_run.id={first_run.id}'
            assert second_run.status == 'SUCCEEDED', f'second_run.status={second_run.status}'

            run_ids = [client.resource_id for client in await Actor.child_runs()]
            assert run_ids == [second_run.id], f'run_ids={run_ids}, second_run.id={second_run.id}'

    actor = await make_actor(label='child-run-missing', main_func=main)
    run_result = await run_actor(actor, force_permission_level='FULL_PERMISSIONS')

    assert run_result.status == 'SUCCEEDED'

    log = await apify_client_async.run(run_result.id).log().get()
    assert log is not None
    assert 'Child run "name:child" no longer exists, starting a new run in its place' in log


async def test_named_task_run_is_reattached_after_reboot(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A named child run of a task started before a reboot is reattached by a named `Actor.call_task` after it."""

    async def main() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(10)
                return

            task_id = actor_input['task_id']
            child_run_id = await Actor.get_value('child_run_id')

            if child_run_id is None:
                run = await Actor.start_task(task_id, run_name='child')
                assert run.actor_task_id == task_id, f'run.actor_task_id={run.actor_task_id}, task_id={task_id}'
                await Actor.set_value('child_run_id', run.id)
                await Actor.reboot()
                return

            run_ids = [client.resource_id for client in await Actor.child_runs()]
            assert run_ids == [child_run_id], f'run_ids={run_ids}, child_run_id={child_run_id}'

            run = await Actor.call_task(task_id, run_name='child')
            assert run.id == child_run_id, f'run.id={run.id}, child_run_id={child_run_id}'
            assert run.status == 'SUCCEEDED', f'run.status={run.status}'

    actor = await make_actor(label='child-run-task', main_func=main)
    actor_info = await actor.get()
    assert actor_info is not None

    task = await apify_client_async.tasks().create(
        actor_id=actor_info.id,
        name=generate_unique_resource_name('child-run-task'),
        task_input={'is_child': True},
    )

    try:
        run_result = await run_actor(
            actor,
            run_input={'task_id': task.id},
            force_permission_level='FULL_PERMISSIONS',
        )

        assert run_result.status == 'SUCCEEDED'
        assert run_result.stats.reboot_count == 1

        registry_record = await apify_client_async.key_value_store(run_result.default_key_value_store_id).get_record(
            CHILD_RUNS_KEY
        )
        assert registry_record is not None
        assert list(registry_record['value']['runs']) == ['name:child']

        # The parent run and the one child run of the task it reattached to.
        assert (await actor.runs().list()).total == 2
    finally:
        await apify_client_async.task(task.id).delete()


@pytest.mark.not_in_runtime('Metamorph is not emulated.')
async def test_metamorph_target_inherits_child_runs(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """The target Actor of a metamorph lists the child runs of the source Actor and reattaches to a named one."""

    async def main_source() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                await asyncio.sleep(10)
                return

            actor_id = Actor.configuration.actor_id or ''
            run = await Actor.start(actor_id=actor_id, run_input={'is_child': True}, run_name='child')
            await Actor.set_value('child_run_id', run.id)
            await Actor.metamorph(actor_input['target_actor_id'], run_input={'source_actor_id': actor_id})

    async def main_target() -> None:
        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            source_actor_id = actor_input['source_actor_id']
            child_run_id = await Actor.get_value('child_run_id')
            assert child_run_id is not None, 'child_run_id is None'

            child_runs = await Actor.child_runs()
            run_ids = [client.resource_id for client in child_runs]
            assert run_ids == [child_run_id], f'run_ids={run_ids}, child_run_id={child_run_id}'
            assert child_runs[0].run_name == 'child', f'run_name={child_runs[0].run_name}'

            run = await Actor.call(actor_id=source_actor_id, run_input={'is_child': True}, run_name='child')
            assert run.id == child_run_id, f'run.id={run.id}, child_run_id={child_run_id}'
            assert run.status == 'SUCCEEDED', f'run.status={run.status}'
            await Actor.set_value('OUTPUT', run.id)

    target_actor = await make_actor(label='child-run-meta-target', main_func=main_target)
    source_actor = await make_actor(label='child-run-meta-source', main_func=main_source)

    target_actor_info = await target_actor.get()
    assert target_actor_info is not None

    run_result = await run_actor(source_actor, run_input={'target_actor_id': target_actor_info.id})
    assert run_result.status == 'SUCCEEDED'

    parent_kvs = apify_client_async.key_value_store(run_result.default_key_value_store_id)
    output_record = await parent_kvs.get_record('OUTPUT')
    child_run_id_record = await parent_kvs.get_record('child_run_id')
    assert output_record is not None
    assert child_run_id_record is not None
    assert output_record['value'] == child_run_id_record['value']

    # The metamorphed parent run and the one child run of the source Actor. The target Actor has no runs of its own.
    assert (await source_actor.runs().list()).total == 2
    assert (await target_actor.runs().list()).total == 0


async def test_child_run_client_iterates_dataset_items_while_child_runs(
    make_actor: MakeActorFunction,
    run_actor: RunActorFunction,
    apify_client_async: ApifyClientAsync,
) -> None:
    """A client from `Actor.child_runs()` yields the dataset items of the child run while the child is still running."""

    async def main() -> None:
        from datetime import timedelta

        async with Actor:
            actor_input = (await Actor.get_input()) or {}
            if actor_input.get('is_child') is True:
                for index in range(10):
                    await Actor.push_data({'index': index})
                    await asyncio.sleep(2)
                # The dataset `item_count` lags behind the pushed items, so the child stays active until the parent
                # has read all of them and aborts it.
                await asyncio.sleep(300)
                return

            actor_id = Actor.configuration.actor_id or ''
            await Actor.start(actor_id=actor_id, run_input={'is_child': True})
            (child_run,) = await Actor.child_runs()

            items = []
            status_at_first_item = None
            async for item in child_run.iterate_dataset_items(poll_interval=timedelta(seconds=1)):
                if status_at_first_item is None:
                    run = await child_run.get()
                    status_at_first_item = run.status if run else None
                items.append(item)
                if len(items) == 10:
                    break
            await child_run.abort()

            assert items == [{'index': index} for index in range(10)], f'items={items}'
            assert status_at_first_item in {'READY', 'RUNNING'}, f'status_at_first_item={status_at_first_item}'

    actor = await make_actor(label='child-run-dataset', main_func=main)
    run_result = await run_actor(actor)

    try:
        assert run_result.status == 'SUCCEEDED'
    finally:
        await abort_run_and_child_runs(apify_client_async, run_result.id)


async def test_child_run_log_redirect_continues_in_the_next_parent_process(
    make_actor: MakeActorFunction,
    apify_client_async: ApifyClientAsync,
    apify_token: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A parent that reattaches to its child run redirects each of its log lines once, also the one it missed.

    The parent runs in the test process, and leaving and entering the `Actor` again stands for its next process. The
    child logs one line in each phase, and waits for a record in its default KVS before it enters the next phase.
    """

    async def main() -> None:
        async with Actor:
            Actor.log.info('Logged in the first parent run')
            while await Actor.get_value('PARENT_STOPPED') is None:  # noqa: ASYNC110
                await asyncio.sleep(0.2)
            Actor.log.info('Logged between the parent runs')
            await Actor.set_value('LOGGED_BETWEEN_PARENT_RUNS', value=True)
            while await Actor.get_value('PARENT_REATTACHED') is None:  # noqa: ASYNC110
                await asyncio.sleep(0.2)
            Actor.log.info('Logged in the second parent run')

    child_actor = await make_actor(label='child-run-log-reattach', main_func=main)
    child_actor_id = child_actor.resource_id
    assert child_actor_id is not None
    monkeypatch.setenv(ApifyEnvVars.TOKEN, apify_token)
    # The parent talks to the API the tests run against.
    api_url = os.getenv(_API_URL_ENV_VAR)
    if api_url is not None:
        monkeypatch.setenv(ApifyEnvVars.API_BASE_URL, api_url)
    redirect_logger = logging.getLogger('child-run-log')
    caplog.set_level(logging.DEBUG, logger=redirect_logger.name)
    phase_lines = [
        'Logged in the first parent run',
        'Logged between the parent runs',
        'Logged in the second parent run',
    ]

    def get_redirected_phase_lines() -> list[str]:
        messages = [record.getMessage() for record in caplog.records if record.name == redirect_logger.name]
        return [phase_line for message in messages for phase_line in phase_lines if message.endswith(phase_line)]

    async def redirect_until(phase_line: str, *, before_waiting: Callable[[], Awaitable[object]] | None = None) -> str:
        """Redirect the log of the child run in a new process of the parent until `phase_line` is redirected."""
        # Leaving the `Actor` exits the process by default, which would end the test.
        async with Actor(exit_process=False):
            call = asyncio.create_task(Actor.call(child_actor_id, run_name='child', logger=redirect_logger))
            try:
                if before_waiting is not None:
                    await before_waiting()
                await poll_until_condition(
                    get_redirected_phase_lines, lambda lines: phase_line in lines, timeout=120, poll_interval=0.2
                )
            finally:
                call.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await call
            [child_run_client] = await Actor.child_runs()
        child_run_id = child_run_client.resource_id
        assert child_run_id is not None
        return child_run_id

    child_run_id = await redirect_until(phase_lines[0])
    child_run_client = apify_client_async.run(child_run_id)
    child_kvs = child_run_client.key_value_store()
    try:
        assert get_redirected_phase_lines() == phase_lines[:1]

        # No process of the parent redirects the log while the child logs its second line.
        await child_kvs.set_record('PARENT_STOPPED', value=True)
        await poll_until_condition(
            lambda: child_kvs.get_record('LOGGED_BETWEEN_PARENT_RUNS'), timeout=120, poll_interval=0.2
        )
        assert get_redirected_phase_lines() == phase_lines[:1]

        async def release_last_line() -> None:
            # The reattached parent gets the line it missed before the child logs the last one.
            await poll_until_condition(
                get_redirected_phase_lines, lambda lines: phase_lines[1] in lines, timeout=120, poll_interval=0.2
            )
            await child_kvs.set_record('PARENT_REATTACHED', value=True)

        await redirect_until(phase_lines[2], before_waiting=release_last_line)
        assert get_redirected_phase_lines() == phase_lines
    finally:
        # A child run of a failed test would wait for its records until it times out.
        await child_run_client.abort()
