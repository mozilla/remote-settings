import functools
import os
import random
import time
from typing import Callable, Tuple

import pytest
import requests
from kinto_http import Client, KintoException
from kinto_http.patch_type import JSONPatch
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


class RemoteSettingsClient(Client):
    def fetch_changeset(self, **kwargs) -> list[dict]:
        """
        Fetch from `/changeset` endpoint introduced by the kinto-remote-settings plugin.
        """
        bucket = self.bucket_name
        collection = self.collection_name
        endpoint = f"/buckets/{bucket}/collections/{collection}/changeset"
        kwargs.setdefault("_expected", random.randint(999999000000, 999999999999))
        body, _ = self.session.request("get", endpoint, params=kwargs)
        return body


DEFAULT_WRITER_SERVER = os.getenv(
    "WRITER_SERVER", os.getenv("SERVER", "http://localhost:8888/v1")
)
DEFAULT_GIT_READER_SERVER = os.getenv("GIT_READER_SERVER", "http://localhost:8888/v2")
DEFAULT_SETUP_AUTH = os.getenv("SETUP_AUTH", "user:pass")
DEFAULT_EDITOR_AUTH = os.getenv("EDITOR_AUTH", "editor:pass")
DEFAULT_REVIEWER_AUTH = os.getenv("REVIEWER_AUTH", "reviewer:pass")
DEFAULT_MAIL_DIR = os.getenv("MAIL_DIR", "mail")
DEFAULT_SLACK_DIR = os.getenv("SLACK_DIR", "")
DEFAULT_HEARTBEAT_TIMEOUT = int(os.getenv("HEARTBEAT_TIMEOUT", "120"))


Auth = Tuple[str, str]
ClientFactory = Callable[[Auth], RemoteSettingsClient]


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "readonly: test only reads from the server, and does not require "
        "editor/reviewer credentials.",
    )


def pytest_addoption(parser):
    parser.addoption(
        "--writer-server",
        action="store",
        default=DEFAULT_WRITER_SERVER,
        help="Kinto writer server (in form 'http(s)://<host>:<port>/v1')",
    )
    parser.addoption(
        "--git-reader-server",
        action="store",
        default=DEFAULT_GIT_READER_SERVER,
        help="Git reader server (in form 'http(s)://<host>:<port>/v2')",
    )
    parser.addoption(
        "--setup-auth",
        action="store",
        default=DEFAULT_SETUP_AUTH,
        help="Basic authentication for server setup",
    )
    parser.addoption(
        "--editor-auth",
        action="store",
        default=DEFAULT_EDITOR_AUTH,
        help="Basic authentication for editor",
    )
    parser.addoption(
        "--reviewer-auth",
        action="store",
        default=DEFAULT_REVIEWER_AUTH,
        help="Basic authentication for reviewer",
    )
    parser.addoption(
        "--mail-dir",
        action="store",
        default=DEFAULT_MAIL_DIR,
        help="Directory of debug email files (from server). Set as empty "
        "string to disable email tests. Should be disabled for browser/integration "
        "tests",
    )
    parser.addoption(
        "--slack-dir",
        action="store",
        default=DEFAULT_SLACK_DIR,
        help="Directory where kinto-slack writes notification files (slack.debug_dir). "
        "Set as empty string to disable Slack tests.",
    )


@pytest.fixture(scope="session")
def writer_server(request) -> str:
    return request.config.getoption("--writer-server")


@pytest.fixture(scope="session")
def git_reader_server(request) -> str:
    return request.config.getoption("--git-reader-server")


@pytest.fixture(scope="session")
def setup_auth(request) -> Auth | None:
    auth = request.config.getoption("--setup-auth")
    if not auth:
        return None
    return tuple(request.config.getoption("--setup-auth").split(":"))


@pytest.fixture(scope="session")
def editor_auth(request) -> Auth:
    return tuple(request.config.getoption("--editor-auth").split(":"))


