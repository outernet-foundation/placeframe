from __future__ import annotations

from collections.abc import Iterator
from io import BytesIO
from typing import ClassVar

import pytest

from placeframe_common.s3 import delete_prefix, get_object, head_object_size, list_objects, upload_fileobj


class StubPaginator:
    def __init__(self, pages: list[dict[str, object]]) -> None:
        self._pages = pages

    def paginate(self, **_kwargs: object) -> Iterator[dict[str, object]]:
        return iter(self._pages)


class StubS3Client:
    delete_response: ClassVar[dict[str, object]] = {"Errors": []}

    def __init__(self, pages: list[dict[str, object]]) -> None:
        self._pages = pages
        self.delete_batches: list[list[object]] = []
        self.upload_calls: list[dict[str, object]] = []
        self.get_calls: list[dict[str, object]] = []
        self.head_calls: list[dict[str, object]] = []

    def get_paginator(self, _operation: str) -> StubPaginator:
        return StubPaginator(self._pages)

    def delete_objects(self, **kwargs: object) -> dict[str, object]:
        delete_request = kwargs["Delete"]
        self.delete_batches.append(delete_request["Objects"])
        return StubS3Client.delete_response

    def upload_fileobj(self, **kwargs: object) -> None:
        self.upload_calls.append(kwargs)

    def get_object(self, **kwargs: object) -> dict[str, object]:
        self.get_calls.append(kwargs)
        return {"Body": "stub-body"}

    def head_object(self, **kwargs: object) -> dict[str, int]:
        self.head_calls.append(kwargs)
        return {"ContentLength": 42}


def test_list_objects_yields_keys_and_sizes_and_skips_null_keys() -> None:
    pages = [{"Contents": [{"Key": "a/one", "Size": 7}, {"Key": None, "Size": 9}, {"Key": "a/two"}]}]

    assert list(list_objects(StubS3Client(pages), "bucket", "a/")) == [("a/one", 7), ("a/two", 0)]


def test_delete_prefix_batches_each_page_and_skips_empty_pages() -> None:
    pages = [
        {"Contents": [{"Key": "a/one"}, {"Key": "a/two"}]},
        {},
        {"Contents": [{"Key": "a/three"}]},
    ]
    client = StubS3Client(pages)

    delete_prefix(client, "bucket", "a/")

    assert client.delete_batches == [[{"Key": "a/one"}, {"Key": "a/two"}], [{"Key": "a/three"}]]


def test_delete_prefix_raises_when_the_response_reports_errors() -> None:
    client = StubS3Client([{"Contents": [{"Key": "a/one"}]}])
    StubS3Client.delete_response = {"Errors": [{"Key": "a/one", "Message": "boom"}]}

    try:
        with pytest.raises(RuntimeError, match="S3 delete failed for 1 objects under a/"):
            delete_prefix(client, "bucket", "a/")
    finally:
        StubS3Client.delete_response = {"Errors": []}


def test_upload_fileobj_passes_the_content_type_as_extra_args() -> None:
    client = StubS3Client([])
    fileobj = BytesIO(b"data")

    upload_fileobj(client, "bucket", "a/one", fileobj, "application/x-tar")

    assert client.upload_calls == [
        {"Fileobj": fileobj, "Bucket": "bucket", "Key": "a/one", "ExtraArgs": {"ContentType": "application/x-tar"}}
    ]


def test_get_object_passes_bucket_and_key_through() -> None:
    client = StubS3Client([])

    assert get_object(client, "bucket", "a/one") == {"Body": "stub-body"}
    assert client.get_calls == [{"Bucket": "bucket", "Key": "a/one"}]


def test_head_object_size_returns_the_content_length() -> None:
    client = StubS3Client([])

    assert head_object_size(client, "bucket", "a/one") == 42
    assert client.head_calls == [{"Bucket": "bucket", "Key": "a/one"}]
