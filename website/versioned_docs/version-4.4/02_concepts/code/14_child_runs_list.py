import asyncio

from apify import Actor


async def main() -> None:
    async with Actor:
        # One client for each child run of this Actor run, including the runs
        # started by earlier processes, in the order in which they started.
        child_runs = await Actor.child_runs()

        for child_run in child_runs:
            run = await child_run.get()
            if run is None:
                continue
            Actor.log.info(
                f'Child run {run.id}: name={child_run.run_name}, status={run.status}, '
                f'abort_with_parent={child_run.abort_with_parent}'
            )

        # Wait until all child runs finish.
        await asyncio.gather(*(child_run.wait_for_finish() for child_run in child_runs))


if __name__ == '__main__':
    asyncio.run(main())
