import asyncio
import datetime
import json
import os
import tempfile
import traceback
import urllib
import urllib.parse
from typing import Any, Iterable, cast

import kinto_http
import pygit2
import requests
from decouple import config
from pygit2 import (
    Keypair,
    RemoteCallbacks,
)

from . import ts2dt
from ._git_export_git_tools import (
    clone_or_fetch,
    list_repo_attachments,
    make_lfs_pointer,
    push_mirror,
    reset_repo,
    tree_upsert_blobs,
    truncate_branch,
)
from ._git_export_lfs import (
    fetch_and_hash,
    github_lfs_batch_upload_many,
    github_lfs_validate_credentials,
)


# Mandatory environment variables (default values)
SERVER_URL: str = config("SERVER", default="http://localhost:8888/v1")
GIT_AUTHOR: str = config("GIT_AUTHOR", default="User <user@example.com>")
REPO_OWNER: str = config("REPO_OWNER", default="mozilla")
REPO_NAME: str = config("REPO_NAME", default="remote-settings-data")
SSH_PRIVKEY_PATH: str = os.path.expanduser(
    config("SSH_PRIVKEY_PATH", default="~/.ssh/id_ed25519")
)
SSH_KEY_PASSPHRASE: str = config("SSH_KEY_PASSPHRASE", default="")

# LFS GitHub authentication
# Option A: Personal Access Token (PAT)
GITHUB_USERNAME: str | None = config("GITHUB_USERNAME", default=None)
GITHUB_TOKEN: str | None = config("GITHUB_TOKEN", default=None)
# Option B: GitHub App authentication
GITHUB_APP_ID: str | None = config("GITHUB_APP_ID", default=None)
GITHUB_APP_PRIVATE_KEY_PATH: str | None = config(
    "GITHUB_APP_PRIVATE_KEY_PATH", default=None
)

# Internal parameters
WORK_DIR: str = config("WORK_DIR", default="/tmp/git-export.git")
MAX_PARALLEL_REQUESTS: int = config("MAX_PARALLEL_REQUESTS", default=10, cast=int)
LOG_LEVEL: str = config("LOG_LEVEL", default="INFO").upper()
GIT_SSH_USERNAME: str = config("GIT_SSH_USERNAME", default="git")
GIT_REMOTE_URL: str = config(
    "GIT_REMOTE_URL",
    default=f"{GIT_SSH_USERNAME}@github.com:{REPO_OWNER}/{REPO_NAME}.git",
)
SSH_PUBKEY_PATH: str = os.path.expanduser(
    config("SSH_PUBKEY_PATH", default=f"{SSH_PRIVKEY_PATH}.pub")
)
# The `common` branch carries the LFS pointers of the attachments. Truncating its
# history will remove objects that are no longer referenced by any commit from
# LFS storage.
COMMON_BRANCH_KEEP_DAYS: int = config("COMMON_BRANCH_KEEP_DAYS", default=90, cast=int)
# With a `file://` remote URL, export into a local bare repository (eg. for integration
# tests). No SSH key nor GitHub credentials are needed, and attachments are stored as
# regular files instead of LFS pointers.
LOCAL_EXPORT: bool = GIT_REMOTE_URL.startswith("file://")

_now = datetime.datetime.now(datetime.timezone.utc)

# By default, we only synchronize if there are data changes.
# But once a day, we run a full sync in order to synchronize collections whose data
# didn't change but whose metadata did (e.g., signature refreshed, new certs, etc.).
# On this full sync, we rebuild the attachment LFS pointers and drop the ones no longer
# referenced by current records (see ``process_attachments``).
_SHOULD_FORCE = _now.hour == 0 and 0 < _now.minute < 15
FORCE = config("FORCE", default=_SHOULD_FORCE, cast=bool)

# Constants
GIT_REF_PREFIX = "v1/"
COMMON_BRANCH = "common"
LEDGER_TIMESTAMP_SEPARATOR = "\t"
TIMESTAMP_FILE = "timestamp"
METADATA_FILE = "metadata"
# Legacy metadata file, which can conflict with a record with id `metadata`.
# Kept until git-reader reads `METADATA_FILE` (see #1696).
LEGACY_METADATA_FILE = "metadata.json"
_user, _email = GIT_AUTHOR.split("<")
GIT_USER = _user.strip()
GIT_EMAIL = _email.rstrip(">")


