from __future__ import annotations

import hashlib
import zlib
from collections.abc import Mapping
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from infra2_sdk.storage import S3Settings, create_s3_client, is_not_found, read_object_bytes
from infra2_sdk.storage import ensure_bucket as ensure_bucket_sdk
from truealpha_contracts.models import RawCapture, RawIngestionEnvelope, RawObjectRef

from truealpha_runtime.config import RuntimeSettings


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
        self._s3_settings: S3Settings | None = None
        self._client: Any | None = client

    @property
    def s3_settings(self) -> S3Settings:
        if self._s3_settings is None:
            self._s3_settings = self.settings.to_s3_settings()
        return self._s3_settings

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = create_s3_client(self.s3_settings)
        return self._client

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
            if allow_create:
                ensure_bucket_sdk(self.client, self.bucket, self.settings.s3_region)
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
            try:
                self.client.put_object(
                    Bucket=self.bucket,
                    Key=ref.key,
                    Body=capture.body,
                    ContentType=capture.content_type,
                    Metadata={"sha256": ref.sha256, "source": capture.source.value},
                )
            except (BotoCoreError, ClientError) as exc:
                raise StorageError(f"cannot store {ref.key}") from exc
        return envelope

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
