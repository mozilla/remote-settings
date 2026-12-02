import json
import logging
import os
import shutil
import tempfile
from unittest import mock

import pygit2
import pytest
from app import (
    EXPECTED_BUCKETS,
    NO_GIT_ERROR,
    app_factory,
    get_repo,
    read_json_mozlz4,
    write_json_mozlz4,
)
from fastapi.testclient import TestClient
from sentry_sdk.integrations.logging import LoggingIntegration


def upsert_blobs(repo, items, base_tree=None):
    if isinstance(base_tree, pygit2.Oid):
        base_tree = repo[base_tree]
    root = repo.TreeBuilder(base_tree)

    def rec(b, parts, oid):
        if len(parts) == 1:
            if oid is None:
                # Deletion
                try:
                    b.remove(parts[0])
                except KeyError:  # pragma: no cover
                    pass
            else:
                b.insert(parts[0], oid, pygit2.GIT_FILEMODE_BLOB)
            return
        h, *t = parts
        e = b.get(h)
        sb = (
            repo.TreeBuilder(repo[e.id])
            if e and e.filemode == pygit2.GIT_FILEMODE_TREE
            else repo.TreeBuilder()
        )
        rec(sb, t, oid)
        b.insert(h, sb.write(), pygit2.GIT_FILEMODE_TREE)

    for path, data in items:
        if data is None:
            oid = None
        else:
            if isinstance(data, dict):
                data = json.dumps(data)
            if isinstance(data, str):
                data = data.encode()
            oid = repo.create_blob(data)
        rec(root, [p for p in path.strip("/").split("/") if p], oid)

    return root.write()


def empty_get_repo():
    return pygit2.Repository()


@pytest.fixture(scope="module")
def temp_dir():
    with tempfile.TemporaryDirectory() as td:
        yield td