def git_export() -> None:
    """
    Export Remote Settings data to a Git repository.
    """
    print(f"Git remote URL {GIT_REMOTE_URL}")
    if LOCAL_EXPORT:
        local_path = urllib.parse.urlparse(GIT_REMOTE_URL).path
        if not os.path.exists(local_path):
            print(f"Initialize bare repository {local_path}")
            # Cloning it will check out the common branch, like on GitHub.
            pygit2.init_repository(
                local_path,
                bare=True,
                initial_head=f"{GIT_REF_PREFIX}{COMMON_BRANCH}",
            )
        callbacks = RemoteCallbacks()

        def auth_header_provider() -> str:  # pragma: no cover
            raise RuntimeError("Nothing is uploaded to LFS on local exports")

    else:
        print(
            f"Use SSH key {SSH_PUBKEY_PATH} with {'*' * len(SSH_KEY_PASSPHRASE) if SSH_KEY_PASSPHRASE else 'empty'} passphrase"
        )
        for key in (SSH_PUBKEY_PATH, SSH_PRIVKEY_PATH):
            open(key, "rb").read()
        credentials = Keypair(
            GIT_SSH_USERNAME,
            SSH_PUBKEY_PATH,
            SSH_PRIVKEY_PATH,
            SSH_KEY_PASSPHRASE,
        )
        callbacks = RemoteCallbacks(credentials=credentials)
        # TODO: use PGP key to sign commits

        print(
            f"Testing GitHub Token for {GITHUB_USERNAME or GITHUB_APP_ID} on {REPO_OWNER}/{REPO_NAME}..."
        )
        auth_header_provider = github_lfs_validate_credentials(
            repo_owner=REPO_OWNER,
            repo_name=REPO_NAME,
            github_username=GITHUB_USERNAME,
            github_token=GITHUB_TOKEN,
            github_app_id=GITHUB_APP_ID,
            github_app_private_key_path=GITHUB_APP_PRIVATE_KEY_PATH,
        )

    repo = clone_or_fetch(GIT_REMOTE_URL, WORK_DIR, callbacks=callbacks)
    if not repo.raw_listall_references():
        print("No branches found in the repository.")
    else:
        if not repo.head_is_unborn:
            print("Head is now at", repo.head.target)

    try:
        changed_attachments, changed_branches = asyncio.run(repo_sync_content(repo))

        # LFS objects are removed from remote storage as soon as they are no longer
        # referenced by any commit.
        common_branch_name = f"{GIT_REF_PREFIX}{COMMON_BRANCH}"
        if truncate_branch(repo, common_branch_name, keep_days=COMMON_BRANCH_KEEP_DAYS):
            # History was rewritten, the branch has to be force pushed (+ prefix)
            changed_branches.remove(f"refs/heads/{common_branch_name}")
            changed_branches.add(f"+refs/heads/{common_branch_name}")

        print(f"{len(changed_attachments)} attachments to upload via LFS.")
        github_lfs_batch_upload_many(
            objects=changed_attachments,
            repo_owner=REPO_OWNER,
            repo_name=REPO_NAME,
            auth_header_provider=auth_header_provider,
        )

        push_mirror(repo, list(changed_branches), callbacks=callbacks)
    except Exception as exc:
        print("Error occurred:", exc)
        traceback.print_exc()
        print("Rolling back local changes...")
        reset_repo(repo)
        raise exc


def json_dumpb(obj: Any) -> bytes:
    """
    Serialize an object to a JSON-formatted byte string.
    """
    return json.dumps(obj, sort_keys=True, indent=2).encode("utf-8")


