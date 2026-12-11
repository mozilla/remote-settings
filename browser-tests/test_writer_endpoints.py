import requests
from playwright.sync_api import Browser, BrowserContext

from .conftest import Auth, RemoteSettingsClient
from .utils import create_extra_headers


def test_heartbeat(writer_server: str, context: BrowserContext) -> None:
    resp = context.request.get(f"{writer_server}/__heartbeat__")
    assert resp.status == 200, resp.text()


def test_config(server_config: dict, to_review_enabled: bool) -> None:
    assert server_config["project_name"]
    assert server_config["project_version"]
    assert server_config["http_api_version"]
    assert server_config["url"]
    assert "prometheus" in server_config["capabilities"]
    assert to_review_enabled == ("dev" not in server_config["project_name"].lower())


def test_broadcasts(writer_server: str, context: BrowserContext) -> None:
    resp = context.request.get(f"{writer_server}/__broadcasts__")
    assert resp.status == 200
    assert "remote-settings/monitor_changes" in resp.json()["broadcasts"]


def test_attachment_download(
    server_config: dict, context: BrowserContext, editor_client: RemoteSettingsClient
) -> None:
    record_id = "attachment-download"
    editor_client.create_record(data={"id": record_id, "title": "val"})
    editor_client.add_attachment(id=record_id, filepath="kinto-logo.svg")
    attachment = editor_client.get_record(id=record_id)["data"]["attachment"]

    base_url = server_config["capabilities"]["attachments"]["base_url"]
    resp = context.request.get(f"{base_url}{attachment['location']}")
    assert resp.status == 200
    with open("kinto-logo.svg", "rb") as f:
        assert resp.body() == f.read()


def test_prometheus_collection(
    request_session: requests.Session,
    writer_server: str,
    editor_client: RemoteSettingsClient,
) -> None:
    editor_client.server_info()  # This will authenticate user.

    r = request_session.get(f"{writer_server}/__metrics__")

    assert '_authentication_account_seconds_count{method="callback"}' in r.text

    # Make sure that the metrics are not duplicated (eg. definitions etc.)
    all_lines = r.text.splitlines()
    unique_lines = set(all_lines)
    assert len(unique_lines) == len(all_lines)


def test_permissions_endpoint(
    writer_server: str,
    editor_auth: Auth,
    reviewer_auth: Auth,
    source_bucket: str,
    source_collection: str,
    browser: Browser,
) -> None:
    for user in (editor_auth, reviewer_auth):
        context = browser.new_context(
            base_url=writer_server,
            extra_http_headers=create_extra_headers(user[0], user[1]),
        )
        resp = context.request.get("/permissions")
        assert resp.status == 200
        permissions = resp.json()["data"]
        collection_perms = next(
            e["permissions"]
            for e in permissions
            if e["resource_name"] == "collection"
            and e["bucket_id"] == source_bucket
            and e["collection_id"] == source_collection
        )
        assert "write" in collection_perms
