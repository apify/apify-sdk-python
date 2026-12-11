import asyncio
from collections.abc import MutableMapping
from typing import Any

from apify import Actor

# At most this many crawls run at once. The other crawls wait for a free slot.
MAX_CONCURRENT_CRAWLS = 3

# How many times a crawl is started before the parent gives up on it.
MAX_ATTEMPTS = 3


async def crawl(index: int, url: str) -> str | None:
    """Crawl one website in a child run and return the ID of a successful run."""
    for attempt in range(MAX_ATTEMPTS):
        run = await Actor.call(
            actor_id='apify/website-content-crawler',
            run_input={'startUrls': [{'url': url}], 'maxCrawlPages': 20},
            # Built from the input and the attempt only, so it's the same in
            # every process of this Actor run.
            run_name=f'crawl-{index}-{attempt}',
            abort_with_parent=True,
            logger=None,
        )
        if run.status == 'SUCCEEDED':
            return run.id
        Actor.log.warning(f'Crawl of {url} ended with status {run.status}')

    return None


async def copy_results(url: str, run_id: str, state: MutableMapping[str, Any]) -> None:
    """Copy the crawled pages of a child run to the dataset of this Actor run."""
    # Skip a run whose results an earlier process already copied.
    if state.get(run_id):
        return

    run_client = Actor.apify_client.run(run_id)
    items = [
        {'startUrl': url, 'url': item.get('url'), 'text': item.get('text')}
        async for item in run_client.iterate_dataset_items()
    ]
    await Actor.push_data(items)
    state[run_id] = True
    Actor.log.info(f'Copied {len(items)} pages crawled from {url}')


async def process(index: int, url: str, state: MutableMapping[str, Any]) -> None:
    run_id = await crawl(index, url)
    if run_id is not None:
        await copy_results(url, run_id, state)


async def main() -> None:
    async with Actor(max_concurrent_child_runs=MAX_CONCURRENT_CRAWLS):
        actor_input = await Actor.get_input() or {}
        start_urls = [item['url'] for item in actor_input.get('startUrls', [])]

        # Records the child runs whose results are already copied, across processes.
        state = await Actor.use_state(default_value={})

        tasks = [process(index, url, state) for index, url in enumerate(start_urls)]
        await asyncio.gather(*tasks)


if __name__ == '__main__':
    asyncio.run(main())
