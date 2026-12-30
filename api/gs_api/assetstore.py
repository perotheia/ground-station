"""The depot's assets of ONE fleet, in the station's store (theia-depot's docs/depot.md).

    theia-depot/<fleet>/<kind>/<name>/<version>/<machine>/asset.json, and the files that it names

The client is made for one fleet (fleetbind.the_fleet: the caller's) and every key it makes begins with that fleet. An
asset is there when its asset.json is: that is written last and deleted first. gs-depot (the repository theia-depot) reads the same.
"""
from __future__ import annotations

import contextlib
import json
from typing import BinaryIO

from fastapi import HTTPException

from . import fleetbind
from .assetform import place
from .settings import Settings


@contextlib.contextmanager
def _answering():
    from botocore.exceptions import BotoCoreError, ClientError
    from boto3.exceptions import Boto3Error
    try:
        yield
    except (BotoCoreError, ClientError, Boto3Error) as e:
        raise HTTPException(status_code=503, detail=f"the station's store does not answer: {type(e).__name__}") from None


class AssetStore:
    def __init__(self, s: Settings, fleet: str):
        import boto3  # noqa: PLC0415 — as clients.py, the heavy import apart
        from botocore.config import Config
        self.fleet, self._bucket = fleet, s.s3_depot_bucket
        self._s3 = boto3.client("s3", endpoint_url=s.s3_endpoint, aws_access_key_id=s.s3_access_key,
                                aws_secret_access_key=s.s3_secret_key, region_name="us-east-1",
                                config=Config(signature_version="s3v4", connect_timeout=5, read_timeout=300))

    def _keys(self, prefix: str) -> list[str]:
        pages = self._s3.get_paginator("list_objects_v2").paginate(Bucket=self._bucket, Prefix=f"{self.fleet}/{prefix}")
        return [o["Key"] for page in pages for o in page.get("Contents", [])]

    def _read(self, key: str) -> dict:
        return json.loads(self._s3.get_object(Bucket=self._bucket, Key=key)["Body"].read())

    def all(self, prefix: str = "") -> list[dict]:
        """The assets under KIND/ or KIND/NAME/, or all of the fleet's."""
        with _answering():
            return [self._read(k) for k in self._keys(prefix) if k.endswith("/asset.json")]

    def get(self, kind: str, name: str, version: str, machine: str) -> dict | None:
        from botocore.exceptions import ClientError
        with _answering():
            try:
                return self._read(f"{self.fleet}/{kind}/{name}/{version}/{machine}/asset.json")
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                    return None
                raise

    def write(self, asset: dict) -> None:
        with _answering():
            self._s3.put_object(Bucket=self._bucket, Key=self._key(asset, "asset.json"), Body=json.dumps(asset, indent=1).encode(),
                                ContentType="application/json")

    def lay(self, asset: dict, file: str, data: BinaryIO) -> None:
        from boto3.s3.transfer import TransferConfig
        data.seek(0)
        with _answering():
            # a piece at a time: ten at once, as it does by itself, are 80 MB of memory
            self._s3.upload_fileobj(data, self._bucket, self._key(asset, file), ExtraArgs={"ContentType": "application/octet-stream"},
                                    Config=TransferConfig(use_threads=False, multipart_chunksize=16 << 20))

    def remove(self, asset: dict) -> None:
        with _answering():
            self._s3.delete_object(Bucket=self._bucket, Key=self._key(asset, "asset.json"))
            for key in self._keys(place(asset) + "/"):
                self._s3.delete_object(Bucket=self._bucket, Key=key)

    def _key(self, asset: dict, file: str) -> str:
        return f"{self.fleet}/{place(asset)}/{file}"


def depot(s: Settings, named: str = "") -> AssetStore:
    """The assets of the fleet that this call is for: the one way to them."""
    return AssetStore(s, fleetbind.the_fleet(named))
