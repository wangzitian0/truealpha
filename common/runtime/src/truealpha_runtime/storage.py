from __future__ import annotations

import base64
import gzip
import hashlib
import re
import threading
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from infra2_sdk.storage import S3
from truealpha_contracts.models import RawCapture, RawIngestionEnvelope, RawObjectRef

from truealpha_runtime.config import ObjectStorageSettings, RuntimeSettings

_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound", "NoSuchBucket"})


def is_not_found(exc: Exception) -> bool:
    """Return True if an S3 ClientError represents a missing bucket or key."""
    if not isinstance(exc, ClientError):
        return False
    response = exc.response or {}
    code = str(response.get("Error", {}).get("Code", ""))
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in _NOT_FOUND_CODES or status == 404


def read_object_bytes(client: Any, *, bucket: str, key: str) -> bytes:
    """Read object bytes from S3 and close the streaming body."""
    response = client.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    try:
        return bytes(body.read())
    finally:
        close_fn = getattr(body, "close", None)
        if callable(close_fn):
            close_fn()


def put_object_bytes(
    client: Any,
    *,
    bucket: str,
    key: str,
    data: bytes,
    content_type: str = "application/octet-stream",
) -> None:
    """Write object bytes to S3 with content type."""
    client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type)


def _secret_digest(value: str | None) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


class CachedS3:
    """Thread-safe hash-keyed cache for a lazily built SDK ``S3`` settings/client holder."""

    def __init__(
        self,
        *,
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
    ) -> None:
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._lock = threading.Lock()
        self._key: tuple[str, str, str, str, str, bool, int] | None = None
        self._s3: S3 | None = None

    @property
    def key(self) -> tuple[str, str, str, str, str, bool, int] | None:
        with self._lock:
            return self._key

    def _cache_key(self, settings: ObjectStorageSettings) -> tuple[str, str, str, str, str, bool, int]:
        return (
            _secret_digest(settings.s3_endpoint),
            _secret_digest(settings.s3_access_key),
            _secret_digest(settings.s3_secret_key.get_secret_value()),
            settings.s3_bucket,
            settings.s3_region,
            bool(settings.s3_use_path_style),
            int(settings.s3_connect_timeout_seconds),
        )

    def get(self, settings: ObjectStorageSettings) -> S3:
        key = self._cache_key(settings)
        with self._lock:
            if self._s3 is not None and self._key == key:
                return self._s3
        kwargs: dict[str, float] = {}
        if self._connect_timeout is not None:
            kwargs["connect_timeout"] = min(float(settings.s3_connect_timeout_seconds), self._connect_timeout)
        if self._read_timeout is not None:
            kwargs["read_timeout"] = min(float(settings.s3_connect_timeout_seconds), self._read_timeout)
        new_s3 = settings.to_s3_settings(**kwargs)
        old_s3: S3 | None = None
        discard_s3: S3 | None = None
        with self._lock:
            if self._s3 is not None and self._key == key:
                discard_s3 = new_s3
                active = self._s3
            else:
                old_s3 = self._s3
                self._s3 = new_s3
                self._key = key
                active = new_s3
        if discard_s3 is not None:
            discard_s3.close()
        if old_s3 is not None:
            old_s3.close()
        return active

    def close(self) -> None:
        with self._lock:
            old_s3 = self._s3
            self._key = None
            self._s3 = None
        if old_s3 is not None:
            old_s3.close()


def _unconfigured(name: str) -> RuntimeError:
    return RuntimeError(f"{name} is not configured; object storage refuses to dial a default")


def build_raw_envelope(capture: RawCapture, *, bucket: str, prefix: str = "raw") -> RawIngestionEnvelope:
    """Build SHA-256 content envelope for `capture`."""
    digest = hashlib.sha256(capture.body).hexdigest()
    key = f"{prefix}/{capture.source.value}/{digest[:2]}/{digest}"
    return RawIngestionEnvelope(
        source=capture.source,
        source_record_id=capture.source_record_id,
        object=RawObjectRef(
            bucket=bucket,
            key=key,
            sha256=digest,
            byte_length=len(capture.body),
            content_type=capture.content_type,
        ),
        fetched_at=capture.fetched_at,
        source_published_at=capture.source_published_at,
        metadata=capture.metadata,
    )


class StorageError(Exception):
    pass


class _ConversionAborted(StorageError):
    """A key holds a gzip object that was not read back, and the plain object could not be written again."""


_SHA256_NAME = re.compile(r"[0-9a-f]{64}")
# A conversion pass stops when this number of objects failed.
_MAX_FAILED_OBJECTS = 20


