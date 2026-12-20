import json
from functools import lru_cache

from azure.core.exceptions import ResourceNotFoundError
from azure.identity import ManagedIdentityCredential
from azure.storage.blob import BlobServiceClient


@lru_cache
def identity():
    return ManagedIdentityCredential()


@lru_cache
def container():
    return BlobServiceClient(
        "https://xpilotcostexport.blob.core.windows.net",
        credential=identity(),
        retry_total=2,
    ).get_container_client("credit-reports")


def read(key: str):
    try:
        return json.loads(container().download_blob(key + ".json").readall())
    except ResourceNotFoundError:
        return None


def write(key: str, value: dict):
    data = json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()
    container().upload_blob(key + ".json", data, overwrite=True)