async def fetch_all_changesets(
    client: kinto_http.AsyncClient,
    collections: Iterable[tuple[str, str]],
    since: int,
) -> list[dict[str, Any]]:
    """
    Fetch the changesets of the specified collections using parallel requests.

    With a `_since` value, the changesets also contain the tombstones of the
    records deleted since then.

    .. note::

        /changeset endpoints don't support pagination, so they are more than
        10K objects (records + tombstones) to fetch between two git-export runs,
       then some data will be lost. Server configuration could be changed to
       return 100K objects :)
    """
    sem = asyncio.Semaphore(MAX_PARALLEL_REQUESTS)

    async def fetch(bid: str, cid: str) -> dict[str, Any]:
        async with sem:
            print("Fetching %s/%s since %s" % (bid, cid, since))
            return await client.get_changeset(
                bucket=bid, collection=cid, _since=since, bust_cache=True
            )

    return await asyncio.gather(*[fetch(bid, cid) for bid, cid in collections])


def fetch_all_cert_chains(
    client: kinto_http.AsyncClient, changesets: list[dict[str, Any]]
) -> list[tuple[str, str]]:
    """
    Fetch all certificate chains for the given changesets, and return URL + PEM content.
    """
    all_x5u = set()
    for changeset in changesets:
        all_x5u.add(changeset["metadata"]["signature"]["x5u"])

    pem_files = []
    for x5u in all_x5u:
        resp = requests.get(x5u)
        resp.raise_for_status()
        pem_files.append((x5u, resp.text))
    return pem_files


async def repo_sync_content(
    repo: pygit2.Repository,
) -> tuple[list[tuple[str, int, str]], set[str]]:
    """
    Sync content from the remote server to the local git repository.
    Return the list of changed attachments to be uploaded to LFS, and the list of
    changed branches.
    """
    changed_attachments: list[tuple[str, int, str]] = []
    changed_branches: set[str] = set()
    author = committer = pygit2.Signature(GIT_USER, GIT_EMAIL)

    common_branch_name = f"refs/heads/{GIT_REF_PREFIX}{COMMON_BRANCH}"

    common_branch_parents, common_base_tree, latest_timestamp = extract_branch_info(
        repo, common_branch_name
    )

    # Fetch content from Remote Settings server.
    client = kinto_http.AsyncClient(server_url=SERVER_URL)

    monitor_changeset = await client.get_changeset(
        bucket="monitor", collection="changes", bust_cache=True
    )
    if not FORCE and monitor_changeset["timestamp"] == latest_timestamp:
        print("No new changes since last run.")
        return changed_attachments, changed_branches

    server_info = await client.server_info()  # ty: ignore[invalid-await]

    # The config file timestamp changes on each redeploy. In order to avoid
    # unnecessary commits, we remove it from the server info.
    server_info["config"].pop("modified")

    # Store the server info and monitor changeset in `common` branch.
    # Anything from previous commits is lost.
    common_content: list[tuple[str, bytes | None]] = [
        ("server-info.json", json_dumpb(server_info)),
        ("monitor-changes.json", json_dumpb(monitor_changeset)),
    ]

    new_changesets = [
        entry
        for entry in monitor_changeset["changes"]
        if FORCE or entry["last_modified"] > latest_timestamp
    ]
    print(f"{len(new_changesets)} collections changed since last sync.")
    # On a full sync we want the whole content of every collection, to refresh the
    # attachments pointers and detect the orphan ones. Otherwise, we fetch
    # only the changes and tombstones published since the last run.
    fetch_since = 0 if FORCE else latest_timestamp
    all_changesets = await fetch_all_changesets(
        client,
        [(entry["bucket"], entry["collection"]) for entry in new_changesets],
        since=fetch_since,
    )

    # Store the broadcast version in `common` branch.
    print("Fetching broadcasts content")
    resp = requests.get(f"{SERVER_URL}/__broadcasts__")
    resp.raise_for_status()
    broadcasts = resp.json()
    common_content.append(("broadcasts.json", json_dumpb(broadcasts)))

    # Store the certificate chains.
    print("Fetching certificate chains")
    for url, pem in fetch_all_cert_chains(client, all_changesets):
        parsed = urllib.parse.urlparse(url)
        cert_path = f"cert-chains/{parsed.path.lstrip('/')}"
        print(f"Storing cert chain {cert_path}")
        common_content.append((cert_path, pem.encode()))

    attachments_base_url = server_info["capabilities"]["attachments"][
        "base_url"
    ].rstrip("/")

    # Scan the existing attachments in the repository, in order to detect changed ones.
    existing_attachments = list_repo_attachments(repo, common_base_tree)
    print(f"Found {len(existing_attachments)} attachments in tree")
    # Compare attachments in the changesets with existing ones, fetch the ones that
    # have changed, and return the content of the 'common' branch.
    changed_attachments, attachments_branch_common_content = process_attachments(
        changesets=all_changesets,
        existing_attachments=existing_attachments,
        attachments_base_url=attachments_base_url,
        delete_orphan_attachments=FORCE,
        store_inline=LOCAL_EXPORT,
    )
    common_content += attachments_branch_common_content or []

    # Write the 'common' branch. If nothing changed, the commit id will be the same.
    monitor_tree_id = tree_upsert_blobs(
        repo, common_content, base_tree=common_base_tree
    )

    if common_base_tree is not None and monitor_tree_id == common_base_tree.id:
        print("No changes for common branch, skipping commit.")
    else:
        ts = monitor_changeset["timestamp"]
        dt = ts2dt(ts).isoformat()
        commit_oid = repo.create_commit(
            common_branch_name,
            author,
            committer,
            f"common@{ts} ({dt})",
            monitor_tree_id,
            common_branch_parents,
        )
        print(f"Created commit {common_branch_name}: {commit_oid}")
        changed_branches.add(common_branch_name)

    # Process from oldest changeset to newest so that commits of the bucket branch
    # are sorted chronologically.
    # If a collection was resigned it should come after one that hasn't changed.
    sorted_changesets = sorted(
        all_changesets, key=lambda cs: cs["metadata"]["last_modified"]
    )
    changesets_by_bucket: dict[str, list[dict[str, Any]]] = {}
    for changeset in sorted_changesets:
        bid = changeset["metadata"]["bucket"]
        changesets_by_bucket.setdefault(bid, []).append(changeset)

    if common_base_tree is None:
        # First run, initialize all bucket branches.
        changed_branches.update(
            initialize_bucket_branches(
                repo,
                author=author,
                committer=committer,
                changesets_by_bucket=changesets_by_bucket,
            )
        )
    else:
        # Now process each collection changeset, creating/updating branches accordingly.
        changed_branches.update(
            update_bucket_branches(
                repo,
                author=author,
                committer=committer,
                changesets_by_bucket=changesets_by_bucket,
            )
        )

    # Purge from the Git repo what is not in monitor/changes.
    # Note that `monitor_changeset` list is fetched unfiltered (no `_since`).
    live_collections = {
        (entry["bucket"], entry["collection"]) for entry in monitor_changeset["changes"]
    }
    changed_branches |= delete_stale_folders(
        repo,
        author=author,
        committer=committer,
        live_collections=live_collections,
    )

    return changed_attachments, changed_branches


