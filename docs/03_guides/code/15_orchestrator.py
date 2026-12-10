import asyncio
from collections.abc import MutableMapping
from typing import Any

from apify import Actor

# How many crawls run at once. The other crawls wait for a free slot.
MAX_CONCURRENT_CRAWLS = 3


async def crawl(index: int, url: str, state: MutableMapping[str, Any]) -> None:
    # The run name depends only on the input, so it's the same in every process.
    run_name = f'crawl-{index}'

    # After a migration or reboot of this Actor, the same call returns the
    # recorded run, so the crawl doesn't start again.
    run = await Actor.call(
        actor_id='apify/website-content-crawler',
        run_input={'startUrls': [{'url': url}], 'maxCrawlPages': 20},
        run_name=run_name,
        abort_with_parent=True,
        logger=None,
    )

    if run.status != 'SUCCEEDED':
        Actor.log.warning(f'Crawl of {url} ended with status {run.status}')
        return

    # Skip the results that an earlier process already copied.
    if state.get(run_name):
        return

    run_client = Actor.apify_client.run(run.id)
    items = [
        {'startUrl': url, 'url': item.get('url'), 'text': item.get('text')}
        async for item in run_client.iterate_dataset_items()
    ]
    await Actor.push_data(items)
    state[run_name] = True
    Actor.log.info(f'Copied {len(items)} pages crawled from {url}')


async def main() -> None:
    async with Actor(max_concurrent_child_runs=MAX_CONCURRENT_CRAWLS):
        actor_input = await Actor.get_input() or {}
        start_urls = [item['url'] for item in actor_input.get('startUrls', [])]

        # Records which crawls are copied to the dataset, across processes.
        state = await Actor.use_state(default_value={})

        crawls = [crawl(index, url, state) for index, url in enumerate(start_urls)]
        await asyncio.gather(*crawls)


if __name__ == '__main__':
    asyncio.run(main())
