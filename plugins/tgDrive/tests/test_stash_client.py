import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stash_client import StashClient, parse_version


class FakeResponse:
    """Context-manager fake for urllib.request.urlopen responses."""

    def __init__(self, payload: bytes):
        self.payload = payload
        self._pos = 0

    def read(self, n=-1):
        if self._pos >= len(self.payload):
            return b""
        size = len(self.payload) if not n or n < 0 else min(n, len(self.payload) - self._pos)
        chunk = self.payload[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def call_variables(mock_exec):
    """Positional arguments of StashClient.execute are (query, variables)."""
    return mock_exec.call_args.args[1]


class TestVersionParsing(unittest.TestCase):
    def test_parse_release_version(self):
        self.assertEqual(parse_version("v0.31.1"), (0, 31))
        self.assertEqual(parse_version("v0.28.0"), (0, 28))
        self.assertEqual(parse_version("v0.31.1-167-gb872e360"), (0, 31))

    def test_parse_garbage(self):
        self.assertIsNone(parse_version("unknown"))
        self.assertIsNone(parse_version(""))
        self.assertIsNone(parse_version(None))


class TestBackupDatabaseInput(unittest.TestCase):
    def setUp(self):
        self.client = StashClient(base_url="http://localhost:9999")

    def _set_version(self, version):
        self.client._version_cache = version

    def test_include_blobs_sent_on_031_plus(self):
        self._set_version("v0.31.1")
        with patch.object(self.client, "execute", return_value={"backupDatabase": "http://x/y.zip"}) as mock_exec:
            self.client.backup_database(include_blobs=True)
        self.assertEqual(call_variables(mock_exec)["input"], {"download": True, "includeBlobs": True})

    def test_include_blobs_omitted_on_030(self):
        self._set_version("v0.30.0")
        with patch.object(self.client, "execute", return_value={"backupDatabase": "http://x/y.zip"}) as mock_exec:
            self.client.backup_database(include_blobs=True)
        self.assertEqual(call_variables(mock_exec)["input"], {"download": True})

    def test_include_blobs_omitted_when_version_unknown(self):
        self._set_version("unknown")
        with patch.object(self.client, "execute", return_value={"backupDatabase": "http://x/y.zip"}) as mock_exec:
            self.client.backup_database(include_blobs=True)
        self.assertEqual(call_variables(mock_exec)["input"], {"download": True})


class TestPluginSettings(unittest.TestCase):
    def test_get_plugin_settings_reads_configuration_map(self):
        client = StashClient(base_url="http://localhost:9999")
        fake_data = {"configuration": {"plugins": {"tgDrive": {"backup_scenes": True, "max_file_size_gb": 4}}}}
        with patch.object(client, "execute", return_value=fake_data) as mock_exec:
            settings = client.get_plugin_settings("tgDrive")
        self.assertEqual(settings, {"backup_scenes": True, "max_file_size_gb": 4})
        self.assertIn("configuration { plugins }", mock_exec.call_args.args[0])

    def test_get_plugin_settings_missing_plugin(self):
        client = StashClient(base_url="http://localhost:9999")
        fake_data = {"configuration": {"plugins": {}}}
        with patch.object(client, "execute", return_value=fake_data):
            self.assertEqual(client.get_plugin_settings("tgDrive"), {})

    def test_get_config_file_path(self):
        client = StashClient(base_url="http://localhost:9999")
        fake_data = {"configuration": {"general": {"configFilePath": "/root/.stash/config.yml"}}}
        with patch.object(client, "execute", return_value=fake_data):
            self.assertEqual(client.get_config_file_path(), "/root/.stash/config.yml")


class TestExportObjects(unittest.TestCase):
    def test_export_input_shape(self):
        client = StashClient(base_url="http://localhost:9999")
        with patch.object(client, "execute", return_value={"exportObjects": "http://x/export.zip"}) as mock_exec:
            url = client.export_objects()
        self.assertEqual(url, "http://x/export.zip")
        inp = call_variables(mock_exec)["input"]
        self.assertEqual(inp["scenes"], {"all": True})
        self.assertEqual(inp["images"], {"all": True})
        self.assertEqual(inp["galleries"], {"all": True})
        self.assertEqual(inp["performers"], {"all": True})
        self.assertEqual(inp["studios"], {"all": True})
        self.assertEqual(inp["tags"], {"all": True})
        self.assertEqual(inp["groups"], {"all": True})
        self.assertTrue(inp["includeDependencies"])


class TestFindImagesAndGalleries(unittest.TestCase):
    def test_find_images_requests_union_fragments_and_gallery_ids(self):
        client = StashClient(base_url="http://localhost:9999")
        fake_data = {"findImages": {"count": 0, "images": []}}
        with patch.object(client, "execute", return_value=fake_data) as mock_exec:
            client.find_images(page=2, per_page=100)
        query = mock_exec.call_args.args[0]
        # VisualFile is a union: both inline fragments are required to read
        # path/size, and video clip members need duration from VideoFile.
        self.assertIn("... on ImageFile", query)
        self.assertIn("... on VideoFile", query)
        self.assertIn("duration", query)
        self.assertIn("galleries {", query)
        self.assertIn("paths {", query)
        self.assertIn("fingerprints {", query)
        variables = call_variables(mock_exec)
        self.assertEqual(variables["filter"], {
            "page": 2, "per_page": 100, "sort": "updated_at", "direction": "ASC",
        })

    def test_find_galleries_requests_files_and_folder(self):
        client = StashClient(base_url="http://localhost:9999")
        fake_data = {"findGalleries": {"count": 0, "galleries": []}}
        with patch.object(client, "execute", return_value=fake_data) as mock_exec:
            client.find_galleries(page=1, per_page=40)
        query = mock_exec.call_args.args[0]
        # files non-empty marks a zip-based gallery; folder marks folder-based.
        self.assertIn("files {", query)
        self.assertIn("folder {", query)
        self.assertIn("image_count", query)
        self.assertIn("fingerprints {", query)


class TempPathMixin:
    def _temp_path(self, name):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        return os.path.join(tmpdir.name, name)


class TestImportObjectsMultipart(TempPathMixin, unittest.TestCase):
    def test_multipart_body_shape(self):
        client = StashClient(base_url="http://localhost:9999", api_key="KEY123")
        tmp = self._temp_path("export.zip")
        with open(tmp, "wb") as f:
            f.write(b"PK-zip-bytes")

        req_holder = {}

        def fake_urlopen(req, timeout=None):
            req_holder["req"] = req
            return FakeResponse(json.dumps({"data": {"importObjects": "77"}}).encode())

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            job_id = client.import_objects(tmp, duplicate_behaviour="OVERWRITE", missing_ref_behaviour="CREATE")

        self.assertEqual(job_id, "77")
        req = req_holder["req"]
        content_type = req.headers.get("Content-type")
        self.assertIn("multipart/form-data", content_type)
        # API key auth travels with the upload
        self.assertEqual(req.headers.get("Apikey"), "KEY123")

        body = req.data
        boundary = content_type.split("boundary=")[1].encode()
        parts = body.split(b"--" + boundary)

        # operations field carries the mutation with the enum literals
        operations_blob = [p for p in parts if b'name="operations"' in p]
        self.assertTrue(operations_blob, "operations field missing")
        operations = json.loads(operations_blob[0].split(b"\r\n\r\n", 1)[1])
        self.assertIn("importObjects(input: {file: $file", operations["query"])
        self.assertIn("duplicateBehaviour: OVERWRITE", operations["query"])
        self.assertIn("missingRefBehaviour: CREATE", operations["query"])
        self.assertEqual(operations["variables"], {"file": None})

        # map field binds file part 0 to variables.file
        map_blob = [p for p in parts if b'name="map"' in p]
        files_map = json.loads(map_blob[0].split(b"\r\n\r\n", 1)[1])
        self.assertEqual(files_map, {"0": ["variables.file"]})

        # the zip bytes are in the file part
        self.assertIn(b"PK-zip-bytes", body)


class TestJobs(unittest.TestCase):
    def test_wait_for_job_polls_until_finished(self):
        client = StashClient(base_url="http://localhost:9999")
        statuses = [
            {"id": "1", "status": "RUNNING", "progress": 0.5},
            {"id": "1", "status": "FINISHED", "progress": 1.0},
        ]
        with patch.object(client, "get_job", side_effect=statuses):
            status = client.wait_for_job("1", timeout_seconds=10, poll_interval=0.01)
        self.assertEqual(status, "FINISHED")

    def test_wait_for_job_failure(self):
        client = StashClient(base_url="http://localhost:9999")
        statuses = [
            {"id": "1", "status": "RUNNING"},
            {"id": "1", "status": "FAILED", "error": "boom"},
        ]
        with patch.object(client, "get_job", side_effect=statuses):
            status = client.wait_for_job("1", timeout_seconds=10, poll_interval=0.01)
        self.assertEqual(status, "FAILED")

    def test_wait_for_job_timeout(self):
        client = StashClient(base_url="http://localhost:9999")
        with patch.object(client, "get_job", return_value={"id": "1", "status": "RUNNING"}):
            status = client.wait_for_job("1", timeout_seconds=0.01, poll_interval=0.05)
        self.assertEqual(status, "TIMEOUT")


class TestDownloadFile(TempPathMixin, unittest.TestCase):
    def test_relative_download_link_joins_base_url(self):
        client = StashClient(base_url="http://stash:9999", api_key="KEY")
        req_holder = {}

        def fake_urlopen(req, timeout=None):
            req_holder["req"] = req
            return FakeResponse(b"file-bytes")

        dest = self._temp_path("download.zip")
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.download_file("/downloads/abcd/export.zip", dest)

        self.assertEqual(req_holder["req"].full_url, "http://stash:9999/downloads/abcd/export.zip")
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"file-bytes")

    def test_absolute_download_link_used_verbatim(self):
        client = StashClient(base_url="http://stash:9999")
        req_holder = {}

        def fake_urlopen(req, timeout=None):
            req_holder["req"] = req
            return FakeResponse(b"file-bytes")

        dest = self._temp_path("download.zip")
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.download_file("http://stash:9999/downloads/abcd/x.zip", dest)
        self.assertEqual(req_holder["req"].full_url, "http://stash:9999/downloads/abcd/x.zip")