def extract_branch_info(
    repo: pygit2.Repository, branch: str
) -> tuple[list[pygit2.Oid], pygit2.Tree | None, int]:
    """
    Extract information about the given branch in the repository.
    Return the list of parent commits, the base tree, and the timestamp of the
    monitor changeset that the previous run exported.
    """
    # The repo may exist without the 'common' ref (first run).
    try:
        common_tip = repo.lookup_reference(branch).target
        common_base_tree = repo.get(common_tip).tree  # ty: ignore[missing-union-attribute]
        parents = [common_tip]
    except KeyError:  # pragma: no cover
        print("No previous run found.")
        return [], None, 0

    # The previous run stored the monitor changeset it exported: its timestamp is
    # where this run picks up.
    try:
        blob = cast(pygit2.Blob, common_base_tree["monitor-changes.json"])
    except KeyError:  # pragma: no cover
        print("No monitor changeset from previous run.")
        return parents, common_base_tree, 0  # ty: ignore[invalid-explicit-return]

    latest_timestamp = json.loads(blob.data.decode("utf-8"))["timestamp"]
    print(
        f"Previous run exported {latest_timestamp}.",
        "Ignoring (forced)" if FORCE else "",
    )
    return parents, common_base_tree, latest_timestamp  # ty: ignore[invalid-explicit-return]