@dataclass(frozen=True)
class CompressionReport:
    """Counts of one pass of `S3RawObjectStore.compress_stored_objects`."""

    scanned: int = 0
    converted: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    mismatched: int = 0
    failed: int = 0
    complete: bool = True


def _metadata(head: Mapping[str, Any]) -> dict[str, str]:
    """Return the user metadata of a HEAD reply with lower-case keys."""
    return {str(key).lower(): str(value) for key, value in (head.get("Metadata") or {}).items()}


def _holds_payload(head: Mapping[str, Any], ref: RawObjectRef) -> bool:
    """Tell if a stored object is the payload of `ref`.

    A recorded SHA-256 must be the SHA-256 of the payload. A gzip object must record it.
    A plain object must have the length of the payload.
    """
    metadata = _metadata(head)
    recorded = metadata.get("sha256")
    if recorded and recorded != ref.sha256:
        return False
    if metadata.get("codec") == "gzip":
        return bool(recorded)
    return int(head.get("ContentLength", -1)) == ref.byte_length


def _gzip_body(body: bytes) -> bytes | None:
    """Return `body` as one gzip member when that saves 10 % or more, else None."""
    packed = gzip.compress(body, compresslevel=6, mtime=0)
    return packed if len(packed) * 10 <= len(body) * 9 else None


def _gzip_payload(stored: bytes, byte_length: int) -> bytes | None:
    """Return the payload of one gzip member, else None. A `byte_length` above 0 is the exact payload length."""
    inflater = zlib.decompressobj(wbits=31)
    try:
        payload = inflater.decompress(stored, byte_length + 1 if byte_length else 0)
    except zlib.error:
        return None
    if not inflater.eof or inflater.unused_data or (byte_length and len(payload) != byte_length):
        return None
    return payload