@pytest.fixture(scope="session")
def reviewer_auth(request) -> Auth:
    return tuple(request.config.getoption("--reviewer-auth").split(":"))


@pytest.fixture(scope="session")
def source_bucket(request) -> str:
    return "main-workspace"


@pytest.fixture(scope="session")
def source_collection(request) -> str:
    return "integration-tests"


@pytest.fixture(scope="session")
def preview_bucket(request) -> str:
    return "main-preview"


@pytest.fixture(scope="session")
def server_config(browser, writer_server) -> dict:
    resp = browser.new_context().request.get(writer_server)
    return resp.json()


@pytest.fixture(scope="session")
def to_review_enabled(server_config) -> bool:
    return server_config["capabilities"]["signer"]["to_review_enabled"]


@pytest.fixture(scope="session")
def mail_dir(request) -> str:
    directory = request.config.getoption("--mail-dir")
    if not directory:
        pytest.skip("MAIL_DIR set to empty string. Skipping email test.")
    return directory


@pytest.fixture(scope="session")
def slack_dir(request) -> str:
    directory = request.config.getoption("--slack-dir")
    if not directory:
        pytest.skip("SLACK_DIR not set. Skipping Slack test.")
    os.makedirs(directory, exist_ok=True)
    return directory


@pytest.fixture(scope="session")
def request_session(writer_server) -> requests.Session:
    session = requests.Session()
    retries = Retry(total=5, backoff_factor=0.1, status_forcelist=[500, 502, 503, 504])
    session.mount(
        f"{writer_server.split('://')[0]}://", HTTPAdapter(max_retries=retries)
    )
    session.request = functools.partial(session.request, timeout=30)  # ty: ignore[invalid-assignment]
    return session


@pytest.fixture(scope="session")
def make_client(
    _wait_for_heartbeats,
    writer_server: str,
    source_bucket: str,
    source_collection: str,
    request_session: requests.Session,
) -> ClientFactory:
    """Factory as fixture for creating a RemoteSettings Client used for tests.

    Args:
        writer_server (str): Kinto writer server (in form 'http(s)://<host>:<port>/v1')
        source_bucket (str): Source bucket
        source_collection (str): Source collection

    Returns:
        RemoteSettingsClient: RemoteSettingsClient
    """

    def _make_client(auth: Auth) -> RemoteSettingsClient:
        if auth:
            create_user(request_session, writer_server, auth)

        return RemoteSettingsClient(
            server_url=writer_server,
            auth=auth,
            bucket=source_bucket,
            collection=source_collection,
            retry=5,
        )

    return _make_client


@pytest.fixture(scope="session")
def setup_client(setup_auth, make_client) -> RemoteSettingsClient | None:
    if setup_auth:
        return make_client(setup_auth)
    return None


@pytest.fixture(scope="session")
def editor_client(editor_auth, make_client) -> RemoteSettingsClient:
    return make_client(editor_auth)


@pytest.fixture(scope="session")
def reviewer_client(reviewer_auth, make_client) -> RemoteSettingsClient:
    return make_client(reviewer_auth)


@pytest.fixture(scope="session")
def anonymous_client(make_client) -> RemoteSettingsClient:
    return make_client(tuple())


@pytest.fixture(scope="session", autouse=True)
def _wait_for_heartbeats(writer_server, git_reader_server):
    deadline = time.monotonic() + DEFAULT_HEARTBEAT_TIMEOUT
    for base_url in (writer_server, git_reader_server):
        url = f"{base_url}/__heartbeat__"
        while True:
            try:
                resp = requests.get(url, timeout=5)
                if resp.ok:
                    break
                details = f"{resp.status_code} {resp.text}"
            except requests.RequestException as e:
                details = str(e)
            if time.monotonic() >= deadline:
                pytest.exit(
                    f"{url} not healthy after {DEFAULT_HEARTBEAT_TIMEOUT}s: {details}",
                    returncode=1,
                )
            time.sleep(1)