def process_attachments(
    attachments_base_url: str,
    changesets: list[dict[str, Any]],
    existing_attachments: dict[str, tuple[str, int]],
    delete_orphan_attachments: bool,
    store_inline: bool = False,
) -> tuple[list[tuple[str, int, str]], list[tuple[str, bytes | None]]]:
    """
    Process attachments from the given changesets.
    Return the list of changed attachments to be uploaded to LFS,
    and the list of blobs to be added to the 'common' branch.

    When `delete_orphan_attachments` is True (full sync), we drop the pointers
    that are no longer referenced by any record of the specified `changesets`.

    When `store_inline` is True, the content of the attachments is stored in the
    tree instead of LFS pointers, and nothing is returned for upload.
    """
    changed_attachments: list[tuple[str, int, str]] = []
    common_content: list[tuple[str, bytes | None]] = []
    # Paths (relative to `attachments/`) referenced by active records and bundles.
    referenced_paths: set[str] = set()

    # Store all the attachments as LFS pointers.
    # Mark the attachments/ folder as fully managed via LFS.
    common_content.append(
        (".gitattributes", b"attachments/** filter=lfs diff=lfs merge=lfs -text\n")
    )
    # Iterate through all records that have attachments, and compare their sha256
    # with the existing LFS pointer. If new or changed, keep track of it for upload.
    for changeset in changesets:
        for record in changeset["changes"]:
            if "attachment" not in record:
                continue

            attachment = record["attachment"]
            location = attachment["location"].lstrip("/")
            referenced_paths.add(location)
            git_path = f"attachments/{location}"
            pointer_blob = make_lfs_pointer(attachment["hash"], attachment["size"])
            common_content.append((git_path, pointer_blob))

            existing_hash = existing_size = None
            if existing := existing_attachments.get(location):
                existing_hash, existing_size = existing
            if (
                existing_hash != attachment["hash"]
                or existing_size != attachment["size"]
            ):
                print(
                    f"Attachment {git_path} {'is new' if existing_hash is None else 'has changed'}"
                )
                changed_attachments.append(
                    (
                        attachment["hash"],
                        attachment["size"],
                        f"{attachments_base_url}/{location}",
                    )
                )

    # Also store the bundles as LFS pointers. But since we don't know their sha256
    # and size, we have to fetch them first before being able to compare them
    # with existing LFS pointers.
    print("Fetching attachments bundles")
    bundles_locations: list[str] = ["bundles/startup.json.mozlz4"]
    for changeset in changesets:
        if not changeset["metadata"].get("attachment", {}).get("bundle", False):
            continue
        has_attachment = any(r.get("attachment") for r in changeset["changes"])
        if not has_attachment:
            continue
        metadata = changeset["metadata"]
        bundles_locations.append(f"bundles/{metadata['bucket']}--{metadata['id']}.zip")
    for location in bundles_locations:
        url = f"{attachments_base_url}/{location}"
        path = f"attachments/{location}"
        referenced_paths.add(location)
        hash, size = fetch_and_hash(url)
        blob = make_lfs_pointer(hash, size)
        common_content.append((path, blob))

        existing_hash = existing_size = None
        if existing := existing_attachments.get(location):
            existing_hash, existing_size = existing
        if existing_hash != hash or existing_size != size:
            print(
                f"Bundle {path} {'is new' if existing_hash is None else 'has changed'}"
            )
            changed_attachments.append((hash, size, url))

    # On a full sync, drop the pointers of attachments that are no longer
    # referenced by any active record.
    if delete_orphan_attachments:
        for path in existing_attachments:
            if path not in referenced_paths:
                print(f"Attachment {path} is no longer referenced, deleting from tree")
                common_content.append((f"attachments/{path}", None))

    if store_inline:
        # Replace the LFS pointers by the attachments content.
        common_content = [
            (
                path,
                blob
                if blob is None
                else fetch_content(
                    f"{attachments_base_url}/{path.removeprefix('attachments/')}"
                ),
            )
            for path, blob in common_content
            if path != ".gitattributes"
        ]
        changed_attachments = []

    return changed_attachments, common_content


def fetch_content(url: str) -> bytes:
    """
    Fetch from the given URL and return its content.
    """
    with tempfile.NamedTemporaryFile() as tmp:
        fetch_and_hash(url, dest_file=tmp.name)
        return tmp.read()