@pytest.fixture(scope="module", autouse=True)
def fake_repo(temp_dir):
    author = pygit2.Signature("Test", "test@example.com", 1234567890)
    repo = pygit2.init_repository(temp_dir, bare=False, initial_head="v1/common")
    base_tree = repo.TreeBuilder().write()
    tree_oid = upsert_blobs(
        repo,
        items=[
            (
                "monitor-changes.json",
                {
                    "metadata": {},
                    "timestamp": 1759201028849,
                    "changes": [
                        {
                            "collection": "password-rules",
                            "bucket": "main",
                            "last_modified": 123456789,
                        },
                        {
                            "collection": "password-rules-preview",
                            "bucket": "main",
                            "last_modified": 113456788,
                        },
                        {
                            "collection": "empty",
                            "bucket": "main",
                            "last_modified": 135000000,
                        },
                        {
                            "collection": "intermediates",
                            "bucket": "security-state",
                            "last_modified": 123456788,
                        },
                    ],
                },
            ),
            (
                "broadcasts.json",
                {
                    "broadcasts": {
                        "remote-settings/monitor_changes": '"1759201028849"'
                    },
                    "code": 200,
                },
            ),
            (
                "server-info.json",
                {
                    "project_name": "Remote Settings PROD",
                    "project_docs": "https://remote-settings.readthedocs.io",
                    "capabilities": {
                        "attachments": {
                            "description": "Add file attachments to records",
                            "url": "https://github.com/Kinto/kinto-attachment/",
                            "version": "7.1.0",
                            "base_url": "https://firefox-settings-attachments.cdn.mozilla.net/",
                        },
                    },
                },
            ),
            (
                "cert-chains/a/b/cert.pem",
                "-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----\n".encode(),
            ),
            (
                "attachments/bundles/startup.json.mozlz4",
                "version https://git-lfs.github.com/spec/v1\n",
            ),
        ],
        base_tree=base_tree,
    )
    # Create a common branch with some data.
    # Server reads content from remote-tracking branches.
    common_oid = repo.create_commit(
        "refs/remotes/origin/v1/common", author, author, "Message", tree_oid, []
    )
    # Only the common branch is checked out locally (for LFS files).
    repo.create_reference("refs/heads/v1/common", common_oid)

    # Create a bucket branch with a collection and a record.
    base_tree = repo.TreeBuilder().write()
    tree_oid = upsert_blobs(
        repo,
        items=[
            (
                "password-rules/abc.json",
                {"id": "abc", "last_modified": 113456788, "foo": "baz"},
            ),
            (
                "password-rules/def.json",
                {"id": "def", "last_modified": 113456789, "pim": "pam"},
            ),
            (
                "password-rules-preview/abc.json",
                {"id": "abc", "last_modified": 113456788, "foo": "baz"},
            ),
            # Collection timestamp, more recent than any of the live records below.
            (
                "password-rules/timestamp",
                b"130000000",
            ),
            (
                "password-rules/metadata",
                {
                    "id": "password-rules",
                    "bucket": "main",
                    "signature": {"x5u": "https://autograph/a/b/cert.pem"},
                    "signatures": [
                        {"x5u": "https://autograph/a/b/cert.pem"},
                    ],
                },
            ),
            (
                "password-rules-preview/timestamp",
                b"113456788",
            ),
            (
                "password-rules-preview/metadata",
                {
                    "id": "password-rules-preview",
                    "bucket": "main",
                    "signature": {"x5u": "https://autograph/a/b/cert.pem"},
                    "signatures": [
                        {"x5u": "https://autograph/a/b/cert.pem"},
                    ],
                },
            ),
        ],
        base_tree=base_tree,
    )
    oid = repo.create_commit(
        "refs/remotes/origin/v1/buckets/main", author, author, "Message", tree_oid, []
    )

    # Create a new version of this collection.
    base_tree = repo[oid].tree
    tree_oid = upsert_blobs(
        repo,
        items=[
            (
                "password-rules/abc.json",
                {"id": "abc", "last_modified": 123456789, "foo": "bar"},
            ),
            (
                "password-rules/def.json",
                None,
            ),
            # Ledger of deleted records, one file per month.
            # Note that "abc" was deleted and created again since, and that
            # "ghi" was deleted twice within the same month.
            (
                "password-rules/tombstones/197001.txt",
                "100000000\tghi\n110000000\tdef\n110000000\tabc\n115000000\tghi\n",
            ),
            (
                "password-rules/tombstones/197002.txt",
                "130000000\tdef\n",
            ),
            # An unknown file
            (
                "password-rules/README.md",
                "Hellowww\n",
            ),
            # A collection without any record.
            (
                "empty/timestamp",
                b"135000000",
            ),
            (
                "empty/metadata",
                {
                    "id": "empty",
                    "bucket": "main",
                    "last_modified": 140000000,
                    "signature": {"x5u": "https://autograph/a/b/cert.pem"},
                    "signatures": [
                        {"x5u": "https://autograph/a/b/cert.pem"},
                    ],
                },
            ),
        ],
        base_tree=base_tree,
    )

    oid = repo.create_commit(
        "refs/remotes/origin/v1/buckets/main",
        author,
        author,
        "Message",
        tree_oid,
        [oid],
    )

    tree_oid = upsert_blobs(
        repo,
        items=[
            ("intermediates/timestamp", b"123456788"),
            (
                "intermediates/metadata",
                {
                    "id": "intermediates",
                    "bucket": "security-state",
                    "signature": {"x5u": "https://autograph/a/b/cert.pem"},
                },
            ),
        ],
        base_tree=repo.TreeBuilder().write(),
    )
    repo.create_commit(
        "refs/remotes/origin/v1/buckets/security-state",
        author,
        author,
        "Message",
        tree_oid,
        [],
    )

    # Create the remaining buckets branches to please heartbeat. They are left
    # empty.
    empty_oid = repo.create_commit(
        None, author, author, "Message", repo.TreeBuilder().write(), []
    )
    for bid in EXPECTED_BUCKETS:
        refname = f"refs/remotes/origin/v1/buckets/{bid}"
        if refname not in repo.references:
            repo.create_reference(refname, empty_oid)

    # Create some attachments.
    os.makedirs(f"{temp_dir}/attachments/bundles", exist_ok=True)
    for path in [
        "main-workspace/regions/world.geojson",
        "security-state/crlite/bloomfilter.bin",
        "security-state/intermediates/file.pem",
    ]:
        full_path = os.path.join(temp_dir, "attachments", path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as f:
            f.write(b"x" * 1000)

    return repo


@pytest.fixture(autouse=True)
def clear_settings_cache():
    from app import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def get_settings_override(temp_dir, monkeypatch):
    from app import Settings

    # we must patch GIT_REPO_PATH to something, or the set_default_headers middleware will throw an error
    monkeypatch.setenv("GIT_REPO_PATH", temp_dir)

    return lambda: Settings(self_contained=True, git_repo_path=temp_dir)


@pytest.fixture
def app(get_settings_override, monkeypatch):
    from app import app, get_settings

    app.dependency_overrides = {}
    app.dependency_overrides[get_settings] = get_settings_override
    return app


@pytest.fixture
def api_client(app):
    with TestClient(app=app, base_url="http://test") as client:
        yield client


def test_lbheartbeat(api_client):
    resp = api_client.get("/v2/__lbheartbeat__")
    assert resp.status_code == 200


def test_heartbeat(api_client, monkeypatch, fake_repo):
    monkeypatch.setenv("GIT_REPO_PATH", fake_repo.path)

    resp = api_client.get("/v2/__heartbeat__")
    assert resp.status_code == 200


def test_version(api_client):
    resp = api_client.get("/v2/__version__")
    assert resp.status_code == 200
    data = resp.json()
    assert data["version"] == "v0.0.0"


@pytest.fixture
def repo_copy(temp_dir, monkeypatch):
    # Copy the fake repo to a temp dir, in order to delete stuff in it.
    with tempfile.TemporaryDirectory() as td:
        shutil.copytree(temp_dir, td, dirs_exist_ok=True)
        monkeypatch.setenv("GIT_REPO_PATH", td)
        yield pygit2.init_repository(td)


@pytest.mark.parametrize(
    "missing_ref",
    [
        "refs/remotes/origin/v1/common",
        "refs/remotes/origin/v1/buckets/main",
        "refs/remotes/origin/v1/buckets/security-state",
    ],
)
def test_heartbeat_failing(api_client, repo_copy, missing_ref):
    repo_copy.references.delete(missing_ref)

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 500
    assert resp.json()["checks"]["git_repo_health"] == "error"


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        # Old export format
        ([("legacy/abc.json", {"id": "abc"})], "main/legacy"),
        # Missing metadata.
        ([("legacy/timestamp", b"42")], "main/legacy"),
        # Missing timestamp.
        ([("legacy/metadata", {"id": "legacy"})], "main/legacy"),
        # Collection is a file.
        ([("cid-as-file", b"not a folder")], "main/cid-as-file"),
        # Ledger is a file.
        (
            [("empty/tombstones", b"not a folder")],
            "main/empty/tombstones",
        ),
        # Ledger file without month.
        (
            [("password-rules/tombstones/2025.txt", "")],
            "main/password-rules/tombstones",
        ),
        # Ledger file with invalid month.
        (
            [("password-rules/tombstones/202513.txt", "")],
            "main/password-rules/tombstones",
        ),
        # Subfolder in ledger.
        (
            [("password-rules/tombstones/202501/a.txt", "")],
            "main/password-rules/tombstones",
        ),
    ],
)
def test_heartbeat_failing_malformed_collection_folder(
    api_client, repo_copy, items, expected
):
    author = pygit2.Signature("Test", "test@example.com")
    ref = repo_copy.lookup_reference("refs/remotes/origin/v1/buckets/main")
    parent = repo_copy[ref.target]
    tree_oid = upsert_blobs(repo_copy, items, base_tree=parent.tree)
    repo_copy.create_commit(ref.name, author, author, "Msg", tree_oid, [parent.id])

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 500
    assert expected in str(resp.json()["details"]["git_repo_health"])


