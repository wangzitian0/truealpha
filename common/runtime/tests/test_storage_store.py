from __future__ import annotations

import gzip
import hashlib
import io
from datetime import UTC, datetime
from typing import Any

import pytest
from botocore.exceptions import ClientError
from truealpha_contracts.models import DataSource, RawCapture, RawObjectRef
from truealpha_runtime import RuntimeSettings, S3RawObjectStore
from truealpha_runtime.storage import StorageError, build_raw_envelope

pytestmark = pytest.mark.deps

BODY = b'{"entityName":"Datadog, Inc."}'


class HeadScriptedS3:
    """Fake S3 client whose `head_object` returns or raises a scripted outcome."""

    def __init__(self, head: dict[str, Any] | Exception, stored: bytes = b"") -> None:
        self.head = head
        self.stored = stored
        self.put_calls: list[dict[str, Any]] = []

    def head_bucket(self, *, Bucket: str) -> dict[str, Any]:
        return {}

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if isinstance(self.head, Exception):
            raise self.head
        return self.head

    def put_object(self, **kwargs: Any) -> None:
        self.put_calls.append(kwargs)

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        return {"Body": io.BytesIO(self.stored)}


def _capture() -> RawCapture:
    return RawCapture(
        source=DataSource.SEC,
        source_record_id="0001564590-20-006422",
        body=BODY,
        content_type="application/json",
        fetched_at=datetime(2026, 7, 10, tzinfo=UTC),
    )


def _store(client: HeadScriptedS3) -> S3RawObjectStore:
    return S3RawObjectStore(RuntimeSettings(_env_file=None, environment="test"), client=client)


def _ref() -> RawObjectRef:
    return build_raw_envelope(_capture(), bucket="truealpha-raw").object


def test_store_refuses_a_content_length_mismatch_with_the_collision_message() -> None:
    client = HeadScriptedS3({"ContentLength": len(BODY) + 1})

    with pytest.raises(StorageError, match="content-address collision"):
        _store(client).store(_capture())

    assert client.put_calls == []


def test_store_writes_the_object_once_when_head_reports_not_found() -> None:
    client = HeadScriptedS3(ClientError({"Error": {"Code": "404"}}, "HeadObject"))

    envelope = _store(client).store(_capture())

    assert len(client.put_calls) == 1
    assert client.put_calls[0]["Key"] == envelope.object.key
    assert client.put_calls[0]["Body"] == BODY


def test_store_reports_cannot_inspect_when_head_fails_for_another_reason() -> None:
    cause = ClientError({"Error": {"Code": "500"}}, "HeadObject")
    client = HeadScriptedS3(cause)

    with pytest.raises(StorageError, match="cannot inspect") as raised:
        _store(client).store(_capture())

    assert raised.value.__cause__ is cause
    assert client.put_calls == []


def test_store_skips_the_write_when_head_reports_the_same_length() -> None:
    client = HeadScriptedS3({"ContentLength": len(BODY)})

    envelope = _store(client).store(_capture())

    assert client.put_calls == []
    assert envelope.object.byte_length == len(BODY)
    assert envelope.object.key.endswith(envelope.object.sha256)


def test_store_skips_the_write_when_head_reports_a_gzip_object_of_the_same_payload() -> None:
    recorded = {"Sha256": hashlib.sha256(BODY).hexdigest(), "codec": "gzip"}
    client = HeadScriptedS3({"ContentLength": 7, "Metadata": recorded})

    _store(client).store(_capture())

    assert client.put_calls == []


def test_store_refuses_an_object_whose_recorded_sha256_is_another_payload() -> None:
    client = HeadScriptedS3({"ContentLength": len(BODY), "Metadata": {"sha256": "0" * 64}})

    with pytest.raises(StorageError, match="content-address collision"):
        _store(client).store(_capture())

    assert client.put_calls == []


def test_store_refuses_a_plain_object_of_another_length_that_records_the_payload_sha256() -> None:
    client = HeadScriptedS3({"ContentLength": len(BODY) - 1, "Metadata": {"sha256": hashlib.sha256(BODY).hexdigest()}})

    with pytest.raises(StorageError, match="content-address collision"):
        _store(client).store(_capture())

    assert client.put_calls == []


def test_get_returns_the_payload_of_a_gzip_object() -> None:
    client = HeadScriptedS3({}, stored=gzip.compress(BODY, mtime=0))

    assert _store(client).get(_ref()) == BODY


def test_get_refuses_a_gzip_object_that_holds_another_payload() -> None:
    client = HeadScriptedS3({}, stored=gzip.compress(BODY + b" ", mtime=0))

    with pytest.raises(StorageError, match="checksum mismatch"):
        _store(client).get(_ref())
