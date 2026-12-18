from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from werkzeug import Response as WerkzeugResponse

from crawlee._utils.byte_size import ByteSize
from tests.unit.storage_clients._fake_api import api_configuration, collection_path, storage_path, storage_payload

from apify.storage_clients._apify._dataset_client import ApifyDatasetClient

if TYPE_CHECKING:
    from pytest_httpserver import HTTPServer
    from werkzeug import Request as WerkzeugRequest


def _make_dataset_client(api_client: AsyncMock | None = None) -> tuple[ApifyDatasetClient, AsyncMock]:
    """Create an ApifyDatasetClient with a mocked API client."""
    if api_client is None:
        api_client = AsyncMock()

    return ApifyDatasetClient(api_client=api_client), api_client


async def test_purge_raises_not_implemented() -> None:
    """Test that purge() raises NotImplementedError."""
    client, _ = _make_dataset_client()
    with pytest.raises(NotImplementedError, match='Purging datasets is not supported'):
        await client.purge()


async def test_drop_calls_api_delete() -> None:
    """Test that drop() delegates to the API client."""
    client, api_client = _make_dataset_client()
    await client.drop()
    api_client.delete.assert_awaited_once()


async def test_push_data_sends_compact_json() -> None:
    """Pushed payloads carry no indentation or separator padding."""
    client, api_client = _make_dataset_client()

    await client.push_data([{'id': 1, 'name': 'first'}, {'id': 2, 'name': 'second'}])

    chunk = api_client.push_items.await_args.kwargs['items']
    assert chunk == '[{"id":1,"name":"first"},{"id":2,"name":"second"}]'


async def test_push_data_serializes_in_a_single_thread_hop_per_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serialization is offloaded once per pushed chunk rather than once per item."""
    monkeypatch.setattr(ApifyDatasetClient, '_EFFECTIVE_LIMIT_SIZE', ByteSize(200))
    to_thread = Mock(wraps=asyncio.to_thread)
    monkeypatch.setattr(asyncio, 'to_thread', to_thread)
    client, api_client = _make_dataset_client()

    await client.push_data([{'id': i} for i in range(500)])

    assert api_client.push_items.await_count > 1
    assert to_thread.call_count == api_client.push_items.await_count


async def test_push_data_makes_progress_when_an_item_fills_a_whole_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    """An item that fits the limit only without the array wrapper still yields one chunk per item."""
    items = [{'value': 'x' * 30} for _ in range(3)]
    payloads = [json.dumps(item, ensure_ascii=False, separators=(',', ':')) for item in items]
    monkeypatch.setattr(ApifyDatasetClient, '_EFFECTIVE_LIMIT_SIZE', ByteSize(len(payloads[0].encode('utf-8'))))
    client, api_client = _make_dataset_client()

    async with asyncio.timeout(5):
        await client.push_data(items)

    chunks = [call.kwargs['items'] for call in api_client.push_items.await_args_list]
    assert chunks == [f'[{payload}]' for payload in payloads]


async def test_push_data_splits_items_into_chunks_within_the_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Items are pushed in several chunks, each staying within the payload size limit."""
    monkeypatch.setattr(ApifyDatasetClient, '_EFFECTIVE_LIMIT_SIZE', ByteSize(100))
    client, api_client = _make_dataset_client()
    items = [{'value': 'x' * 30} for _ in range(5)]

    await client.push_data(items)

    chunks = [call.kwargs['items'] for call in api_client.push_items.await_args_list]
    assert len(chunks) > 1
    assert all(len(chunk.encode('utf-8')) <= 100 for chunk in chunks)
    assert [item for chunk in chunks for item in json.loads(chunk)] == items


async def test_push_data_rejects_an_oversized_item(monkeypatch: pytest.MonkeyPatch) -> None:
    """An item exceeding the payload size limit raises with its index."""
    monkeypatch.setattr(ApifyDatasetClient, '_EFFECTIVE_LIMIT_SIZE', ByteSize(100))
    client, _ = _make_dataset_client()

    with pytest.raises(ValueError, match='at index 1 is too large'):
        await client.push_data([{'id': 1}, {'value': 'x' * 200}])


async def test_push_data_rejects_a_non_serializable_item() -> None:
    """An item that cannot be serialized to JSON raises with its index."""
    client, _ = _make_dataset_client()
    circular: dict = {}
    circular['self'] = circular

    with pytest.raises(ValueError, match='at index 0 is not serializable'):
        await client.push_data(circular)