def tombstones_to_ledger_files(
    branch_tree: pygit2.Tree | None,
    cid: str,
    tombstones: list[tuple[str, int]],
) -> list[tuple[str, bytes | None]]:
    """
    Merge the tombstones into the ledger files of the collection, one per month.

    Each entry goes to the file of its own month, since git-reader relies on
    file names to locate the most recent deletion without reading them all.
    """
    by_month: dict[str, set[tuple[int, str]]] = {}
    for rid, timestamp in tombstones:
        month = ts2dt(timestamp).strftime("%Y%m")
        by_month.setdefault(month, set()).add((timestamp, rid))

    ledger_files: list[tuple[str, bytes | None]] = []
    for month, entries in by_month.items():
        path = f"{cid}/tombstones/{month}.txt"
        known: set[tuple[int, str]] = set()
        if branch_tree is not None:
            try:
                blob = cast(pygit2.Blob, branch_tree[path])
            except KeyError:
                pass  # First deletion of this month.
            else:
                for line in blob.data.decode("utf-8").splitlines():
                    timestamp, rid = line.rsplit(LEDGER_TIMESTAMP_SEPARATOR, 1)
                    known.add((int(timestamp), rid))

        merged = known | entries
        if merged == known:
            # Nothing new: a full sync repeats every tombstone of the collection.
            continue

        ledger_files.append(
            (
                path,
                "".join(
                    f"{timestamp}{LEDGER_TIMESTAMP_SEPARATOR}{rid}\n"
                    for timestamp, rid in sorted(merged)
                ).encode("utf-8"),
            )
        )

    return ledger_files


def changeset_to_branch_folder(
    branch_tree: pygit2.Tree | None, changeset: dict[str, Any]
) -> list[tuple[str, bytes | None]]:
    """
    Convert a changeset to a list of files to be stored in the corresponding branch folder.
    """
    cid = changeset["metadata"]["id"]
    metadata = json_dumpb(changeset["metadata"])
    branch_content: list[tuple[str, bytes | None]] = [
        (f"{cid}/{METADATA_FILE}", metadata),
        (f"{cid}/{LEGACY_METADATA_FILE}", metadata),
        # Store the collection timestamp as reported by the server, since it cannot
        # be reliably rebuilt from an empty list of records.
        (f"{cid}/{TIMESTAMP_FILE}", str(changeset["timestamp"]).encode()),
    ]

    # Create one blob per record, and remove the ones that were deleted.
    tombstones = []
    for record in sorted(changeset["changes"], key=lambda r: r["id"]):
        if record.get("deleted"):
            record_file = f"{cid}/{record['id']}.json"
            # The file is missing from the branch if the record was already
            # deleted in a previous run, or never published (eg. created and
            # deleted between two runs). Full syncs repeat every tombstone.
            if branch_tree is not None and record_file in branch_tree:
                branch_content.append((record_file, None))
            tombstones.append((record["id"], record["last_modified"]))
        else:
            branch_content.append((f"{cid}/{record['id']}.json", json_dumpb(record)))

    branch_content += tombstones_to_ledger_files(branch_tree, cid, tombstones)

    return branch_content


def initialize_bucket_branches(
    repo: pygit2.Repository,
    author: pygit2.Signature,
    committer: pygit2.Signature,
    changesets_by_bucket: dict[str, list[dict[str, Any]]],
) -> set[str]:
    """
    Initialize the bucket branches from the given changesets.
    Return the set of created branches.
    """
    created_changes: set[str] = set()
    # On first run, we process all changesets to create the initial branches.
    # Each branch will all records of all collections of the related bucket.
    for bid, bucket_changesets in changesets_by_bucket.items():
        branch_content: list[tuple[str, bytes | None]] = []
        for changeset in bucket_changesets:
            branch_content += changeset_to_branch_folder(
                branch_tree=None, changeset=changeset
            )

        # Bucket branch does not exist yet, create it as an empty branch.
        empty_tree_id = repo.TreeBuilder().write()
        branch_tree = repo.get(empty_tree_id)
        branch_tree_id = tree_upsert_blobs(repo, branch_content, base_tree=branch_tree)  # ty: ignore[invalid-argument-type]

        branch_refname = f"refs/heads/{GIT_REF_PREFIX}buckets/{bid}"
        commit_oid = repo.create_commit(
            branch_refname,
            author,
            committer,
            f"Initialize bucket branch {bid}",
            branch_tree_id,
            [],  # No parents.
        )
        print(f"Created bucket branch {branch_refname} at {commit_oid}")
        created_changes.add(branch_refname)

    return created_changes


