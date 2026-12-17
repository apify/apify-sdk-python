import asyncio

from apify import Actor


async def main() -> None:
    async with Actor:
        proxy_cfg = await Actor.create_proxy_configuration()

        if not proxy_cfg:
            Actor.log.warning('Apify Proxy is not available, exiting...')
            return

        proxy_url = await proxy_cfg.new_url()
        # The URL includes the proxy password. Pass it to your HTTP client, don't log it.


if __name__ == '__main__':
    asyncio.run(main())
