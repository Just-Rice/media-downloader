"""Tests for the download API. yt-dlp is replaced by a stand-in, so nothing touches the network."""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as downloader  # noqa: E402
from yt_dlp import YoutubeDL  # noqa: E402

URL = "https://video.example/canoe"


def stream(format_id, height=None, size=None, ext="mp4", audio=False):
    return {
        "format_id": format_id, "ext": ext, "height": height, "filesize": size, "url": URL,
        "vcodec": "none" if audio else "h264", "acodec": "aac" if audio else "none",
    }


class FakeYoutubeDL(YoutubeDL):
    """Real option handling and format selection; fake extraction and download."""

    info = {}
    error = None
    release = None  # when set, the download waits for it part-way through

    def extract_info(self, url, download=True, **_):
        if self.error:
            raise self.error
        return dict(self.info)

    def process_ie_result(self, info, download=True, extra_info=None):
        path = self.params["outtmpl"]["default"].split("%(title)")[0] + "Canoe.mp4"
        hook = self.params["progress_hooks"][0]
        progress = {"filename": path, "total_bytes": 100, "speed": 10}
        with open(path + ".part", "wb") as f:
            f.write(b"x" * 40)
        hook({**progress, "status": "downloading", "downloaded_bytes": 40})
        if self.release:
            self.release.wait(5)
            hook({**progress, "status": "downloading", "downloaded_bytes": 60})
        os.replace(path + ".part", path)
        return {**info, "requested_downloads": [{"filepath": path}]}


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for patch in (
            mock.patch.object(downloader, "DOWNLOAD_DIR", self.dir.name),
            mock.patch.object(downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL),
            mock.patch.object(downloader.shutil, "which", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(downloader.app.logger, "exception"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        FakeYoutubeDL.info = {"title": "Canoe", "duration": 60, "formats": [
            stream("a", size=1_000_000, ext="m4a", audio=True),
            stream("v720", 720, 20_000_000), stream("v1080", 1080, 40_000_000), stream("v2160", 2160, 90_000_000),
        ]}
        FakeYoutubeDL.error = FakeYoutubeDL.release = None
        downloader._jobs.clear()
        self.client = downloader.app.test_client()
        self.client.environ_base["HTTP_HOST"] = "127.0.0.1:5000"

    def look(self, url=URL):
        return self.client.post("/look", json={"url": url})

    def start(self, fmt="720p"):
        return self.client.post("/jobs", json={"url": URL, "format": fmt})

    def wait_for(self, job_id, *states):
        for _ in range(200):
            job = self.client.get(f"/jobs/{job_id}").json
            if job["state"] in states:
                return job
            time.sleep(0.02)
        self.fail(f"job stayed {job['state']}")

    def test_page_and_host_check(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/", headers={"Host": "evil.example"}).status_code, 400)

    def test_look_quotes_each_size(self):
        sizes = {s["format"]: s for s in self.look().json["sizes"]}
        self.assertEqual(sizes["best_mp4"], {"format": "best_mp4", "bytes": 91_000_000, "height": 2160})
        self.assertEqual(sizes["1080p"]["bytes"], 41_000_000)
        self.assertEqual(sizes["720p"]["bytes"], 21_000_000)
        self.assertEqual(sizes["mp3"], {"format": "mp3", "bytes": 60 * 40_000, "height": None})

    def test_identical_choices_are_folded(self):
        FakeYoutubeDL.info["formats"] = FakeYoutubeDL.info["formats"][:2]
        self.assertEqual([s["format"] for s in self.look().json["sizes"]], ["best_mp4", "mp3"])

    def test_formats_are_offered_even_if_sizes_cannot_be_read(self):
        with mock.patch.object(FakeYoutubeDL, "_select_formats", side_effect=AttributeError):
            sizes = self.look().json["sizes"]
        self.assertEqual([(s["format"], s["bytes"]) for s in sizes], [(f, None) for f in downloader.FORMATS])

    def test_bad_links_are_refused(self):
        for url in ("", "canoe", "file:///etc/passwd", "http://", "http://[", 7, "https://a.example/" + "x" * 3000):
            self.assertEqual(self.look(url).json, {"error": "bad_link"}, url)

    def test_playlists_and_live_streams_are_refused(self):
        video = FakeYoutubeDL.info
        FakeYoutubeDL.info = {"_type": "playlist", "entries": [video, video]}
        self.assertEqual(self.look().json, {"error": "playlist"})
        FakeYoutubeDL.info = {"_type": "playlist", "entries": [video]}
        self.assertEqual(self.look().json["title"], "Canoe")
        FakeYoutubeDL.info = {**video, "is_live": True}
        self.assertEqual(self.look().json, {"error": "live"})

    def test_failures_are_named(self):
        for text, code in (
            ("Private video. Sign in if you've been granted access", "sign_in"),
            ("Video unavailable", "gone"),
            ("Unable to download webpage: Failed to resolve 'x'", "network"),
            ("[Errno 28] No space left on device", "disk_full"),
            ("nsig extraction failed", "unknown"),
        ):
            FakeYoutubeDL.error = downloader.yt_dlp.utils.DownloadError(text)
            self.assertEqual(self.look().json, {"error": code}, text)

    def test_download_then_file_can_be_fetched_twice(self):
        job = self.wait_for(self.start().json["id"], "ready")
        self.assertEqual(job["name"], "Canoe.mp4")
        for _ in range(2):
            res = self.client.get(f"/jobs/{job['id']}/file")
            self.assertEqual(len(res.data), 40)
            res.close()

    def test_stop_keeps_the_part_and_resume_finishes(self):
        FakeYoutubeDL.release = threading.Event()
        job_id = self.start().json["id"]
        self.wait_for(job_id, "downloading")
        self.assertTrue(self.client.post(f"/jobs/{job_id}/stop").json["stopping"])
        FakeYoutubeDL.release.set()
        self.assertEqual(self.wait_for(job_id, "stopped")["done"], 40)
        self.assertEqual(len(os.listdir(self.dir.name)), 1)
        self.client.post(f"/jobs/{job_id}/resume")
        self.wait_for(job_id, "ready")

    def test_third_download_waits_its_turn(self):
        FakeYoutubeDL.release = threading.Event()
        ids = [self.start().json["id"] for _ in range(2)]
        self.assertEqual(self.start().status_code, 429)
        FakeYoutubeDL.release.set()
        for job_id in ids:
            self.wait_for(job_id, "ready")
        self.wait_for(self.start().json["id"], "ready")

    def test_discard_and_sweep_delete_files(self):
        first = self.wait_for(self.start().json["id"], "ready")
        self.client.delete(f"/jobs/{first['id']}")
        self.assertEqual(os.listdir(self.dir.name), [])
        second = self.wait_for(self.start().json["id"], "ready")
        downloader.sweep()
        self.assertEqual(len(os.listdir(self.dir.name)), 1)
        downloader._jobs[second["id"]].touched -= downloader.KEEP_IDLE_SECONDS + 1
        downloader.sweep()
        self.assertEqual(os.listdir(self.dir.name), [])

    def test_leftovers_are_cleared_but_other_files_are_not(self):
        for name in ("a" * 32 + "_old.mp4", "my holiday.mp4"):
            open(os.path.join(self.dir.name, name), "w").close()
        downloader.clear_leftovers()
        self.assertEqual(os.listdir(self.dir.name), ["my holiday.mp4"])


if __name__ == "__main__":
    unittest.main()
