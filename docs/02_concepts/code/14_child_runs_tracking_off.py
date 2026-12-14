from __future__ import annotations

import asyncio

from apify import Actor


async def main() -> None:
    # The child runs aren't recorded, so starting them causes no key-value store
    # writes. The child run features on this page raise an error.
    async with Actor(track_child_runs=False):
        actor_input = await Actor.get_input() or {}
        urls = actor_input.get('urls', [])

        for url in urls:
            run = await Actor.start(
                actor_id='apify/website-content-crawler',
                run_input={'startUrls': [{'url': url}], 'maxCrawlPages': 10},
            )
            Actor.log.info(f'Started run {run.id} for {url}')


if __name__ == '__main__':
    asyncio.run(main())
