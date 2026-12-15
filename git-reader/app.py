from __future__ import annotations

import io
import json
import logging
import logging.config
import mimetypes
import os
import pathlib
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime
from enum import Enum
from functools import lru_cache
from http import HTTPStatus
from typing import (
    Annotated,
    Any,
    Awaitable,
    BinaryIO,
    Callable,
    Generator,
    Mapping,
    cast,
)
from urllib.parse import urlencode, urlparse

import lz4.block
import prometheus_client
import pygit2
import sentry_sdk
from dockerflow import checks
from dockerflow.fastapi import router as dockerflow_router
from dockerflow.fastapi.middleware import (
    MozlogRequestSummaryLogger,
    RequestIdMiddleware,
)
from fastapi import Depends, FastAPI, Path, Query, Request, Response
from fastapi.exceptions import HTTPException, RequestValidationError
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from granian.utils.proxies import wrap_asgi_with_proxy_headers
from pydantic import AnyUrl, BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sentry_sdk.integrations.logging import LoggingIntegration
from starlette.exceptions import HTTPException as StarletteHTTPException


HERE = pathlib.Path(__file__).parent.resolve()
VERSION = "0.0.1"
# The API is served under /v2 prefix since /records endpoints present in /v1
# are not implemented.
API_PREFIX = "v2/"
REMOTE_NAME = "origin"
LFS_POINTER_FILE_SIZE_BYTES = 140
STARTUP_BUNDLE_FILE = "bundles/startup.json.mozlz4"
GIT_REF_PREFIX = "v1/"  # See cronjobs/src/commands/git_export.py
COMMON_BRANCH = f"{GIT_REF_PREFIX}common"
# Same format as Kinto bucket and collection ids.
# See https://github.com/Kinto/kinto/blob/eb4743/kinto/core/storage/generators.py#L13
NAME_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_-]+$"
# Buckets that must have been replicated for the server to be considered healthy.
EXPECTED_BUCKETS = (
    "blocklists",
    "blocklists-preview",
    "main",
    "main-preview",
    "security-state",
    "security-state-preview",
)
LEDGER_TIMESTAMP_SEPARATOR = "\t"
LEDGER_FILE_PATTERN = r"\d{4}(0[1-9]|1[0-2])\.txt"
TIMESTAMP_FILE = "timestamp"
METADATA_FILE = "metadata"
METRICS_PREFIX = "remotesettings"
METRICS = {
    "request_duration_seconds": prometheus_client.Histogram(
        name=f"{METRICS_PREFIX}_request_duration_seconds",
        documentation="Histogram of request duration in seconds",
        labelnames=[
            "method",
            "endpoint",
            "status",
            "bucket_id",
            "collection_id",
        ],
        buckets=[0.01, 0.05, 0.1, 0.5, 1.0, 3.0, 6.0, float("inf")],
    ),
    "request_summary": prometheus_client.Counter(
        name=f"{METRICS_PREFIX}_request_summary",
        documentation="Counter of requests",
        labelnames=[
            "method",
            "endpoint",
            "status",
            "bucket_id",
            "collection_id",
        ],
    ),
    "repository_age_seconds": prometheus_client.Gauge(
        name=f"{METRICS_PREFIX}_repository_age_seconds",
        documentation="Gauge of repository latest commit age in seconds",
    ),
    "repository_read_latency_seconds": prometheus_client.Histogram(
        name=f"{METRICS_PREFIX}_repository_read_latency_seconds",
        documentation="Histogram of repository read latency in seconds",
        labelnames=["operation"],
        buckets=[0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, float("inf")],
    ),
}
NO_GIT_ERROR = (
    "Unable to load state from `GIT_REPO_PATH`. Has the `gitupdate` job completed?"
)

# Augment the default mimetypes with our own.
mimetypes.init(files=[HERE / "mimetypes.txt"])

# Basic logging configuration. Everything to stdout.
logger = logging.getLogger("git-reader")
logging.config.dictConfig(
    {
        "version": 1,
        "filters": {
            "request_id": {
                "()": "dockerflow.logging.RequestIdLogFilter",
            },
        },
        "handlers": {
            "console": {
                "level": "DEBUG",
                "class": "dockerflow.logging.MozlogHandler",
                "filters": ["request_id"],
                "stream": "ext://sys.stdout",
            },
        },
        "loggers": {
            "request.summary": {
                "handlers": ["console"],
                "level": "DEBUG",
            },
            "granian": {
                "handlers": ["console"],
                "level": "DEBUG",
            },
            "git-reader": {
                "handlers": ["console"],
                "level": "DEBUG",
            },
        },
    }
)


