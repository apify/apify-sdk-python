import asyncio

from apify import Actor


async def main() -> None:
    async with Actor:
        # The child run is aborted when this Actor run is gracefully aborted,
        # or when it exits before the child run finishes.
        await Actor.start(
            actor_id='apify/website-content-crawler',
            run_input={
                'startUrls': [{'url': 'https://docs.apify.com/'}],
                'maxCrawlPages': 10,
            },
            abort_with_parent=True,
        )

        # The abort happens on every exit, so wait for the marked child runs first.
        child_runs = await Actor.child_runs()
        marked = [child_run for child_run in child_runs if child_run.abort_with_parent]
        await asyncio.gather(*(child_run.wait_for_finish() for child_run in marked))


if __name__ == '__main__':
    asyncio.run(main())
