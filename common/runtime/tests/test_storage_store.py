from __future__ import annotations

import base64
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


def test_get_delegates_to_sdk_s3_get_bytes_and_wraps_sdk_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from infra2_sdk.storage import S3, S3NotFoundError, S3UnavailableError
    from truealpha_runtime.storage import is_not_found

    settings = RuntimeSettings(
        _env_file=None,
        environment="test",
        s3_endpoint="http://localhost:9000",
        s3_access_key="s3local",
        s3_secret_key="s3_local_secret",
    )
    store = S3RawObjectStore(settings)
    ref = _ref()
    calls: list[str] = []

    def _ok(self: S3, key: str) -> bytes:
        assert self is store.s3_settings
        calls.append(key)
        return BODY

    monkeypatch.setattr(S3, "get_bytes", _ok)
    assert store.get(ref) == BODY
    assert calls == [ref.key]

    missing = S3NotFoundError("not found")
    unavailable = S3UnavailableError("down")
    assert is_not_found(missing) is True
    assert is_not_found(unavailable) is False

    for exc in (missing, unavailable):

        def _fail(self: S3, _key: str, _err: Exception = exc) -> bytes:
            assert self is store.s3_settings
            raise _err

        monkeypatch.setattr(S3, "get_bytes", _fail)
        with pytest.raises(StorageError, match="cannot read") as raised:
            store.get(ref)
        assert raised.value.__cause__ is exc