class TestFindScenesQuery(unittest.TestCase):
    def test_find_scenes_requests_fingerprints(self):
        client = StashClient(base_url="http://localhost:9999")
        fake_data = {"findScenes": {"count": 0, "scenes": []}}
        with patch.object(client, "execute", return_value=fake_data) as mock_exec:
            client.find_scenes(page=1, per_page=40)
        query = mock_exec.call_args.args[0]
        self.assertIn("files {", query)
        self.assertIn("fingerprints {", query)
        self.assertIn("duration", query)


class TestFileFingerprint(unittest.TestCase):
    def test_stable_sorted_derivation(self):
        from stash_client import file_fingerprint

        file_a = {"fingerprints": [
            {"type": "md5", "value": "abc"},
            {"type": "oshash", "value": "xyz"},
        ]}
        file_b = {"fingerprints": [
            {"type": "oshash", "value": "xyz"},
            {"type": "md5", "value": "abc"},
        ]}
        self.assertEqual(file_fingerprint(file_a), file_fingerprint(file_b))
        self.assertIn("md5=abc", file_fingerprint(file_a))

    def test_no_fingerprints_yields_none(self):
        from stash_client import file_fingerprint

        self.assertIsNone(file_fingerprint({}))
        self.assertIsNone(file_fingerprint({"fingerprints": []}))
        self.assertIsNone(file_fingerprint({"fingerprints": [{"type": "md5"}]}))


