import requests


def test_heartbeat(git_reader_server: str) -> None:
    resp = requests.get(f"{git_reader_server}/__heartbeat__")
    assert resp.status_code == 200, resp.text


def test_hello(git_reader_server: str) -> None:
    resp = requests.get(f"{git_reader_server}/")
    assert resp.status_code == 200
    assert resp.json()["project_version"]


def test_collection_changeset(git_reader_server: str) -> None:
    resp = requests.get(
        f"{git_reader_server}/buckets/monitor/collections/changes/changeset",
        params={"_expected": 0},
    )
    assert resp.status_code == 200
    changes = resp.json()["changes"]
    assert changes

    entry = changes[0]
    resp = requests.get(
        f"{git_reader_server}/buckets/{entry['bucket']}/collections/{entry['collection']}/changeset",
        params={"_expected": entry["last_modified"]},
    )
    assert resp.status_code == 200
    changeset = resp.json()
    assert changeset["timestamp"] == entry["last_modified"]
    assert changeset["metadata"]["signatures"]