class S3RawObjectStore:
    def __init__(self, settings: RuntimeSettings | None = None, *, client: Any | None = None) -> None:
        self.settings = settings or RuntimeSettings()
        self.bucket = self.settings.s3_bucket
        self._has_injected_client = client is not None
        self._s3_settings: S3 | None = None
        self._client: Any | None = client

    @property
    def s3_settings(self) -> S3:
        if self._s3_settings is None:
            self._s3_settings = self.settings.to_s3_settings()
        return self._s3_settings

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self.s3_settings.client()
        return self._client

    def close(self) -> None:
        if self._s3_settings is not None:
            self._s3_settings.close()
            self._s3_settings = None
        if not self._has_injected_client:
            self._client = None

    def _require_endpoint(self) -> None:
        if self._has_injected_client:
            return
        if not (self.settings.s3_endpoint or "").strip():
            raise _unconfigured("S3_ENDPOINT")
        if not self.settings.s3_access_key.strip() or not self.settings.s3_secret_key.get_secret_value().strip():
            raise _unconfigured("S3_ACCESS_KEY / S3_SECRET_KEY")

    def ensure_bucket(self, *, create: bool | None = None) -> None:
        self._require_endpoint()
        allow_create = self.settings.may_create_bucket if create is None else create
        try:
            if allow_create and not self._has_injected_client:
                self.s3_settings.ensure_bucket(self.bucket)
            elif allow_create:
                try:
                    self.client.head_bucket(Bucket=self.bucket)
                except Exception as exc:
                    if not is_not_found(exc):
                        raise
                    create_kw: dict[str, Any] = {"Bucket": self.bucket}
                    if self.settings.s3_region and self.settings.s3_region != "us-east-1":
                        create_kw["CreateBucketConfiguration"] = {"LocationConstraint": self.settings.s3_region}
                    self.client.create_bucket(**create_kw)
            else:
                self.client.head_bucket(Bucket=self.bucket)
        except Exception as exc:
            raise StorageError(f"cannot access or create bucket {self.bucket}: {exc}") from exc

    def store(self, capture: RawCapture) -> RawIngestionEnvelope:
        self._require_endpoint()
        envelope = build_raw_envelope(capture, bucket=self.bucket, prefix=self.settings.s3_raw_prefix)
        ref = envelope.object
        self.ensure_bucket()

        existing: Mapping[str, Any] | None = None
        try:
            existing = self.client.head_object(Bucket=self.bucket, Key=ref.key)
        except Exception as exc:
            if not is_not_found(exc):
                raise StorageError(f"cannot inspect {ref.key}") from exc

        if existing is not None and not _holds_payload(existing, ref):
            raise StorageError(f"content-address collision for {ref.key}")

        if existing is None:
            packed = _gzip_body(capture.body) if self.settings.writes_gzip_raw_objects else None
            metadata = {"sha256": ref.sha256, "source": capture.source.value}
            if packed is not None:
                metadata["codec"] = "gzip"
            try:
                self._put(ref.key, capture.body if packed is None else packed, capture.content_type, metadata)
            except (BotoCoreError, ClientError) as exc:
                raise StorageError(f"cannot store {ref.key}") from exc
        return envelope

    def _put(self, key: str, body: bytes, content_type: str, metadata: Mapping[str, str]) -> None:
        """Write one object. The service refuses the write when it receives other bytes."""
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=body,
            ContentType=content_type,
            Metadata=dict(metadata),
            ChecksumSHA256=base64.b64encode(hashlib.sha256(body).digest()).decode(),
        )

    def compress_stored_objects(self, *, apply: bool, limit: int | None = None) -> CompressionReport:
        """Verify each object of the raw prefix and write each plain object again as gzip.

        Without `apply` it writes nothing. `limit` stops the pass after that number of conversions.
        An object that fails is counted and the pass continues, up to `_MAX_FAILED_OBJECTS`.
        """
        if not self.settings.writes_gzip_raw_objects:
            raise StorageError("this environment writes plain raw objects; the conversion is refused")
        self._require_endpoint()
        scanned = converted = before = after = mismatched = failed = 0
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=f"{self.settings.s3_raw_prefix}/"
        )
        for page in pages:
            for item in page.get("Contents", ()):
                if limit is not None and converted >= limit:
                    return CompressionReport(scanned, converted, before, after, mismatched, failed, complete=False)
                key = str(item["Key"])
                digest = key.rsplit("/", 1)[-1]
                if not _SHA256_NAME.fullmatch(digest):
                    continue
                scanned += 1
                try:
                    sizes = self._compress_object(key, digest, apply=apply)
                except _ConversionAborted:
                    raise
                except Exception as exc:
                    failed += 1
                    if failed >= _MAX_FAILED_OBJECTS:
                        raise StorageError(f"{failed} objects failed; the last one is {key}: {exc}") from exc
                    continue
                if sizes is None:
                    mismatched += 1
                elif sizes[0]:
                    converted += 1
                    before += sizes[0]
                    after += sizes[1]
        return CompressionReport(scanned, converted, before, after, mismatched, failed)

    def _compress_object(self, key: str, digest: str, *, apply: bool) -> tuple[int, int] | None:
        """Return (payload bytes, gzip bytes) of a conversion, (0, 0) when none is due.

        Return None when the stored bytes are not the payload of `digest`.
        """
        head = self.client.head_object(Bucket=self.bucket, Key=key)
        metadata = _metadata(head)
        stored = read_object_bytes(self.client, bucket=self.bucket, key=key)
        if metadata.get("codec") == "gzip":
            payload = _gzip_payload(stored, 0)
            return (0, 0) if payload is not None and hashlib.sha256(payload).hexdigest() == digest else None
        if hashlib.sha256(stored).hexdigest() != digest:
            return None
        packed = _gzip_body(stored)
        if packed is None:
            return (0, 0)
        if apply:
            content_type = str(head.get("ContentType") or "application/octet-stream")
            self._put(key, packed, content_type, {**metadata, "sha256": digest, "codec": "gzip"})
            try:
                written = read_object_bytes(self.client, bucket=self.bucket, key=key)
            except Exception:
                written = b""
            if _gzip_payload(written, len(stored)) != stored:
                try:
                    self._put(key, stored, content_type, metadata)
                except Exception as exc:
                    raise _ConversionAborted(
                        f"{key} holds a gzip object that was not read back; the plain object could not be written again"
                    ) from exc
                raise StorageError(f"cannot read back the gzip object {key}; the plain object is written again")
        return len(stored), len(packed)

    def get(self, ref: RawObjectRef) -> bytes:
        if ref.bucket != self.bucket:
            raise StorageError(f"object belongs to unexpected bucket {ref.bucket}")
        self._require_endpoint()
        try:
            content = read_object_bytes(self.client, bucket=ref.bucket, key=ref.key)
        except Exception as exc:
            raise StorageError(f"cannot read {ref.key}: {exc}") from exc
        if hashlib.sha256(content).hexdigest() == ref.sha256:
            return content
        payload = _gzip_payload(content, ref.byte_length)
        if payload is None or hashlib.sha256(payload).hexdigest() != ref.sha256:
            raise StorageError(f"checksum mismatch for {ref.key}")
        return payload
