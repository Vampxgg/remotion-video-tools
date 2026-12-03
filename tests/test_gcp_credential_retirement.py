import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from utils import gcp_credentials as auth
from utils import gcp_project_pool as pool


RETIRED = [f"videomaker-endpoint-{index}" for index in range(1, 6)]


@pytest.fixture(autouse=True)
def isolate_credentials(monkeypatch):
    monkeypatch.setattr(auth._settings, "GCP_DISABLED_PROJECTS", ",".join(RETIRED))
    monkeypatch.setattr(auth._settings, "GCP_PROJECT_ID", "active-project")
    monkeypatch.setattr(auth, "_credentials", None)
    monkeypatch.setattr(auth, "_gcs_credentials", None)


def credentials(project, *, valid=False):
    return SimpleNamespace(
        project_id=project,
        service_account_email=f"uploader@{project}.iam.gserviceaccount.com",
        valid=valid,
        token="test-token",
        refresh=Mock(),
    )


def test_pool_excludes_all_retired_projects():
    projects = pool._parse_projects([
        {"project_id": project, "credentials_file": "unused.json"}
        for project in RETIRED + ["active-project"]
    ], 5)
    assert [project.project_id for project in projects] == ["active-project"]


@pytest.mark.parametrize("project", RETIRED)
def test_global_fallback_rejected_before_loading(monkeypatch, project):
    monkeypatch.setattr(auth._settings, "GCP_PROJECT_ID", project)
    loader = Mock(side_effect=AssertionError("must not load retired credentials"))
    monkeypatch.setattr(auth, "_load_credentials", loader)
    with pytest.raises(RuntimeError, match="is disabled"):
        auth._refresh_token()
    loader.assert_not_called()


@pytest.mark.parametrize("project", RETIRED)
@pytest.mark.parametrize("valid", [False, True])
def test_cached_retired_credentials_are_not_refreshed_or_returned(monkeypatch, project, valid):
    creds = credentials(project, valid=valid)
    monkeypatch.setattr(auth, "_credentials", creds)
    monkeypatch.setattr(auth, "_gcs_credentials", creds)
    runtime = pool.GcpProjectRuntime("alias", "active-project", "unused.json")
    runtime._credentials = creds
    for get_token in (auth._refresh_token, auth._refresh_gcs_token, runtime._refresh_token):
        with pytest.raises(RuntimeError, match="is disabled"):
            get_token()
    creds.refresh.assert_not_called()


def test_account_identity_cannot_be_hidden_by_project_alias():
    creds = credentials(RETIRED[0])
    creds.project_id = "alias"
    with pytest.raises(RuntimeError, match="is disabled"):
        auth.ensure_credentials_enabled(creds)


def test_dedicated_storage_works_with_disabled_generation_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(auth._settings, "GCP_PROJECT_ID", RETIRED[2])
    path = tmp_path / "storage.json"
    path.write_text("{}")
    monkeypatch.setattr(auth._settings, "GCS_CREDENTIALS_FILE", str(path))
    creds = credentials("x-pilot-469902")
    monkeypatch.setattr(auth.service_account.Credentials, "from_service_account_file", Mock(return_value=creds))
    monkeypatch.setattr(auth, "_build_auth_request", Mock(return_value=object()))
    assert auth._refresh_gcs_token() == "test-token"
    creds.refresh.assert_called_once()


def test_storage_fallback_does_not_reenable_disabled_global_account(monkeypatch):
    monkeypatch.setattr(auth._settings, "GCS_CREDENTIALS_FILE", "")
    monkeypatch.setattr(auth._settings, "GCP_PROJECT_ID", RETIRED[2])
    with pytest.raises(RuntimeError, match="is disabled"):
        auth._refresh_gcs_token()


def test_adc_retired_account_is_rejected(monkeypatch):
    monkeypatch.setattr(auth._settings, "GCP_CREDENTIALS_FILE", "")
    creds = credentials(RETIRED[1])
    monkeypatch.setattr(auth.google.auth, "default", Mock(return_value=(creds, RETIRED[1])))
    with pytest.raises(RuntimeError, match="is disabled"):
        auth._refresh_token()
    creds.refresh.assert_not_called()


def test_azure_storage_upload_and_reference_download_use_dedicated_account(monkeypatch):
    from api import cre_image_azure as azure

    monkeypatch.setattr(auth._settings, "GCP_PROJECT_ID", RETIRED[2])
    monkeypatch.setattr(auth, "_gcs_credentials", credentials("x-pilot-469902", valid=True))
    requests = []

    def handle(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer test-token"
        return httpx.Response(200, content=b"test-image", headers={"content-type": "image/png"})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            monkeypatch.setattr(azure, "gcs_client", client)
            url = await azure.upload_to_gcs(b"test-image", "image/png")
            assert url.startswith(azure.GCS_PUBLIC_URL_PREFIX)
            result = await azure._reference_to_file(azure.ReferenceImageInput(gs_uri="gs://test-bucket/ref.png"))
            assert result[1] == b"test-image"

    asyncio.run(exercise())
    assert [request.method for request in requests] == ["POST", "GET"]
