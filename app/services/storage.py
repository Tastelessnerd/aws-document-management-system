"""Amazon S3 storage with server-side encryption using a customer-managed AWS KMS key.

Security model
--------------
* Every object is written with SSE-KMS using *our* key (KMS_KEY_ARN). The bucket
  policy rejects any upload that does not name this key.
* Objects live under ``users/<user_id>/<document_uuid>.<ext>``; the EC2 instance
  role is only allowed to touch the ``users/*`` prefix.
* Downloads use short-lived presigned URLs (default 60 s) that are generated
  only after the app has checked that the logged-in user owns the document.
* The app never handles AWS access keys: boto3 picks up temporary credentials
  from the EC2 instance profile (IAM role).
"""

from __future__ import annotations

import logging
import uuid
from urllib.parse import quote

import boto3
from botocore.config import Config
from flask import current_app

log = logging.getLogger(__name__)


class StorageNotConfigured(RuntimeError):
    """Raised when S3_BUCKET or KMS_KEY_ARN is missing."""


def content_disposition(filename: str, inline: bool = False) -> str:
    """Build a Content-Disposition header that is safe for any Unicode filename (RFC 6266/5987)."""
    kind = "inline" if inline else "attachment"
    fallback = filename.encode("ascii", "ignore").decode("ascii")
    fallback = "".join(ch for ch in fallback if ch.isprintable() and ch not in '"\\') or "download"
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


class DocumentStorage:
    def __init__(
        self,
        bucket: str,
        kms_key_arn: str,
        region: str,
        endpoint_url: str | None = None,
        url_expiry: int = 60,
    ) -> None:
        if not bucket or not kms_key_arn:
            raise StorageNotConfigured("S3_BUCKET and KMS_KEY_ARN must both be set.")
        self.bucket = bucket
        self.kms_key_arn = kms_key_arn
        self.url_expiry = url_expiry
        # A regional endpoint + SigV4 is required for presigned URLs on SSE-KMS objects
        # (and avoids redirect/signature errors on newly created buckets).
        # A custom endpoint (LocalStack / moto server for local dev) uses path-style URLs.
        self.client = boto3.client(
            "s3",
            region_name=region,
            endpoint_url=endpoint_url or f"https://s3.{region}.amazonaws.com",
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path" if endpoint_url else "virtual"},
                retries={"max_attempts": 5, "mode": "standard"},
            ),
        )

    @staticmethod
    def build_key(user_id: int, document_id: uuid.UUID, extension: str) -> str:
        return f"users/{user_id}/{document_id}.{extension}"

    def upload(self, fileobj, key: str, content_type: str, owner_id: int, sha256: str) -> None:
        # A single PutObject (not multipart) so the bucket policy's KMS-key
        # condition is evaluated on the one request that carries the header.
        fileobj.seek(0)
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=fileobj,
            ContentType=content_type,
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=self.kms_key_arn,
            BucketKeyEnabled=True,  # fewer KMS calls -> lower cost
            Metadata={"owner-id": str(owner_id), "sha256": sha256},
        )

    def presigned_download_url(
        self, key: str, filename: str, content_type: str, inline: bool = False
    ) -> str:
        if inline and content_type.startswith("text/"):
            content_type = f"{content_type}; charset=utf-8"
        return self.client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": self.bucket,
                "Key": key,
                "ResponseContentDisposition": content_disposition(filename, inline),
                "ResponseContentType": content_type,
            },
            ExpiresIn=self.url_expiry,
        )

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def self_test(self) -> dict:
        """Write, read back and delete a tiny object to prove S3 + KMS + IAM are wired correctly."""
        key = f"users/0/healthcheck-{uuid.uuid4()}.txt"
        body = b"docvault connectivity check"
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=body,
            ContentType="text/plain",
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=self.kms_key_arn,
            BucketKeyEnabled=True,
        )
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=key)
            data = obj["Body"].read()
            return {
                "bucket": self.bucket,
                "round_trip_ok": data == body,
                "server_side_encryption": obj.get("ServerSideEncryption"),
                "kms_key": obj.get("SSEKMSKeyId"),
                "bucket_key_enabled": obj.get("BucketKeyEnabled", False),
            }
        finally:
            self.client.delete_object(Bucket=self.bucket, Key=key)


def get_storage() -> DocumentStorage:
    """Return the app-wide storage client (created lazily, boto3 clients are thread-safe)."""
    storage = current_app.extensions.get("dms_storage")
    if storage is None:
        cfg = current_app.config
        storage = DocumentStorage(
            bucket=cfg["S3_BUCKET"],
            kms_key_arn=cfg["KMS_KEY_ARN"],
            region=cfg["AWS_REGION"],
            endpoint_url=cfg.get("S3_ENDPOINT_URL"),
            url_expiry=cfg["PRESIGNED_URL_EXPIRY"],
        )
        current_app.extensions["dms_storage"] = storage
    return storage
