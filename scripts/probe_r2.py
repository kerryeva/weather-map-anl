"""Single-use private R2 probe. Limited to a newly allocated test prefix."""

import json
import os
import re
import sys
import uuid
from pathlib import Path

from archive import digest, object_key, publish


class Probe:
    def __init__(self):
        import boto3
        from botocore.config import Config

        self.bucket = os.environ["ANL_R2_BUCKET"]
        account = os.environ["ANL_R2_ACCOUNT_ID"]
        if self.bucket != "ewins-anl-tiles-wnam" or not re.fullmatch("[0-9a-f]{32}", account):
            raise ValueError("incorrect ANL configuration")
        self.client = boto3.client(
            "s3",
            endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
            region_name="auto",
            aws_access_key_id=os.environ["ANL_R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["ANL_R2_SECRET_ACCESS_KEY"],
            config=Config(
                signature_version="s3v4",
                retries={"total_max_attempts": 1},
                connect_timeout=12,
                read_timeout=35,
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )
        self.prefix = "experiments/gfs025/" + uuid.uuid4().hex + "/"
        self.owned = {}
        self.writes = 0

    def location(self, key):
        if not re.fullmatch(r"[a-z0-9./-]+", key) or ".." in key or key.startswith("/"):
            raise ValueError("invalid path")
        return dict(Bucket=self.bucket, Key=self.prefix + key)

    def remaining(self):
        return 64 - self.writes

    def size(self):
        return sum(len(b) for b in self.owned.values())

    def put(self, key, body, **condition):
        if self.remaining() < 1 or self.size() + len(body) > 245_000_000:
            raise ValueError("probe cap")
        self.writes += 1
        self.client.put_object(
            **self.location(key), Body=body, Metadata={"sha256": digest(body)}, **condition
        )
        self.owned[key] = body

    def create(self, key, body):
        self.put(key, body, IfNoneMatch="*")
        if not self.matches(key, digest(body), len(body)):
            raise ValueError("write not verified")

    def matches(self, key, sha, length):
        if key not in self.owned:
            return False
        headers = self.client.head_object(**self.location(key))
        if headers["ContentLength"] != length or headers["Metadata"].get("sha256") != sha:
            raise ValueError("object changed")
        return True

    def read(self, key):
        return self.client.get_object(**self.location(key))["Body"].read()

    def index(self):
        if "index.json" not in self.owned:
            return {}, None
        r = self.client.get_object(**self.location("index.json"))
        return json.loads(r["Body"].read())["cycles"], r["ETag"]

    def commit(self, body, etag):
        if etag:
            self.put("index.json", body, IfMatch=etag)
        else:
            self.create("index.json", body)

    def check(self, folder):
        if publish(self, folder, False) != 43:
            raise ValueError("wrong initial count")
        if self.index() != ({}, None) or self.writes != 43:
            raise ValueError("incomplete cycle was exposed")
        if publish(self, folder) != 4:
            raise ValueError("wrong backfill count")
        written = self.writes
        if publish(self, folder) != 0 or self.writes != written:
            raise ValueError("duplicate upload")
        entries, _ = self.index()
        (cycle,) = entries
        revision = entries[cycle]["revision"]
        body = self.read(f"runs/{cycle}/{revision}/manifest.json")
        if digest(body) != revision or written != 49:
            raise ValueError("wrong manifest or write count")
        manifest = json.loads(body)
        if len(manifest["products"]) != 47:
            raise ValueError("incomplete manifest")
        for p in manifest["products"]:
            key = object_key(cycle, p)
            if digest(self.read(key)) != p["sha256"]:
                raise ValueError("readback digest")
        sample = next(p for p in manifest["products"] if p["key"] == "tropopause-temp")
        key = object_key(cycle, sample)
        response = self.client.get_object(**self.location(key), Range="bytes=0-126")
        if (
            response["ResponseMetadata"]["HTTPStatusCode"] != 206
            or response.get("ContentRange") != f"bytes 0-126/{sample['bytes']}"
            or response["Body"].read() != self.owned[key][:127]
        ):
            raise ValueError("range validation")
        print("Cycle", cycle, "bytes", self.size(), "writes", written, "revision", revision, flush=True)
        print(
            "ANL: verified 43 + 4 products, repeat 0 uploads, 47 SHA-256 checks, HTTP 206",
            flush=True,
        )

    def cleanup(self):
        failed = 0
        for key in reversed(self.owned):
            try:
                self.client.delete_object(**self.location(key))
            except Exception:
                failed += 1
        result = self.client.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix, MaxKeys=1)
        if failed or result.get("Contents"):
            raise ValueError("cleanup incomplete")
        print("Probe prefix verified empty", flush=True)


if __name__ == "__main__":
    try:
        store = Probe()
        print("Probe prefix", store.prefix, flush=True)
        try:
            store.check(Path(sys.argv[1]))
        finally:
            store.cleanup()
    except Exception as exc:
        print(
            "Probe stopped:",
            type(exc).__name__,
            getattr(exc, "response", {}).get("Error", {}).get("Code", ""),
            flush=True,
        )
        sys.exit(1)