@pytest.mark.parametrize(
    "items",
    [
        [("server-info.json", None)],
        [("monitor-changes.json", None)],
        [("broadcasts.json", None)],
        [("cert-chains", None)],
        [("attachments", None)],
        [("attachments/bundles/startup.json.mozlz4", None)],
        [("cert-chains", b"not a folder")],
    ],
)
def test_heartbeat_failing_common_branch_content(api_client, repo_copy, items):
    author = pygit2.Signature("Test", "test@example.com")
    parent = repo_copy.head.peel(pygit2.Commit)
    tree_oid = upsert_blobs(repo_copy, items, base_tree=parent.tree)
    repo_copy.create_commit("HEAD", author, author, "Msg", tree_oid, [parent.id])

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 500
    assert items[0][0] in str(resp.json()["details"]["git_repo_health"])


def edit_monitor_changes(repo, edit):
    author = pygit2.Signature("Test", "test@example.com")
    parent = repo.head.peel(pygit2.Commit)
    content = json.loads(parent.tree["monitor-changes.json"].data)
    edit(content["changes"])
    tree_oid = upsert_blobs(
        repo, [("monitor-changes.json", content)], base_tree=parent.tree
    )
    repo.create_commit("HEAD", author, author, "Msg", tree_oid, [parent.id])


def edit_main_bucket(repo, items):
    author = pygit2.Signature("Test", "test@example.com")
    ref = repo.lookup_reference("refs/remotes/origin/v1/buckets/main")
    parent = repo[ref.target]
    tree_oid = upsert_blobs(repo, items, base_tree=parent.tree)
    repo.create_commit(ref.name, author, author, "Msg", tree_oid, [parent.id])