async def test_concurrent_push_data_overlaps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent pushes reach the API at the same time instead of queueing behind each other."""
    concurrency = 3
    barrier = asyncio.Barrier(concurrency)
    client, api_client = _make_dataset_client()

    async def push_items(**_kwargs: Any) -> None:
        # Every concurrent push must reach the API call before any of them is allowed to return.
        await barrier.wait()

    monkeypatch.setattr(api_client, 'push_items', AsyncMock(side_effect=push_items))

    async with asyncio.timeout(5):
        await asyncio.gather(*(client.push_data({'id': i}) for i in range(concurrency)))


async def test_concurrent_multi_chunk_pushes_preserve_per_push_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """A push's own chunks stay in order even while they interleave on the wire with other pushes' chunks."""
    monkeypatch.setattr(ApifyDatasetClient, '_EFFECTIVE_LIMIT_SIZE', ByteSize(60))
    client, api_client = _make_dataset_client()
    received: list[tuple[int, int]] = []
    chunk_count = 0

    async def push_items(**kwargs: Any) -> None:
        nonlocal chunk_count
        chunk_count += 1
        await asyncio.sleep(0)  # Yield so chunks from other concurrent pushes can land in between.
        received.extend((item['push'], item['i']) for item in json.loads(kwargs['items']))

    monkeypatch.setattr(api_client, 'push_items', AsyncMock(side_effect=push_items))

    concurrency, items_per_push = 4, 6
    async with asyncio.timeout(5):
        await asyncio.gather(
            *(client.push_data([{'push': p, 'i': i} for i in range(items_per_push)]) for p in range(concurrency))
        )

    assert chunk_count > concurrency, 'each push must split into more than one chunk'
    for push in range(concurrency):
        indices = [i for p, i in received if p == push]
        assert indices == list(range(items_per_push))


_DATASET_ITEMS = [{'index': index} for index in range(5)]


def _serve_dataset(httpserver: HTTPServer, dataset_id: str) -> None:
    """Serve the metadata and the items of a dataset holding `_DATASET_ITEMS`, paginated by `offset` and `limit`."""

    def list_items(request: WerkzeugRequest) -> WerkzeugResponse:
        offset = int(request.args.get('offset', 0))
        limit = int(request.args.get('limit', 999_999_999_999))
        items = _DATASET_ITEMS[offset : offset + limit]
        headers = {
            'x-apify-pagination-total': str(len(_DATASET_ITEMS)),
            'x-apify-pagination-offset': str(offset),
            'x-apify-pagination-count': str(len(items)),
            'x-apify-pagination-limit': str(limit),
            'x-apify-pagination-desc': request.args.get('desc', 'false'),
        }
        return WerkzeugResponse(json.dumps(items), headers=headers, content_type='application/json')

    httpserver.expect_request(storage_path('Dataset', dataset_id), method='GET').respond_with_json(
        storage_payload('Dataset', dataset_id, name='my-dataset', itemCount=len(_DATASET_ITEMS))
    )
    httpserver.expect_request(f'{storage_path("Dataset", dataset_id)}/items', method='GET').respond_with_handler(
        list_items
    )


@pytest.mark.parametrize(
    ('open_kwargs', 'is_default'),
    [
        pytest.param({}, True, id='configured-default'),
        pytest.param({'id': 'default-id'}, True, id='default-id'),
        pytest.param({'id': 'other-id'}, False, id='other-id'),
        pytest.param({'name': 'my-dataset'}, False, id='named'),
        pytest.param({'alias': 'my-alias'}, False, id='aliased'),
    ],
)
async def test_open_tells_whether_the_dataset_is_the_default_one(
    httpserver: HTTPServer,
    open_kwargs: dict[str, str],
    *,
    is_default: bool,
) -> None:
    """Only the configured default dataset, opened without a name or alias, is treated as the default dataset."""
    for dataset_id in ('default-id', 'other-id'):
        _serve_dataset(httpserver, dataset_id)
    httpserver.expect_request(collection_path('Dataset'), method='POST').respond_with_json(
        storage_payload('Dataset', 'created-id'), status=201
    )
    configuration = api_configuration(httpserver, default_dataset_id='default-id')

    client = await ApifyDatasetClient.open(
        id=open_kwargs.get('id'),
        name=open_kwargs.get('name'),
        alias=open_kwargs.get('alias'),
        configuration=configuration,
    )

    assert client.is_default_dataset is is_default


async def test_get_metadata_reads_dataset_from_api(httpserver: HTTPServer) -> None:
    """Dataset metadata is read from the API."""
    _serve_dataset(httpserver, 'ds-id')
    client = await ApifyDatasetClient.open(
        id='ds-id', name=None, alias=None, configuration=api_configuration(httpserver)
    )

    metadata = await client.get_metadata()

    assert metadata.id == 'ds-id'
    assert metadata.name == 'my-dataset'
    assert metadata.item_count == len(_DATASET_ITEMS)


async def test_get_metadata_raises_when_dataset_is_missing() -> None:
    """Metadata of a dataset that the API no longer returns raises `ValueError`."""
    client, api_client = _make_dataset_client()
    api_client.get.return_value = None

    with pytest.raises(ValueError, match='Failed to retrieve dataset metadata'):
        await client.get_metadata()


async def test_push_data_without_items_makes_no_api_call() -> None:
    """Pushing an empty list of items sends nothing to the API."""
    client, api_client = _make_dataset_client()

    await client.push_data([])

    api_client.push_items.assert_not_awaited()


async def test_get_data_returns_page_from_api(httpserver: HTTPServer) -> None:
    """`get_data` returns the requested page of items together with its pagination info."""
    _serve_dataset(httpserver, 'ds-id')
    client = await ApifyDatasetClient.open(
        id='ds-id', name=None, alias=None, configuration=api_configuration(httpserver)
    )

    page = await client.get_data(offset=1, limit=2)

    assert page.items == _DATASET_ITEMS[1:3]
    assert page.total == len(_DATASET_ITEMS)
    assert page.offset == 1
    assert page.limit == 2
    assert page.count == 2
    assert page.desc is False


async def test_iterate_items_yields_items_from_api(httpserver: HTTPServer) -> None:
    """`iterate_items` yields the dataset items from the given offset."""
    _serve_dataset(httpserver, 'ds-id')
    client = await ApifyDatasetClient.open(
        id='ds-id', name=None, alias=None, configuration=api_configuration(httpserver)
    )

    items = [item async for item in client.iterate_items(offset=2)]

    assert items == _DATASET_ITEMS[2:]
