"""One verified ANL cycle. Default invocation is entirely offline."""

import argparse
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from archive import cleanup_expired, digest, package, publish, validate_index, SLOTS
from source import validate_cycle

PREFIX = "analysis/gfs025/v1/"
BUCKET = "ewins-anl-tiles-wnam"


def connect():
    account = os.environ["ANL_R2_ACCOUNT_ID"]
    if os.environ["ANL_R2_BUCKET"] != BUCKET or not re.fullmatch("[0-9a-f]{32}", account):
        raise ValueError("incorrect ANL destination")
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3", region_name="auto", endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["ANL_R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["ANL_R2_SECRET_ACCESS_KEY"],
        config=Config(
            signature_version="s3v4", retries={"total_max_attempts": 1},
            connect_timeout=12, read_timeout=35, request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


class CycleStore:
    """Use one instance per publication. The index is the only mutable object."""

    def __init__(self, client):
        self.client = client
        self.writes = 0
        self.objects = {}
        # Account for all objects in the dedicated bucket, but only modify ANL keys.
        self.other_bytes = 0
        pages = client.get_paginator("list_objects_v2").paginate(Bucket=BUCKET)
        total = 0
        for page in pages:
            for row in page.get("Contents", []):
                total += 1
                if total > 10_000:
                    raise ValueError("unexpected ANL inventory")
                if not row["Key"].startswith(PREFIX):
                    self.other_bytes += row["Size"]
                    continue
                self.objects[row["Key"][len(PREFIX):]] = row["Size"]

    def location(self, key):
        if key != "index.json" and not re.fullmatch(
            r"runs/[0-9]{10}/[a-f0-9]{64}/(?:manifest\.json|[a-z0-9-]+\.(?:pmtiles|wind\.f32\.gz))", key
        ):
            raise ValueError("unrecognized ANL path")
        return dict(Bucket=BUCKET, Key=PREFIX + key)

    def remaining(self):
        return 64 - self.writes

    def size(self):
        return self.other_bytes + sum(self.objects.values())

    def keys(self):
        return tuple(self.objects)

    def read(self, key):
        return self.client.get_object(**self.location(key))["Body"].read()

    def index(self):
        if "index.json" not in self.objects:
            return {}, None
        res = self.client.get_object(**self.location("index.json"))
        data = json.loads(res["Body"].read())
        entries = data["cycles"]
        validate_index(entries)
        if data["schema"] != 1 or max(entries) != data["latest"] or not res["ETag"]:
            raise ValueError("invalid ANL index")
        return entries, res["ETag"]

    def matches(self, key, sha, length):
        if key not in self.objects:
            return False
        if self.objects[key] != length or digest(self.read(key)) != sha:
            raise ValueError("existing ANL object changed")
        return True

    def put(self, key, body, **condition):
        if self.remaining() < 1:
            raise ValueError("ANL write limit")
        self.writes += 1
        self.client.put_object(**self.location(key), Body=body, **condition)
        self.objects[key] = len(body)
        self.matches(key, digest(body), len(body))

    def create(self, key, body):
        self.put(key, body, IfNoneMatch="*")

    def commit(self, body, etag):
        if etag:
            self.put("index.json", body, IfMatch=etag)
        else:
            self.create("index.json", body)

    def retire(self, key):
        if not key.startswith("runs/") or key not in self.objects:
            raise ValueError("unsafe retirement")
        self.client.delete_object(**self.location(key))
        del self.objects[key]


def main(args=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--publish-cycle", metavar="YYYYMMDDHH", help="explicitly publish this UTC cycle")
    opts = parser.parse_args(args)
    data = package(opts.folder)
    cycle = data["cycle"]
    print(cycle, len(data["products"]), "products", sum(p["bytes"] for p in data["products"]), "bytes")
    if not opts.publish_cycle:
        print("Offline verification only")
        return
    age = datetime.now(timezone.utc).replace(tzinfo=None) - validate_cycle(cycle)
    if opts.publish_cycle != cycle or not timedelta(0) <= age < timedelta(hours=6 * SLOTS):
        raise ValueError("cycle mismatch or outside retention window")
    store = CycleStore(connect())
    # Finish previously interrupted retirements first. A failed delete stops new writes.
    removed = cleanup_expired(store)
    created = publish(store, opts.folder)
    removed += cleanup_expired(store)
    print("New products", created, "expired objects", removed, "writes", store.writes)


if __name__ == "__main__":
    main()
