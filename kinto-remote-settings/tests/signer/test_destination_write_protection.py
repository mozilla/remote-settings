import os
import unittest

import webtest
from kinto import main as kinto_main

from .support import get_user_headers


HERE = os.path.abspath(os.path.dirname(__file__))


class DestinationRecordWriteProtectionTest(unittest.TestCase):
    def setUp(self):
        settings = {
            "kinto.userid_hmac_secret": "test-secret",
            "multiauth.policies": "basicauth",
            "kinto.includes": "kinto_remote_settings.signer",
            "storage_backend": "kinto.core.storage.memory",
            "permission_backend": "kinto.core.permission.memory",
            "cache_backend": "kinto.core.cache.memory",
            "signer.to_review_enabled": "false",
            "kinto.signer.signer_backend": "kinto_remote_settings.signer.backends.local_ecdsa",
            "kinto.signer.ecdsa.private_key": os.path.join(HERE, "ecdsa.private.pem"),
            "kinto.signer.resources": (
                "/buckets/source -> /buckets/preview -> /buckets/main\n"
                "/buckets/source/collections/no-preview -> /buckets/main/collections/no-preview"
            ),
        }
        self.app = webtest.TestApp(kinto_main({}, **settings))
        self.headers = get_user_headers("alice")
        self.userid = self.app.get("/v1/", headers=self.headers).json["user"]["id"]

        # Creating the source bucket and collection causes the signer to lazily
        # create /buckets/preview and /buckets/main with write granted to alice.
        self.app.put_json("/v1/buckets/source", headers=self.headers)
        self.app.put_json("/v1/buckets/source/collections/cid", headers=self.headers)

    def test_creator_cannot_create_record_in_preview_or_destination(self):
        # kinto.core.storage.memory does not roll back writes when ResourceChanged
        # aborts the transaction; PostgreSQL rolls back atomically on HTTPForbidden.
        for bucket in ("preview", "main"):
            resp = self.app.post_json(
                f"/v1/buckets/{bucket}/collections/cid/records",
                {"data": {"title": "tampered"}},
                headers=self.headers,
                status=403,
            )
            assert "signer-managed" in resp.json["message"]

    def test_creator_cannot_create_record_in_specific_signer_destination(self):
        self.app.put_json(
            "/v1/buckets/source/collections/no-preview", headers=self.headers
        )
        resp = self.app.post_json(
            "/v1/buckets/main/collections/no-preview/records",
            {"data": {"title": "tampered"}},
            headers=self.headers,
            status=403,
        )
        assert "signer-managed" in resp.json["message"]

    def test_creator_cannot_update_or_delete_signer_published_record(self):
        created = self.app.post_json(
            "/v1/buckets/source/collections/cid/records",
            {"data": {"id": "rec-1", "title": "original"}},
            headers=self.headers,
        )
        assert created.status_code == 201

        # Trigger signing so the plugin writes rec-1 into preview and main.
        self.app.patch_json(
            "/v1/buckets/source/collections/cid",
            {"data": {"status": "to-sign"}},
            headers=self.headers,
        )

        for bucket in ("preview", "main"):
            record_url = f"/v1/buckets/{bucket}/collections/cid/records/rec-1"
            self.app.patch_json(
                record_url,
                {"data": {"title": "tampered"}},
                headers=self.headers,
                status=403,
            )
            self.app.delete(record_url, headers=self.headers, status=403)

    def test_source_and_unmanaged_collections_remain_writable(self):
        self.app.post_json(
            "/v1/buckets/source/collections/cid/records",
            {"data": {"title": "allowed"}},
            headers=self.headers,
            status=201,
        )
        # no-preview overrides the bucket-wide signer so /buckets/preview/collections/no-preview
        # is not managed by any signer.
        self.app.put_json(
            "/v1/buckets/preview/collections/no-preview", headers=self.headers
        )
        self.app.post_json(
            "/v1/buckets/preview/collections/no-preview/records",
            {"data": {"title": "allowed"}},
            headers=self.headers,
            status=201,
        )

    def test_destination_records_writable_once_source_is_deleted(self):
        self.app.app.registry.settings["bucket_write_principals"] = self.userid
        self.app.delete("/v1/buckets/source/collections/cid", headers=self.headers)
        self.app.post_json(
            "/v1/buckets/preview/collections/cid/records",
            {"data": {"title": "after-delete"}},
            headers=self.headers,
            status=201,
        )

    def test_preview_bucket_remains_readable_by_creator(self):
        resp = self.app.get("/v1/buckets/preview", headers=self.headers)
        assert resp.status_code == 200