@pytest.fixture(scope="session", autouse=True)
def _setup_server(
    request,
    setup_client,
):
    if not setup_client:
        return

    # Requested lazily, since creating them can create users on the server.
    editor_client = request.getfixturevalue("editor_client")
    reviewer_client = request.getfixturevalue("reviewer_client")

    setup_client.create_bucket(
        permissions={
            "collection:create": ["system.Authenticated"],
        },
        if_not_exists=True,
    )

    setup_client.create_collection(
        if_not_exists=True,
        data={
            "attachment": {"enabled": True, "required": True},
            "cache_expires": 0,
            "displayFields": ["title", "attachment.filename"],
            "id": "integration-tests",
            "schema": {
                "description": "Integration test data",
                "properties": {
                    "attachment": {
                        "additionalProperties": False,
                        "description": "Information about the attached file.",
                        "properties": {
                            "filename": {"title": "Filename", "type": "string"},
                            "hash": {"title": "Hash", "type": "string"},
                            "location": {"title": "URL", "type": "string"},
                            "mimetype": {"title": "MIME type", "type": "string"},
                            "original": {
                                "additionalProperties": False,
                                "properties": {
                                    "filename": {"title": "Filename", "type": "string"},
                                    "hash": {"title": "Hash", "type": "string"},
                                    "mimetype": {
                                        "title": "MIME type",
                                        "type": "string",
                                    },
                                    "size": {"title": "Size (bytes)", "type": "number"},
                                },
                                "title": "Pre-gzipped file",
                                "type": "object",
                            },
                            "size": {"title": "Size (bytes)", "type": "number"},
                        },
                        "title": "The attachment itself",
                        "type": "object",
                    },
                    "title": {
                        "description": "Some text title",
                        "title": "Title",
                        "type": "string",
                    },
                },
                "type": "object",
            },
            "sort": "-last_modified",
            "uiSchema": {},
        },
    )

    editor_id = (editor_client.server_info())["user"]["id"]
    data = JSONPatch([{"op": "add", "path": "/data/members/0", "value": editor_id}])
    setup_client.patch_group(id=f"{setup_client.collection_name}-editors", changes=data)

    reviewer_id = (reviewer_client.server_info())["user"]["id"]
    data = JSONPatch([{"op": "add", "path": "/data/members/0", "value": reviewer_id}])
    setup_client.patch_group(
        id=f"{setup_client.collection_name}-reviewers", changes=data
    )


@pytest.fixture(autouse=True)
def _flush_default_collection(
    request,
    editor_auth: Auth,
):
    if request.node.get_closest_marker("readonly"):
        return

    editor_client = request.getfixturevalue("editor_client")
    try:
        editor_client.delete_records()
    except KintoException as e:
        # in the case where a user doesn't have permissions to delete
        print(e)


def create_user(request_session: requests.Session, server: str, auth: Auth):
    # check if user already exists before creating
    r = request_session.get(server, auth=auth)
    if "user" not in r.json():
        assert request_session.put(
            f"{server}/accounts/{auth[0]}",
            json={"data": {"password": auth[1]}},
        )


def signed_resource(client):
    bid, cid = client.bucket_name, client.collection_name
    signer_resources = (client.server_info())["capabilities"]["signer"]["resources"]
    signed_resource = [
        r
        for r in signer_resources
        if r["source"]["bucket"] == bid and r["source"]["collection"] == cid
    ]
    if len(signed_resource) == 0:
        # Not explicitly configured. Check if configured at bucket level.
        signed_resource = [
            r
            for r in signer_resources
            if r["source"]["bucket"] == bid and r["source"]["collection"] is None
        ]

    assert signed_resource, (
        f"{source_bucket}/{source_collection} not configured to be signed"
    )
    return signed_resource[0]
