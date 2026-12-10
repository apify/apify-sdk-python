import asyncio

from apify import Actor


async def main() -> None:
    async with Actor:
        # The run name identifies this call within the Actor run. After a migration,
        # reboot, or resurrection, the same call returns the recorded run, so the
        # crawl doesn't start twice.
        run = await Actor.call(
            actor_id='apify/website-content-crawler',
            run_input={
                'startUrls': [{'url': 'https://docs.apify.com/'}],
                'maxCrawlPages': 10,
            },
            run_name='crawl-docs',
        )

        Actor.log.info(f'Child run {run.id} finished with status {run.status}')


if __name__ == '__main__':
    asyncio.run(main())
