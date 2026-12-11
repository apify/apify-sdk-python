import asyncio

from apify import Actor, Configuration


async def main() -> None:
    configuration = Configuration(auto_memoize_child_runs=True)

    async with Actor(configuration=configuration):
        run_input = {
            'startUrls': [{'url': 'https://docs.apify.com/'}],
            'maxCrawlPages': 10,
        }

        # Both calls have the same Actor, input, and run options, so they get the
        # same implicit run name and resolve to the same child run.
        first = await Actor.start('apify/website-content-crawler', run_input)
        second = await Actor.start('apify/website-content-crawler', run_input)
        Actor.log.info(f'Same run: {first.id == second.id}')

        # An explicit run name starts a separate run.
        third = await Actor.start(
            'apify/website-content-crawler',
            run_input,
            run_name='second-crawl',
        )
        Actor.log.info(f'Same run: {first.id == third.id}')


if __name__ == '__main__':
    asyncio.run(main())