class TestDownloadImageChunked(TempPathMixin, unittest.TestCase):
    def test_download_image_streams_chunks(self):
        client = StashClient(base_url="http://stash:9999")
        payload = os.urandom(3 * 1024 * 1024 + 7)

        class ChunkedResponse:
            def __init__(self, data):
                self._data = data
                self._pos = 0

            def read(self, n=-1):
                if self._pos >= len(self._data):
                    return b""
                size = len(self._data) - self._pos if not n or n < 0 else min(n, len(self._data) - self._pos)
                chunk = self._data[self._pos:self._pos + size]
                self._pos += len(chunk)
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        dest = self._temp_path("shot.jpg")
        with patch("urllib.request.urlopen", return_value=ChunkedResponse(payload)):
            self.assertTrue(client.download_image("/scenes/1/screenshot", dest))
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), payload)

    def test_download_image_failure_returns_false(self):
        client = StashClient(base_url="http://stash:9999")
        dest = self._temp_path("shot.jpg")
        with patch("urllib.request.urlopen", side_effect=OSError("down")):
            self.assertFalse(client.download_image("/x", dest))


class TestFileFingerprintFastPath(unittest.TestCase):
    def test_missing_key_returns_none_without_work(self):
        from stash_client import file_fingerprint

        self.assertIsNone(file_fingerprint({"path": "/x"}))
        self.assertIsNone(file_fingerprint({"fingerprints": None}))

    def test_single_fingerprint(self):
        from stash_client import file_fingerprint

        self.assertEqual(
            file_fingerprint({"fingerprints": [{"type": "md5", "value": "abc"}]}),
            "md5=abc",
        )


class TestImportObjectsByteExactness(TempPathMixin, unittest.TestCase):
    def test_multipart_wire_bytes_exact(self):
        client = StashClient(base_url="http://localhost:9999")
        file_bytes = bytes(range(256)) * 40
        tmp = self._temp_path("export.zip")
        with open(tmp, "wb") as f:
            f.write(file_bytes)

        req_holder = {}

        def fake_urlopen(req, timeout=None):
            req_holder["req"] = req
            return FakeResponse(json.dumps({"data": {"importObjects": "5"}}).encode())

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client.import_objects(tmp)

        body = req_holder["req"].data
        content_type = req_holder["req"].headers.get("Content-type")
        boundary = content_type.split("boundary=")[1].encode()
        crlf = b"\r\n"

        # Rebuild the expected body independently and compare byte-for-byte.
        query = (
            "mutation($file: Upload!) {"
            " importObjects(input: {file: $file,"
            " duplicateBehaviour: OVERWRITE,"
            " missingRefBehaviour: CREATE})"
            " }"
        )
        operations = json.dumps({"query": query, "variables": {"file": None}}).encode()
        files_map = json.dumps({"0": ["variables.file"]}).encode()
        expected = crlf.join([
            b"--" + boundary,
            b'Content-Disposition: form-data; name="operations"',
            b"",
            operations,
            b"--" + boundary,
            b'Content-Disposition: form-data; name="map"',
            b"",
            files_map,
            b"--" + boundary,
            b'Content-Disposition: form-data; name="0"; filename="export.zip"',
            b"Content-Type: application/zip",
            b"",
            file_bytes,
            b"--" + boundary + b"--",
        ])
        self.assertEqual(body, expected)


if __name__ == "__main__":
    unittest.main()