class EnvEnum(str, Enum):
    dev = "dev"
    stage = "stage"
    prod = "prod"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)
    git_repo_path: str = Field("", description="Path to the Git repository")
    self_contained: bool = Field(
        False,
        description="Whether to serve `attachments/` and `cert-chains/` endpoints.",
    )
    attachments_base_url: str | None = Field(
        None,
        description="Base URL for attachments. Required if SELF_CONTAINED is false.",
    )
    trusted_hosts: str = Field(
        "",
        alias="granian_trusted_hosts",
        description="List of trusted hosts for proxy headers.",
    )
    cache_control_short_expires_seconds: int = Field(
        60,
        description="Sets the cache-control response header to max-age={value} for volatile endpoints, default is 60",
    )
    cache_control_long_expires_seconds: int = Field(
        3600,
        description="Sets the cache-control response header to max-age={value} for stable endpoints, default is 3600",
    )
    cache_control_static_expires_seconds: int = Field(
        604800,
        description="Sets the cache-control response header to max-age={value} for static content, like attachments. Default is 604800 (1 week)",
    )
    storage_max_fetch_size: int = Field(
        10000,
        description="Maximum number of objects returned in changeset responses. Name matches Kinto's `storage_max_fetch_size`. Default is 10000",
    )
    sentry_dsn: AnyUrl | None = Field(
        None,
        description="Sentry DSN. Errors are not reported to Sentry if not set.",
    )
    sentry_env: EnvEnum | None = Field(
        None,
        description="Sentry environment (eg. `prod`, `stage`, ...).",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    logger.info("Using settings: %s", settings)
    return settings


def get_last_modified(settings: Settings = Depends(get_settings)) -> int | float:
    try:
        return os.path.getmtime(settings.git_repo_path)
    except OSError:
        return -1


@lru_cache(maxsize=1)
def get_repo(
    settings: Settings = Depends(get_settings),
    cache_bust: int = Depends(get_last_modified),
) -> pygit2.Repository:
    if not settings.git_repo_path:
        raise RuntimeError("GIT_REPO_PATH is not set")
    if not os.path.exists(settings.git_repo_path):
        logger.error(f"GIT_REPO_PATH does not exist: {settings.git_repo_path}")
        return pygit2.Repository()
    try:
        logger.info("Opening git repo at: %s", settings.git_repo_path)
        repo = pygit2.Repository(settings.git_repo_path)
    except Exception as e:
        raise RuntimeError(
            f"Failed to open git repo at {settings.git_repo_path}: {e}"
        ) from e
    return repo


class CollectionNotFound(Exception):
    """
    Raised when a requested collection or bucket is not found.
    """

    pass


class LFSPointerFoundError(Exception):
    """Raised when the requested file is a Git LFS pointer file."""

    pass


class HelloResponse(BaseModel):
    project_version: str = Field(description="Project version")
    git: dict[str, dict] = Field(description="Git branches info")
    capabilities: dict[str, dict] = Field(description="API capabilities")


class BroadcastsResponse(BaseModel):
    broadcasts: dict[str, str] = Field(description="Broadcasts")
    code: int = Field(description="HTTP status code")


class ChangesetResponse(BaseModel):
    timestamp: int = Field(description="")
    metadata: dict = Field(description="")
    changes: list[dict] = Field(description="")


"""
See `cronjobs/src/commands/build_bundles.py` for the code that builds the
startup bundle with mozLz4 compression (mozilla lz4 variant).
There is an open bug to use standard lz4 (without magic number)
https://bugzilla.mozilla.org/show_bug.cgi?id=1209390
"""
MOZLZ4_HEADER_MAGIC = b"mozLz40\x00"


def read_json_mozlz4(content: bytes) -> list[dict]:
    """
    Read changesets from a mozLz4 compressed file.
    """
    if not content.startswith(MOZLZ4_HEADER_MAGIC):
        raise ValueError("File does not start with mozLz4 magic number")
    compressed = content[len(MOZLZ4_HEADER_MAGIC) :]
    decompressed = lz4.block.decompress(compressed)
    return json.loads(decompressed.decode("utf-8"))


def write_json_mozlz4(fd: BinaryIO, changesets: list[dict]) -> None:
    """
    Write changesets to a mozLz4 compressed file.
    """
    json_str = json.dumps(changesets).encode("utf-8")
    compressed = lz4.block.compress(json_str)
    fd.write(MOZLZ4_HEADER_MAGIC + compressed)


def measure_git_read_time(operation: str) -> Callable[[Callable], Callable]:
    """
    Decorator to measure the time spent in Git read operations.
    """

    def decorator(func: Callable) -> Callable:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            global METRICS
            start_time = time.time()
            try:
                return func(*args, **kwargs)
            finally:
                elapsed_sec = time.time() - start_time
                METRICS["repository_read_latency_seconds"].labels(
                    operation=operation
                ).observe(elapsed_sec)  # ty: ignore[missing-union-attribute]

        return wrapper

    return decorator


class GitService:
    """
    Wrapper on top of pygit2 to serve content.
    """

    def __init__(self, repo: pygit2.Repository, settings: Settings) -> None:
        self.repo = repo
        self.settings = settings

    @staticmethod
    def dep(
        repo: pygit2.Repository = Depends(get_repo),
        settings: Settings = Depends(get_settings),
    ) -> "GitService":
        return GitService(repo, settings)

    def check_content(self) -> None:
        """
        Check that the repository is sound, raise if not.
        """
        self._check_head()
        common_tree = self.repo.head.peel(pygit2.Commit).tree
        self._check_common_content(common_tree)
        self._check_branches()
        self._check_collection_folders()
        self._check_monitored_collections(common_tree)
        if self.settings.self_contained:
            self._check_cert_chains(common_tree)
            self._check_lfs_files()

    def _check_head(self) -> None:
        # The common branch is the one checked out by the update job, and the
        # attachments served from the working directory come from it.
        head = (
            None
            if self.repo.head_is_unborn or self.repo.head_is_detached
            else self.repo.head.name
        )
        if head != f"refs/heads/{COMMON_BRANCH}":
            raise RuntimeError(
                f"Branch '{COMMON_BRANCH}' is not checked out. HEAD is {head!r}"
            )

    def _check_common_content(self, common_tree: pygit2.Tree) -> None:
        expected_entries = {
            "server-info.json": pygit2.GIT_OBJECT_BLOB,
            "monitor-changes.json": pygit2.GIT_OBJECT_BLOB,
            "broadcasts.json": pygit2.GIT_OBJECT_BLOB,
            "cert-chains": pygit2.GIT_OBJECT_TREE,
            f"attachments/{STARTUP_BUNDLE_FILE}": pygit2.GIT_OBJECT_BLOB,
        }
        if missing := [
            name
            for name, obj_type in expected_entries.items()
            if name not in common_tree or common_tree[name].type != obj_type
        ]:
            raise RuntimeError(
                f"Missing or invalid content in '{COMMON_BRANCH}' branch: {missing}"
            )

    def _check_branches(self) -> None:
        # Content is read from the remote-tracking branches.
        branches = {branch_name for branch_name in self.repo.branches.remote}
        expected = {f"{REMOTE_NAME}/{COMMON_BRANCH}"} | {
            f"{REMOTE_NAME}/{GIT_REF_PREFIX}buckets/{bid}" for bid in EXPECTED_BUCKETS
        }
        if missing := expected - branches:
            raise RuntimeError(
                f"Missing branches in repository: {sorted(missing)}. Found: {sorted(branches)}"
            )

    def _bucket_trees(self) -> Generator[tuple[str, pygit2.Tree], None, None]:
        """
        Yield the id and tree of each bucket branch.
        """
        buckets_prefix = f"{REMOTE_NAME}/{GIT_REF_PREFIX}buckets/"
        for branch_name in sorted(self.repo.branches.remote):
            if branch_name.startswith(buckets_prefix):
                bid = branch_name.removeprefix(buckets_prefix)
                branch = self.repo.branches.remote[branch_name]
                yield bid, branch.peel(pygit2.Commit).tree

    def _check_collection_folders(self) -> None:
        # Every collection folder must be readable by `get_collection_changeset()`.
        malformed = []
        for bid, tree in self._bucket_trees():
            for entry in tree:
                cid = cast(str, entry.name)
                if entry.type != pygit2.GIT_OBJECT_TREE or not all(
                    f"{cid}/{f}" in tree for f in (METADATA_FILE, TIMESTAMP_FILE)
                ):
                    malformed.append(f"{bid}/{cid}")
                    continue
                # If there is a tombstones ledger, check its format.
                ledger = f"{cid}/tombstones"
                if ledger in tree and (
                    tree[ledger].type != pygit2.GIT_OBJECT_TREE
                    or not all(
                        f.type == pygit2.GIT_OBJECT_BLOB
                        and re.fullmatch(LEDGER_FILE_PATTERN, f.name or "")
                        for f in cast(pygit2.Tree, tree[ledger])
                    )
                ):
                    malformed.append(f"{bid}/{ledger}")
        if malformed:
            raise RuntimeError(f"Malformed collection folders: {malformed}")

    def _check_monitored_collections(self, common_tree: pygit2.Tree) -> None:
        # Collections listed in monitor/changes must match the bucket branches.
        monitor_changes = json.loads(
            cast(pygit2.Blob, common_tree["monitor-changes.json"]).data
        )
        monitored = {(c["bucket"], c["collection"]) for c in monitor_changes["changes"]}
        collections = {
            (bid, cast(str, entry.name))
            for bid, tree in self._bucket_trees()
            for entry in tree
        }
        if unknown := sorted(f"{b}/{c}" for b, c in monitored - collections):
            raise RuntimeError(f"Monitored collections without folder: {unknown}")
        if stale := sorted(f"{b}/{c}" for b, c in collections - monitored):
            raise RuntimeError(f"Collection folders not monitored: {stale}")

    def _check_cert_chains(self, common_tree: pygit2.Tree) -> None:
        missing_certs = []
        for bid, tree in self._bucket_trees():
            for entry in tree:
                cid = entry.name
                metadata = json.loads(
                    cast(pygit2.Blob, tree[f"{cid}/{METADATA_FILE}"]).data
                )
                x5u = metadata.get("signature", {}).get("x5u", "")
                pem = urlparse(x5u).path.lstrip("/")
                if not pem or f"cert-chains/{pem}" not in common_tree:
                    missing_certs.append(f"{bid}/{cid}")
        if missing_certs:
            raise RuntimeError(f"Missing certificate chains for: {missing_certs}")

    def _check_lfs_files(self) -> None:
        known_lfs_file = os.path.join(
            self.settings.git_repo_path, "attachments", STARTUP_BUNDLE_FILE
        )
        if os.path.getsize(known_lfs_file) < LFS_POINTER_FILE_SIZE_BYTES:
            raise LFSPointerFoundError(
                f"{STARTUP_BUNDLE_FILE} is a Git LFS pointer file"
            )

    def get_head_info(self, branch: str = COMMON_BRANCH) -> dict:
        """
        Get the HEAD information for a specific branch.
        """
        refobj = self.repo.lookup_reference(f"refs/remotes/{REMOTE_NAME}/{branch}")
        commit = cast(pygit2.Commit, self.repo[refobj.target])
        return {
            "id": str(commit.id),
            "timestamp": commit.commit_time,
            "datetime": datetime.fromtimestamp(commit.commit_time).isoformat(),
        }

    @measure_git_read_time(operation="build_changeset")
    def get_collection_changeset(
        self, bid: str, cid: str, _since: int | None = None
    ) -> tuple[int, dict, list[dict]]:
        """
        Get the changeset for a specific collection.
        """
        # 1. Read the collection content at the tip of the bucket branch.
        try:
            refobj = self.repo.lookup_reference(
                f"refs/remotes/{REMOTE_NAME}/{GIT_REF_PREFIX}buckets/{bid}"
            )
        except KeyError:
            raise CollectionNotFound(bid, cid)
        commit = cast(pygit2.Commit, self.repo[refobj.target])
        tree = commit.tree
        if cid not in tree:
            raise CollectionNotFound(bid, cid)

        metadata = None
        records_by_id = {}
        timestamp = None
        for path, oid in self._scan_folder(tree, path=cid):
            # Get metadata, timestamp, and records from {cid}/ folder.
            bcontent = cast(pygit2.Blob, self.repo[oid]).data
            if path == TIMESTAMP_FILE:
                timestamp = int(bcontent)
                continue
            if path == METADATA_FILE:
                metadata = json.loads(bcontent.decode("utf-8"))
                continue
            if path == "metadata.json" or not path.endswith(".json"):
                # Ignore unknown files.
                continue
            # Each record is stored in a separate file named {id}.json
            rid = pathlib.Path(path).stem
            records_by_id[rid] = json.loads(bcontent.decode("utf-8"))
        assert metadata is not None, f"{METADATA_FILE} not found"
        assert timestamp is not None, f"{TIMESTAMP_FILE} not found"

        # 2. If _since is provided, only keep the records modified since then, and
        # add the tombstones of the records deleted since then.
        if _since is not None:
            changes = [
                record
                for record in records_by_id.values()
                if record.get("last_modified", 0) > _since
            ]
            max_tombstones_count = self.settings.storage_max_fetch_size - len(changes)
            changes += self._read_tombstones(
                tree,
                cid,
                _since,
                live_ids=set(records_by_id),
                max_tombstones_count=max_tombstones_count,
            )
        else:
            changes = list(records_by_id.values())

        # Sort records by last_modified desc.
        changes.sort(key=lambda r: r.get("last_modified", 0), reverse=True)
        return timestamp, metadata, changes

    def get_monitor_changes_changeset(
        self,
        _since: int | None = None,
        collection: str | None = None,
        bucket: str | None = None,
    ) -> tuple[int, dict, list[dict]]:
        """
        This is a specific case, since it is stored as a single file in the common branch.
        """
        bcontent = self._get_file_content("monitor-changes.json")
        content = json.loads(bcontent.decode("utf-8"))
        timestamp, metadata, changes = (
            content["timestamp"],
            content["metadata"],
            content["changes"],
        )

        if _since is not None:
            changes = [c for c in changes if c["last_modified"] > _since]

        if collection is not None:
            changes = [c for c in changes if c["collection"] == collection]

        if bucket is not None:
            changes = [c for c in changes if c["bucket"] == bucket]

        return timestamp, metadata, changes

    def get_server_info(self) -> dict:
        """
        Get the server information from the common branch.
        """
        bcontent = self._get_file_content("server-info.json")
        content = json.loads(bcontent.decode("utf-8"))
        return content

    def get_broadcasts(self) -> dict:
        """
        Get the broadcasts from the common branch.
        """
        try:
            bcontent = self._get_file_content("broadcasts.json")
            content = json.loads(bcontent.decode("utf-8"))
            return content
        except Exception as e:
            logger.error(e)
            return {
                "broadcasts": {},
                "code": 200,
            }

    def get_cert_chain(self, pem: str) -> str:
        """
        Get the certificate chain for a specific PEM file.
        """
        bcontent = self._get_file_content(f"cert-chains/{pem}")
        content = bcontent.decode("utf-8")
        return content

    @measure_git_read_time(operation="scan_folder")
    def _scan_folder(
        self, tree: pygit2.Tree, path: str
    ) -> Generator[tuple[str, pygit2.Oid], None, None]:
        """
        Scan a folder in the repository and return the list of files.
        """
        for entry in tree:
            if entry.name == path:
                if entry.type != pygit2.GIT_OBJECT_TREE:
                    raise ValueError(f"Path is not a folder: {path}")
                folder_tree = cast(pygit2.Tree, self.repo[entry.id])
                for subentry in folder_tree:
                    if subentry.type == pygit2.GIT_OBJECT_BLOB:
                        yield subentry.name or "", subentry.id

    def _tombstones_ledger_files(
        self, tree: pygit2.Tree, cid: str
    ) -> list[pygit2.Object]:
        """
        Return the files of deleted records, most recent first.

        Tombstones are stored in `{cid}/tombstones/{YYYYMM}.txt` files, with one
        `{timestamp}\t{rid}` per line.
        """
        try:
            folder = cast(pygit2.Tree, tree[f"{cid}/tombstones"])
        except KeyError:
            # No record was ever deleted in this collection.
            return []
        return sorted(folder, key=lambda entry: entry.name or "", reverse=True)

    def _parse_ledger_file(self, entry: pygit2.Object) -> list[tuple[int, str]]:
        """
        Parse a ledger file as a list of (deletion timestamp, record id),
        in the order they were appended, from the oldest to the most recent.
        """
        bcontent = cast(pygit2.Blob, self.repo[entry.id]).data
        tombstones = []
        for line in bcontent.decode("utf-8").splitlines():
            deleted_at, rid = line.rsplit(LEDGER_TIMESTAMP_SEPARATOR, 1)
            tombstones.append((int(deleted_at), rid))
        return tombstones

    def _read_tombstones(
        self,
        tree: pygit2.Tree,
        cid: str,
        _since: int,
        live_ids: set[str],
        max_tombstones_count: int,
    ) -> list[dict]:
        """
        Return the tombstones of the records deleted since the specified timestamp.

        Since ledger files are named by month, and their entries are sorted by
        timestamp, we read everything backwards and stop as soon as `_since` is
        reached: all the remaining entries and files are older.

        At most `max_tombstones_count` tombstones are returned. Since the most
        recent ones are read first, the oldest are dropped.
        """
        tombstones: dict[str, dict] = {}
        for entry in self._tombstones_ledger_files(tree, cid):
            for deleted_at, rid in reversed(self._parse_ledger_file(entry)):
                if len(tombstones) >= max_tombstones_count:
                    return list(tombstones.values())
                if deleted_at <= _since:
                    return list(tombstones.values())
                if rid in live_ids:
                    # Records that were deleted and created again are served as changes.
                    continue
                # A record can be deleted several times (deleted, created again,
                # deleted again). Since we read from the most recent, the first
                # tombstone we find for a record is the only relevant one.
                tombstones.setdefault(
                    rid, {"id": rid, "deleted": True, "last_modified": deleted_at}
                )

        return list(tombstones.values())

    @measure_git_read_time(operation="get_file_content")
    def _get_file_content(self, path: str, branch: str = COMMON_BRANCH) -> bytes:
        """
        Get the content of a file in the repository.
        """
        refobj = self.repo.lookup_reference(f"refs/remotes/{REMOTE_NAME}/{branch}")
        commit = self.repo[refobj.target]
        node = commit.tree

        parts = [p for p in path.strip("/").split("/") if p]
        if not parts:
            raise FileNotFoundError(f"Empty path: {path}")
        for i, name in enumerate(parts):
            try:
                entry = node[name]
            except KeyError:
                raise FileNotFoundError(f"File not found: {path}")

            obj = self.repo[entry.id]

            if i < len(parts) - 1:
                if entry.type == pygit2.GIT_OBJECT_BLOB:
                    raise FileNotFoundError(
                        f"Path component '{name}' is a file, not a directory: {path}"
                    )
                node = cast(pygit2.Tree, obj)  # descend into the subtree
            else:
                if entry.type != pygit2.GIT_OBJECT_BLOB:
                    raise IsADirectoryError(f"Path is a directory, not a file: {path}")
                return cast(pygit2.Blob, obj).data
        raise FileNotFoundError(f"File not found: {path}")


@asynccontextmanager
async def lifespan(app: FastAPI) -> Any:
    """
    Add a very simple in-memory cache to store data during the app lifespan.
    """
    # This tells dockerflow's version endpoint where to find the app directory.
    app.state.APP_DIR = HERE
    yield {"cache": {}}


app = FastAPI(title="Remote Settings Over Git", lifespan=lifespan, version=VERSION)
app.include_router(dockerflow_router, prefix=f"/{API_PREFIX[:-1]}", tags=["dockerflow"])
app.mount(f"/{API_PREFIX}__metrics__", prometheus_client.make_asgi_app())
app.add_middleware(MozlogRequestSummaryLogger)
app.add_middleware(RequestIdMiddleware)


# Errno values from https://github.com/Kinto/kinto/blob/7c8fb413/kinto/core/errors.py
ERRNO_BY_STATUS = {
    400: 107,  # INVALID_PARAMETERS
    422: 107,  # INVALID_PARAMETERS
    404: 111,  # MISSING_RESOURCE
    405: 115,  # METHOD_NOT_ALLOWED
    503: 201,  # BACKEND
}
DEFAULT_MESSAGES = {
    404: "The resource you are looking for could not be found.",
    405: "Method not allowed on this endpoint.",
}


def error_response(
    status_code: int,
    message: str,
    error: str | None = None,
    details: Any = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """
    Return a JSON error response matching the Kinto error format.
    See https://docs.kinto-storage.org/en/stable/api/1.x/errors.html
    """
    content = {
        "code": status_code,
        "errno": ERRNO_BY_STATUS.get(status_code, 999),
        "error": error or HTTPStatus(status_code).phrase,
        "message": message,
    }
    if details is not None:
        content["details"] = details
    return JSONResponse(status_code=status_code, content=content, headers=headers)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> Response:
    message = exc.detail
    if message == HTTPStatus(exc.status_code).phrase:
        # Raised by the router (eg. unknown URL), without custom message.
        message = DEFAULT_MESSAGES.get(exc.status_code, message)
    return error_response(exc.status_code, message, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> Response:
    # Mimic https://github.com/Kinto/kinto/blob/7c8fb413/kinto/core/errors.py#L131-L177
    details = [
        {
            # Note: Kinto uses `querystring` where FastAPI uses `query`.
            "location": error["loc"][0],
            "name": ".".join(str(part) for part in error["loc"][1:]),
            "description": error["msg"],
        }
        for error in exc.errors()
    ]
    first = details[0]
    return error_response(
        422,
        f"{first['name']} in {first['location']}: {first['description']}",
        error="Invalid parameters",
        details=details,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> Response:
    # This shouldn't be necessary when ran with `uvicorn``, which already does that.
    # Doing it here gives us more control on future requirements about format etc.,
    # and most importantly allows us to test it with `TestClient`.
    logger.exception(exc)
    # Mimic https://github.com/Kinto/kinto/blob/7c8fb413/kinto/core/views/errors.py#L107-L145
    return error_response(
        500, "A programmatic error occurred, developers have been informed"
    )


@app.middleware("http")
async def requests_metrics(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    global METRICS

    start_time = time.time()
    response = await call_next(request)
    elapsed_sec = time.time() - start_time

    labels = (
        request.method,
        request.scope["route"].name if "route" in request.scope else "unknown",
        response.status_code,
        request.path_params.get("bid", ""),
        request.path_params.get("cid", ""),
    )
    METRICS["request_summary"].labels(*labels).inc()  # ty: ignore[missing-union-attribute]
    METRICS["request_duration_seconds"].labels(*labels).observe(elapsed_sec)  # ty: ignore[missing-union-attribute]

    return response


@app.middleware("http")
async def set_default_headers(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    response = await call_next(request)
    settings = get_settings()
    if "cache-control" not in response.headers:
        response.headers["cache-control"] = (
            f"max-age={settings.cache_control_long_expires_seconds}"
        )
    return response


@checks.register
def git_repo_health() -> list:
    result = []
    try:
        git = GitService.dep(
            repo=get_repo(settings=get_settings()), settings=get_settings()
        )
        git.check_content()
    except LFSPointerFoundError as exc:
        result.append(checks.Error(str(exc), id="git.health.0002"))
    except Exception as exc:
        logger.exception(exc)
        result.append(checks.Error(str(exc), id="git.health.0003"))
    return result


@app.api_route("/", methods=["GET", "HEAD"])
def root() -> RedirectResponse:
    return RedirectResponse(f"/{API_PREFIX}", status_code=307)


@app.api_route(f"/{API_PREFIX[:-1]}", methods=["GET", "HEAD"])
def hello_unsuffixed() -> RedirectResponse:
    return RedirectResponse(f"/{API_PREFIX}", status_code=307)


@app.api_route(f"/{API_PREFIX}", methods=["GET", "HEAD"], response_model=HelloResponse)
def hello(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    git: GitService = Depends(GitService.dep),
) -> dict:
    if git.repo.workdir is None:
        raise HTTPException(
            status_code=503,
            detail=NO_GIT_ERROR,
        )

    # Determine attachments base URL
    attachments_base_url = settings.attachments_base_url
    if not attachments_base_url:
        assert settings.self_contained, (
            "ATTACHMENTS_BASE_URL is required when not SELF_CONTAINED"
        )
        attachments_base_url = str(request.url_for("attachments", path=""))
    if not attachments_base_url.endswith("/"):
        attachments_base_url += "/"

    server_info = git.get_server_info()
    common_branch_info = git.get_head_info()

    repo_age_seconds = int(time.time()) - common_branch_info["timestamp"]
    METRICS["repository_age_seconds"].set(repo_age_seconds)  # ty: ignore[missing-union-attribute]

    return {
        "project_name": server_info["project_name"],
        "project_docs": server_info["project_docs"],
        "http_api_version": "2.0",
        "project_version": app.version,
        "settings": {
            "readonly": True,
        },
        "git": {
            "common": common_branch_info,
        },
        "capabilities": {
            "attachments": {
                **server_info["capabilities"]["attachments"],
                "base_url": attachments_base_url,
            },
        },
    }


@app.api_route(
    f"/{API_PREFIX}buckets/monitor/collections/changes/changeset",
    methods=["GET", "HEAD"],
    response_model=ChangesetResponse,
)
def monitor_changes(
    request: Request,
    response: Response,
    _expected: Annotated[int, Query(ge=0)],
    _since: Annotated[int, Query(ge=0)] | None = None,
    bucket: str | None = None,
    collection: str | None = None,
    settings: Settings = Depends(get_settings),
    git: GitService = Depends(GitService.dep),
) -> ChangesetResponse | RedirectResponse:
    if _since and _expected > 0 and _expected < _since:
        # The client is already more recent than the expected timestamp (eg. it
        # received a debounced Push broadcast after a timer sync).
        # Redirect to a cacheable URL (`_expected={_since}`).
        params = dict(request.query_params)
        params["_expected"] = str(_since)
        return RedirectResponse(
            f"{request.url.path}?{urlencode(params)}", status_code=307
        )

    if _expected == 0 or f"{_expected}".startswith("9999"):
        response.headers["cache-control"] = (
            f"max-age={settings.cache_control_short_expires_seconds}"
        )

    timestamp, metadata, changes = git.get_monitor_changes_changeset(
        _since=_since, bucket=bucket, collection=collection
    )
    return ChangesetResponse(
        timestamp=timestamp,
        metadata=metadata,
        changes=changes,
    )


@app.api_route(
    f"/{API_PREFIX}buckets/{{bid}}/collections/{{cid}}/changeset",
    methods=["GET", "HEAD"],
    response_model=ChangesetResponse,
)
def collection_changeset(
    request: Request,
    response: Response,
    bid: Annotated[str, Path(pattern=NAME_PATTERN)],
    cid: Annotated[str, Path(pattern=NAME_PATTERN)],
    _expected: Annotated[int, Query(ge=0)],
    _since: Annotated[int, Query(ge=0)] | None = None,
    settings: Settings = Depends(get_settings),
    git: GitService = Depends(GitService.dep),
) -> ChangesetResponse | RedirectResponse:
    if _since and _expected > 0 and _expected < _since:
        # The client is already more recent than the expected timestamp.
        # Redirect to a cacheable URL (`_expected={_since}`).
        params = dict(request.query_params)
        params["_expected"] = str(_since)
        return RedirectResponse(
            f"{request.url.path}?{urlencode(params)}", status_code=307
        )

    try:
        timestamp, metadata, changes = git.get_collection_changeset(
            bid, cid, _since=_since
        )
    except CollectionNotFound:
        raise HTTPException(status_code=404, detail=f"{bid}/{cid} not found")

    if "-preview" in f"{bid}/{cid}":
        response.headers["cache-control"] = (
            f"max-age={settings.cache_control_short_expires_seconds}"
        )

    if settings.self_contained:
        # Certificate chains are served from this server.
        x5u = metadata["signature"]["x5u"]
        parsed = urlparse(x5u)
        rewritten_x5u = str(request.url_for("cert-chain", pem=parsed.path.lstrip("/")))
        metadata["signature"]["x5u"] = rewritten_x5u
        for signature in metadata["signatures"]:
            x5u = signature["x5u"]
            rewritten_x5u = str(
                request.url_for("cert-chain", pem=parsed.path.lstrip("/"))
            )
            signature["x5u"] = rewritten_x5u

    return ChangesetResponse(
        timestamp=timestamp,
        metadata=metadata,
        changes=changes,
    )


@app.api_route(
    f"/{API_PREFIX}__broadcasts__",
    methods=["GET", "HEAD"],
    response_model=BroadcastsResponse,
)
def broadcasts(
    response: Response,
    settings: Settings = Depends(get_settings),
    git: GitService = Depends(GitService.dep),
) -> dict:
    response.headers["cache-control"] = (
        f"max-age={settings.cache_control_short_expires_seconds}"
    )
    return git.get_broadcasts()


@app.api_route(
    f"/{API_PREFIX}cert-chains/{{pem:path}}",
    methods=["GET", "HEAD"],
    response_class=PlainTextResponse,
    name="cert-chain",
)
def cert_chain(
    pem: str,
    response: Response,
    settings: Settings = Depends(get_settings),
) -> str:
    if not settings.self_contained:
        raise HTTPException(status_code=404, detail="cert-chains/ not enabled")
    try:
        response.headers["cache-control"] = (
            f"max-age={settings.cache_control_static_expires_seconds}"
        )
        # Load the Git repo here and not via a FastAPI dependency,
        # to avoid loading when self-contained.
        repo = get_repo(
            settings=settings, cache_bust=get_last_modified(settings=settings)
        )
        git = GitService.dep(repo=repo, settings=settings)
        return git.get_cert_chain(pem)
    except FileNotFoundError, IsADirectoryError:
        raise HTTPException(status_code=404, detail=f"{pem} not found")


@app.api_route(
    f"/{API_PREFIX}attachments/{{path:path}}",
    methods=["GET", "HEAD"],
    name="attachments",
    response_model=None,
)
def attachments(
    request: Request,
    path: str,
    settings: Settings = Depends(get_settings),
) -> StreamingResponse | FileResponse:
    if not settings.self_contained:
        raise HTTPException(status_code=404, detail="attachments/ not enabled")

    base_dir = os.path.join(os.path.realpath(settings.git_repo_path), "attachments")

    # Normalize requested_path
    # Translate '..' and remove redundant separators.
    # This is ugly but CodeQL does not like pathlib.Path.resolve().
    requested_path = os.path.normpath(os.path.join(base_dir, path))

    # Prevent directory traversal: ensure requested_path is inside base_dir
    # See https://codeql.github.com/codeql-query-help/python/py-path-injection/
    if not requested_path.startswith(base_dir):
        raise HTTPException(status_code=400, detail="Invalid path")

    if not os.path.exists(requested_path) or not os.path.isfile(requested_path):
        raise HTTPException(status_code=404, detail=f"Attachment {path} not found")

    # Make sure we won't serve the LFS pointer file to clients.
    if os.path.getsize(requested_path) < LFS_POINTER_FILE_SIZE_BYTES:
        content = open(requested_path, "rb").read()
        if content.startswith(b"version https://git-lfs.github.com/spec/v1"):
            raise LFSPointerFoundError(f"{path} is a Git LFS pointer file")

    # The startup bundle contains all collections changesets.
    # Their x5u URLs must be rewritten to point to this server.
    if path == STARTUP_BUNDLE_FILE:
        # Load the Git repo here and not via a FastAPI dependency,
        # to avoid loading it for the all 4XX responses cases above.
        repo = get_repo(
            settings=settings, cache_bust=get_last_modified(settings=settings)
        )
        git = GitService.dep(repo=repo, settings=settings)
        cached = request.state.cache.get("_cached_startup_bundle")
        current_commit: str = git.get_head_info()["id"]
        if cached != current_commit:
            logger.info("Rewriting x5u URL inside startup bundle")
            # Read from disk
            content = open(requested_path, "rb").read()
            startup_changesets = read_json_mozlz4(content)
            for changeset in startup_changesets:
                x5u = changeset["metadata"]["signature"]["x5u"]
                parsed = urlparse(x5u)
                rewritten_x5u = str(
                    request.url_for("cert-chain", pem=parsed.path.lstrip("/"))
                )
                changeset["metadata"]["signature"]["x5u"] = rewritten_x5u

            # Dump into memory bytes and cache content to skip rewriting next time.
            buffer = io.BytesIO()
            write_json_mozlz4(buffer, startup_changesets)
            request.state.cache["_cached_startup_content"] = buffer
            request.state.cache["_cached_startup_bundle"] = current_commit

        cached_content: io.BytesIO = request.state.cache["_cached_startup_content"]
        cached_content.seek(0)
        # Stream from memory.
        return StreamingResponse(
            cached_content,
            media_type="application/x-mozlz4",
            headers={
                "cache-control": f"max-age={settings.cache_control_static_expires_seconds}"
            },
        )

    # Stream from disk
    mimetype, _ = mimetypes.guess_type(requested_path)
    return FileResponse(
        requested_path,
        media_type=mimetype,
        headers={
            "cache-control": f"max-age={settings.cache_control_static_expires_seconds}"
        },
    )


def app_factory() -> FastAPI:
    """
    Factory function to create and configure the ASGI application.
    Only works with ``--factory`` CLI flag.
    """
    global app
    settings = get_settings()
    if settings.sentry_dsn:
        # The FastAPI integration is enabled automatically when `fastapi` package is installed.
        sentry_sdk.init(
            dsn=str(settings.sentry_dsn),
            environment=settings.sentry_env.value if settings.sentry_env else None,
            integrations=[
                # Same levels as Kinto (debug for breadcrumbs, warning for events)
                # https://github.com/Kinto/kinto/blob/ec8cdeb112dd/kinto/core/initialization.py#L329-L343
                LoggingIntegration(level=logging.DEBUG, event_level=logging.WARNING),
            ],
        )
        logger.info("Sentry SDK initialized")
    else:
        logger.warning("Sentry not configured")
    app = wrap_asgi_with_proxy_headers(app, trusted_hosts=settings.trusted_hosts)
    return app
