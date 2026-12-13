import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sync_naming import (
    IMAGE_EXTENSIONS,
    _album_chunks,
    _browse_extension,
    _caption_text,
    _content_changed,
    _format_duration,
    _hashtag,
    _mirror_remote_path,
    _scene_is_curated,
    build_browse_display_name,
    build_browse_remote_path,
    build_gallery_browse_display_name,
    build_image_browse_remote_path,
    is_image_file,
    resolve_local_path,
    scene_presentation,
)


def make_scene(**overrides):
    scene = {
        "id": "1",
        "title": "A Scene",
        "code": "ABC-1",
        "date": "2024-03-04",
        "studio": {"name": "Studio One"},
        "performers": [{"name": "Perf One"}],
        "tags": [{"name": "tag one"}],
        "stash_ids": [{"stash_id": "abcd"}],
    }
    scene.update(overrides)
    return scene


class TestCaptionHelpers(unittest.TestCase):
    def test_caption_text_compacts_whitespace_and_strips_slashes(self):
        self.assertEqual(_caption_text("a  b\n c/d\\e"), "a b c∕d∖e")

    def test_caption_text_respects_limit(self):
        self.assertEqual(_caption_text("x" * 200, 10), "x" * 10)

    def test_hashtag_bare_unicode_token(self):
        self.assertEqual(_hashtag("my tag"), "#my_tag")
        self.assertEqual(_hashtag(""), "")
        self.assertEqual(_hashtag("!!!"), "")

    def test_format_duration(self):
        self.assertEqual(_format_duration(None), "")
        self.assertEqual(_format_duration(59), "0:59")
        self.assertEqual(_format_duration(61), "1:01")
        self.assertEqual(_format_duration(3661), "1:01:01")
        self.assertEqual(_format_duration("bad"), "")


class TestBrowsePaths(unittest.TestCase):
    def test_scene_browse_path_carries_caption_details(self):
        path = build_browse_remote_path(make_scene(), "/data/lib/file.mp4", 3661, 1920, 1080)
        self.assertTrue(path.startswith("/stash-browse/1/"))
        self.assertIn("A Scene", path)
        self.assertIn("ABC-1", path)
        self.assertIn("1:01:01", path)
        self.assertIn("1920x1080", path)
        self.assertIn("#Studio_One", path)
        self.assertIn("#tag_one", path)
        self.assertTrue(path.endswith(".mp4"))

    def test_scene_browse_path_details_dedup_shared_builder(self):
        no_code = build_browse_remote_path(make_scene(code=None, date=None), "/x/y.mp4", None, None, None)
        self.assertNotIn("·", no_code.split("/")[-1].split("|")[0])

    def test_image_browse_path(self):
        image = {
            "id": "9",
            "title": "Poster",
            "code": "P-1",
            "date": "2025-01-01",
            "tags": [{"name": "pinup"}],
            "visual_files": [{"path": "/data/poster.jpg"}],
        }
        path = build_image_browse_remote_path(image, 800, 600)
        self.assertTrue(path.startswith("/stash-browse/image/9/"))
        self.assertIn("800x600", path)
        self.assertTrue(path.endswith(".jpg"))

    def test_image_browse_path_zip_extension_falls_back_to_jpg(self):
        image = {"id": "9", "title": "z", "visual_files": [{"path": "/data/g.zip"}]}
        self.assertTrue(build_image_browse_remote_path(image, None, None).endswith(".jpg"))

    def test_gallery_display_name_includes_photo_count(self):
        gallery = {"id": "4", "title": "Gal", "image_count": 12, "date": "2024-01-01"}
        name = build_gallery_browse_display_name(gallery, ".jpg")
        self.assertIn("12 photos", name)
        self.assertTrue(name.endswith(".jpg"))

    def test_display_name_truncates_to_caption_limit(self):
        name = build_browse_display_name("t" * 800, [], [], ".mp4")
        self.assertLessEqual(len(name), 700)
        self.assertTrue(name.endswith(".mp4"))


class TestClassification(unittest.TestCase):
    def test_scene_presentation_modes(self):
        self.assertEqual(scene_presentation("/x/a.mp4", "archive"), "document")
        self.assertEqual(scene_presentation("/x/a.mp4", "browse"), "video")
        self.assertEqual(scene_presentation("/x/a.jpg", "browse"), "photo")

    def test_is_image_file(self):
        self.assertTrue(is_image_file("/x/a.JPG"))
        self.assertFalse(is_image_file("/x/a.mp4"))
        for ext in IMAGE_EXTENSIONS:
            self.assertTrue(is_image_file(f"/x/a{ext}"))

    def test_mirror_remote_path(self):
        self.assertEqual(_mirror_remote_path("/data/x"), "/data/x")
        self.assertEqual(_mirror_remote_path("data/x"), "/data/x")

    def test_browse_extension(self):
        self.assertEqual(_browse_extension("/x/a.png", 1), ".png")
        self.assertEqual(_browse_extension("/x/a.zip", 1), ".jpg")
        self.assertEqual(_browse_extension("", 1), ".jpg")

    def test_album_chunks_of_ten(self):
        chunks = _album_chunks(list(range(25)))
        self.assertEqual([len(c) for c in chunks], [10, 10, 5])

    def test_content_changed_by_fingerprint(self):
        row = {"fingerprint": "md5=aaa", "size": 100}
        fp_a = {"fingerprints": [{"type": "md5", "value": "aaa"}], "size": 200}
        fp_b = {"fingerprints": [{"type": "md5", "value": "bbb"}], "size": 100}
        self.assertFalse(_content_changed(fp_a, row))
        self.assertTrue(_content_changed(fp_b, row))
        self.assertFalse(_content_changed({"size": 100}, {"size": 100}))
        self.assertTrue(_content_changed({"size": 101}, {"size": 100}))
        self.assertFalse(_content_changed({"size": 101}, None))

    def test_scene_is_curated(self):
        self.assertTrue(_scene_is_curated(make_scene()))
        self.assertFalse(_scene_is_curated(make_scene(title="")))
        self.assertFalse(_scene_is_curated(make_scene(tags=[])))
        self.assertFalse(_scene_is_curated(make_scene(stash_ids=[])))
        self.assertFalse(_scene_is_curated(make_scene(stash_ids=[{"stash_id": ""}])))


class TestResolveLocalPath(unittest.TestCase):
    def test_passthrough_for_missing_path(self):
        self.assertEqual(resolve_local_path(""), "")
        self.assertEqual(resolve_local_path("/nonexistent-xyz/file.mp4"), "/nonexistent-xyz/file.mp4")


if __name__ == "__main__":
    unittest.main()
