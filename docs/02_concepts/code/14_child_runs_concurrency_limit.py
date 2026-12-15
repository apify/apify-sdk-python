import asyncio

from apify import Actor

START_URLS = [
    'https://docs.apify.com/platform',
    'https://docs.apify.com/academy',
    'https://docs.apify.com/api',
    'https://docs.apify.com/sdk/python',
    'https://docs.apify.com/sdk/js',
]


async def main() -> None:
    # At most two child runs are active at once. The other calls wait for a slot.
    async with Actor(max_concurrent_child_runs=2):
        calls = [
            Actor.call(
                actor_id='apify/website-content-crawler',
                run_input={'startUrls': [{'url': url}], 'maxCrawlPages': 10},
                run_name=f'crawl-{index}',
            )
            for index, url in enumerate(START_URLS)
        ]

        # Log each child run as soon as it finishes.
        for next_finished in asyncio.as_completed(calls):
            run = await next_finished
            Actor.log.info(f'Child run {run.id} finished with status {run.status}')


if __name__ == '__main__':
    asyncio.run(main())
