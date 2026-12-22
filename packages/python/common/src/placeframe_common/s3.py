from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import GetObjectOutputTypeDef, ObjectIdentifierTypeDef


def list_objects(s3_client: S3Client, bucket: str, prefix: str) -> Iterator[tuple[str, int]]:
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj.get("Key")
            if key is None:
                continue
            yield key, obj.get("Size", 0)


def delete_prefix(s3_client: S3Client, bucket: str, prefix: str) -> None:
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        # Delete each page's objects under the prefix in one batch
        objects: list[ObjectIdentifierTypeDef] = [
            {"Key": key} for obj in page.get("Contents", []) if (key := obj.get("Key")) is not None
        ]
        if not objects:
            continue
        response = s3_client.delete_objects(Bucket=bucket, Delete={"Objects": objects})

        # Raise when any object failed to delete
        errors = response.get("Errors", [])
        if errors:
            raise RuntimeError(f"S3 delete failed for {len(errors)} objects under {prefix}")


def upload_fileobj(s3_client: S3Client, bucket: str, key: str, fileobj: BinaryIO, content_type: str) -> None:
    s3_client.upload_fileobj(Fileobj=fileobj, Bucket=bucket, Key=key, ExtraArgs={"ContentType": content_type})


def get_object(s3_client: S3Client, bucket: str, key: str) -> GetObjectOutputTypeDef:
    return s3_client.get_object(Bucket=bucket, Key=key)


def head_object_size(s3_client: S3Client, bucket: str, key: str) -> int:
    return s3_client.head_object(Bucket=bucket, Key=key)["ContentLength"]
