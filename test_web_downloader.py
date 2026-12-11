import json
import queue
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import web_downloader as downloader


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.folder = Path(self.temp_dir.name)
        self.source = self.folder / "source.webm"
        self.source.write_bytes(b"original video")
        self.output = self.folder / "output.mp4"

    def test_success_preserves_source_permissions_and_cleans_temp_file(self):
        self.source.chmod(0o640)

        def successful_run(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"converted video")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with mock.patch.object(downloader, "FFMPEG_PATH", "/fake/ffmpeg"), \
                mock.patch.object(downloader.subprocess, "run", side_effect=successful_run) as run:
            ok, error = downloader.convert_to_mp4(str(self.source), str(self.output))

        self.assertTrue(ok)
        self.assertIsNone(error)
        self.assertEqual(self.output.read_bytes(), b"converted video")
        self.assertEqual(self.source.read_bytes(), b"original video")
        self.assertEqual(
            stat.S_IMODE(self.output.stat().st_mode),
            stat.S_IMODE(self.source.stat().st_mode),
        )
        self.assertEqual(list(self.folder.glob("*.mp4")), [self.output])
        self.assertFalse(run.call_args.kwargs["text"])
        self.assertEqual(run.call_args.kwargs["timeout"], downloader.CONVERSION_TIMEOUT)

    def test_non_utf8_stderr_is_a_conversion_failure_not_an_exception(self):
        result = subprocess.CompletedProcess(
            ["ffmpeg"], 1, stdout=b"", stderr=b"\xff invalid codec\n"
        )
        with mock.patch.object(downloader, "FFMPEG_PATH", "/fake/ffmpeg"), \
                mock.patch.object(downloader.subprocess, "run", return_value=result):
            ok, error = downloader.convert_to_mp4(str(self.source), str(self.output))

        self.assertFalse(ok)
        self.assertIn("invalid codec", error)
        self.assertIn("�", error)
        self.assertEqual(self.source.read_bytes(), b"original video")
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.folder.glob("*.mp4")), [])

    def test_timeout_leaves_source_and_removes_temp_file(self):
        with mock.patch.object(downloader, "FFMPEG_PATH", "/fake/ffmpeg"), \
                mock.patch.object(
                    downloader.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(["ffmpeg"], 1),
                ):
            ok, error = downloader.convert_to_mp4(str(self.source), str(self.output))

        self.assertFalse(ok)
        self.assertIn(str(downloader.CONVERSION_TIMEOUT), error)
        self.assertEqual(self.source.read_bytes(), b"original video")
        self.assertEqual(list(self.folder.glob("*.mp4")), [])

    def test_rename_failure_leaves_source_and_removes_temp_file(self):
        def successful_run(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"converted video")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with mock.patch.object(downloader, "FFMPEG_PATH", "/fake/ffmpeg"), \
                mock.patch.object(downloader.subprocess, "run", side_effect=successful_run), \
                mock.patch.object(downloader.os, "replace", side_effect=OSError("rename failed")):
            ok, error = downloader.convert_to_mp4(str(self.source), str(self.output))

        self.assertFalse(ok)
        self.assertIn("rename failed", error)
        self.assertEqual(self.source.read_bytes(), b"original video")
        self.assertEqual(list(self.folder.glob("*.mp4")), [])

    @unittest.skipUnless(downloader.FFMPEG_PATH, "ffmpeg is not installed")
    def test_real_webm_conversion(self):
        subprocess.run(
            [
                downloader.FFMPEG_PATH,
                "-v", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=32x32:r=5:d=0.2",
                "-f", "lavfi", "-i", "sine=frequency=1000:duration=0.2",
                "-c:v", "libvpx",
                "-c:a", "libopus",
                "-shortest",
                "-y", str(self.source),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )

        ok, error = downloader.convert_to_mp4(str(self.source), str(self.output))

        self.assertTrue(ok, error)
        self.assertIsNone(error)
        self.assertEqual(self.output.read_bytes()[4:8], b"ftyp")
        self.assertTrue(self.source.exists())


class DownloadTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.base_dir = Path(self.temp_dir.name) / "downloads"
        self.history_file = Path(self.temp_dir.name) / "history.json"

        for target, value in (
            ("HISTORY_FILE", str(self.history_file)),
        ):
            patcher = mock.patch.object(downloader, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target in (downloader.jobs, downloader.job_status):
            patcher = mock.patch.dict(target, {}, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_download(self, converter):
        url = "https://www.youtube.com/watch?v=video123"

        class FakeYoutubeDL:
            download_calls = 0

            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, requested_url, download=False):
                return {"id": "video123", "title": "Example", "ext": "webm"}

            def download(self, urls):
                type(self).download_calls += 1
                path = self.options["outtmpl"].replace("%(id)s", "video123")
                path = path.replace("%(ext)s", "webm")
                Path(path).write_bytes(b"downloaded webm")

        job_id = "test-job"
        downloader.jobs[job_id] = queue.Queue()
        downloader.job_status[job_id] = {
            "status": "running",
            "urls": [url],
            "options": {"base_dir": str(self.base_dir), "convert_mp4": True},
            "retries_left": 2,
        }

        with mock.patch.object(downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL), \
                mock.patch.object(downloader, "convert_to_mp4", converter):
            downloader.download_task(job_id)

        messages = []
        while True:
            message = downloader.jobs[job_id].get_nowait()
            if message is None:
                break
            messages.append(message)
        history = json.loads(self.history_file.read_text(encoding="utf-8"))
        return history[0]["results"][0], messages, FakeYoutubeDL.download_calls

    def test_conversion_success_preserves_existing_mp4_and_reports_final_path(self):
        platform_folder = self.base_dir / "YouTube"
        platform_folder.mkdir(parents=True)
        existing = platform_folder / "Example.mp4"
        existing.write_bytes(b"do not overwrite")

        def successful_conversion(input_path, output_path):
            Path(output_path).write_bytes(b"converted video")
            return True, None

        result, messages, download_calls = self.run_download(successful_conversion)

        self.assertEqual(existing.read_bytes(), b"do not overwrite")
        self.assertEqual(Path(result["saved"]), platform_folder / "Example_1.mp4")
        self.assertEqual(Path(result["saved"]).read_bytes(), b"converted video")
        self.assertFalse((platform_folder / "Example.webm").exists())
        self.assertNotIn("conversion_warning", result)
        saved_messages = [message for message in messages if "Saved:" in message]
        self.assertEqual(saved_messages, [f"✅ Saved: {result['saved']}"])
        self.assertEqual(download_calls, 1)

    def test_conversion_failure_keeps_original_records_warning_and_does_not_retry(self):
        converter = mock.Mock(return_value=(False, "invalid � codec"))

        result, messages, download_calls = self.run_download(converter)

        original = self.base_dir / "YouTube" / "Example.webm"
        self.assertEqual(Path(result["saved"]), original)
        self.assertEqual(original.read_bytes(), b"downloaded webm")
        self.assertIn("conversion failed", result["conversion_warning"])
        self.assertIn("invalid � codec", result["conversion_warning"])
        self.assertEqual(download_calls, 1)
        self.assertIn(f"✅ Saved: {original}", messages)

    def test_download_deduplication_keeps_video_id_suffix(self):
        platform_folder = self.base_dir / "YouTube"
        platform_folder.mkdir(parents=True)
        (platform_folder / "Example.webm").write_bytes(b"first download")
        (platform_folder / "Example_video123.webm").write_bytes(b"second download")

        result, _, _ = self.run_download(mock.Mock(return_value=(False, "stop")))

        self.assertEqual(Path(result["saved"]), platform_folder / "Example_1.webm")
        self.assertEqual((platform_folder / "Example.webm").read_bytes(), b"first download")
        self.assertEqual(
            (platform_folder / "Example_video123.webm").read_bytes(), b"second download"
        )


if __name__ == "__main__":
    unittest.main()
