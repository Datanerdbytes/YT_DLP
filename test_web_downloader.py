import io
import json
import queue
import stat
import subprocess
import tempfile
import time
import unittest
import uuid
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


class UploadConversionTests(unittest.TestCase):
    """Uploading an existing video file and converting it to MP4."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.base_dir = Path(self.temp_dir.name) / "downloads"
        self.upload_dir = Path(self.temp_dir.name) / "uploads"
        self.upload_dir.mkdir()
        self.history_file = Path(self.temp_dir.name) / "history.json"
        self.output_folder = self.base_dir / "Uploads"
        history_patcher = mock.patch.object(downloader, "HISTORY_FILE", str(self.history_file))
        history_patcher.start()
        self.addCleanup(history_patcher.stop)
        for target in (downloader.jobs, downloader.job_status):
            patcher = mock.patch.dict(target, {}, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_saved_file(self, original_name="My Clip.webm", content=b"uploaded webm"):
        upload_path = self.upload_dir / (uuid.uuid4().hex + ".webm")
        upload_path.write_bytes(content)
        return {"temp_path": str(upload_path), "original_name": original_name}

    def start_job(self, job_id="upload-job"):
        downloader.jobs[job_id] = queue.Queue()
        downloader.job_status[job_id] = {
            "status": "running",
            "urls": [],
            "kind": "upload_conversion",
            "options": {},
            "retries_left": 0,
            "converted": [],
            "failed": [],
        }
        return job_id

    def drain(self, job_id="upload-job"):
        messages = []
        while True:
            message = downloader.jobs[job_id].get_nowait()
            if message is None:
                return messages
            messages.append(message)

    def test_conversion_writes_mp4_to_uploads_folder_and_cleans_temp_files(self):
        saved = [self.make_saved_file()]

        def successful_conversion(input_path, output_path):
            Path(output_path).write_bytes(b"converted video")
            return True, None

        with mock.patch.object(downloader, "convert_to_mp4", side_effect=successful_conversion):
            downloader.run_upload_conversion(
                self.start_job(), saved, str(self.upload_dir), str(self.output_folder)
            )

        output = self.output_folder / "My_Clip.mp4"
        self.assertEqual(output.read_bytes(), b"converted video")
        self.assertEqual(downloader.job_status["upload-job"]["status"], "done")
        self.assertEqual(downloader.job_status["upload-job"]["converted"], [str(output)])
        self.assertEqual(downloader.job_status["upload-job"]["failed"], [])
        self.assertFalse(Path(saved[0]["temp_path"]).exists())
        messages = self.drain()
        self.assertIn(f"✅ Saved: {output}", messages)
        self.assertIn("=== UPLOAD CONVERSION FINISHED: 1 converted, 0 failed ===", messages)
        history = json.loads(self.history_file.read_text(encoding="utf-8"))
        self.assertEqual(history[0]["kind"], "upload_conversion")
        self.assertEqual(history[0]["results"][0]["title"], "My_Clip.mp4")
        self.assertEqual(history[0]["results"][0]["saved"], str(output))
        self.assertEqual(history[0]["results"][0]["platform"], "Upload")

    def test_existing_mp4_is_never_overwritten(self):
        self.output_folder.mkdir(parents=True)
        existing = self.output_folder / "My_Clip.mp4"
        existing.write_bytes(b"existing")

        with mock.patch.object(
            downloader, "convert_to_mp4",
            side_effect=lambda i, o: (Path(o).write_bytes(b"new"), (True, None))[1],
        ):
            downloader.run_upload_conversion(
                self.start_job(), [self.make_saved_file()],
                str(self.upload_dir), str(self.output_folder),
            )

        self.assertEqual(existing.read_bytes(), b"existing")
        self.assertEqual(downloader.job_status["upload-job"]["converted"],
                         [str(self.output_folder / "My_Clip_1.mp4")])

    def test_failure_keeps_job_done_and_reports_error(self):
        saved = [self.make_saved_file("broken.webm")]

        with mock.patch.object(downloader, "convert_to_mp4", return_value=(False, "invalid codec")):
            downloader.run_upload_conversion(
                self.start_job(), saved, str(self.upload_dir), str(self.output_folder)
            )

        status = downloader.job_status["upload-job"]
        self.assertEqual(status["status"], "done")
        self.assertEqual(status["converted"], [])
        self.assertEqual(status["failed"], [{"name": "broken.webm", "error": "invalid codec"}])
        self.assertEqual(list(self.output_folder.glob("*.mp4")), [])
        self.assertFalse(Path(saved[0]["temp_path"]).exists())
        self.assertTrue(any("invalid codec" in m for m in self.drain()))

    def test_missing_ffmpeg_fails_without_calling_converter(self):
        saved = [self.make_saved_file("clip.webm")]
        converter = mock.Mock()

        with mock.patch.object(downloader, "FFMPEG_PATH", None), \
                mock.patch.object(downloader, "convert_to_mp4", converter):
            downloader.run_upload_conversion(
                self.start_job(), saved, str(self.upload_dir), str(self.output_folder)
            )

        converter.assert_not_called()
        status = downloader.job_status["upload-job"]
        self.assertEqual(status["status"], "done")
        self.assertIn("ffmpeg not found", status["failed"][0]["error"])
        self.assertFalse(Path(saved[0]["temp_path"]).exists())

    def test_client_filename_cannot_escape_uploads_folder(self):
        saved = [self.make_saved_file("../../evil.webm")]

        with mock.patch.object(
            downloader, "convert_to_mp4",
            side_effect=lambda i, o: (Path(o).write_bytes(b"x"), (True, None))[1],
        ):
            downloader.run_upload_conversion(
                self.start_job(), saved, str(self.upload_dir), str(self.output_folder)
            )

        self.assertEqual(downloader.job_status["upload-job"]["converted"],
                         [str(self.output_folder / "evil.mp4")])
        self.assertEqual(list(self.base_dir.rglob("*.mp4")), [self.output_folder / "evil.mp4"])

    def wait_for_job(self, job_id, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if downloader.job_status.get(job_id, {}).get("status") == "done":
                return True
            time.sleep(0.05)
        return False

    def test_upload_route_converts_webm_end_to_end(self):
        client = downloader.app.test_client()

        def successful_conversion(input_path, output_path):
            Path(output_path).write_bytes(Path(input_path).read_bytes() + b" -> mp4")
            return True, None

        with mock.patch.object(downloader, "convert_to_mp4", side_effect=successful_conversion):
            resp = client.post(
                "/convert_upload",
                data={
                    "base_dir": str(self.base_dir),
                    "video": (io.BytesIO(b"uploaded webm"), "Holiday Clip.webm"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
            payload = resp.get_json()
            self.assertTrue(payload["ok"])
            self.assertTrue(self.wait_for_job(payload["job_id"]))

            result = client.get(f"/convert_result/{payload['job_id']}").get_json()

        self.assertEqual(result["status"], "done")
        self.assertEqual([item["name"] for item in result["converted"]], ["Holiday_Clip.mp4"])
        converted_path = Path(result["converted"][0]["path"])
        self.assertEqual(converted_path.read_bytes(), b"uploaded webm -> mp4")
        self.assertTrue(converted_path.is_relative_to(self.output_folder))

        download = client.get(f"/converted_file/{payload['job_id']}/0")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.data, b"uploaded webm -> mp4")
        download.close()
        self.assertFalse(list(self.upload_dir.iterdir()))

    def test_upload_route_rejects_unsupported_extension(self):
        client = downloader.app.test_client()
        resp = client.post(
            "/convert_upload",
            data={"video": (io.BytesIO(b"hello"), "notes.txt")},
            content_type="multipart/form-data",
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("unsupported", resp.get_json()["error"].lower())
        self.assertEqual(downloader.jobs, {})

    def test_upload_route_rejects_empty_upload(self):
        client = downloader.app.test_client()
        resp = client.post("/convert_upload", data={}, content_type="multipart/form-data")

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(downloader.jobs, {})

    def test_upload_route_reports_missing_ffmpeg(self):
        client = downloader.app.test_client()
        with mock.patch.object(downloader, "FFMPEG_PATH", None):
            resp = client.post(
                "/convert_upload",
                data={"video": (io.BytesIO(b"webm"), "clip.webm")},
                content_type="multipart/form-data",
            )

        self.assertEqual(resp.status_code, 503)
        self.assertIn("ffmpeg", resp.get_json()["error"])
        self.assertEqual(downloader.jobs, {})

    def test_converted_file_route_rejects_unknown_index(self):
        client = downloader.app.test_client()
        job_id = self.start_job()
        downloader.job_status[job_id]["status"] = "done"

        self.assertEqual(client.get(f"/converted_file/{job_id}/0").status_code, 404)
        self.assertEqual(client.get("/converted_file/does-not-exist/0").status_code, 404)


class IndexHtmlStructureTests(unittest.TestCase):
    """The redesigned workbench: 3 navbar tabs, unified queue, inline format picker, zero CDN."""

    REQUIRED_IDS = [
        "tab-download", "tab-convert", "tab-history",
        "view-download", "view-convert", "view-history",
        "queue-panel", "queue-count", "activity-convert",
        "shared-bar", "status-ffmpeg", "status-js",
        "console-drawer", "console-toggle", "console-preview", "console-resize",
        "toast-region", "status-announcer",
        "urls", "clear_urls", "platform-chips", "url-validation",
        "format-code-wrap", "format_code", "list_formats",
        "format-picker", "format-filter", "format-table-body", "format-picker-close",
        "download_playlist", "convert_mp4", "convert-mp4-label",
        "base_dir", "choose_clipboard", "start",
        "clearlogs", "log",
        "active-jobs", "active-jobs-empty",
        "upload-dropzone", "upload_files", "upload-selection",
        "upload-selection-head", "upload-selection-count", "clear_uploads",
        "upload-validation", "convert_upload", "upload-results",
        "history", "history-tab-badge", "history-pagination", "history-count",
        "history_load_more", "refresh_history", "download_history",
        "theme-toggle", "theme-icon",
    ]

    def setUp(self):
        self.html = downloader.app.test_client().get("/").get_data(as_text=True)
        self.elements = {}   # id -> (tag, attrs)
        self.ancestors = {}  # id -> set of ancestor ids
        stack = []
        void = {"area", "base", "br", "col", "embed", "hr", "img", "input",
                "link", "meta", "source", "track", "wbr"}

        outer = self

        class Parser(__import__("html.parser", fromlist=["HTMLParser"]).HTMLParser):
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                element_id = attrs.get("id")
                if element_id:
                    outer.elements[element_id] = (tag, attrs)
                    outer.ancestors[element_id] = {
                        ancestor for _, ancestor in stack if ancestor
                    }
                if tag not in void:
                    stack.append((tag, element_id))

            def handle_endtag(self, tag):
                for index in range(len(stack) - 1, -1, -1):
                    if stack[index][0] == tag:
                        del stack[index:]
                        break

        Parser(convert_charrefs=True).feed(self.html)

    def test_every_js_wired_id_exists_exactly_once(self):
        for element_id in self.REQUIRED_IDS:
            self.assertIn(element_id, self.elements, element_id)
            self.assertEqual(
                self.html.count(f'id="{element_id}"'), 1, element_id
            )

    def test_navbar_tabs_separate_download_convert_and_history(self):
        tab_download = self.elements["tab-download"][1]
        tab_convert = self.elements["tab-convert"][1]
        tab_history = self.elements["tab-history"][1]
        self.assertEqual(tab_download["role"], "tab")
        self.assertEqual(tab_download["aria-selected"], "true")
        self.assertEqual(tab_download["aria-controls"], "view-download")
        self.assertEqual(tab_convert["role"], "tab")
        self.assertEqual(tab_convert["aria-selected"], "false")
        self.assertEqual(tab_convert["aria-controls"], "view-convert")
        self.assertEqual(tab_history["role"], "tab")
        self.assertEqual(tab_history["aria-selected"], "false")
        self.assertEqual(tab_history["aria-controls"], "view-history")
        self.assertNotIn("hidden", self.elements["view-download"][1])
        self.assertNotIn("hidden", self.elements["queue-panel"][1])
        self.assertIn("hidden", self.elements["view-convert"][1])
        self.assertIn("hidden", self.elements["activity-convert"][1])
        self.assertIn("hidden", self.elements["view-history"][1])

    def test_views_keep_their_own_panels_separate(self):
        self.assertIn("view-download", self.ancestors["urls"])
        self.assertIn("view-download", self.ancestors["format-picker"])
        self.assertIn("queue-panel", self.ancestors["active-jobs"])
        self.assertIn("view-convert", self.ancestors["upload-dropzone"])
        self.assertNotIn("view-download", self.ancestors["upload-dropzone"])
        self.assertIn("activity-convert", self.ancestors["upload-results"])
        self.assertIn("view-history", self.ancestors["history"])

    def test_shared_chrome_and_local_first_constraints(self):
        self.assertIn("shared-bar", self.ancestors["base_dir"])
        self.assertIn("shared-bar", self.ancestors["status-ffmpeg"])
        self.assertIn("shared-bar", self.ancestors["status-js"])
        self.assertIn("console-drawer", self.ancestors["log"])
        self.assertIn("console-drawer", self.ancestors["clearlogs"])
        toggle = self.elements["console-toggle"][1]
        self.assertEqual(toggle["aria-expanded"], "false")
        # Offline-first: no external CDN fonts/icons, no blocking alert() dialogs.
        self.assertNotIn("fonts.googleapis.com", self.html)
        self.assertNotIn("unpkg.com/lucide", self.html)
        self.assertNotIn("alert(", self.html)
        # Cancel download button wiring exists.
        self.assertIn("data-cancel-job", self.html)
        self.assertIn("/cancel_job/", self.html)


class CancelDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.base_dir = Path(self.temp_dir.name) / "downloads"
        self.history_file = Path(self.temp_dir.name) / "history.json"
        history_patcher = mock.patch.object(downloader, "HISTORY_FILE", str(self.history_file))
        history_patcher.start()
        self.addCleanup(history_patcher.stop)
        for target in (downloader.jobs, downloader.job_status):
            patcher = mock.patch.dict(target, {}, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_cancel_queued_job_marks_cancelled_and_hides_from_pending(self):
        client = downloader.app.test_client()
        job_id = "queued-job"
        downloader.jobs[job_id] = queue.Queue()
        downloader.job_status[job_id] = {
            "status": "queued",
            "urls": ["https://www.youtube.com/watch?v=abc"],
            "options": {"base_dir": str(self.base_dir)},
            "retries_left": 2,
            "cancel_event": downloader.threading.Event(),
            "cancelled": False,
        }

        resp = client.post(f"/cancel_job/{job_id}")
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "cancelled")
        self.assertTrue(downloader.is_job_cancelled(job_id))
        self.assertEqual(client.get("/pending_jobs").get_json()["jobs"], [])

        msgs = []
        while True:
            msg = downloader.jobs[job_id].get_nowait()
            if msg is None:
                break
            msgs.append(msg)
        self.assertEqual(msgs, ["=== JOB CANCELLED ==="])
        history = json.loads(self.history_file.read_text(encoding="utf-8"))
        self.assertTrue(history[0]["results"][0]["cancelled"])

    def test_cancel_during_download_aborts_without_retry_and_cleans_part_files(self):
        platform_folder = self.base_dir / "YouTube"
        platform_folder.mkdir(parents=True)
        part_file = platform_folder / "video123.webm.part"
        ytdl_file = platform_folder / "video123.webm.ytdl"

        class CancellingYoutubeDL:
            download_calls = 0

            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                return {"id": "video123", "title": "Long video", "ext": "webm"}

            def download(self, urls):
                type(self).download_calls += 1
                part_file.write_bytes(b"partial data")
                ytdl_file.write_bytes(b"{}")
                downloader.job_status["run-job"]["cancel_event"].set()
                downloader.job_status["run-job"]["cancelled"] = True
                for hook in self.options["progress_hooks"]:
                    hook({"status": "downloading", "downloaded_bytes": 10, "total_bytes": 100})

        downloader.jobs["run-job"] = queue.Queue()
        downloader.job_status["run-job"] = {
            "status": "running",
            "urls": ["https://www.youtube.com/watch?v=video123"],
            "options": {"base_dir": str(self.base_dir)},
            "retries_left": 2,
            "cancel_event": downloader.threading.Event(),
            "cancelled": False,
        }

        with mock.patch.object(downloader.yt_dlp, "YoutubeDL", CancellingYoutubeDL):
            downloader.download_task("run-job")

        self.assertEqual(CancellingYoutubeDL.download_calls, 1)
        self.assertEqual(downloader.job_status["run-job"]["status"], "cancelled")
        self.assertFalse(part_file.exists())
        self.assertFalse(ytdl_file.exists())
        history = json.loads(self.history_file.read_text(encoding="utf-8"))
        self.assertTrue(history[0]["results"][0]["cancelled"])
        self.assertEqual(history[0]["results"][0]["title"], "Long video")

    def test_cancel_error_cases(self):
        client = downloader.app.test_client()
        self.assertEqual(client.post("/cancel_job/missing").status_code, 404)

        downloader.jobs["done-job"] = queue.Queue()
        downloader.job_status["done-job"] = {"status": "done", "urls": [], "options": {}}
        resp = client.post("/cancel_job/done-job")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["already_finished"])

        downloader.jobs["up-job"] = queue.Queue()
        downloader.job_status["up-job"] = {"status": "running", "kind": "upload_conversion", "urls": []}
        self.assertEqual(client.post("/cancel_job/up-job").status_code, 400)


if __name__ == "__main__":
    unittest.main()