def test_heartbeat_failing_monitored_collection_without_folder(api_client, repo_copy):
    edit_monitor_changes(
        repo_copy,
        lambda changes: changes.append(
            {"bucket": "main", "collection": "unknown", "last_modified": 42}
        ),
    )

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 500
    assert "without folder: ['main/unknown']" in str(resp.json()["details"])


def test_heartbeat_failing_collection_folder_not_monitored(api_client, repo_copy):
    edit_main_bucket(
        repo_copy,
        [("deleted/metadata", {"id": "deleted"}), ("deleted/timestamp", b"42")],
    )

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 500
    assert "not monitored: ['main/deleted']" in str(resp.json()["details"])


@pytest.mark.parametrize(
    "metadata",
    [
        # Certificate chain not exported.
        {"id": "empty", "signature": {"x5u": "https://autograph/unknown.pem"}},
        # Unsigned collection.
        {"id": "empty"},
    ],
)
def test_heartbeat_failing_missing_cert_chain(
    api_client, repo_copy, monkeypatch, metadata
):
    monkeypatch.setenv("SELF_CONTAINED", "true")
    edit_main_bucket(repo_copy, [("empty/metadata", metadata)])

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 500
    assert "certificate chains for: ['main/empty']" in str(resp.json()["details"])


def test_heartbeat_ignores_cert_chains_if_not_self_contained(api_client, repo_copy):
    edit_main_bucket(repo_copy, [("empty/metadata", {"id": "empty"})])

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 200


def test_heartbeat_failing_common_not_checked_out(api_client, repo_copy):
    repo_copy.references.delete("refs/heads/v1/common")

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 500
    assert resp.json()["checks"]["git_repo_health"] == "error"


def test_error_endpoint(caplog, app):
    with caplog.at_level(logging.ERROR):
        with TestClient(
            app=app, base_url="http://test", raise_server_exceptions=False
        ) as client:
            resp = client.get("/v2/__error__")
    assert resp.status_code == 500
    assert resp.json() == {
        "code": 500,
        "errno": 999,
        "error": "Internal Server Error",
        "message": "A programmatic error occurred, developers have been informed",
    }
    assert "This is a test exception from the /__error__ endpoint." in caplog.text


def test_bad_git_folder(api_client, monkeypatch):
    monkeypatch.setenv("GIT_REPO_PATH", "/tmp/does/not/exist")

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 500
    assert resp.json()["checks"]["git_repo_health"] == "error"


def test_lfs_pointer_found(api_client, temp_dir, monkeypatch):
    monkeypatch.setenv("GIT_REPO_PATH", temp_dir)
    monkeypatch.setenv("SELF_CONTAINED", "true")
    with open(f"{temp_dir}/attachments/bundles/startup.json.mozlz4", "wb") as f:
        f.write(b"version https://git-lfs.github.com/spec/v1\n")

    resp = api_client.get("/v2/__heartbeat__")

    assert resp.status_code == 500
    assert "git.health.0002" in resp.json()["details"]["git_repo_health"]["messages"]