class MemoryS3:
    """Fake S3 client that keeps each object with its metadata."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.put_count = 0
        self.put_limit: int | None = None

    def head_bucket(self, *, Bucket: str) -> dict[str, Any]:
        return {}

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        stored = self.objects[Key]
        return {
            "ContentLength": len(stored["Body"]),
            "ContentType": stored["ContentType"],
            "Metadata": stored["Metadata"],
        }

    def put_object(
        self, *, Bucket: str, Key: str, Body: bytes, ContentType: str, Metadata: dict[str, str], ChecksumSHA256: str
    ) -> None:
        assert ChecksumSHA256 == base64.b64encode(hashlib.sha256(Body).digest()).decode()
        if self.put_limit is not None and self.put_count >= self.put_limit:
            raise ClientError({"Error": {"Code": "500"}}, "PutObject")
        self.put_count += 1
        self.objects[Key] = {"Body": Body, "ContentType": ContentType, "Metadata": Metadata}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        return {"Body": io.BytesIO(self.objects[Key]["Body"])}

    def get_paginator(self, name: str) -> MemoryS3:
        return self

    def paginate(self, *, Bucket: str, Prefix: str) -> list[dict[str, Any]]:
        return [{"Contents": [{"Key": key} for key in sorted(self.objects) if key.startswith(Prefix)]}]


LARGE_BODY = b'{"entityName":"Datadog, Inc."}' * 200


def _large_capture() -> RawCapture:
    return _capture().model_copy(update={"body": LARGE_BODY})


def _settings(environment: str) -> RuntimeSettings:
    return RuntimeSettings(_env_file=None, environment=environment)


def test_store_writes_a_gzip_object_that_get_reads_back() -> None:
    client = MemoryS3()
    store = S3RawObjectStore(_settings("staging"), client=client)

    ref = store.store(_large_capture()).object

    assert len(client.objects[ref.key]["Body"]) * 10 <= len(LARGE_BODY)
    assert client.objects[ref.key]["Metadata"]["codec"] == "gzip"
    assert store.get(ref) == LARGE_BODY


def test_production_store_writes_the_plain_payload_and_refuses_the_conversion() -> None:
    client = MemoryS3()
    store = S3RawObjectStore(_settings("production"), client=client)

    ref = store.store(_large_capture()).object

    assert client.objects[ref.key]["Body"] == LARGE_BODY
    with pytest.raises(StorageError, match="conversion is refused"):
        store.compress_stored_objects(apply=True)


def test_conversion_without_apply_reports_the_plain_object_and_writes_nothing() -> None:
    client = MemoryS3()
    ref = S3RawObjectStore(_settings("production"), client=client).store(_large_capture()).object

    report = S3RawObjectStore(_settings("staging"), client=client).compress_stored_objects(apply=False)

    assert (report.scanned, report.converted, report.bytes_before) == (1, 1, len(LARGE_BODY))
    assert client.objects[ref.key]["Body"] == LARGE_BODY
    assert client.put_count == 1


def test_conversion_with_apply_rewrites_a_plain_object_one_time() -> None:
    client = MemoryS3()
    ref = S3RawObjectStore(_settings("production"), client=client).store(_large_capture()).object
    store = S3RawObjectStore(_settings("staging"), client=client)

    first = store.compress_stored_objects(apply=True)
    second = store.compress_stored_objects(apply=True)

    assert (first.converted, first.bytes_after) == (1, len(client.objects[ref.key]["Body"]))
    assert client.objects[ref.key]["Metadata"] == {"sha256": ref.sha256, "source": "sec", "codec": "gzip"}
    assert store.get(ref) == LARGE_BODY
    assert (second.scanned, second.converted) == (1, 0)
    assert client.put_count == 2


def test_conversion_counts_an_object_whose_bytes_are_not_its_key_and_leaves_it() -> None:
    client = MemoryS3()
    store = S3RawObjectStore(_settings("staging"), client=client)
    key = f"raw/sec/00/{'0' * 64}"
    client.objects[key] = {"Body": LARGE_BODY, "ContentType": "application/json", "Metadata": {}}

    report = store.compress_stored_objects(apply=True)

    assert (report.mismatched, report.converted) == (1, 0)
    assert client.objects[key]["Body"] == LARGE_BODY


def test_a_later_pass_counts_a_gzip_object_whose_bytes_are_damaged() -> None:
    client = MemoryS3()
    store = S3RawObjectStore(_settings("staging"), client=client)
    ref = store.store(_large_capture()).object
    client.objects[ref.key]["Body"] = client.objects[ref.key]["Body"][:-4] + b"\x00\x00\x00\x00"

    report = store.compress_stored_objects(apply=True)

    assert (report.scanned, report.converted, report.mismatched) == (1, 0, 1)


class ReadBackFailsS3(MemoryS3):
    """Fake S3 client whose reads fail after the first write of a gzip object."""

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if self.objects[Key]["Metadata"].get("codec") == "gzip":
            raise ClientError({"Error": {"Code": "500"}}, "GetObject")
        return super().get_object(Bucket=Bucket, Key=Key)


def test_conversion_writes_the_plain_object_again_and_counts_it_when_the_read_back_fails() -> None:
    client = ReadBackFailsS3()
    ref = S3RawObjectStore(_settings("production"), client=client).store(_large_capture()).object

    report = S3RawObjectStore(_settings("staging"), client=client).compress_stored_objects(apply=True)

    assert (report.converted, report.failed) == (0, 1)
    assert client.objects[ref.key]["Body"] == LARGE_BODY
    assert client.objects[ref.key]["Metadata"] == {"sha256": ref.sha256, "source": "sec"}


def test_conversion_stops_when_the_plain_object_cannot_be_written_again() -> None:
    client = ReadBackFailsS3()
    S3RawObjectStore(_settings("production"), client=client).store(_large_capture())
    client.put_limit = client.put_count + 1

    with pytest.raises(StorageError, match="could not be written again"):
        S3RawObjectStore(_settings("staging"), client=client).compress_stored_objects(apply=True)


def test_cli_conversion_exits_one_when_the_pass_scans_no_object(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import truealpha_runtime.cli as cli_module

    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setattr(cli_module, "S3RawObjectStore", lambda settings: S3RawObjectStore(settings, client=MemoryS3()))

    assert cli_module.main(["compress-raw-objects"]) == 1
    assert "scanned=0 convertible=0" in capsys.readouterr().out
