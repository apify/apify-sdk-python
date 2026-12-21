from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any, get_args

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from scrapy import Request, Spider
from scrapy.downloadermiddlewares.retry import get_retry_request
from scrapy.http import HtmlResponse
from scrapy.utils.test import get_crawler

from crawlee._types import HttpMethod

from ...._utils import JSON_VALUES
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


URL_PATH_PIECES = ['a', 'Z', '0', '-', '_', '.', '~', '/', '%20', '%2F', ' ', '\xe9', '\u4e2d', '&', '=', '?', '#']

URLS = st.builds(
    '{}://{}/{}'.format,
    st.sampled_from(['http', 'https']),
    st.sampled_from(['example.com', 'example.com:8080', 'sub.example.org']),
    st.lists(st.sampled_from(URL_PATH_PIECES), max_size=10).map(''.join),
)
"""HTTP(S) URLs with characters that need percent-encoding, a query or a fragment."""

RESERVED_META_KEYS = {'userData', 'apify_request_unique_key', 'apify_request_fingerprint'}

META = st.dictionaries(st.text().filter(lambda key: key not in RESERVED_META_KEYS), JSON_VALUES, max_size=4)

# `label` and `__crawlee` are fields of crawlee `UserData`, and `to_apify_request` stores the Scrapy request under
# `scrapy_request`.
RESERVED_USER_DATA_KEYS = {'label', '__crawlee', 'scrapy_request'}

USER_DATA = st.dictionaries(st.text().filter(lambda key: key not in RESERVED_USER_DATA_KEYS), JSON_VALUES, max_size=4)

SCRAPY_REQUESTS = st.builds(
    Request,
    url=URLS,
    method=st.sampled_from(get_args(HttpMethod)),
    # `Request.payload` of crawlee is serialized with `bytes.decode()`, so a body that is not valid UTF-8 cannot be
    # stored in the RQ. Generate only UTF-8 bodies until crawlee handles it.
    body=st.text(max_size=20).map(str.encode),
    # `to_scrapy_request` merges the headers with `|=`, which adds a lowercase duplicate of each header on every pass
    # through the RQ. Generate requests without headers until it is fixed.
    meta=META,
    cb_kwargs=st.dictionaries(st.text(), JSON_VALUES, max_size=3),
    dont_filter=st.booleans(),
)
"""Scrapy requests with any HTTP method the RQ accepts, a UTF-8 body, and JSON values in `meta` and `cb_kwargs`."""


def pass_through_request_queue(scrapy_request: Request, spider: Spider) -> tuple[ApifyRequest, Request]:
    """Convert a Scrapy request to an Apify request, store it as JSON the way the RQ does, and convert it back."""
    apify_request = to_apify_request(scrapy_request, spider)
    assert apify_request is not None
    stored_request = ApifyRequest.model_validate_json(apify_request.model_dump_json())
    return stored_request, to_scrapy_request(stored_request, spider)


@settings(max_examples=200)
@given(scrapy_request=SCRAPY_REQUESTS)
def test_request_passed_through_request_queue_keeps_its_fields(scrapy_request: Request) -> None:
    """A Scrapy request passed through the RQ keeps its URL, method, body, meta, callback kwargs, and `dont_filter`."""
    _, restored = pass_through_request_queue(scrapy_request, DummySpider())

    assert restored.url == scrapy_request.url
    assert restored.method == scrapy_request.method
    assert restored.body == scrapy_request.body
    assert restored.meta.items() >= scrapy_request.meta.items()
    assert restored.cb_kwargs == scrapy_request.cb_kwargs
    assert restored.dont_filter == scrapy_request.dont_filter


@settings(max_examples=200)
@given(scrapy_request=SCRAPY_REQUESTS, user_data=USER_DATA)
def test_request_passed_through_request_queue_repeatedly_is_stored_the_same(
    scrapy_request: Request, user_data: dict[str, Any]
) -> None:
    """A filtered request passed through the RQ unchanged keeps its unique key and user data, and is stored the same."""
    # A request with `dont_filter` gets a new random unique key on each pass, so that it is always enqueued.
    scrapy_request = scrapy_request.replace(dont_filter=False)
    scrapy_request.meta['userData'] = user_data
    spider = DummySpider()
    first_stored, restored = pass_through_request_queue(scrapy_request, spider)
    # The first pass stamps the unique key of the RQ into `meta`, so the stored form is final from the second pass.
    second_stored, restored = pass_through_request_queue(restored, spider)

    third_stored, _ = pass_through_request_queue(restored, spider)

    assert third_stored.model_dump_json() == second_stored.model_dump_json()
    assert third_stored.unique_key == first_stored.unique_key
    assert {key: third_stored.user_data[key] for key in user_data} == user_data


@settings(max_examples=200)
@given(scrapy_request=SCRAPY_REQUESTS, user_data=USER_DATA)
def test_conversion_does_not_change_the_spider_request(scrapy_request: Request, user_data: dict[str, Any]) -> None:
    """Converting a Scrapy request to an Apify request leaves its `meta` and `userData` unchanged."""
    scrapy_request.meta['userData'] = user_data
    meta_before = deepcopy(scrapy_request.meta)

    assert to_apify_request(scrapy_request, DummySpider()) is not None

    assert scrapy_request.meta == meta_before


@settings(max_examples=200)
@given(scrapy_request=SCRAPY_REQUESTS, new_url=URLS)
def test_redirected_request_gets_the_unique_key_of_a_new_request(scrapy_request: Request, new_url: str) -> None:
    """A request from the RQ moved to another URL gets the unique key that a new request to that URL would get."""
    scrapy_request = scrapy_request.replace(dont_filter=False)
    spider = DummySpider()
    _, restored = pass_through_request_queue(scrapy_request, spider)
    redirected = restored.replace(url=new_url)
    new_request = Request(new_url, method=redirected.method, body=redirected.body, headers=redirected.headers)

    redirected_apify_request = to_apify_request(redirected, spider)
    new_apify_request = to_apify_request(new_request, spider)

    assert redirected_apify_request is not None
    assert new_apify_request is not None
    assert redirected_apify_request.unique_key == new_apify_request.unique_key