def update_bucket_branches(
    repo: pygit2.Repository,
    author: pygit2.Signature,
    committer: pygit2.Signature,
    changesets_by_bucket: dict[str, list[dict[str, Any]]],
) -> set[str]:
    """
    Process the given changesets and create/update branches accordingly.
    Return the set of changed branches.
    """
    changed_branches: set[str] = set()

    # In the next runs, we only add commits on top of the existing branches with the
    # changed data.
    for bid, bucket_changesets in changesets_by_bucket.items():
        # Find the bucket branch tip and base tree.
        branch_refname = f"refs/heads/{GIT_REF_PREFIX}buckets/{bid}"
        try:
            branch_tip = repo.lookup_reference(branch_refname).target
            branch_tree = repo.get(branch_tip).tree  # ty: ignore[missing-union-attribute]
            parents = [branch_tip]
        except KeyError:
            # New bucket since last run, start its branch from an empty tree.
            print(f"Bucket branch {branch_refname} does not exist, creating it.")
            branch_tree = cast(pygit2.Tree, repo[repo.TreeBuilder().write()])
            parents = []

        for changeset in bucket_changesets:
            cid = changeset["metadata"]["id"]

            timestamp = changeset["timestamp"]
            dtcollection = ts2dt(timestamp).isoformat()
            commit_message = f"{bid}/{cid}@{timestamp} ({dtcollection})"

            branch_content = changeset_to_branch_folder(branch_tree, changeset)
            files_tree_id = tree_upsert_blobs(
                repo, branch_content, base_tree=branch_tree
            )
            if files_tree_id == branch_tree.id:
                print(f"No changes for {bid}/{cid} branch, skipping.")
                continue

            commit_oid = repo.create_commit(
                branch_refname,
                author,
                committer,
                commit_message,
                files_tree_id,
                parents,
            )
            print(f"Created commit {branch_refname}: {commit_oid}")
            changed_branches.add(branch_refname)

            # Next collection will be put on top of the branch.
            new_tip = repo.lookup_reference(branch_refname).target
            branch_tree = repo.get(new_tip).tree  # ty: ignore[missing-union-attribute]
            parents = [new_tip]

    return changed_branches


def delete_stale_folders(
    repo: pygit2.Repository,
    author: pygit2.Signature,
    committer: pygit2.Signature,
    live_collections: set[tuple[str, str]],
) -> set[str]:
    """
    Remove the folders of collections that no longer exist on the server.
    Return the set of changed branches.
    """
    changed_branches: set[str] = set()
    bucket_prefix = f"{GIT_REF_PREFIX}buckets/"
    for branch_name in list(repo.branches.local):
        if not branch_name.startswith(bucket_prefix):
            continue
        bid = branch_name.removeprefix(bucket_prefix)
        branch_refname = f"refs/heads/{branch_name}"
        branch_tip = repo.lookup_reference(branch_refname).target
        branch_tree = repo.get(branch_tip).tree  # ty: ignore[missing-union-attribute]

        for entry in branch_tree:
            cid = cast(str, entry.name)
            if (bid, cid) in live_collections:
                continue
            # Delete the `cid` folder.
            print(f"Remove deleted collection {bid}/{cid}")
            files_tree_id = tree_upsert_blobs(
                repo, [(cid, None)], base_tree=branch_tree
            )
            branch_tip = repo.create_commit(
                branch_refname,
                author,
                committer,
                f"Remove deleted collection {bid}/{cid}",
                files_tree_id,
                [branch_tip],
            )
            print(f"Created commit {branch_refname}: {branch_tip}")
            branch_tree = repo.get(branch_tip).tree  # ty: ignore[missing-union-attribute]
            changed_branches.add(branch_refname)

    return changed_branches
