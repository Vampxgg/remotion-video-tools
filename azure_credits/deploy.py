"""Publish a versioned package to the existing credit apps. Run python -m azure_credits.deploy audit|view."""

import argparse
import hashlib
import io
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

import requests
from azure.identity import AzureCliCredential
from azure.storage.blob import BlobServiceClient

SUBSCRIPTION = "a6dfdf96-3081-4996-bd76-7e07d8ea63b0"
ARM = "https://management.azure.com"
GROUP = f"{ARM}/subscriptions/{SUBSCRIPTION}/resourceGroups/x-pilot/providers"
ROOT = Path(__file__).parent
FILES = {
    "audit": ["job.py", "collect.py", "engine.py"],
    "view": ["web.py", "report.html"],
}


def package(mode: str, dependencies: Path) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in ("host.json", "function_app.py"):
            archive.write(ROOT / name, name)
        for name in ["__init__.py", "storage.py"] + FILES[mode]:
            archive.write(ROOT / name, "azure_credits/" + name)
        for path in sorted(dependencies.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                archive.write(
                    path,
                    ".python_packages/lib/site-packages/"
                    + path.relative_to(dependencies).as_posix(),
                )
    return output.getvalue()


def publish(mode: str, data: bytes) -> None:
    credential = AzureCliCredential(subscription=SUBSCRIPTION)

    def request(path: str, method="GET", body=None, version="2023-12-01"):
        token = credential.get_token(ARM + "/.default").token
        response = requests.request(
            method,
            GROUP + path + "?api-version=" + version,
            json=body,
            headers={"Authorization": "Bearer " + token},
            timeout=60,
        )
        response.raise_for_status()
        return response.json() if response.content else {}

    app = "/Microsoft.Web/sites/xpilot-credit-" + mode
    if request(app)["tags"].get("purpose") != "xpilot-credit-audit":
        raise RuntimeError("Unexpected deployment target")
    settings = request(app + "/config/appsettings/list", "POST")["properties"]
    if settings["CREDIT_MODE"] != mode:
        raise RuntimeError("Unexpected app mode")
    key = request(
        "/Microsoft.Storage/storageAccounts/xpilotcostexport/listKeys",
        "POST",
        version="2023-05-01",
    )["keys"][0]["value"]
    service = BlobServiceClient(
        "https://xpilotcostexport.blob.core.windows.net", credential=key
    )
    name = mode + "-" + hashlib.sha256(data).hexdigest()[:16] + ".zip"
    blob = service.get_blob_client("credit-packages", name)
    if not blob.exists():
        blob.upload_blob(data, overwrite=False)
    settings["WEBSITE_RUN_FROM_PACKAGE"] = blob.url
    request(app + "/config/appsettings", "PUT", {"properties": settings})
    for attempt in range(6):
        time.sleep(12)
        try:
            request(app + "/syncfunctiontriggers", "POST")
            funcs = request(app + "/functions")["value"]
            if funcs:
                print(name, [item["name"] for item in funcs])
                return
        except requests.RequestException:
            if attempt == 5:
                raise
    raise RuntimeError("Check trigger registration")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=list(FILES))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--target",
                tmp,
                "--python-version",
                "3.12",
                "--python-platform",
                "x86_64-manylinux_2_28",
                "--only-binary",
                ":all:",
                "-r",
                str(ROOT / "requirements.txt"),
            ],
            check=True,
        )
        publish(args.mode, package(args.mode, Path(tmp)))
