import os
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from services.file_storage import (
    decode_data_uri,
    decode_image,
    file_path,
    write_file,
)


class FileStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_root = os.environ.get("APP_FILE_STORAGE_DIR")
        os.environ["APP_FILE_STORAGE_DIR"] = self.temp_dir.name

    def tearDown(self):
        if self.previous_root is None:
            os.environ.pop("APP_FILE_STORAGE_DIR", None)
        else:
            os.environ["APP_FILE_STORAGE_DIR"] = self.previous_root
        self.temp_dir.cleanup()

    def test_write_file_persists_content_outside_database(self):
        result = write_file("attachment-123", b"file-content")

        self.assertEqual(result, Path(self.temp_dir.name) / "attachment-123")
        self.assertEqual(result.read_bytes(), b"file-content")

    def test_file_id_rejects_path_traversal(self):
        with self.assertRaises(HTTPException):
            file_path("../outside")

    def test_decode_data_uri_returns_mime_and_bytes(self):
        mime_type, content = decode_data_uri("data:text/plain;base64,SGVsbG8=")

        self.assertEqual(mime_type, "text/plain")
        self.assertEqual(content, b"Hello")

    def test_decode_image_normalizes_valid_image(self):
        one_pixel_png = (
            "data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/"
            "wXcAAAAASUVORK5CYII="
        )

        result = decode_image(one_pixel_png)

        self.assertTrue(result.startswith(b"\xff\xd8"))
        self.assertTrue(result.endswith(b"\xff\xd9"))


if __name__ == "__main__":
    unittest.main()