def test_hello_view_redirects(api_client):
    resp = api_client.get("/", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["Location"] == "/v2/"

    resp = api_client.get("/v2", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["Location"] == "/v2/"


def test_hello_view(api_client):
    resp = api_client.get("/v2/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["project_version"] == "0.0.1"
    assert (
        data["capabilities"]["attachments"]["base_url"] == "http://test/v2/attachments/"
    )
    assert resp.headers["cache-control"] == "max-age=3600"


def test_hello_view_with_empty_attachments_base_url(app, temp_dir, api_client):
    from app import Settings, get_settings

    app.dependency_overrides[get_settings] = lambda: Settings(
        self_contained=True, git_repo_path=temp_dir, attachments_base_url=""
    )

    resp = api_client.get("/v2/")
    assert resp.status_code == 200
    data = resp.json()
    assert (
        data["capabilities"]["attachments"]["base_url"] == "http://test/v2/attachments/"
    )


def test_hello_supports_head(api_client):
    resp = api_client.head("/v2/")
    assert resp.status_code == 200


def test_hello_view_git_error(app, api_client):
    app.dependency_overrides[get_repo] = empty_get_repo
    resp = api_client.get("/v2/")

    assert resp.status_code == 503
    assert resp.json() == {
        "code": 503,
        "errno": 201,
        "error": "Service Unavailable",
        "message": NO_GIT_ERROR,
    }


def test_broadcast_view(api_client):
    resp = api_client.get("/v2/__broadcasts__")
    assert resp.status_code == 200
    data = resp.json()
    assert "remote-settings/monitor_changes" in data["broadcasts"]
    assert resp.headers["cache-control"] == "max-age=60"


def test_broadcast_supports_head(api_client):
    resp = api_client.head("/v2/__broadcasts__")
    assert resp.status_code == 200


def test_broadcast_view_git_error(app, api_client):
    app.dependency_overrides[get_repo] = empty_get_repo
    resp = api_client.get("/v2/__broadcasts__")

    assert resp.status_code == 200
    data = resp.json()
    assert data["broadcasts"] == {}


def test_monitor_changes_view(api_client):
    resp = api_client.get(
        "/v2/buckets/monitor/collections/changes/changeset?_expected=0"
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["changes"][0]["bucket"] == "main"
    assert data["changes"][0]["collection"] == "password-rules"
    assert "last_modified" in data["changes"][0]
    assert resp.headers["cache-control"] == "max-age=60"


def test_monitor_changes_supports_head(api_client):
    resp = api_client.head(
        "/v2/buckets/monitor/collections/changes/changeset?_expected=0"
    )
    assert resp.status_code == 200


def test_monitor_changes_view_filtered_since(api_client):
    resp = api_client.get(
        "/v2/buckets/monitor/collections/changes/changeset?_since=223456789&_expected=0"
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["changes"] == []


@pytest.mark.parametrize("_expected", ["", "-1", "abc", '"42"'])
def test_monitor_changes_bad_expected(api_client, _expected):
    expected_param = f"?_expected={_expected}" if _expected else ""
    resp = api_client.get(
        f"/v2/buckets/monitor/collections/changes/changeset{expected_param}"
    )
    assert resp.status_code in (400, 422)
    assert resp.headers["cache-control"] == "max-age=3600"


def test_monitor_changes_expected_older_than_since_redirects(api_client):
    resp = api_client.get(
        "/v2/buckets/monitor/collections/changes/changeset?_since=223456789&_expected=123456789&bucket=main",
        follow_redirects=False,
    )
    assert resp.status_code == 307
    assert resp.headers["location"] == (
        "/v2/buckets/monitor/collections/changes/changeset?_since=223456789&_expected=223456789&bucket=main"
    )
    assert resp.headers["cache-control"] == "max-age=3600"

    resp = api_client.get(resp.headers["location"])
    assert resp.status_code == 200
    assert resp.json()["changes"] == []


def test_monitor_changes_negative_values(api_client):
    resp = api_client.get(
        "/v2/buckets/monitor/collections/changes/changeset?_since=-1&_expected=223456789"
    )
    assert resp.status_code == 422
    assert resp.json() == {
        "code": 422,
        "errno": 107,
        "error": "Invalid parameters",
        "message": "_since in query: Input should be greater than or equal to 0",
        "details": [
            {
                "location": "query",
                "name": "_since",
                "description": "Input should be greater than or equal to 0",
            }
        ],
    }
    resp = api_client.get(
        "/v2/buckets/monitor/collections/changes/changeset?_since=-2&_expected=-1"
    )
    assert resp.status_code == 422
    assert len(resp.json()["details"]) == 2


def test_monitor_changes_view_filtered_bid(api_client):
    resp = api_client.get(
        "/v2/buckets/monitor/collections/changes/changeset?_expected=0&bucket=main"
    )
    assert resp.status_code == 200
    data = resp.json()

    assert len(data["changes"]) == 3
    assert {c["bucket"] for c in data["changes"]} == {"main"}


def test_monitor_changes_view_filtered_cid(api_client):
    resp = api_client.get(
        "/v2/buckets/monitor/collections/changes/changeset?_expected=0&collection=intermediates"
    )
    assert resp.status_code == 200
    data = resp.json()

    assert len(data["changes"]) == 1
    assert data["changes"][0]["collection"] == "intermediates"


def test_changeset(api_client):
    resp = api_client.get(
        "/v2/buckets/main/collections/password-rules/changeset?_expected=0"
    )
    assert resp.status_code == 200
    data = resp.json()

    # Timestamp is read from the `timestamp` file, not rebuilt from the records.
    assert data["timestamp"] == 130000000
    assert (
        data["metadata"]["signature"]["x5u"]
        == "http://test/v2/cert-chains/a/b/cert.pem"
    )
    assert data["changes"] == [{"id": "abc", "last_modified": 123456789, "foo": "bar"}]
    assert resp.headers["cache-control"] == "max-age=3600"


def test_changeset_supports_head(api_client):
    resp = api_client.head(
        "/v2/buckets/main/collections/password-rules/changeset?_expected=0"
    )
    assert resp.status_code == 200


def test_changeset_unknown_collection(api_client):
    resp = api_client.get(
        "/v2/buckets/main/collections/wallpapers/changeset?_expected=0"
    )
    assert resp.status_code == 404
    assert resp.json() == {
        "code": 404,
        "errno": 111,
        "error": "Not Found",
        "message": "main/wallpapers not found",
    }


def test_unknown_url(api_client):
    resp = api_client.get("/v2/unknown")
    assert resp.status_code == 404
    assert resp.json() == {
        "code": 404,
        "errno": 111,
        "error": "Not Found",
        "message": "The resource you are looking for could not be found.",
    }


def test_method_not_allowed(api_client):
    resp = api_client.post("/v2/__broadcasts__")
    assert resp.status_code == 405
    assert set(resp.headers["allow"].split(", ")) == {"GET", "HEAD"}
    assert resp.json() == {
        "code": 405,
        "errno": 115,
        "error": "Method Not Allowed",
        "message": "Method not allowed on this endpoint.",
    }


def test_changeset_unknown_bucket(api_client):
    resp = api_client.get(
        "/v2/buckets/unknown/collections/password-rules/changeset?_expected=0"
    )
    assert resp.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/v2/buckets/main;declare @q varchar(99);--/collections/password-rules/changeset",
        "/v2/buckets/main/collections/password-rules'+(function(){}())+'/changeset",
        "/v2/buckets/-main/collections/password-rules/changeset",
    ],
)
def test_changeset_invalid_names(api_client, path):
    resp = api_client.get(f"{path}?_expected=0")
    assert resp.status_code == 422
    assert resp.json()["details"][0]["location"] == "path"


def test_changeset_preview_collection(api_client):
    resp = api_client.get(
        "/v2/buckets/main/collections/password-rules-preview/changeset?_expected=0"
    )
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "max-age=60"


@pytest.mark.parametrize(
    "since", ['"42"', '"not-a-number"', "123.456", "-1", '"223456789"']
)
def test_changeset_bad_since(api_client, since):
    resp = api_client.get(
        f"/v2/buckets/main/collections/password-rules/changeset?_since={since}&_expected=123456789"
    )
    assert resp.status_code in (400, 422)


def test_changeset_expected_older_than_since_redirects(api_client):
    resp = api_client.get(
        "/v2/buckets/main/collections/password-rules/changeset?_since=223456789&_expected=123456789",
        follow_redirects=False,
    )
    assert resp.status_code == 307
    assert resp.headers["location"] == (
        "/v2/buckets/main/collections/password-rules/changeset?_since=223456789&_expected=223456789"
    )
    assert resp.headers["cache-control"] == "max-age=3600"

    resp = api_client.get(resp.headers["location"])
    assert resp.status_code == 200


@pytest.mark.parametrize("_expected", ["", "-1", "abc", '"42"'])
def test_changeset_bad_expected(api_client, _expected):
    expected_param = f"?_expected={_expected}" if _expected else ""
    resp = api_client.get(
        f"/v2/buckets/main/collections/password-rules/changeset{expected_param}"
    )
    assert resp.status_code in (400, 422)


def test_changeset_since_older_than_all_tombstones(api_client):
    resp = api_client.get(
        "/v2/buckets/main/collections/password-rules/changeset?_expected=0&_since=42"
    )
    assert resp.status_code == 200
    data = resp.json()

    # All the ledger files are read. "abc" was deleted but exists again, and is
    # hence served as a change instead of a tombstone. Only the most recent
    # deletion of "ghi" is served.
    assert data["changes"] == [
        {"id": "def", "deleted": True, "last_modified": 130000000},
        {"id": "abc", "last_modified": 123456789, "foo": "bar"},
        {"id": "ghi", "deleted": True, "last_modified": 115000000},
    ]


def test_changeset_since_unknown_timestamp(api_client):
    # 120000000 was never published, any value is accepted.
    resp = api_client.get(
        "/v2/buckets/main/collections/password-rules/changeset?_expected=0&_since=120000000"
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["timestamp"] == 130000000
    assert data["changes"] == [
        {"id": "def", "deleted": True, "last_modified": 130000000},
        {"id": "abc", "last_modified": 123456789, "foo": "bar"},
    ]


def test_changeset_since_newer_than_latest_returns_empty_list(api_client):
    resp = api_client.get(
        "/v2/buckets/main/collections/password-rules/changeset?_expected=0&_since=999999999"
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["timestamp"] == 130000000
    assert data["changes"] == []


def test_changeset_since(api_client):
    resp = api_client.get(
        "/v2/buckets/main/collections/password-rules/changeset?_expected=0&_since=113456789"
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["timestamp"] == 130000000
    # The whole ledger file is read, even once an entry older than `_since`
    # was found in it: "ghi" was deleted again afterwards.
    assert data["changes"] == [
        {"id": "def", "deleted": True, "last_modified": 130000000},
        {"id": "abc", "last_modified": 123456789, "foo": "bar"},
        {"id": "ghi", "deleted": True, "last_modified": 115000000},
    ]


def test_changeset_since_truncates_tombstones(app, temp_dir, api_client):
    from app import Settings, get_settings

    app.dependency_overrides[get_settings] = lambda: Settings(
        self_contained=True, git_repo_path=temp_dir, storage_max_fetch_size=2
    )

    resp = api_client.get(
        "/v2/buckets/main/collections/password-rules/changeset?_expected=0&_since=42"
    )
    assert resp.status_code == 200
    data = resp.json()

    # Without the limit, "ghi" would also be served as a tombstone (see
    # test_changeset_since_older_than_all_tombstones). The single live change
    # takes one slot, leaving room for the most recent tombstone only.
    assert data["changes"] == [
        {"id": "def", "deleted": True, "last_modified": 130000000},
        {"id": "abc", "last_modified": 123456789, "foo": "bar"},
    ]


def test_changeset_empty_collection(api_client):
    resp = api_client.get("/v2/buckets/main/collections/empty/changeset?_expected=0")
    assert resp.status_code == 200
    data = resp.json()

    assert data["timestamp"] == 135000000
    assert data["metadata"]["last_modified"] == 140000000
    assert data["changes"] == []


def test_changeset_ignores_legacy_metadata_file(app, api_client, repo_copy):
    from app import Settings, get_settings

    app.dependency_overrides[get_settings] = lambda: Settings(
        self_contained=True, git_repo_path=os.environ["GIT_REPO_PATH"]
    )
    # git-export also writes the collection metadata to `metadata.json` (legacy).
    edit_main_bucket(
        repo_copy, [("empty/metadata.json", {"id": "empty", "last_modified": 42})]
    )

    resp = api_client.get("/v2/buckets/main/collections/empty/changeset?_expected=0")
    assert resp.status_code == 200
    data = resp.json()

    assert data["metadata"]["id"] == "empty"
    assert data["changes"] == []


def test_changeset_since_without_any_tombstone(api_client):
    resp = api_client.get(
        "/v2/buckets/main/collections/empty/changeset?_expected=0&_since=42"
    )
    assert resp.status_code == 200
    data = resp.json()

    # No record was ever deleted in this collection, hence no ledger file.
    assert data["timestamp"] == 135000000
    assert data["changes"] == []


def test_cert_chain(api_client):
    resp = api_client.get("/v2/cert-chains/a/b/cert.pem")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "max-age=604800"
    assert "-----BEGIN CERTIFICATE-----" in resp.text


def test_cert_chain_404(api_client):
    resp = api_client.get("/v2/cert-chains/a/b/")
    assert resp.status_code == 404
    resp = api_client.get("/v2/cert-chains/a/b/unknown.pem")
    assert resp.status_code == 404


def test_cert_chain_supports_head(api_client):
    resp = api_client.head("/v2/cert-chains/a/b/cert.pem")
    assert resp.status_code == 200


def test_cert_chain_without_self_contained_does_not_load_git(app, temp_dir):
    from app import Settings, app, get_settings

    app.dependency_overrides[get_settings] = lambda: Settings(
        self_contained=False, git_repo_path=temp_dir
    )
    with mock.patch("app.pygit2.Repository") as mocked_git:
        with TestClient(app=app, base_url="http://test") as client:
            resp = client.get("/v2/cert-chains/a/b/unknown.pem")
    assert resp.status_code == 404
    assert not mocked_git.called


def test_startup_rewrites_x5u(api_client, temp_dir):
    with open(
        os.path.join(temp_dir, "attachments", "bundles", "startup.json.mozlz4"), "wb"
    ) as f:
        write_json_mozlz4(
            f,
            [
                {"metadata": {"signature": {"x5u": "https://autograph/a/b/cert.pem"}}},
            ],
        )

    resp = api_client.get("/v2/attachments/bundles/startup.json.mozlz4")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "max-age=604800"
    data = read_json_mozlz4(resp.content)
    assert (
        data[0]["metadata"]["signature"]["x5u"]
        == "http://test/v2/cert-chains/a/b/cert.pem"
    )


def test_attachment_bad_path(api_client):
    resp = api_client.get("/v2/attachments/../../etc/hosts")
    assert resp.status_code == 404


def test_attachment_unknown_file(api_client):
    resp = api_client.get("/v2/attachments/path/unknown.txt")
    assert resp.status_code == 404
    assert resp.json()["message"] == "Attachment path/unknown.txt not found"


def test_attachment_lfs_file(api_client, temp_dir):
    with open(
        f"{temp_dir}/attachments/bundles/security-state--intermediates.zip", "w"
    ) as f:
        f.write("version https://git-lfs.github.com/spec/v1")

    with pytest.raises(Exception, match="LFS pointer"):
        api_client.get("/v2/attachments/bundles/security-state--intermediates.zip")


def test_attachment_real_file(api_client):
    resp = api_client.get("/v2/attachments/main-workspace/regions/world.geojson")
    assert resp.status_code == 200
    assert len(resp.content) == 1000


def test_attachment_supports_head(api_client):
    resp = api_client.head("/v2/attachments/main-workspace/regions/world.geojson")
    assert resp.status_code == 200


def test_attachment_mimetype(api_client):
    resp = api_client.get("/v2/attachments/main-workspace/regions/world.geojson")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "application/geo+json"


def test_attachment_custom_mimetype(api_client):
    resp = api_client.get("/v2/attachments/security-state/intermediates/file.pem")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "application/x-pem-file"


def test_attachment_unknown_mimetype(api_client):
    resp = api_client.get("/v2/attachments/security-state/crlite/bloomfilter.bin")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "application/octet-stream"


def test_metrics_traces_durations(api_client):
    # Generate metrics by hitting the endpoints that produce the expected metric labels.
    api_client.get("/v2/buckets/main/collections/password-rules/changeset?_expected=0")
    api_client.get("/v2/cert-chains/a/b/cert.pem")

    resp = api_client.get("/v2/__metrics__")
    assert resp.status_code == 200
    metrics_text = resp.text

    assert (
        'remotesettings_request_duration_seconds_bucket{bucket_id="main",collection_id="password-rules",endpoint="collection_changeset"'
        in metrics_text
    )
    assert (
        'remotesettings_request_summary_total{bucket_id="main",collection_id="password-rules",endpoint="collection_changeset"'
        in metrics_text
    )
    assert "remotesettings_repository_age_seconds " in metrics_text
    assert (
        'remotesettings_repository_read_latency_seconds_bucket{le="0.001",operation="get_file_content"}'
        in metrics_text
    )


def test_attachments_without_self_contained_does_not_load_git(app, temp_dir):
    from app import Settings, app, get_settings

    app.dependency_overrides[get_settings] = lambda: Settings(
        self_contained=False, git_repo_path=temp_dir
    )
    with mock.patch("app.pygit2.Repository") as mocked_git:
        with TestClient(app=app, base_url="http://test") as client:
            resp = client.get("/v2/attachments/unknown.file")
    assert resp.status_code == 404
    assert not mocked_git.called


def test_repo_caching(temp_dir, app, api_client):
    resp = api_client.get("/v2/")
    assert resp.status_code == 200
    os.rename(temp_dir, f"{temp_dir}-bak")

    resp = api_client.get("/v2/")
    assert resp.status_code == 503
    os.rename(f"{temp_dir}-bak", temp_dir)

    resp = api_client.get("/v2/")
    assert resp.status_code == 200


@pytest.fixture
def mocked_sentry_init():
    with mock.patch("app.sentry_sdk.init") as mocked_init:
        # Avoid replacing the global `app` used by other tests.
        with mock.patch(
            "app.wrap_asgi_with_proxy_headers", side_effect=lambda a, **kw: a
        ):
            yield mocked_init


def test_app_factory_initializes_sentry_if_dsn_not_set(mocked_sentry_init, monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)

    app_factory()

    assert not mocked_sentry_init.called


def test_app_factory_initializes_sentry_if_dsn_set(mocked_sentry_init, monkeypatch):
    env = "dev"
    dsn = "https://key@sentry.example.com/1"
    monkeypatch.setenv("SENTRY_DSN", dsn)
    monkeypatch.setenv("SENTRY_ENV", env)

    app_factory()

    mocked_sentry_init.assert_called_once_with(
        dsn=dsn, environment=env, integrations=[mock.ANY]
    )
    (integration,) = mocked_sentry_init.call_args.kwargs["integrations"]
    assert isinstance(integration, LoggingIntegration)
