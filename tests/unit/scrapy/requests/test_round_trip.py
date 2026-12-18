from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from scrapy import Request, Spider
from scrapy.downloadermiddlewares.retry import get_retry_request
from scrapy.http import HtmlResponse
from scrapy.utils.test import get_crawler

from apify import Request as ApifyRequest
from apify.scrapy.requests import to_apify_request, to_scrapy_request

if TYPE_CHECKING:
    from collections.abc import Callable


class DummySpider(Spider):
    name = 'dummy_spider'


@pytest.fixture
def spider() -> DummySpider:
    """A spider bound to a crawler, as Scrapy's retry helper reads the crawler's stats."""
    return DummySpider.from_crawler(get_crawler(DummySpider))


def _retry(request: Request, spider: Spider, _hop: int) -> Request:
    """Derive the request the way `RetryMiddleware` does."""
    retry_request = get_retry_request(request, spider=spider, reason='timeout', max_retry_times=100)
    assert retry_request is not None
    return retry_request


def _redirect(request: Request, _spider: Spider, hop: int) -> Request:
    """Derive the request the way `RedirectMiddleware` does, keeping the URL length the same on each hop."""
    return request.replace(url=f'https://example.com/{hop:02}')


def _follow_up(request: Request, _spider: Spider, hop: int) -> Request:
    """Derive a new request the way a spider callback does when it forwards `response.meta`."""
    response = HtmlResponse(url=request.url, body=b'<html></html>', request=request)
    return Request(f'https://example.com/{hop:02}', meta=response.meta)


_DERIVATIONS: list[Callable[[Request, Spider, int], Request]] = [_retry, _redirect, _follow_up]


def test_stored_request_size_stays_bounded_across_mixed_hops(spider: DummySpider) -> None:
    """A request passed through the RQ on many retry, redirect and follow-up hops keeps a bounded stored size."""
    scrapy_request = Request('https://example.com/00', meta={'userData': {'custom_key': 'custom_value'}})
    stored_sizes = []

    for hop in range(1, 13):
        apify_request = to_apify_request(scrapy_request, spider)
        assert apify_request is not None

        # The RQ stores the request as JSON and hands back a request parsed from it.
        stored_request = apify_request.model_dump_json()
        stored_sizes.append(len(stored_request))
        scrapy_request = to_scrapy_request(ApifyRequest.model_validate_json(stored_request), spider)
        assert scrapy_request.meta['userData']['custom_key'] == 'custom_value'

        derive = _DERIVATIONS[hop % len(_DERIVATIONS)]
        scrapy_request = derive(scrapy_request, spider, hop)

    # After the first cycle of the three hop kinds, every cycle stores the same amount per hop.
    cycles = {tuple(stored_sizes[start : start + 3]) for start in range(3, len(stored_sizes), 3)}
    assert len(cycles) == 1, stored_sizes
    assert max(stored_sizes) < 2 * stored_sizes[0], stored_sizes
