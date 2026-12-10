from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from urllib.parse import ParseResult, urlparse

import pytest
from scrapy import Request, Spider
from scrapy.core.downloader.handlers.http11 import TunnelError
from scrapy.crawler import Crawler
from scrapy.exceptions import NotConfigured

from apify import Actor, ProxyConfiguration
from apify.scrapy.middlewares import ApifyHttpProxyMiddleware


class DummySpider(Spider):
    name = 'dummy_spider'


@pytest.fixture
def middleware() -> ApifyHttpProxyMiddleware:
    """Fixture to create an Apify HTTP proxy middleware."""
    proxy_settings = {'useApifyProxy': True}
    return ApifyHttpProxyMiddleware(proxy_settings)


@pytest.fixture
def crawler(monkeypatch: pytest.MonkeyPatch) -> Crawler:
    """Fixture to create a Scrapy crawler."""
    crawler = Crawler(DummySpider)
    monkeypatch.setattr(crawler, 'settings', {})
    return crawler


@pytest.fixture
def dummy_request() -> Request:
    """Fixture to create a "dummy" Scrapy spider."""
    return Request('https://example.com')


@pytest.fixture
def proxy_configuration() -> ProxyConfiguration:
    """Fixture to create an Apify ProxyConfiguration object."""
    return ProxyConfiguration()


@pytest.mark.parametrize(
    ('settings', 'expected_exception'),
    [
        pytest.param({'APIFY_PROXY_SETTINGS': {'useApifyProxy': True}}, None, id='valid-proxy-settings-enabled'),
        pytest.param(
            {'APIFY_PROXY_SETTINGS': {'useApifyProxy': True, 'apifyProxyGroups': []}},
            None,
            id='valid-proxy-settings-with-groups',
        ),
        pytest.param({}, NotConfigured, id='no-settings'),
        pytest.param({'a': 1}, NotConfigured, id='irrelevant-setting'),
        pytest.param({'APIFY_PROXY_SETTINGS': {}}, NotConfigured, id='empty-proxy-settings'),
        pytest.param({'APIFY_PROXY_SETTINGS': {'useApifyProxy': None}}, NotConfigured, id='use-apify-proxy-none'),
        pytest.param({'APIFY_PROXY_SETTINGS': {'useApifyProxy': False}}, NotConfigured, id='use-apify-proxy-false'),
    ],
)
def test_initialization_from_crawler(
    crawler: Crawler,
    monkeypatch: pytest.MonkeyPatch,
    settings: dict,
    expected_exception: type[Exception] | None,
) -> None:
    monkeypatch.setattr(crawler, 'settings', settings)

    if expected_exception is None:
        middleware = ApifyHttpProxyMiddleware.from_crawler(crawler)
        assert middleware._proxy_settings == settings['APIFY_PROXY_SETTINGS']

    else:
        with pytest.raises(expected_exception):
            ApifyHttpProxyMiddleware.from_crawler(crawler)


@pytest.mark.parametrize(
    'expected_proxy_url',
    [
        pytest.param('http://username:password@proxy.example.com:8080', id='example-proxy'),
        pytest.param('http://hsdfgds:52354325@proxy.apify.com:5748', id='apify-proxy'),
    ],
)
async def test_retrieves_new_proxy_url(
    monkeypatch: pytest.MonkeyPatch,
    middleware: ApifyHttpProxyMiddleware,
    proxy_configuration: ProxyConfiguration,
    expected_proxy_url: str,
) -> None:
    async def mock_new_url() -> str:
        return expected_proxy_url

    monkeypatch.setattr(proxy_configuration, 'new_url', mock_new_url)
    middleware._proxy_cfg_internal = proxy_configuration
    proxy_url = await middleware._get_new_proxy_url()
    assert proxy_url == urlparse(expected_proxy_url)


@pytest.mark.parametrize(
    ('proxy_url', 'expected_exception', 'expected_request_header'),
    [
        pytest.param(
            'http://username:password@proxy.example.com:8080',
            None,
            b'Basic dXNlcm5hbWU6cGFzc3dvcmQ=',
            id='valid-example-proxy',
        ),
        pytest.param(
            'http://user123:pass456@proxy.apify.com:5748', None, b'Basic dXNlcjEyMzpwYXNzNDU2', id='valid-apify-proxy'
        ),
        pytest.param('http://@proxy.example.com:2943', ValueError, b'', id='invalid-proxy-missing-credentials'),
    ],
)
async def test_process_request_with_proxy(
    *,
    monkeypatch: pytest.MonkeyPatch,
    middleware: ApifyHttpProxyMiddleware,
    dummy_request: Request,
    proxy_url: str,
    expected_exception: type[Exception] | None,
    expected_request_header: bytes,
) -> None:
    async def mock_get_new_proxy_url() -> ParseResult:
        return urlparse(proxy_url)

    monkeypatch.setattr(middleware, '_get_new_proxy_url', mock_get_new_proxy_url)

    if expected_exception is None:
        await middleware.process_request(dummy_request)
        assert dummy_request.meta['proxy'] == proxy_url
        assert dummy_request.headers[b'Proxy-Authorization'] == expected_request_header
    else:
        with pytest.raises(expected_exception):
            await middleware.process_request(dummy_request)


async def test_process_request_without_proxy_configuration(
    monkeypatch: pytest.MonkeyPatch,
    middleware: ApifyHttpProxyMiddleware,
    dummy_request: Request,
) -> None:
    """Without a proxy configuration, requests go without a proxy and the creation is not retried."""
    create_proxy_configuration = AsyncMock(return_value=None)
    monkeypatch.setattr(Actor, 'create_proxy_configuration', create_proxy_configuration)

    await middleware.process_request(dummy_request)
    await middleware.process_request(Request('https://example.com/other'))

    assert 'proxy' not in dummy_request.meta
    assert b'Proxy-Authorization' not in dummy_request.headers
    create_proxy_configuration.assert_awaited_once()


async def test_concurrent_requests_create_proxy_configuration_once(
    monkeypatch: pytest.MonkeyPatch,
    middleware: ApifyHttpProxyMiddleware,
) -> None:
    """Concurrent first requests share one proxy configuration creation."""

    async def slow_create_proxy_configuration(**_: object) -> None:
        await asyncio.sleep(0.01)

    create_proxy_configuration = AsyncMock(side_effect=slow_create_proxy_configuration)
    monkeypatch.setattr(Actor, 'create_proxy_configuration', create_proxy_configuration)

    await asyncio.gather(*(middleware.process_request(Request(f'https://example.com/{i}')) for i in range(3)))

    create_proxy_configuration.assert_awaited_once()


@pytest.mark.parametrize(
    'exception',
    [pytest.param(TunnelError(), id='tunnel-error'), pytest.param(ValueError(), id='value-error')],
)
def test_handles_exceptions(
    middleware: ApifyHttpProxyMiddleware,
    dummy_request: Request,
    exception: Exception,
) -> None:
    returned_value = middleware.process_exception(dummy_request, exception)
    assert returned_value is None
