# web_downloader_c3.py
import os
import re
import sys
import unicodedata
import shutil
import stat
import tempfile
import uuid
import queue
import threading
import time
import json
import subprocess
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, render_template_string, request, Response, send_file

import yt_dlp

# ---------- CONFIG ----------
DEFAULT_BASE_SAVE = os.path.join(Path.home(), "Downloads", "VideoDownloader")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5050
HISTORY_FILE = os.path.join(Path.home(), ".web_downloader_history.json")
MAX_FILENAME_TOTAL = 255
ALLOWED_HOSTS_PLATFORMS = {
    "YouTube": ["youtube.com", "youtu.be"],
    "X": ["x.com", "twitter.com", "t.co"],
    "Facebook": ["facebook.com", "fb.watch", "m.facebook.com"],
    "Instagram": ["instagram.com", "www.instagram.com", "instagr.am"],
    "Reddit": ["reddit.com", "v.redd.it"],
    "TikTok": ["tiktok.com", "www.tiktok.com"],
}
# How many times to retry failed downloads automatically
DEFAULT_RETRIES = 2
# Chunk size for HTTP downloads (bytes). YouTube's CDN URLs are signed and can
# expire mid-transfer, which shows up as "HTTP Error 403: Forbidden" part-way
# through a download. Chunking makes yt-dlp re-request (and re-sign) as it goes.
HTTP_CHUNK_SIZE = 10 * 1024 * 1024
# Maximum time allowed for a single ffmpeg conversion (seconds).
CONVERSION_TIMEOUT = 60 * 60
# Video containers accepted for the "convert an existing file to MP4" feature.
UPLOAD_VIDEO_EXTENSIONS = {
    ".webm", ".mkv", ".mov", ".avi", ".m4v", ".flv",
    ".wmv", ".mpg", ".mpeg", ".ts", ".ogv",
}
# Upper bound for one upload request (bytes). The Flask dev server rejects
# anything larger before it is written to disk.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024 * 1024
# ----------------------------

# FFmpeg path for post-download conversion
FFMPEG_PATH = shutil.which("ffmpeg")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
# In-memory structures
jobs = {}             # job_id -> queue.Queue of messages
job_status = {}       # job_id -> {status, urls, options, retries_left}
pending_queue = queue.Queue()  # holds job_ids to process
history_lock = threading.Lock()
manager_lock = threading.Lock()
mgr_thread = None

# ----------------------------
# Utilities
# ----------------------------
def detect_platform(url):
    try:
        host = urlparse(url).hostname or ""
    except Exception:
        host = ""
    host = host.lower()
    for platform, domains in ALLOWED_HOSTS_PLATFORMS.items():
        for d in domains:
            if d in host:
                return platform
    return "Other"

def sanitize_filename(title, ext, save_path, max_filename_total=MAX_FILENAME_TOTAL, reserved=10):
    """
    Create safe filename that fits filesystem constraints.
    """
    title = unicodedata.normalize("NFKD", title)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)
    title = title.replace("·", "-").replace("｜", "-").replace("＂", '"')
    title = re.sub(r'\s+', " ", title).strip()
    title = re.sub(r'[_\s]+', "_", title)
    title = title.rstrip("._ ")

    abs_path = os.path.abspath(save_path)
    ext_dot = "." + ext.lstrip(".") if ext else ""
    max_len = max_filename_total - len(abs_path) - len(ext_dot) - 2
    if max_len < 20:
        max_len = 20
    if len(title) > (max_len - reserved):
        title = title[: (max_len - reserved - 3)].rstrip("_") + "..."
    return f"{title}{ext_dot}"

def build_save_folder(base_dir, platform_name):
    folder = os.path.join(base_dir, platform_name)
    os.makedirs(folder, exist_ok=True)
    return folder

def deduplicate_path(path, vid_id=""):
    """Return a destination that does not replace an existing file."""
    if not os.path.exists(path):
        return path

    stem, ext = os.path.splitext(path)
    if vid_id:
        candidate = f"{stem}_{vid_id}{ext}"
        if not os.path.exists(candidate):
            return candidate

    counter = 1
    while True:
        candidate = f"{stem}_{counter}{ext}"
        if not os.path.exists(candidate):
            return candidate
        counter += 1

def detect_js_runtimes():
    """
    Find an available JavaScript runtime for yt-dlp.

    yt-dlp has to run JavaScript to compute YouTube's signed-URL parameters.
    Its default runtime is deno, which is frequently not installed; node and
    bun are common alternatives. Every runtime found is enabled so yt-dlp can
    pick whichever works.
    """
    runtimes = {}
    for name in ("deno", "node", "bun"):
        path = shutil.which(name)
        if path:
            runtimes[name] = {"path": path}
    return runtimes

JS_RUNTIMES = detect_js_runtimes()

def check_ytdlp_version():
    """
    Warn (non-blocking) when the installed yt-dlp is out of date.

    An outdated yt-dlp is the usual cause of YouTube HTTP 403 failures: YouTube
    changes its player, the old extractor computes a stale signature, and the
    CDN rejects the download.
    """
    try:
        import json
        import urllib.request
        with urllib.request.urlopen("https://pypi.org/pypi/yt-dlp/json", timeout=8) as resp:
            latest = json.load(resp)["info"]["version"]
        current = yt_dlp.version.__version__
        if current != latest:
            print(f"[WARN] yt-dlp {current} is outdated (latest {latest}).")
            print(f"       Run: {sys.executable} -m pip install -U yt-dlp yt-dlp-ejs")
    except Exception:
        pass  # never let a version check break the app

def save_history(entry):
    with history_lock:
        data = []
        if os.path.exists(HISTORY_FILE):
            try:
                with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = []
        data.insert(0, entry)
        # truncate history to reasonable size
        data = data[:200]
        try:
            with open(HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

def load_history():
    with history_lock:
        if os.path.exists(HISTORY_FILE):
            try:
                with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return []
        return []

def convert_to_mp4(input_path, output_path):
    """
    Convert a video file to MP4 using ffmpeg.
    Returns (success: bool, error_message: str or None).
    """
    if not FFMPEG_PATH:
        return False, "ffmpeg not found in PATH"

    # Keep partial output separate from the requested destination.
    tmp_fd, tmp_output_path = tempfile.mkstemp(
        suffix=".mp4", dir=os.path.dirname(output_path)
    )
    os.close(tmp_fd)

    cmd = [
        FFMPEG_PATH,
        "-y",  # the temporary output is exclusively ours
        "-i", input_path,
        "-c:v", "libx264",
        "-c:a", "aac",
        "-movflags", "+faststart",
        tmp_output_path,
    ]

    try:
        # Keep output as bytes: ffmpeg stderr is not guaranteed to be UTF-8.
        result = subprocess.run(
            cmd, capture_output=True, text=False, timeout=CONVERSION_TIMEOUT
        )
        if result.returncode == 0:
            # mkstemp uses mode 0600; retain the source's permissions instead.
            os.chmod(tmp_output_path, stat.S_IMODE(os.stat(input_path).st_mode))
            os.replace(tmp_output_path, output_path)
            tmp_output_path = None
            return True, None

        stderr = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        stdout = (result.stdout or b"").decode("utf-8", errors="replace").strip()
        return False, stderr or stdout or "Unknown ffmpeg error"
    except subprocess.TimeoutExpired:
        return False, f"Conversion timed out after {CONVERSION_TIMEOUT} seconds"
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        return False, str(e)
    finally:
        # A successful rename clears the path; every failure must clean up
        # without masking the conversion result.
        if tmp_output_path is not None:
            try:
                os.remove(tmp_output_path)
            except OSError:
                pass

# ----------------------------
# Uploaded-file conversion
# ----------------------------
def is_supported_upload(filename):
    """True when the client filename extension is one the converter accepts."""
    return Path(filename or "").suffix.lower() in UPLOAD_VIDEO_EXTENSIONS


def run_upload_conversion(job_id, saved_files, temp_dir, output_folder):
    """
    Convert already-uploaded video files to MP4, streaming progress to the job
    queue so the existing SSE log endpoint can display it.

    saved_files: [{"temp_path": str, "original_name": str}]
    temp_dir:    directory holding the temporary uploads; always removed.
    """
    q = jobs.get(job_id)
    status = job_status.get(job_id)

    def log(message):
        if q is not None:
            q.put(message)

    converted = []
    failed = []
    try:
        os.makedirs(output_folder, exist_ok=True)
        for item in saved_files:
            name = item["original_name"]
            log(f"⬆️ Received: {name}")

            if not FFMPEG_PATH:
                error = "ffmpeg not found in PATH; cannot convert"
                failed.append({"name": name, "error": error})
                log(f"❌ Conversion failed: {name} — {error}")
                continue

            stem = Path(name).stem or "video"
            filename = sanitize_filename(stem, "mp4", output_folder)
            target = deduplicate_path(os.path.join(output_folder, filename))
            log(f"🎬 Converting {name} → {os.path.basename(target)}")

            ok, error = convert_to_mp4(item["temp_path"], target)
            if ok:
                converted.append(target)
                log(f"✅ Saved: {target}")
            else:
                failed.append({"name": name, "error": error})
                log(f"❌ Conversion failed: {name} — {error}")
    except Exception as e:
        # A conversion job must never leave the UI waiting forever.
        failed.append({"name": "upload", "error": str(e)})
        log(f"❌ Upload conversion error: {e}")
    finally:
        if status is not None:
            status["converted"] = converted
            status["failed"] = failed
            status["status"] = "done"
        history_results = [
            {
                "title": os.path.basename(path),
                "saved": path,
                "platform": "Upload",
            }
            for path in converted
        ] + [
            {
                "title": item["name"],
                "error": item["error"],
                "platform": "Upload",
            }
            for item in failed
        ]
        if history_results:
            save_history({
                "id": job_id,
                "kind": "upload_conversion",
                "timestamp": int(time.time()),
                "options": (status or {}).get("options", {}),
                "results": history_results,
            })
        log(
            f"=== UPLOAD CONVERSION FINISHED: {len(converted)} converted, "
            f"{len(failed)} failed ==="
        )
        shutil.rmtree(temp_dir, ignore_errors=True)
        if q is not None:
            q.put(None)

# ----------------------------
# Worker & download logic
# ----------------------------
class DownloadCancelled(Exception):
    """Raised inside yt-dlp hooks when a user cancels an active download."""


def is_job_cancelled(job_id):
    meta = job_status.get(job_id)
    if not meta:
        return False
    event = meta.get("cancel_event")
    return bool(meta.get("cancelled") or (event is not None and event.is_set()))


def cleanup_partial_files(save_folder, vid_id):
    """Remove leftover partial (.part/.ytdl) files for a video id."""
    if not vid_id:
        return
    try:
        for fname in os.listdir(save_folder):
            if fname.startswith(vid_id) and (fname.endswith(".part") or fname.endswith(".ytdl")):
                try:
                    os.remove(os.path.join(save_folder, fname))
                except OSError:
                    pass
    except OSError:
        pass


def progress_hook(d, job_id):
    if is_job_cancelled(job_id):
        raise DownloadCancelled("Download cancelled by user.")
    q = jobs.get(job_id)
    if q is None:
        return
    status = d.get("status")
    if status == "downloading":
        downloaded = d.get("downloaded_bytes") or 0
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        pct = None
        if total:
            try:
                pct = downloaded / total * 100
            except Exception:
                pct = None
        speed = d.get("speed")
        eta = d.get("eta")
        fname = d.get("filename") or ""
        msg = f"downloading: {os.path.basename(fname)}"
        if pct is not None:
            msg += f" {pct:.1f}%"
        if speed:
            try:
                msg += f" @ {int(speed)} B/s"
            except Exception:
                pass
        if eta:
            msg += f" ETA {eta}s"
        q.put(msg)
    elif status == "finished":
        q.put("Processing/merging (finalizing)...")

def find_downloaded_file_by_id(save_dir, vid_id):
    # Look for files starting with id but not .part
    candidates = []
    for fname in os.listdir(save_dir):
        if fname.startswith(vid_id):
            candidates.append(os.path.join(save_dir, fname))
    if not candidates:
        return None
    # prefer ones without .part
    candidates.sort(key=lambda p: (not p.endswith(".part"), len(p)), reverse=True)
    return candidates[0]

def download_task(job_id):
    """
    Processes a single job from job_status.
    Each job may contain multiple URLs (batch).
    """
    meta = job_status.get(job_id)
    if not meta:
        return
    q = jobs.get(job_id)
    if q is None:
        q = queue.Queue()
        jobs[job_id] = q

    urls = meta.get("urls", [])
    options = meta.get("options", {})
    base_dir = options.get("base_dir", DEFAULT_BASE_SAVE)
    retry_allowed = meta.get("retries_left", DEFAULT_RETRIES)

    q.put(f"JOB STARTED: {len(urls)} URL(s) in queue. Options: {options}")

    results = []
    cancelled = False
    for idx, url in enumerate(urls, start=1):
        if is_job_cancelled(job_id):
            cancelled = True
            results.append({"url": url, "cancelled": True})
            break
        q.put(f"[{idx}/{len(urls)}] Starting: {url}")
        platform = detect_platform(url)
        save_folder = build_save_folder(base_dir, platform)

        if options.get("audio_only"):
            fmt = "bestaudio/best"
        elif options.get("best"):
            fmt = "bestvideo+bestaudio/best"
        elif options.get("format_code"):
            fmt = options["format_code"]
        else:
            fmt = "best"

        tmp_template = os.path.join(save_folder, "%(id)s.%(ext)s")
        ydl_opts = {
            "format": fmt,
            "outtmpl": tmp_template,
            "noplaylist": not options.get("download_playlist", False),
            "merge_output_format": "mp4",
            "quiet": True,
            "progress_hooks": [lambda d: progress_hook(d, job_id)],
            # YouTube signs its CDN URLs with a JS-derived parameter. If that
            # parameter cannot be computed, the CDN answers HTTP 403 part-way
            # through the transfer. Point yt-dlp at an available JS runtime.
            "js_runtimes": JS_RUNTIMES,
            # Download in chunks: each chunk is a separate request, so a URL
            # that expires mid-transfer is refreshed instead of failing at 25%.
            "http_chunk_size": HTTP_CHUNK_SIZE,
            # Let yt-dlp absorb transient network failures itself before the
            # job-level retry loop kicks in.
            "retries": 5,
            "fragment_retries": 5,
            "file_access_retries": 3,
            "extractor_retries": 3,
        }
        if options.get("audio_only"):
            ydl_opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

        attempt = 0
        success = False
        last_err = None
        info = None
        vid_id = ""

        while attempt <= retry_allowed and not success and not cancelled:
            attempt += 1
            title = ""
            actual = None
            try:
                if is_job_cancelled(job_id):
                    raise DownloadCancelled("Download cancelled by user.")
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    q.put("Fetching metadata...")
                    info = ydl.extract_info(url, download=False)
                    if is_job_cancelled(job_id):
                        raise DownloadCancelled("Download cancelled by user.")
                    title = info.get("title") or info.get("id") or "video"
                    vid_id = str(info.get("id") or "")
                    if not meta.get("title"):
                        meta["title"] = title
                    q.put(f"Title: {title}")
                    q.put("Downloading...")
                    # perform download
                    ydl.download([url])

                if is_job_cancelled(job_id):
                    raise DownloadCancelled("Download cancelled by user.")

                # locate file by id
                actual = find_downloaded_file_by_id(save_folder, vid_id)
                if not actual:
                    last_err = "Downloaded file not found after yt-dlp finished."
                    q.put(f"⚠️ {last_err}")
                    raise Exception(last_err)

                # determine extension
                _, ext = os.path.splitext(actual)
                ext = ext.lstrip(".") or (info or {}).get("ext", "mp4")
                safe_name = sanitize_filename(title, ext, save_folder)
                final_path = os.path.join(save_folder, safe_name)

                final_path = deduplicate_path(final_path, vid_id)
                shutil.move(actual, final_path)
                actual = None

                if is_job_cancelled(job_id):
                    try:
                        os.remove(final_path)
                    except OSError:
                        pass
                    raise DownloadCancelled("Download cancelled by user.")

                # Post-download conversion to MP4
                convert_warning = None
                if options.get("convert_mp4"):
                    if options.get("audio_only"):
                        q.put("⏭️ Skipping conversion: audio-only job")
                    elif ext.lower() == "mp4":
                        q.put("⏭️ Skipping conversion: already MP4")
                    elif not FFMPEG_PATH:
                        convert_warning = "ffmpeg not found in PATH; skipping conversion"
                        q.put(f"⚠️ {convert_warning}")
                    else:
                        mp4_path = deduplicate_path(
                            os.path.join(save_folder, f"{Path(final_path).stem}.mp4")
                        )
                        q.put(f"🔄 Converting to MP4: {os.path.basename(final_path)}")
                        ok, err = convert_to_mp4(final_path, mp4_path)
                        if ok:
                            # Remove original only after conversion succeeds.
                            try:
                                os.remove(final_path)
                            except OSError as e:
                                q.put(f"⚠️ Failed to remove original file: {e}")
                                convert_warning = f"conversion succeeded but original not removed: {e}"
                            final_path = mp4_path
                        else:
                            q.put(f"⚠️ Conversion failed, keeping original: {err}")
                            convert_warning = f"conversion failed: {err}"

                # Report the final path after conversion, not the source that
                # a successful conversion has just removed.
                q.put(f"✅ Saved: {final_path}")
                result_entry = {"url": url, "saved": final_path, "title": title}
                if convert_warning:
                    result_entry["conversion_warning"] = convert_warning
                results.append(result_entry)
                success = True

            except DownloadCancelled:
                cancelled = True
                if actual and os.path.exists(actual):
                    try:
                        os.remove(actual)
                    except OSError:
                        pass
                cleanup_partial_files(save_folder, vid_id)
                entry = {"url": url, "cancelled": True}
                if title:
                    entry["title"] = title
                results.append(entry)
                q.put("Download cancelled by user.")
                break

            except Exception as e:
                if is_job_cancelled(job_id):
                    cancelled = True
                    cleanup_partial_files(save_folder, vid_id)
                    entry = {"url": url, "cancelled": True}
                    if title:
                        entry["title"] = title
                    results.append(entry)
                    q.put("Download cancelled by user.")
                    break
                last_err = str(e)
                q.put(f"❌ ERROR (attempt {attempt}/{retry_allowed+1}): {last_err}")
                cleanup_partial_files(save_folder, vid_id)
                # small backoff
                time.sleep(1)

        if cancelled:
            break
        if not success:
            results.append({"url": url, "error": last_err})

    if cancelled:
        q.put("=== JOB CANCELLED ===")
        final_status = "cancelled"
    else:
        q.put("=== JOB COMPLETE ===")
        final_status = "done"
    # store history
    history_entry = {
        "id": job_id,
        "timestamp": int(time.time()),
        "options": options,
        "results": results,
    }
    save_history(history_entry)
    # mark job_status finished before signalling SSE stream EOF
    job_status[job_id]["status"] = final_status
    q.put(None)

# Manager thread consumes pending_queue and launches download_task threads
def manager_worker():
    while True:
        try:
            job_id = pending_queue.get()
            if job_id is None:
                break
            meta = job_status.get(job_id)
            if not meta or is_job_cancelled(job_id) or meta.get("status") in ("done", "cancelled"):
                continue
            meta["status"] = "running"
            t = threading.Thread(target=download_task, args=(job_id,), daemon=True)
            t.start()
            time.sleep(0.2)
        except Exception:
            time.sleep(0.5)

def ensure_manager_started():
    """Start the background queue manager thread once on demand."""
    global mgr_thread
    with manager_lock:
        if mgr_thread is None or not mgr_thread.is_alive():
            mgr_thread = threading.Thread(target=manager_worker, daemon=True)
            mgr_thread.start()

# ----------------------------
# Flask routes & SSE
# ----------------------------
# NOTE: This MUST be a raw string. The template contains JavaScript escape
# sequences such as "\n" inside string literals. In a normal (non-raw) Python
# string Python consumes the backslash and emits a literal newline, which
# terminates the JavaScript string and raises a SyntaxError for the whole
# <script> block -- leaving every button on the page dead.
INDEX_HTML = r"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Video Downloader</title>
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="color-scheme" content="light dark" />
  <script>
    (function () {
      try {
        var saved = localStorage.getItem("vd-theme");
        var prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
        var theme = saved === "dark" || saved === "light" ? saved : (prefersDark ? "dark" : "light");
        document.documentElement.setAttribute("data-theme", theme);
      } catch (e) {}
    })();
  </script>
  <style>
    :root {
      --bg: #f4f4f5;
      --surface: #ffffff;
      --surface-subtle: #f4f4f6;
      --border: #d4d4d8;
      --border-subtle: #e4e4e7;
      --ink: #18181b;
      --ink-muted: #52525b;
      --accent: #1d4ed8;
      --accent-hover: #1e40af;
      --accent-text: #1d4ed8;
      --accent-soft: #eff6ff;
      --on-accent: #ffffff;
      --success: #15803d;
      --success-text: #15803d;
      --success-soft: #f0fdf4;
      --warning: #b45309;
      --warning-text: #b45309;
      --warning-soft: #fffbeb;
      --danger: #b91c1c;
      --danger-text: #b91c1c;
      --danger-soft: #fef2f2;

      --radius-sm: 6px;
      --radius-md: 8px;
      --radius-lg: 10px;
      --shadow-sm: 0 1px 2px rgba(24, 24, 27, 0.06);
      --shadow-md: 0 4px 12px rgba(24, 24, 27, 0.08);
      --font-sans: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
      --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      --t-fast: 140ms ease;
    }

    [data-theme="dark"] {
      --bg: #121214;
      --surface: #1a1a1e;
      --surface-subtle: #232328;
      --border: #32323a;
      --border-subtle: #27272e;
      --ink: #f4f4f5;
      --ink-muted: #a1a1aa;
      --accent: #2563eb;
      --accent-hover: #3b82f6;
      --accent-text: #60a5fa;
      --accent-soft: #172554;
      --on-accent: #ffffff;
      --success: #16a34a;
      --success-text: #4ade80;
      --success-soft: #052e16;
      --warning: #d97706;
      --warning-text: #fbbf24;
      --warning-soft: #451a03;
      --danger: #dc2626;
      --danger-text: #f87171;
      --danger-soft: #450a0a;
      --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.35);
      --shadow-md: 0 6px 18px rgba(0, 0, 0, 0.45);
    }

    *, *::before, *::after { box-sizing: border-box; }
    [hidden] { display: none !important; }

    body {
      margin: 0;
      padding-bottom: 58px;
      background: var(--bg);
      color: var(--ink);
      font-family: var(--font-sans);
      font-size: 14px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }

    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after { animation: none !important; transition: none !important; }
    }

    .sr-only {
      position: absolute;
      width: 1px;
      height: 1px;
      padding: 0;
      margin: -1px;
      overflow: hidden;
      clip: rect(0, 0, 0, 0);
      white-space: nowrap;
      border: 0;
    }

    .skip-link {
      position: absolute;
      left: 12px;
      top: -48px;
      z-index: 120;
      background: var(--accent);
      color: var(--on-accent);
      padding: 8px 14px;
      border-radius: var(--radius-sm);
      font-weight: 600;
      text-decoration: none;
    }
    .skip-link:focus { top: 10px; }

    :focus-visible {
      outline: 2px solid var(--accent-text);
      outline-offset: 2px;
    }

    .icon {
      width: 16px;
      height: 16px;
      flex: none;
      stroke: currentColor;
      fill: none;
      stroke-width: 1.9;
      stroke-linecap: round;
      stroke-linejoin: round;
    }
    .icon-sm { width: 14px; height: 14px; }
    .icon-lg { width: 20px; height: 20px; }

    .mono {
      font-family: var(--font-mono);
      font-variant-numeric: tabular-nums;
    }

    /* ---------- Navbar ---------- */
    .navbar {
      position: sticky;
      top: 0;
      z-index: 60;
      background: var(--surface);
      border-bottom: 1px solid var(--border);
    }
    .navbar-inner {
      max-width: 1180px;
      margin: 0 auto;
      min-height: 52px;
      display: flex;
      align-items: center;
      gap: 24px;
      padding: 0 20px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 9px;
      min-width: 0;
    }
    .brand-mark {
      flex: none;
      width: 26px;
      height: 26px;
      border-radius: 6px;
      display: grid;
      place-items: center;
      background: var(--accent);
      color: var(--on-accent);
    }
    .brand h1 {
      margin: 0;
      font-size: 15px;
      font-weight: 650;
      letter-spacing: -0.015em;
      white-space: nowrap;
    }

    .tabs {
      flex: 1;
      display: flex;
      align-items: stretch;
      gap: 4px;
      align-self: stretch;
    }
    .tab {
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 0 12px;
      min-height: 52px;
      border: 0;
      border-radius: 0;
      background: transparent;
      color: var(--ink-muted);
      font-family: inherit;
      font-size: 14px;
      font-weight: 500;
      cursor: pointer;
      transition: color var(--t-fast);
    }
    .tab::after {
      content: "";
      position: absolute;
      left: 10px;
      right: 10px;
      bottom: 0;
      height: 2px;
      background: transparent;
      transition: background var(--t-fast);
    }
    .tab:hover { color: var(--ink); }
    .tab[aria-selected="true"] {
      color: var(--ink);
      font-weight: 600;
    }
    .tab[aria-selected="true"]::after {
      background: var(--accent);
    }
    .tab-badge {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 20px;
      height: 18px;
      padding: 0 6px;
      border-radius: 999px;
      background: var(--surface-subtle);
      border: 1px solid var(--border-subtle);
      color: var(--ink-muted);
      font-family: var(--font-mono);
      font-size: 11px;
      font-variant-numeric: tabular-nums;
      line-height: 1;
    }
    .tab[aria-selected="true"] .tab-badge {
      background: var(--accent-soft);
      border-color: transparent;
      color: var(--accent-text);
    }

    .navbar-actions {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .icon-btn {
      width: 34px;
      height: 34px;
      padding: 0;
      display: inline-grid;
      place-items: center;
      border-radius: var(--radius-sm);
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--ink);
      cursor: pointer;
      transition: background var(--t-fast), border-color var(--t-fast);
    }
    .icon-btn:hover { background: var(--surface-subtle); }

    /* ---------- Page shell & shared save bar ---------- */
    .shell {
      max-width: 1180px;
      margin: 0 auto;
      padding: 16px 20px 28px;
    }

    .shared-bar {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 9px 12px;
      margin-bottom: 16px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius-lg);
      box-shadow: var(--shadow-sm);
    }
    .shared-bar label {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 13px;
      font-weight: 600;
      color: var(--ink);
      white-space: nowrap;
    }
    .shared-bar input[type="text"] {
      flex: 1;
      min-width: 0;
      height: 34px;
      padding: 0 10px;
      font-family: var(--font-mono);
      font-size: 12.5px;
      border-radius: var(--radius-sm);
      border: 1px solid var(--border);
      background: var(--surface-subtle);
      color: var(--ink);
    }
    .runtime-pills {
      display: flex;
      align-items: center;
      gap: 6px;
      flex: none;
    }
    .runtime-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      height: 26px;
      padding: 0 9px;
      border-radius: 999px;
      font-family: var(--font-mono);
      font-size: 11.5px;
      font-weight: 500;
      border: 1px solid var(--border-subtle);
      background: var(--surface-subtle);
      color: var(--ink-muted);
      white-space: nowrap;
    }
    .runtime-dot {
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--ink-muted);
    }
    .runtime-pill.ok {
      color: var(--success-text);
      background: var(--success-soft);
      border-color: color-mix(in srgb, var(--success) 25%, transparent);
    }
    .runtime-pill.ok .runtime-dot { background: var(--success); }
    .runtime-pill.missing {
      color: var(--warning-text);
      background: var(--warning-soft);
      border-color: color-mix(in srgb, var(--warning) 30%, transparent);
    }
    .runtime-pill.missing .runtime-dot { background: var(--warning); }

    /* ---------- Workbench layout ---------- */
    .workbench {
      display: grid;
      grid-template-columns: minmax(0, 1.35fr) minmax(300px, 1fr);
      gap: 16px;
      align-items: start;
    }
    .workbench.single {
      grid-template-columns: minmax(0, 1fr);
    }

    @keyframes panel-reveal {
      from { opacity: 0.65; transform: translateY(3px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .panel-reveal { animation: panel-reveal 120ms ease-out; }

    .panel {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius-lg);
      box-shadow: var(--shadow-sm);
      padding: 20px;
    }
    .panel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
    }
    .panel-head h2,
    .panel-title {
      margin: 0;
      font-size: 16px;
      font-weight: 650;
      letter-spacing: -0.015em;
    }
    .panel-sub {
      margin: 2px 0 0;
      font-size: 13px;
      color: var(--ink-muted);
      max-width: 66ch;
    }
    .stack {
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .row {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .spacer { flex: 1; }

    /* ---------- Form controls ---------- */
    .field-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 6px;
    }
    .field-label {
      font-size: 13px;
      font-weight: 600;
      color: var(--ink);
    }
    .field-hint {
      margin: 5px 0 0;
      font-size: 12px;
      color: var(--ink-muted);
      max-width: 68ch;
    }

    textarea,
    input[type="text"],
    select {
      width: 100%;
      border: 1px solid var(--border);
      border-radius: var(--radius-md);
      background: var(--surface);
      color: var(--ink);
      font-family: inherit;
      font-size: 13.5px;
      transition: border-color var(--t-fast), background var(--t-fast);
    }
    textarea {
      min-height: 128px;
      padding: 11px 12px;
      resize: vertical;
      line-height: 1.45;
      font-family: var(--font-mono);
      font-size: 12.5px;
    }
    textarea.drag-over {
      border-style: dashed;
      border-color: var(--accent);
      background: var(--accent-soft);
    }
    input[type="text"] {
      height: 38px;
      padding: 0 11px;
    }
    input[type="text"]:disabled,
    textarea:disabled {
      opacity: 0.55;
      background: var(--surface-subtle);
      cursor: not-allowed;
    }

    /* ---------- Quality radio group ---------- */
    fieldset.quality-group {
      margin: 0;
      padding: 0;
      border: 0;
    }
    fieldset.quality-group legend {
      padding: 0;
      margin-bottom: 6px;
      font-size: 13px;
      font-weight: 600;
    }
    .segmented {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 4px;
      padding: 3px;
      background: var(--surface-subtle);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
    }
    .segmented-option {
      position: relative;
      margin: 0;
    }
    .segmented-option input {
      position: absolute;
      inset: 0;
      opacity: 0;
      margin: 0;
      cursor: pointer;
    }
    .segmented-option span {
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      min-height: 34px;
      padding: 0 10px;
      border: 1px solid transparent;
      border-radius: var(--radius-sm);
      font-size: 13px;
      font-weight: 500;
      color: var(--ink-muted);
      text-align: center;
      transition: background var(--t-fast), color var(--t-fast), box-shadow var(--t-fast);
    }
    .segmented-option input:checked + span {
      background: var(--surface);
      color: var(--ink);
      font-weight: 600;
      box-shadow: var(--shadow-sm);
      border: 1px solid var(--border);
    }
    .segmented-option input:focus-visible + span {
      outline: 2px solid var(--accent-text);
      outline-offset: 1px;
    }

    .format-row {
      display: flex;
      align-items: center;
      gap: 8px;
      margin-top: 8px;
    }
    .format-row input[type="text"] {
      flex: 1;
      font-family: var(--font-mono);
      font-size: 12.5px;
    }

    .check-row {
      display: flex;
      flex-wrap: wrap;
      gap: 10px 22px;
      padding-top: 2px;
    }
    label.check {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 13px;
      font-weight: 500;
      color: var(--ink);
      cursor: pointer;
    }
    label.check input[type="checkbox"] {
      width: 16px;
      height: 16px;
      margin: 0;
      accent-color: var(--accent);
      cursor: pointer;
    }
    label.check.disabled {
      color: var(--ink-muted);
      cursor: not-allowed;
    }
    label.check.disabled input { cursor: not-allowed; }

    /* ---------- Buttons ---------- */
    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      min-height: 38px;
      padding: 0 14px;
      border-radius: var(--radius-sm);
      border: 1px solid transparent;
      background: var(--accent);
      color: var(--on-accent);
      font-family: inherit;
      font-size: 13.5px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
      transition: background var(--t-fast), border-color var(--t-fast), opacity var(--t-fast);
    }
    .btn:hover:not(:disabled) { background: var(--accent-hover); }
    .btn:disabled { opacity: 0.5; cursor: not-allowed; }

    .btn-secondary {
      background: var(--surface);
      color: var(--ink);
      border-color: var(--border);
    }
    .btn-secondary:hover:not(:disabled) { background: var(--surface-subtle); }

    .btn-ghost {
      background: transparent;
      color: var(--ink-muted);
      border-color: transparent;
      padding: 0 8px;
      min-height: 30px;
      font-size: 12.5px;
      font-weight: 500;
    }
    .btn-ghost:hover:not(:disabled) {
      background: var(--surface-subtle);
      color: var(--ink);
    }

    .btn-danger-outline {
      background: transparent;
      color: var(--danger-text);
      border-color: color-mix(in srgb, var(--danger) 40%, transparent);
    }
    .btn-danger-outline:hover:not(:disabled) {
      background: var(--danger-soft);
      border-color: var(--danger);
    }

    .btn-sm {
      min-height: 30px;
      padding: 0 10px;
      font-size: 12.5px;
    }

    .actions-bar {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 8px;
      padding-top: 6px;
      border-top: 1px solid var(--border-subtle);
    }

    /* ---------- Inline alerts & chips ---------- */
    .inline-alert {
      display: flex;
      align-items: flex-start;
      gap: 8px;
      padding: 9px 11px;
      border-radius: var(--radius-sm);
      font-size: 13px;
      border: 1px solid transparent;
    }
    .inline-alert.error {
      background: var(--danger-soft);
      color: var(--danger-text);
      border-color: color-mix(in srgb, var(--danger) 28%, transparent);
    }
    .inline-alert.warning {
      background: var(--warning-soft);
      color: var(--warning-text);
      border-color: color-mix(in srgb, var(--warning) 30%, transparent);
    }

    .platform-chips {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .platform-chip {
      display: inline-flex;
      align-items: center;
      height: 22px;
      padding: 0 8px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 500;
      background: var(--surface-subtle);
      border: 1px solid var(--border-subtle);
      color: var(--ink-muted);
    }
    .platform-chip.youtube { color: #b91c1c; background: #fef2f2; border-color: #fecaca; }
    .platform-chip.x { color: #18181b; background: #f4f4f5; border-color: #d4d4d8; }
    .platform-chip.facebook { color: #1d4ed8; background: #eff6ff; border-color: #bfdbfe; }
    .platform-chip.instagram { color: #be185d; background: #fdf2f8; border-color: #fbcfe8; }
    .platform-chip.reddit { color: #c2410c; background: #fff7ed; border-color: #fed7aa; }
    .platform-chip.tiktok { color: #0f766e; background: #f0fdfa; border-color: #99f6e4; }
    .platform-chip.upload { color: #4338ca; background: #eef2ff; border-color: #c7d2fe; }
    [data-theme="dark"] .platform-chip.youtube { color: #fca5a5; background: #3b1111; border-color: #7f1d1d; }
    [data-theme="dark"] .platform-chip.x { color: #e4e4e7; background: #27272a; border-color: #3f3f46; }
    [data-theme="dark"] .platform-chip.facebook { color: #93c5fd; background: #172554; border-color: #1e3a8a; }
    [data-theme="dark"] .platform-chip.instagram { color: #f9a8d4; background: #4a0d2e; border-color: #831843; }
    [data-theme="dark"] .platform-chip.reddit { color: #fdba74; background: #431407; border-color: #7c2d12; }
    [data-theme="dark"] .platform-chip.tiktok { color: #5eead4; background: #042f2e; border-color: #115e59; }
    [data-theme="dark"] .platform-chip.upload { color: #a5b4fc; background: #1e1b4b; border-color: #312e81; }

    /* ---------- Inline format picker ---------- */
    .format-picker {
      border: 1px solid var(--border);
      border-radius: var(--radius-md);
      background: var(--surface-subtle);
      overflow: hidden;
    }
    .format-picker-head {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 8px 10px;
      border-bottom: 1px solid var(--border-subtle);
      background: var(--surface);
    }
    .format-picker-head input[type="text"] {
      flex: 1;
      height: 30px;
      font-size: 12.5px;
    }
    .format-table-wrap {
      max-height: 240px;
      overflow: auto;
    }
    table.format-table {
      width: 100%;
      border-collapse: collapse;
      font-size: 12.5px;
    }
    table.format-table th {
      position: sticky;
      top: 0;
      text-align: left;
      font-weight: 600;
      font-size: 12px;
      color: var(--ink-muted);
      background: var(--surface);
      padding: 7px 10px;
      border-bottom: 1px solid var(--border-subtle);
    }
    table.format-table td {
      padding: 6px 10px;
      border-bottom: 1px solid var(--border-subtle);
      vertical-align: middle;
    }
    table.format-table tbody tr {
      cursor: pointer;
      transition: background var(--t-fast);
    }
    table.format-table tbody tr:hover {
      background: var(--accent-soft);
    }
    table.format-table tbody tr:last-child td { border-bottom: 0; }
    table.format-table tr.selected {
      background: var(--accent-soft);
    }
    .format-num { text-align: right; white-space: nowrap; }

    /* ---------- Upload dropzone & file list ---------- */
    .upload-dropzone {
      border: 1.5px dashed var(--border);
      border-radius: var(--radius-md);
      background: var(--surface-subtle);
      padding: 28px 16px;
      text-align: center;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 6px;
      color: var(--ink-muted);
      transition: border-color var(--t-fast), background var(--t-fast), color var(--t-fast);
    }
    .upload-dropzone strong { color: var(--ink); font-size: 14px; font-weight: 600; }
    .upload-dropzone span { font-size: 12.5px; }
    .upload-dropzone:hover,
    .upload-dropzone.drag-over {
      border-color: var(--accent);
      background: var(--accent-soft);
      color: var(--accent-text);
    }

    .file-list {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .file-row {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 8px 10px;
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-sm);
      background: var(--surface-subtle);
    }
    .file-row-meta {
      flex: 1;
      min-width: 0;
    }
    .file-row-name {
      font-size: 13px;
      font-weight: 500;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .file-row-size {
      font-size: 11.5px;
      color: var(--ink-muted);
    }

    /* ---------- Queue & job cards ---------- */
    .queue-list {
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .job-card {
      border: 1px solid var(--border);
      border-radius: var(--radius-md);
      background: var(--surface);
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .job-card-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 10px;
    }
    .job-title {
      font-size: 13.5px;
      font-weight: 600;
      color: var(--ink);
      word-break: break-word;
      line-height: 1.35;
    }
    .job-meta {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 3px;
      font-size: 12px;
      color: var(--ink-muted);
    }
    .status-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      height: 22px;
      padding: 0 8px;
      border-radius: 999px;
      font-size: 11.5px;
      font-weight: 600;
      white-space: nowrap;
      flex: none;
    }
    .status-dot {
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: currentColor;
    }
    .status-pill.queued { background: var(--surface-subtle); color: var(--ink-muted); border: 1px solid var(--border-subtle); }
    .status-pill.running { background: var(--accent-soft); color: var(--accent-text); }
    .status-pill.done { background: var(--success-soft); color: var(--success-text); }
    .status-pill.warning { background: var(--warning-soft); color: var(--warning-text); }
    .status-pill.error { background: var(--danger-soft); color: var(--danger-text); }

    .progress-track {
      width: 100%;
      height: 6px;
      background: var(--surface-subtle);
      border: 1px solid var(--border-subtle);
      border-radius: 999px;
      overflow: hidden;
    }
    .progress-fill {
      height: 100%;
      width: 0%;
      background: var(--accent);
      transition: width 160ms linear;
    }
    .progress-fill.done { background: var(--success); }
    .progress-fill.error { background: var(--danger); }

    .job-metrics {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-size: 12px;
      color: var(--ink-muted);
    }
    .job-saved-list {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .path-link {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      max-width: 100%;
      padding: 0;
      border: 0;
      background: transparent;
      color: var(--success-text);
      font-family: var(--font-mono);
      font-size: 12px;
      text-align: left;
      cursor: pointer;
      overflow-wrap: anywhere;
      text-decoration: underline;
      text-underline-offset: 2px;
    }
    .path-link:hover { opacity: 0.85; }
    .job-error-text {
      font-size: 12px;
      color: var(--danger-text);
      word-break: break-word;
    }
    .job-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding-top: 4px;
      border-top: 1px solid var(--border-subtle);
    }

    /* ---------- Empty states ---------- */
    .empty-state {
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 6px;
      text-align: center;
      padding: 28px 16px;
      border: 1px dashed var(--border);
      border-radius: var(--radius-md);
      background: var(--surface-subtle);
      color: var(--ink-muted);
      font-size: 13px;
    }
    .empty-state strong { color: var(--ink); font-weight: 600; font-size: 13.5px; }

    /* ---------- History ---------- */
    .history-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .history-row {
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      padding: 12px 14px;
      background: var(--surface);
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .history-row-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
    }
    .history-title {
      font-size: 13.5px;
      font-weight: 600;
      color: var(--ink);
      word-break: break-word;
    }
    .history-time {
      font-size: 12px;
      color: var(--ink-muted);
      white-space: nowrap;
      flex: none;
    }
    .history-items {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .history-warning {
      font-size: 12px;
      color: var(--warning-text);
    }
    .history-error {
      font-size: 12px;
      color: var(--danger-text);
    }
    .history-pagination {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid var(--border-subtle);
      font-size: 12.5px;
      color: var(--ink-muted);
    }

    /* ---------- Activity log drawer ---------- */
    .console-drawer {
      position: fixed;
      left: 0;
      right: 0;
      bottom: 0;
      z-index: 55;
      height: var(--drawer-height, 280px);
      max-height: 72vh;
      min-height: 42px;
      display: flex;
      flex-direction: column;
      background: var(--surface);
      border-top: 1px solid var(--border);
      box-shadow: 0 -4px 20px rgba(0, 0, 0, 0.08);
      transform: translateY(calc(100% - 42px));
      transition: transform 180ms ease;
    }
    .console-drawer.open { transform: translateY(0); }
    .console-drawer.resizing { transition: none; }
    .console-resize {
      position: absolute;
      left: 0;
      right: 0;
      top: -4px;
      height: 8px;
      cursor: ns-resize;
      display: none;
    }
    .console-drawer.open .console-resize { display: block; }
    .console-head {
      flex: none;
      height: 42px;
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 0 12px;
      border-bottom: 1px solid transparent;
    }
    .console-drawer.open .console-head { border-bottom-color: var(--border-subtle); }
    .console-toggle {
      flex: 1;
      min-width: 0;
      height: 34px;
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 0 8px;
      border: 0;
      border-radius: var(--radius-sm);
      background: transparent;
      color: var(--ink);
      font-family: inherit;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      text-align: left;
    }
    .console-toggle:hover { background: var(--surface-subtle); }
    .console-preview {
      flex: 1;
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      font-family: var(--font-mono);
      font-size: 12px;
      font-weight: 400;
      color: var(--ink-muted);
    }
    .console-drawer.open .console-preview { display: none; }
    .console-chevron {
      margin-left: auto;
      display: inline-flex;
      transition: transform var(--t-fast);
    }
    .console-drawer.open .console-chevron { transform: rotate(180deg); }

    #log {
      flex: 1;
      min-height: 0;
      margin: 0;
      padding: 10px 14px;
      overflow: auto;
      background: var(--surface-subtle);
      color: var(--ink);
      font-family: var(--font-mono);
      font-size: 12px;
      line-height: 1.5;
      white-space: pre-wrap;
      word-break: break-word;
    }

    /* ---------- Toast notifications ---------- */
    .toast-region {
      position: fixed;
      right: 16px;
      bottom: 56px;
      z-index: 90;
      display: flex;
      flex-direction: column;
      gap: 8px;
      max-width: min(360px, calc(100vw - 32px));
      pointer-events: none;
    }
    .toast {
      pointer-events: auto;
      display: flex;
      align-items: flex-start;
      gap: 8px;
      padding: 10px 12px;
      border-radius: var(--radius-md);
      background: var(--surface);
      color: var(--ink);
      border: 1px solid var(--border);
      box-shadow: var(--shadow-md);
      font-size: 13px;
    }
    .toast.success { border-left: 3px solid var(--success); }
    .toast.error { border-left: 3px solid var(--danger); }
    .toast.info { border-left: 3px solid var(--accent); }

    /* ---------- Converted results ---------- */
    .result-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 10px 12px;
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      background: var(--surface);
    }
    .result-meta {
      min-width: 0;
      flex: 1;
    }
    .result-name {
      font-size: 13px;
      font-weight: 600;
      word-break: break-word;
    }
    .result-path {
      font-family: var(--font-mono);
      font-size: 11.5px;
      color: var(--ink-muted);
      overflow-wrap: anywhere;
    }

    /* ---------- Responsive ---------- */
    @media (max-width: 900px) {
      .workbench { grid-template-columns: minmax(0, 1fr); }
      .shared-bar { flex-wrap: wrap; }
      .shared-bar input[type="text"] { flex-basis: calc(100% - 86px); }
      .runtime-pills { width: 100%; }
    }
    @media (max-width: 640px) {
      .navbar-inner {
        flex-wrap: wrap;
        gap: 8px;
        padding: 8px 14px 0;
      }
      .brand { flex: 1; }
      .navbar-actions { order: 2; }
      .tabs {
        order: 3;
        flex-basis: 100%;
        border-top: 1px solid var(--border-subtle);
      }
      .tab {
        flex: 1;
        justify-content: center;
        min-height: 44px;
        padding: 0 8px;
        font-size: 13px;
      }
      .shell { padding: 12px 14px 24px; }
      .panel { padding: 14px; }
      .segmented { grid-template-columns: 1fr; }
      .actions-bar { flex-direction: column-reverse; align-items: stretch; }
      .shared-bar input[type="text"] { flex-basis: 100%; }
    }
  </style>
</head>
<body>
  <svg hidden aria-hidden="true">
    <defs>
      <symbol id="i-download" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></symbol>
      <symbol id="i-convert" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m10 9 5 3-5 3z"/></symbol>
      <symbol id="i-history" viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l3 2"/></symbol>
      <symbol id="i-folder" viewBox="0 0 24 24"><path d="M4 20h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.93a2 2 0 0 1-1.66-.9l-.82-1.2A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13c0 1.1.9 2 2 2Z"/></symbol>
      <symbol id="i-paste" viewBox="0 0 24 24"><rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/></symbol>
      <symbol id="i-list" viewBox="0 0 24 24"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></symbol>
      <symbol id="i-upload" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></symbol>
      <symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></symbol>
      <symbol id="i-moon" viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></symbol>
      <symbol id="i-terminal" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></symbol>
      <symbol id="i-chevron-up" viewBox="0 0 24 24"><polyline points="18 15 12 9 6 15"/></symbol>
      <symbol id="i-refresh" viewBox="0 0 24 24"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></symbol>
      <symbol id="i-x" viewBox="0 0 24 24"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></symbol>
      <symbol id="i-copy" viewBox="0 0 24 24"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></symbol>
      <symbol id="i-alert" viewBox="0 0 24 24"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></symbol>
    </defs>
  </svg>

  <a class="skip-link" href="#main-content">Skip to main content</a>
  <div id="status-announcer" class="sr-only" aria-live="polite" aria-atomic="true"></div>

  <header class="navbar">
    <div class="navbar-inner">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true">
          <svg class="icon"><use href="#i-download"/></svg>
        </span>
        <h1>Video Downloader</h1>
      </div>

      <nav class="tabs" aria-label="Workspace views" role="tablist">
        <button id="tab-download" class="tab" type="button" role="tab" aria-selected="true" aria-controls="view-download">
          <svg class="icon" aria-hidden="true"><use href="#i-download"/></svg>
          <span>Download</span>
        </button>
        <button id="tab-convert" class="tab" type="button" role="tab" aria-selected="false" aria-controls="view-convert" tabindex="-1">
          <svg class="icon" aria-hidden="true"><use href="#i-convert"/></svg>
          <span>Convert</span>
        </button>
        <button id="tab-history" class="tab" type="button" role="tab" aria-selected="false" aria-controls="view-history" tabindex="-1">
          <svg class="icon" aria-hidden="true"><use href="#i-history"/></svg>
          <span>History</span>
          <span id="history-tab-badge" class="tab-badge" hidden>0</span>
        </button>
      </nav>

      <div class="navbar-actions">
        <button id="theme-toggle" class="icon-btn" type="button" aria-label="Switch to dark theme" title="Toggle theme">
          <svg id="theme-icon" class="icon" aria-hidden="true"><use href="#i-moon"/></svg>
        </button>
      </div>
    </div>
  </header>

  <main id="main-content" class="shell" tabindex="-1">
    <section id="shared-bar" class="shared-bar" aria-label="Output folder and tools">
      <label for="base_dir">
        <svg class="icon icon-sm" aria-hidden="true"><use href="#i-folder"/></svg>
        <span>Save to</span>
      </label>
      <input type="text" id="base_dir" value="{{ default_base }}" placeholder="Output folder path">
      <div class="runtime-pills" aria-label="Local tool status">
        {% if ffmpeg_available %}
        <span id="status-ffmpeg" class="runtime-pill ok" title="ffmpeg is available for MP4 conversion">
          <span class="runtime-dot" aria-hidden="true"></span>ffmpeg ok
        </span>
        {% else %}
        <span id="status-ffmpeg" class="runtime-pill missing" title="Install ffmpeg to enable MP4 conversion">
          <span class="runtime-dot" aria-hidden="true"></span>ffmpeg missing
        </span>
        {% endif %}
        {% if js_runtimes %}
        <span id="status-js" class="runtime-pill ok" title="JavaScript runtime available for YouTube signatures">
          <span class="runtime-dot" aria-hidden="true"></span>JS: {{ js_runtimes | join(', ') }}
        </span>
        {% else %}
        <span id="status-js" class="runtime-pill missing" title="Install deno, node, or bun if YouTube returns HTTP 403">
          <span class="runtime-dot" aria-hidden="true"></span>JS runtime missing
        </span>
        {% endif %}
      </div>
    </section>

    <div id="workbench-grid" class="workbench">
      <!-- Download form -->
      <section id="view-download" class="panel stack" role="tabpanel" aria-labelledby="tab-download">
        <div>
          <h2 class="panel-title">Download videos</h2>
          <p class="panel-sub">Supports YouTube, X, Facebook, Instagram, Reddit, and TikTok.</p>
        </div>

        <div>
          <div class="field-header">
            <label class="field-label" for="urls">Video URLs</label>
            <div class="row">
              <button id="choose_clipboard" type="button" class="btn btn-ghost">
                <svg class="icon icon-sm" aria-hidden="true"><use href="#i-paste"/></svg>
                <span>Paste</span>
              </button>
              <button id="clear_urls" type="button" class="btn btn-ghost" hidden>Clear</button>
            </div>
          </div>
          <textarea id="urls" placeholder="Paste or drop one URL per line" aria-describedby="urls-hint"></textarea>
          <p id="urls-hint" class="field-hint">Drop links directly into this box. Files are organized into subfolders by platform.</p>
        </div>

        <div id="platform-chips" class="platform-chips" aria-label="Detected platforms" hidden></div>

        <div id="url-validation" class="inline-alert error" role="alert" hidden>
          <svg class="icon icon-sm" aria-hidden="true"><use href="#i-alert"/></svg>
          <span id="url-validation-text">Enter at least one URL to start.</span>
        </div>

        <fieldset class="quality-group">
          <legend>Quality</legend>
          <div class="segmented">
            <label class="segmented-option">
              <input type="radio" name="quality_mode" value="best" checked>
              <span>Best video</span>
            </label>
            <label class="segmented-option">
              <input type="radio" name="quality_mode" value="audio">
              <span>Audio (MP3)</span>
            </label>
            <label class="segmented-option">
              <input type="radio" name="quality_mode" value="custom">
              <span>Format ID</span>
            </label>
          </div>
          <div id="format-code-wrap" class="format-row" hidden>
            <input type="text" id="format_code" placeholder="e.g. 248+251 or best" aria-label="Custom format code">
            <button id="list_formats" type="button" class="btn btn-secondary">
              <svg class="icon icon-sm" aria-hidden="true"><use href="#i-list"/></svg>
              <span>Choose format</span>
            </button>
          </div>
        </fieldset>

        <div id="format-picker" class="format-picker" hidden>
          <div class="format-picker-head">
            <input type="text" id="format-filter" placeholder="Filter by container, resolution, or ID" aria-label="Filter formats">
            <button id="format-picker-close" type="button" class="btn btn-ghost" aria-label="Close format picker">
              <svg class="icon icon-sm" aria-hidden="true"><use href="#i-x"/></svg>
            </button>
          </div>
          <div class="format-table-wrap">
            <table class="format-table">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Ext</th>
                  <th>Details</th>
                  <th class="format-num">Size</th>
                </tr>
              </thead>
              <tbody id="format-table-body"></tbody>
            </table>
          </div>
        </div>

        <div class="check-row">
          <label class="check">
            <input type="checkbox" id="download_playlist">
            <span>Download full playlist</span>
          </label>
          <label id="convert-mp4-label" class="check">
            <input type="checkbox" id="convert_mp4" {% if not ffmpeg_available %}disabled{% endif %}>
            <span>Save as MP4</span>
          </label>
        </div>
        {% if not ffmpeg_available %}
        <div class="inline-alert warning">
          <svg class="icon icon-sm" aria-hidden="true"><use href="#i-alert"/></svg>
          <span>Install ffmpeg (for example <code>brew install ffmpeg</code>) to enable MP4 conversion.</span>
        </div>
        {% endif %}

        <div class="actions-bar">
          <button id="start" type="button" class="btn">
            <svg class="icon icon-sm" aria-hidden="true"><use href="#i-download"/></svg>
            <span>Download</span>
          </button>
        </div>
      </section>

      <!-- Convert form -->
      <section id="view-convert" class="panel stack" role="tabpanel" aria-labelledby="tab-convert" hidden>
        <div>
          <h2 class="panel-title">Convert video to MP4</h2>
          <p class="panel-sub">Converted files are saved in the Uploads subfolder. Originals stay untouched.</p>
        </div>

        {% if not ffmpeg_available %}
        <div class="inline-alert warning">
          <svg class="icon icon-sm" aria-hidden="true"><use href="#i-alert"/></svg>
          <span>ffmpeg is not installed, so uploads cannot be converted right now.</span>
        </div>
        {% endif %}

        <div class="upload-dropzone" id="upload-dropzone" role="button" tabindex="0" aria-label="Drop video files here or choose files">
          <svg class="icon icon-lg" aria-hidden="true"><use href="#i-upload"/></svg>
          <strong>Drop video files here or browse</strong>
          <span>WEBM, MKV, MOV, AVI, M4V, FLV, WMV, MPG, TS, OGV</span>
        </div>
        <input type="file" id="upload_files" multiple accept=".webm,.mkv,.mov,.avi,.m4v,.flv,.wmv,.mpg,.mpeg,.ts,.ogv,video/*" hidden>

        <div id="upload-selection-head" class="field-header" hidden>
          <span class="field-label" id="upload-selection-count">Selected files</span>
          <button id="clear_uploads" type="button" class="btn btn-ghost">Clear all</button>
        </div>
        <div id="upload-selection" class="file-list"></div>

        <div id="upload-validation" class="inline-alert error" role="alert" hidden>
          <svg class="icon icon-sm" aria-hidden="true"><use href="#i-alert"/></svg>
          <span id="upload-validation-text">Choose at least one video file to convert.</span>
        </div>

        <div class="actions-bar">
          <button id="convert_upload" type="button" class="btn" {% if not ffmpeg_available %}disabled{% endif %}>
            <svg class="icon icon-sm" aria-hidden="true"><use href="#i-convert"/></svg>
            <span>Convert to MP4</span>
          </button>
        </div>
      </section>

      <!-- Right column (Download): Unified Queue -->
      <aside id="queue-panel" class="panel stack" aria-label="Download queue">
        <div class="panel-head" style="margin-bottom:0;">
          <h2>Queue</h2>
          <span id="queue-count" class="tab-badge">0</span>
        </div>
        <div id="active-jobs" class="queue-list">
          <div class="empty-state" id="active-jobs-empty">
            <strong>No active jobs</strong>
            <span>Paste a URL and choose Download to add one.</span>
          </div>
        </div>
      </aside>

      <!-- Right column (Convert): Conversion results -->
      <aside id="activity-convert" class="panel stack" aria-label="Conversion results" hidden>
        <div class="panel-head" style="margin-bottom:0;">
          <h2>Converted files</h2>
        </div>
        <div id="upload-results" class="stack">
          <div class="empty-state">
            <strong>No conversions yet</strong>
            <span>Completed MP4 files and any errors appear here.</span>
          </div>
        </div>
      </aside>

      <!-- Dedicated History tab -->
      <section id="view-history" class="panel stack" role="tabpanel" aria-labelledby="tab-history" hidden>
        <div class="panel-head" style="margin-bottom:0;">
          <div>
            <h2>History</h2>
            <p class="panel-sub">Recent downloads and MP4 conversions.</p>
          </div>
          <div class="row">
            <button id="refresh_history" type="button" class="btn btn-secondary btn-sm">
              <svg class="icon icon-sm" aria-hidden="true"><use href="#i-refresh"/></svg>
              <span>Refresh</span>
            </button>
            <button id="download_history" type="button" class="btn btn-secondary btn-sm">
              <svg class="icon icon-sm" aria-hidden="true"><use href="#i-download"/></svg>
              <span>Export JSON</span>
            </button>
          </div>
        </div>
        <div id="history" class="history-list"></div>
        <div id="history-pagination" class="history-pagination" hidden>
          <span id="history-count" class="mono"></span>
          <button id="history_load_more" type="button" class="btn btn-secondary btn-sm">Load more</button>
        </div>
      </section>
    </div>
  </main>

  <!-- Shared collapsible + resizable activity log drawer -->
  <section id="console-drawer" class="console-drawer" aria-label="Activity log">
    <div id="console-resize" class="console-resize" aria-hidden="true"></div>
    <div class="console-head">
      <button id="console-toggle" class="console-toggle" type="button" aria-expanded="false" aria-controls="log">
        <svg class="icon icon-sm" aria-hidden="true"><use href="#i-terminal"/></svg>
        <span>Activity log</span>
        <span id="console-preview" class="console-preview">Idle</span>
        <span class="console-chevron" aria-hidden="true">
          <svg class="icon icon-sm"><use href="#i-chevron-up"/></svg>
        </span>
      </button>
      <button id="clearlogs" type="button" class="btn btn-ghost">Clear</button>
    </div>
    <pre id="log" aria-label="Raw job output">No job started yet.
</pre>
  </section>

  <div id="toast-region" class="toast-region" aria-live="polite"></div>

  <script>
    const DEFAULT_BASE = {{ default_base | tojson }};
    const FFMPEG_AVAILABLE = {{ ffmpeg_available | tojson }};
    const HISTORY_PAGE_SIZE = 10;

    const logEl = document.getElementById("log");
    const consolePreviewEl = document.getElementById("console-preview");
    const consoleDrawerEl = document.getElementById("console-drawer");
    const consoleToggleEl = document.getElementById("console-toggle");
    const consoleResizeEl = document.getElementById("console-resize");
    const toastRegionEl = document.getElementById("toast-region");
    const announcerEl = document.getElementById("status-announcer");

    const urlsEl = document.getElementById("urls");
    const clearUrlsBtn = document.getElementById("clear_urls");
    const platformChipsEl = document.getElementById("platform-chips");
    const urlValidationEl = document.getElementById("url-validation");
    const urlValidationTextEl = document.getElementById("url-validation-text");
    const formatCodeWrapEl = document.getElementById("format-code-wrap");
    const formatCodeEl = document.getElementById("format_code");
    const convertMp4El = document.getElementById("convert_mp4");
    const convertMp4LabelEl = document.getElementById("convert-mp4-label");
    const formatPickerEl = document.getElementById("format-picker");
    const formatFilterEl = document.getElementById("format-filter");
    const formatTableBodyEl = document.getElementById("format-table-body");

    const activeJobsEl = document.getElementById("active-jobs");
    const activeJobsEmptyEl = document.getElementById("active-jobs-empty");
    const queueCountEl = document.getElementById("queue-count");
    const uploadInputEl = document.getElementById("upload_files");
    const uploadDropEl = document.getElementById("upload-dropzone");
    const uploadSelectionEl = document.getElementById("upload-selection");
    const uploadSelectionHeadEl = document.getElementById("upload-selection-head");
    const uploadSelectionCountEl = document.getElementById("upload-selection-count");
    const uploadValidationEl = document.getElementById("upload-validation");
    const uploadValidationTextEl = document.getElementById("upload-validation-text");
    const uploadResultsEl = document.getElementById("upload-results");

    const historyEl = document.getElementById("history");
    const historyTabBadgeEl = document.getElementById("history-tab-badge");
    const historyPaginationEl = document.getElementById("history-pagination");
    const historyCountEl = document.getElementById("history-count");
    const historyLoadMoreBtn = document.getElementById("history_load_more");

    const tabDownloadEl = document.getElementById("tab-download");
    const tabConvertEl = document.getElementById("tab-convert");
    const tabHistoryEl = document.getElementById("tab-history");
    const viewDownloadEl = document.getElementById("view-download");
    const viewConvertEl = document.getElementById("view-convert");
    const viewHistoryEl = document.getElementById("view-history");
    const queuePanelEl = document.getElementById("queue-panel");
    const activityConvertEl = document.getElementById("activity-convert");
    const workbenchGridEl = document.getElementById("workbench-grid");

    let sse = null;
    let currentJob = null;
    let loadedFormats = [];
    let selectedUploads = [];
    let historyOffset = 0;
    let historyTotal = 0;
    const jobData = new Map(); // job_id -> {id, title, kind, urls, status, progress, speed, eta, saved[], errors[]}

    function escapeHtml(value) {
      return String(value == null ? "" : value)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    function announce(message) {
      announcerEl.textContent = "";
      requestAnimationFrame(() => { announcerEl.textContent = message; });
    }

    function showToast(message, tone = "info", duration = 3600) {
      const el = document.createElement("div");
      el.className = "toast " + tone;
      el.textContent = message;
      toastRegionEl.appendChild(el);
      if (duration > 0) {
        setTimeout(() => { el.remove(); }, duration);
      }
      if (tone === "error") announce(message);
    }

    function humanBytes(bytes) {
      if (!bytes || !isFinite(bytes) || bytes <= 0) return "";
      const units = ["B", "KB", "MB", "GB", "TB"];
      let value = bytes;
      let idx = 0;
      while (value >= 1024 && idx < units.length - 1) {
        value /= 1024;
        idx += 1;
      }
      return (value >= 10 || idx === 0 ? value.toFixed(0) : value.toFixed(1)) + " " + units[idx];
    }

    function humanEta(seconds) {
      if (!isFinite(seconds) || seconds < 0) return "";
      const total = Math.round(seconds);
      if (total < 60) return total + "s";
      const mins = Math.floor(total / 60);
      const secs = total % 60;
      if (mins < 60) return secs ? `${mins}m ${secs}s` : `${mins}m`;
      const hrs = Math.floor(mins / 60);
      return `${hrs}h ${mins % 60}m`;
    }

    function appendLog(line) {
      if (logEl.textContent === "No job started yet.\n") {
        logEl.textContent = "";
      }
      logEl.textContent += line + "\n";
      logEl.scrollTop = logEl.scrollHeight;
      const trimmed = String(line || "").trim();
      if (trimmed) consolePreviewEl.textContent = trimmed;
    }

    function clearLog() {
      logEl.textContent = "Log cleared.\n";
      consolePreviewEl.textContent = "Idle";
    }

    function copyToClipboard(text) {
      const fallback = () => {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.top = "-1000px";
        document.body.appendChild(ta);
        ta.select();
        let ok = false;
        try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
        ta.remove();
        return ok;
      };
      const done = (ok) => {
        showToast(ok ? "Copied path to clipboard." : "Could not copy path.", ok ? "success" : "error");
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(() => done(true)).catch(() => done(fallback()));
      } else {
        done(fallback());
      }
    }

    /* ---------- Theme ---------- */
    const themeToggleEl = document.getElementById("theme-toggle");
    const themeIconEl = document.getElementById("theme-icon");
    function syncThemeButton() {
      const isDark = document.documentElement.getAttribute("data-theme") === "dark";
      themeIconEl.innerHTML = `<use href="#i-${isDark ? "sun" : "moon"}"/>`;
      themeToggleEl.setAttribute("aria-label", isDark ? "Switch to light theme" : "Switch to dark theme");
    }
    themeToggleEl.addEventListener("click", () => {
      const isDark = document.documentElement.getAttribute("data-theme") === "dark";
      const next = isDark ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("vd-theme", next); } catch (e) {}
      syncThemeButton();
    });
    syncThemeButton();

    /* ---------- Platform detection ---------- */
    function detectPlatform(url) {
      let host = "";
      try { host = new URL(url).hostname.toLowerCase(); } catch (e) { return "Other"; }
      const map = {
        YouTube: ["youtube.com", "youtu.be"],
        X: ["x.com", "twitter.com", "t.co"],
        Facebook: ["facebook.com", "fb.watch", "m.facebook.com"],
        Instagram: ["instagram.com", "instagr.am"],
        Reddit: ["reddit.com", "v.redd.it"],
        TikTok: ["tiktok.com"],
      };
      for (const [name, domains] of Object.entries(map)) {
        if (domains.some((d) => host.includes(d))) return name;
      }
      return "Other";
    }

    function getUrls() {
      return urlsEl.value.split("\n").map((s) => s.trim()).filter(Boolean);
    }

    function updateUrlUi() {
      const urls = getUrls();
      clearUrlsBtn.hidden = urls.length === 0;
      urlValidationEl.hidden = true;
      const seen = new Set();
      platformChipsEl.innerHTML = "";
      urls.forEach((u) => {
        const p = detectPlatform(u);
        if (seen.has(p)) return;
        seen.add(p);
        const chip = document.createElement("span");
        chip.className = "platform-chip " + p.toLowerCase();
        chip.textContent = p;
        platformChipsEl.appendChild(chip);
      });
      platformChipsEl.hidden = seen.size === 0;
    }

    urlsEl.addEventListener("input", updateUrlUi);
    urlsEl.addEventListener("dragover", (ev) => {
      ev.preventDefault();
      urlsEl.classList.add("drag-over");
    });
    urlsEl.addEventListener("dragleave", () => urlsEl.classList.remove("drag-over"));
    urlsEl.addEventListener("drop", (ev) => {
      ev.preventDefault();
      urlsEl.classList.remove("drag-over");
      const text = ev.dataTransfer && ev.dataTransfer.getData("text/plain");
      if (text) {
        const prefix = urlsEl.value && !urlsEl.value.endsWith("\n") ? "\n" : "";
        urlsEl.value += prefix + text.trim() + "\n";
        updateUrlUi();
      }
    });

    clearUrlsBtn.addEventListener("click", () => {
      urlsEl.value = "";
      updateUrlUi();
      urlsEl.focus();
    });

    document.getElementById("choose_clipboard").addEventListener("click", async () => {
      try {
        const txt = await navigator.clipboard.readText();
        if (!txt.trim()) {
          showToast("Clipboard is empty.", "info");
          return;
        }
        const prefix = urlsEl.value && !urlsEl.value.endsWith("\n") ? "\n" : "";
        urlsEl.value += prefix + txt.trim() + "\n";
        updateUrlUi();
        showToast("Pasted URLs from clipboard.", "success");
      } catch (e) {
        showToast("Clipboard access blocked. Paste directly into the URL box.", "error");
      }
    });

    /* ---------- Quality radio group ---------- */
    function getQualityMode() {
      const checked = document.querySelector('input[name="quality_mode"]:checked');
      return checked ? checked.value : "best";
    }

    function syncQualityControls() {
      const mode = getQualityMode();
      formatCodeWrapEl.hidden = mode !== "custom";
      if (mode !== "custom") formatPickerEl.hidden = true;
      const disableMp4 = mode === "audio" || !FFMPEG_AVAILABLE;
      convertMp4El.disabled = disableMp4;
      convertMp4LabelEl.classList.toggle("disabled", disableMp4);
      if (mode === "audio") convertMp4El.checked = false;
    }

    document.querySelectorAll('input[name="quality_mode"]').forEach((radio) => {
      radio.addEventListener("change", () => {
        syncQualityControls();
        if (getQualityMode() === "custom") formatCodeEl.focus();
      });
    });
    syncQualityControls();

    /* ---------- Inline format picker ---------- */
    function formatDetails(f) {
      const note = String(f.format_note || "").trim();
      const res = f.height ? `${f.height}p` : "";
      if (res && note.toLowerCase().includes(res.toLowerCase())) return note;
      return [res, note].filter(Boolean).join(" ") || "—";
    }

    function renderFormatRows() {
      const query = formatFilterEl.value.trim().toLowerCase();
      const filtered = loadedFormats.filter((f) => {
        if (!query) return true;
        const hay = `${f.format_id || ""} ${f.ext || ""} ${f.format_note || ""} ${f.height || ""}`.toLowerCase();
        return hay.includes(query);
      });
      if (!filtered.length) {
        formatTableBodyEl.innerHTML = `<tr><td colspan="4" style="color:var(--ink-muted);text-align:center;padding:16px;">No matching formats.</td></tr>`;
        return;
      }
      const current = formatCodeEl.value.trim();
      formatTableBodyEl.innerHTML = filtered.map((f) => {
        const id = String(f.format_id || "");
        const details = formatDetails(f);
        const size = f.filesize ? humanBytes(f.filesize) : "—";
        return `<tr data-format-id="${escapeHtml(id)}" class="${id === current ? "selected" : ""}">
          <td class="mono"><strong>${escapeHtml(id)}</strong></td>
          <td class="mono">${escapeHtml(f.ext || "—")}</td>
          <td>${escapeHtml(details)}</td>
          <td class="format-num mono">${escapeHtml(size)}</td>
        </tr>`;
      }).join("");
    }

    formatTableBodyEl.addEventListener("click", (ev) => {
      const row = ev.target.closest("tr[data-format-id]");
      if (!row) return;
      const id = row.getAttribute("data-format-id");
      formatCodeEl.value = id;
      formatPickerEl.hidden = true;
      showToast(`Selected format ${id}.`, "success");
    });

    formatFilterEl.addEventListener("input", renderFormatRows);
    document.getElementById("format-picker-close").addEventListener("click", () => {
      formatPickerEl.hidden = true;
    });

    document.getElementById("list_formats").addEventListener("click", async () => {
      const urls = getUrls();
      if (!urls.length) {
        urlValidationTextEl.textContent = "Enter at least one URL to list formats.";
        urlValidationEl.hidden = false;
        urlsEl.focus();
        return;
      }
      const btn = document.getElementById("list_formats");
      const first = urls[0];
      btn.disabled = true;
      appendLog("Fetching formats for: " + first);
      try {
        const resp = await fetch("/list_formats", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url: first }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) {
          showToast(data.error || "Could not list formats.", "error");
          appendLog("Format fetch failed: " + (data.error || "unknown error"));
          return;
        }
        loadedFormats = data.formats || [];
        formatFilterEl.value = "";
        renderFormatRows();
        formatPickerEl.hidden = false;
        formatFilterEl.focus();
      } catch (e) {
        showToast("Network error while listing formats.", "error");
        appendLog("Format fetch error: " + e);
      } finally {
        btn.disabled = false;
      }
    });

    /* ---------- Unified queue cards ---------- */
    function statusMeta(status) {
      if (status === "queued") return { cls: "queued", label: "Queued" };
      if (status === "running") return { cls: "running", label: "Running" };
      if (status === "downloading") return { cls: "running", label: "Downloading" };
      if (status === "processing") return { cls: "running", label: "Finalizing" };
      if (status === "cancelling") return { cls: "warning", label: "Cancelling" };
      if (status === "cancelled") return { cls: "queued", label: "Cancelled" };
      if (status === "done") return { cls: "done", label: "Saved" };
      if (status === "partial") return { cls: "warning", label: "Partial" };
      if (status === "error") return { cls: "error", label: "Failed" };
      return { cls: "queued", label: status };
    }

    function fallbackJobTitle(job) {
      if (job.kind === "upload_conversion") {
        return job.title || "Uploaded video conversion";
      }
      const urls = job.urls || [];
      if (!urls.length) return "Download job";
      const platform = detectPlatform(urls[0]);
      if (urls.length === 1) return `${platform} video`;
      return `${platform} (${urls.length} URLs)`;
    }

    function renderQueue() {
      const entries = Array.from(jobData.values()).reverse();
      queueCountEl.textContent = String(entries.length);
      if (!entries.length) {
        activeJobsEl.innerHTML = "";
        activeJobsEl.appendChild(activeJobsEmptyEl);
        activeJobsEmptyEl.hidden = false;
        return;
      }
      activeJobsEmptyEl.hidden = true;
      activeJobsEl.innerHTML = entries.map((job) => {
        const sm = statusMeta(job.status);
        const title = job.title || fallbackJobTitle(job);
        const subtitle = job.kind === "upload_conversion"
          ? "Upload to MP4"
          : (job.urls && job.urls.length ? `${job.urls.length} URL${job.urls.length === 1 ? "" : "s"}` : "");
        const barCls = job.status === "done" || job.status === "partial" ? "done"
          : job.status === "error" ? "error" : "";
        const metricsLeft = job.progress > 0 ? `${job.progress.toFixed(1)}%` : (job.status === "queued" ? "Waiting" : "");
        const metricsRight = [job.speed, job.eta ? `ETA ${job.eta}` : ""].filter(Boolean).join(" · ");
        const savedHtml = (job.saved || []).map((p) =>
          `<button type="button" class="path-link" data-copy-path="${escapeHtml(p)}" title="Copy file path">
            <svg class="icon icon-sm" aria-hidden="true"><use href="#i-copy"/></svg>
            <span>${escapeHtml(p)}</span>
          </button>`
        ).join("");
        const errHtml = (job.errors || []).slice(-2).map((e) =>
          `<div class="job-error-text">${escapeHtml(e)}</div>`
        ).join("");
        const showBar = job.status !== "queued" || job.progress > 0;
        const canCancel = job.kind !== "upload_conversion"
          && ["queued", "running", "downloading", "processing", "cancelling"].includes(job.status);
        const cancelBtnHtml = canCancel
          ? `<button type="button" class="btn btn-danger-outline btn-sm" data-cancel-job="${escapeHtml(job.id)}" ${job.status === "cancelling" ? "disabled" : ""}>${job.status === "cancelling" ? "Cancelling..." : "Cancel"}</button>`
          : "";
        return `<article class="job-card" data-job-id="${escapeHtml(job.id)}">
          <div class="job-card-head">
            <div style="min-width:0;flex:1;">
              <div class="job-title">${escapeHtml(title)}</div>
              <div class="job-meta">
                <span>${escapeHtml(subtitle)}</span>
              </div>
            </div>
            <span class="status-pill ${sm.cls}">
              <span class="status-dot" aria-hidden="true"></span>${escapeHtml(sm.label)}
            </span>
          </div>
          ${showBar ? `<div class="progress-track"><div class="progress-fill ${barCls}" style="width:${Math.min(100, Math.max(0, job.progress || 0))}%"></div></div>` : ""}
          ${(metricsLeft || metricsRight) ? `<div class="job-metrics mono"><span>${escapeHtml(metricsLeft)}</span><span>${escapeHtml(metricsRight)}</span></div>` : ""}
          ${savedHtml ? `<div class="job-saved-list">${savedHtml}</div>` : ""}
          ${errHtml}
          <div class="job-foot">
            <span class="mono" style="font-size:11px;color:var(--ink-muted);">#${escapeHtml(job.id.slice(0, 8))}</span>
            <div class="row" style="gap:6px;">
              ${cancelBtnHtml}
              <button type="button" class="btn btn-secondary btn-sm" data-stream-job="${escapeHtml(job.id)}">View log</button>
            </div>
          </div>
        </article>`;
      }).join("");
    }

    async function cancelJob(jobId) {
      const job = jobData.get(jobId);
      const prevStatus = job ? job.status : "running";
      if (job) {
        job.status = "cancelling";
        job.speed = "";
        job.eta = "";
        renderQueue();
      }
      try {
        const resp = await fetch("/cancel_job/" + encodeURIComponent(jobId), { method: "POST" });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) {
          if (job && job.status === "cancelling") {
            job.status = prevStatus;
            renderQueue();
          }
          showToast(data.error || "Could not cancel download.", "error");
          return;
        }
        if (data.status === "cancelled") {
          if (job) {
            job.status = "cancelled";
            job.speed = "";
            job.eta = "";
            renderQueue();
          }
          showToast("Download cancelled.", "info");
          refreshHistory();
        } else if (data.already_finished) {
          if (job && job.status === "cancelling") {
            job.status = data.status || "done";
            renderQueue();
          }
          showToast("Download already finished.", "info");
        } else {
          showToast("Cancelling download...", "info");
        }
      } catch (e) {
        if (job && job.status === "cancelling") {
          job.status = prevStatus;
          renderQueue();
        }
        showToast("Could not reach server to cancel download.", "error");
      }
    }

    activeJobsEl.addEventListener("click", (ev) => {
      const copyBtn = ev.target.closest("[data-copy-path]");
      if (copyBtn) {
        copyToClipboard(copyBtn.getAttribute("data-copy-path"));
        return;
      }
      const cancelBtn = ev.target.closest("[data-cancel-job]");
      if (cancelBtn) {
        cancelJob(cancelBtn.getAttribute("data-cancel-job"));
        return;
      }
      const streamBtn = ev.target.closest("[data-stream-job]");
      if (streamBtn) {
        const jobId = streamBtn.getAttribute("data-stream-job");
        setConsole(true);
        openSSE(jobId);
      }
    });

    function upsertJob(id, patch) {
      const existing = jobData.get(id) || {
        id,
        title: "",
        kind: "download",
        urls: [],
        status: "queued",
        progress: 0,
        speed: "",
        eta: "",
        saved: [],
        errors: [],
      };
      Object.assign(existing, patch);
      jobData.set(id, existing);
      renderQueue();
      return existing;
    }

    function applyLogMessage(jobId, msg) {
      const job = jobData.get(jobId);
      if (!job) return;

      const titleMatch = msg.match(/^Title:\s+(.+)$/);
      if (titleMatch) {
        job.title = titleMatch[1].trim();
        renderQueue();
        return;
      }

      if (msg.startsWith("downloading:")) {
        job.status = "downloading";
        const pctMatch = msg.match(/([0-9]+(?:\.[0-9]+)?)%/);
        if (pctMatch) job.progress = parseFloat(pctMatch[1]);
        const speedMatch = msg.match(/@\s*([0-9]+)\s*B\/s/);
        if (speedMatch) job.speed = humanBytes(parseInt(speedMatch[1], 10)) + "/s";
        const etaMatch = msg.match(/ETA\s*([0-9]+)s/);
        if (etaMatch) job.eta = humanEta(parseInt(etaMatch[1], 10));
        renderQueue();
        return;
      }

      const convLog = msg.match(/^🎬\s*Converting\s+(.+)$/);
      if (convLog) {
        job.status = "processing";
        job.speed = "";
        job.eta = "";
        renderQueue();
        return;
      }

      if (msg.startsWith("Processing/merging") || msg.startsWith("🔄 Converting")) {
        job.status = "processing";
        job.speed = "";
        job.eta = "";
        renderQueue();
        return;
      }

      const savedMatch = msg.match(/^(?:✅\s*)?Saved:\s+(.+)$/);
      if (savedMatch) {
        const path = savedMatch[1].trim();
        if (path && !job.saved.includes(path)) job.saved.push(path);
        job.progress = 100;
        job.speed = "";
        job.eta = "";
        if (job.status !== "error") job.status = "done";
        renderQueue();
        return;
      }

      if (msg.startsWith("❌")) {
        job.errors.push(msg.replace(/^❌\s*/, "").trim());
        job.speed = "";
        job.eta = "";
        job.status = "error";
        renderQueue();
        return;
      }

      if (msg === "Cancellation requested...") {
        job.status = "cancelling";
        job.speed = "";
        job.eta = "";
        renderQueue();
        return;
      }

      if (msg === "=== JOB CANCELLED ===") {
        job.speed = "";
        job.eta = "";
        job.status = "cancelled";
        announce("Download cancelled.");
        renderQueue();
        return;
      }

      if (msg === "=== JOB COMPLETE ===") {
        job.speed = "";
        job.eta = "";
        if (job.errors.length && job.saved.length) {
          job.status = "partial";
          announce("Download finished with some errors.");
        } else if (job.errors.length && !job.saved.length) {
          job.status = "error";
          announce("Download failed.");
        } else {
          job.status = "done";
          job.progress = 100;
          announce("Download saved.");
        }
        renderQueue();
        return;
      }

      const convDone = msg.match(/^=== UPLOAD CONVERSION FINISHED:\s*(\d+)\s*converted,\s*(\d+)\s*failed\s*===$/);
      if (convDone) {
        const okCount = parseInt(convDone[1], 10);
        const failCount = parseInt(convDone[2], 10);
        job.speed = "";
        job.eta = "";
        job.progress = 100;
        if (failCount > 0 && okCount > 0) {
          job.status = "partial";
          announce(`Conversion finished: ${okCount} saved, ${failCount} failed.`);
        } else if (failCount > 0) {
          job.status = "error";
          announce("Conversion failed.");
        } else {
          job.status = "done";
          announce(`Conversion saved (${okCount} file${okCount === 1 ? "" : "s"}).`);
        }
        renderQueue();
      }
    }

    function collectForm() {
      const mode = getQualityMode();
      const customCode = formatCodeEl.value.trim();
      return {
        urls: getUrls(),
        best: mode === "best",
        audio_only: mode === "audio",
        download_playlist: document.getElementById("download_playlist").checked,
        convert_mp4: mode !== "audio" && convertMp4El.checked,
        format_code: mode === "custom" ? customCode : "",
        base_dir: document.getElementById("base_dir").value.trim() || DEFAULT_BASE,
      };
    }

    document.getElementById("start").addEventListener("click", async () => {
      const payload = collectForm();
      if (!payload.urls.length) {
        urlValidationTextEl.textContent = "Enter at least one URL to start.";
        urlValidationEl.hidden = false;
        urlsEl.focus();
        return;
      }
      if (getQualityMode() === "custom" && !payload.format_code) {
        urlValidationTextEl.textContent = "Enter a format ID or switch back to Best video.";
        urlValidationEl.hidden = false;
        formatCodeEl.focus();
        return;
      }
      urlValidationEl.hidden = true;
      const startBtn = document.getElementById("start");
      startBtn.disabled = true;
      try {
        const resp = await fetch("/start_job", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.job_id) {
          showToast(data.error || "Failed to start download.", "error");
          return;
        }
        upsertJob(data.job_id, {
          urls: payload.urls,
          kind: "download",
          status: "queued",
        });
        appendLog("Started job " + data.job_id.slice(0, 8));
        announce("Download started.");
        openSSE(data.job_id);
      } catch (e) {
        showToast("Could not reach server to start download.", "error");
      } finally {
        startBtn.disabled = false;
      }
    });

    /* ---------- SSE stream ---------- */
    function openSSE(jobId) {
      if (sse) sse.close();
      currentJob = jobId;
      sse = new EventSource("/stream/" + encodeURIComponent(jobId));
      sse.onmessage = (ev) => {
        try {
          const data = JSON.parse(ev.data);
          if (data.msg === null) {
            appendLog("Job finished.");
            sse.close();
            sse = null;
            refreshJobs();
            refreshHistory();
            renderUploadResults(jobId);
          } else {
            appendLog(data.msg);
            applyLogMessage(currentJob, data.msg);
          }
        } catch (err) {
          appendLog(ev.data);
        }
      };
      sse.onerror = () => {
        appendLog("[Stream closed]");
        if (sse) {
          sse.close();
          sse = null;
        }
      };
    }

    async function refreshJobs() {
      try {
        const resp = await fetch("/pending_jobs");
        if (!resp.ok) return;
        const data = await resp.json();
        (data.jobs || []).forEach((j) => {
          const existing = jobData.get(j.id);
          if (existing) {
            if (!existing.title && j.title) existing.title = j.title;
            if (existing.status === "queued" && j.status === "running") existing.status = "running";
          } else {
            upsertJob(j.id, {
              kind: j.kind || "download",
              urls: j.urls || [],
              status: j.status || "queued",
              title: j.title || "",
            });
          }
        });
        renderQueue();
      } catch (e) {}
    }

    /* ---------- Upload conversion ---------- */
    function renderSelectedUploads() {
      uploadValidationEl.hidden = true;
      if (!selectedUploads.length) {
        uploadSelectionHeadEl.hidden = true;
        uploadSelectionEl.innerHTML = "";
        return;
      }
      uploadSelectionHeadEl.hidden = false;
      uploadSelectionCountEl.textContent = `${selectedUploads.length} file${selectedUploads.length === 1 ? "" : "s"} selected`;
      uploadSelectionEl.innerHTML = selectedUploads.map((f, idx) =>
        `<div class="file-row">
          <div class="file-row-meta">
            <div class="file-row-name">${escapeHtml(f.name)}</div>
            <div class="file-row-size mono">${escapeHtml(humanBytes(f.size))}</div>
          </div>
          <button type="button" class="btn btn-ghost" data-remove-upload="${idx}" aria-label="Remove ${escapeHtml(f.name)}">
            <svg class="icon icon-sm" aria-hidden="true"><use href="#i-x"/></svg>
          </button>
        </div>`
      ).join("");
    }

    function addUploadFiles(fileList) {
      const incoming = Array.from(fileList || []);
      incoming.forEach((file) => {
        const exists = selectedUploads.some(
          (f) => f.name === file.name && f.size === file.size && f.lastModified === file.lastModified
        );
        if (!exists) selectedUploads.push(file);
      });
      renderSelectedUploads();
    }

    uploadDropEl.addEventListener("click", () => uploadInputEl.click());
    uploadDropEl.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        uploadInputEl.click();
      }
    });
    uploadInputEl.addEventListener("change", () => {
      addUploadFiles(uploadInputEl.files);
      uploadInputEl.value = "";
    });
    uploadDropEl.addEventListener("dragover", (ev) => {
      ev.preventDefault();
      uploadDropEl.classList.add("drag-over");
    });
    uploadDropEl.addEventListener("dragleave", () => uploadDropEl.classList.remove("drag-over"));
    uploadDropEl.addEventListener("drop", (ev) => {
      ev.preventDefault();
      uploadDropEl.classList.remove("drag-over");
      if (ev.dataTransfer && ev.dataTransfer.files) {
        addUploadFiles(ev.dataTransfer.files);
      }
    });

    uploadSelectionEl.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-remove-upload]");
      if (!btn) return;
      const idx = parseInt(btn.getAttribute("data-remove-upload"), 10);
      selectedUploads.splice(idx, 1);
      renderSelectedUploads();
    });

    document.getElementById("clear_uploads").addEventListener("click", () => {
      selectedUploads = [];
      renderSelectedUploads();
    });

    async function renderUploadResults(jobId) {
      try {
        const resp = await fetch("/convert_result/" + encodeURIComponent(jobId));
        if (!resp.ok) return;
        const data = await resp.json();
        const converted = data.converted || [];
        const failed = data.failed || [];
        if (!converted.length && !failed.length) return;
        let html = "";
        converted.forEach((item) => {
          html += `<div class="result-row">
            <div class="result-meta">
              <div class="result-name">${escapeHtml(item.name)}</div>
              <div class="result-path">${escapeHtml(item.path)}</div>
            </div>
            <div class="row">
              <button type="button" class="btn btn-secondary btn-sm" data-copy-path="${escapeHtml(item.path)}" aria-label="Copy path for ${escapeHtml(item.name)}">Copy</button>
              <a class="btn btn-sm" href="/converted_file/${encodeURIComponent(jobId)}/${encodeURIComponent(item.index)}" style="text-decoration:none;">Save</a>
            </div>
          </div>`;
        });
        failed.forEach((item) => {
          html += `<div class="inline-alert error">
            <svg class="icon icon-sm" aria-hidden="true"><use href="#i-alert"/></svg>
            <span><strong>${escapeHtml(item.name)}</strong>: ${escapeHtml(item.error)}</span>
          </div>`;
        });
        uploadResultsEl.innerHTML = html;
      } catch (e) {}
    }

    uploadResultsEl.addEventListener("click", (ev) => {
      const copyBtn = ev.target.closest("[data-copy-path]");
      if (copyBtn) copyToClipboard(copyBtn.getAttribute("data-copy-path"));
    });

    document.getElementById("convert_upload").addEventListener("click", async () => {
      if (!selectedUploads.length) {
        uploadValidationTextEl.textContent = "Choose at least one video file to convert.";
        uploadValidationEl.hidden = false;
        return;
      }
      uploadValidationEl.hidden = true;
      const btn = document.getElementById("convert_upload");
      btn.disabled = true;
      const fd = new FormData();
      selectedUploads.forEach((f) => fd.append("video", f, f.name));
      fd.append("base_dir", document.getElementById("base_dir").value.trim() || DEFAULT_BASE);
      uploadResultsEl.innerHTML = `<div class="empty-state"><strong>Converting ${selectedUploads.length} file${selectedUploads.length === 1 ? "" : "s"}...</strong><span>Output appears here when ffmpeg finishes.</span></div>`;
      appendLog(`Uploading ${selectedUploads.length} file(s) for MP4 conversion...`);
      try {
        const resp = await fetch("/convert_upload", { method: "POST", body: fd });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) {
          const msg = data.error || "Upload failed.";
          uploadValidationTextEl.textContent = msg;
          uploadValidationEl.hidden = false;
          showToast(msg, "error");
          appendLog("Upload failed: " + msg);
          return;
        }
        upsertJob(data.job_id, {
          kind: "upload_conversion",
          title: selectedUploads.length === 1 ? selectedUploads[0].name : `${selectedUploads.length} uploaded videos`,
          status: "processing",
        });
        appendLog(`Conversion started: ${data.output_folder}`);
        showToast("Conversion started.", "info");
        selectedUploads = [];
        renderSelectedUploads();
        setConsole(true);
        openSSE(data.job_id);
      } catch (e) {
        showToast("Upload failed due to a network error.", "error");
        appendLog("Upload error: " + e);
      } finally {
        btn.disabled = !FFMPEG_AVAILABLE;
      }
    });

    /* ---------- History ---------- */
    function buildHistoryRow(entry) {
      const results = entry.results || [];
      const row = document.createElement("article");
      row.className = "history-row";
      const isUpload = entry.kind === "upload_conversion";
      const firstTitle = results.find((r) => r.title)?.title
        || (isUpload ? "Uploaded video conversion" : "Download");
      const extraCount = results.length > 1 ? ` (+${results.length - 1} more)` : "";
      const timestamp = entry.timestamp ? new Date(entry.timestamp * 1000).toLocaleString() : "";

      const platforms = new Set();
      if (isUpload) {
        platforms.add("Upload");
      } else {
        results.forEach((r) => {
          if (r.platform) platforms.add(r.platform);
          else if (r.url) platforms.add(detectPlatform(r.url));
        });
      }

      const hasError = results.some((r) => r.error);
      const hasSaved = results.some((r) => r.saved);
      const hasCancelled = results.some((r) => r.cancelled);
      const hasWarning = results.some((r) => r.conversion_warning);
      const badgeCls = hasError && !hasSaved ? "error"
        : hasCancelled && !hasSaved && !hasError ? "queued"
        : (hasError || hasWarning || hasCancelled) ? "warning"
        : "done";
      const badgeLabel = hasError && !hasSaved ? "Failed"
        : hasCancelled && !hasSaved && !hasError ? "Cancelled"
        : (hasError || hasCancelled) && hasSaved ? "Partial"
        : hasWarning ? "Warning"
        : "Saved";

      const chipsHtml = Array.from(platforms).map((p) =>
        `<span class="platform-chip ${escapeHtml(p.toLowerCase())}">${escapeHtml(p)}</span>`
      ).join("");

      const itemsHtml = results.map((r) => {
        if (r.cancelled) {
          return `<div class="history-time">${escapeHtml(r.title || r.url || "Item")}: cancelled</div>`;
        }
        if (r.error) {
          return `<div class="history-error">${escapeHtml(r.title || r.url || "Item")}: ${escapeHtml(r.error)}</div>`;
        }
        const warn = r.conversion_warning
          ? `<div class="history-warning">${escapeHtml(r.conversion_warning)}</div>`
          : "";
        const saved = r.saved
          ? `<button type="button" class="path-link" data-copy-path="${escapeHtml(r.saved)}" title="Copy path">
              <svg class="icon icon-sm" aria-hidden="true"><use href="#i-copy"/></svg>
              <span>${escapeHtml(r.saved)}</span>
            </button>`
          : "";
        return `${saved}${warn}`;
      }).join("");

      row.innerHTML = `<div class="history-row-head">
        <div class="history-title">${escapeHtml(firstTitle + extraCount)}</div>
        <div class="row" style="flex:none;gap:8px;">
          <span class="history-time">${escapeHtml(timestamp)}</span>
          <span class="status-pill ${badgeCls}"><span class="status-dot" aria-hidden="true"></span>${escapeHtml(badgeLabel)}</span>
        </div>
      </div>
      <div class="platform-chips">${chipsHtml}</div>
      ${itemsHtml ? `<div class="history-items">${itemsHtml}</div>` : ""}`;
      return row;
    }

    historyEl.addEventListener("click", (ev) => {
      const copyBtn = ev.target.closest("[data-copy-path]");
      if (copyBtn) copyToClipboard(copyBtn.getAttribute("data-copy-path"));
    });

    function updateHistoryPagination() {
      historyTabBadgeEl.textContent = String(historyTotal);
      historyTabBadgeEl.hidden = historyTotal === 0;
      if (historyTotal === 0) {
        historyPaginationEl.hidden = true;
        return;
      }
      historyPaginationEl.hidden = false;
      historyCountEl.textContent = `Showing ${historyOffset} of ${historyTotal}`;
      historyLoadMoreBtn.hidden = historyOffset >= historyTotal;
    }

    async function loadHistoryPage(reset) {
      const offset = reset ? 0 : historyOffset;
      historyLoadMoreBtn.disabled = true;
      try {
        const resp = await fetch(`/history?offset=${offset}&limit=${HISTORY_PAGE_SIZE}`);
        if (!resp.ok) return;
        const data = await resp.json();
        const list = data.history || [];
        historyTotal = data.total || 0;
        if (reset) {
          historyEl.innerHTML = "";
          historyOffset = 0;
        }
        if (historyOffset === 0 && !list.length) {
          historyEl.innerHTML = `<div class="empty-state"><strong>No history yet</strong><span>Finished downloads and conversions appear here.</span></div>`;
        } else {
          list.forEach((h) => historyEl.appendChild(buildHistoryRow(h)));
          historyOffset += list.length;
        }
      } finally {
        historyLoadMoreBtn.disabled = false;
        updateHistoryPagination();
      }
    }

    function refreshHistory() { return loadHistoryPage(true); }

    document.getElementById("refresh_history").addEventListener("click", refreshHistory);
    historyLoadMoreBtn.addEventListener("click", () => loadHistoryPage(false));
    document.getElementById("download_history").addEventListener("click", () => {
      if (historyTotal === 0) {
        showToast("No history to export yet.", "info");
        return;
      }
      window.location = "/export_history";
    });

    /* ---------- Tabs ---------- */
    const tabs = [tabDownloadEl, tabConvertEl, tabHistoryEl];
    function switchView(name) {
      const isDownload = name === "download";
      const isConvert = name === "convert";
      const isHistory = name === "history";

      viewDownloadEl.hidden = !isDownload;
      queuePanelEl.hidden = !isDownload;
      viewConvertEl.hidden = !isConvert;
      activityConvertEl.hidden = !isConvert;
      viewHistoryEl.hidden = !isHistory;
      workbenchGridEl.classList.toggle("single", isHistory);

      tabDownloadEl.setAttribute("aria-selected", String(isDownload));
      tabConvertEl.setAttribute("aria-selected", String(isConvert));
      tabHistoryEl.setAttribute("aria-selected", String(isHistory));
      tabDownloadEl.tabIndex = isDownload ? 0 : -1;
      tabConvertEl.tabIndex = isConvert ? 0 : -1;
      tabHistoryEl.tabIndex = isHistory ? 0 : -1;

      const revealed = isDownload ? [viewDownloadEl, queuePanelEl]
        : isConvert ? [viewConvertEl, activityConvertEl]
        : [viewHistoryEl];
      revealed.forEach((el) => {
        el.classList.remove("panel-reveal");
        void el.offsetWidth;
        el.classList.add("panel-reveal");
      });
    }

    tabDownloadEl.addEventListener("click", () => switchView("download"));
    tabConvertEl.addEventListener("click", () => switchView("convert"));
    tabHistoryEl.addEventListener("click", () => switchView("history"));

    document.querySelector('[role="tablist"]').addEventListener("keydown", (ev) => {
      const currentIdx = tabs.findIndex((t) => t.getAttribute("aria-selected") === "true");
      let nextIdx = -1;
      if (ev.key === "ArrowRight") nextIdx = (currentIdx + 1) % tabs.length;
      else if (ev.key === "ArrowLeft") nextIdx = (currentIdx - 1 + tabs.length) % tabs.length;
      else if (ev.key === "Home") nextIdx = 0;
      else if (ev.key === "End") nextIdx = tabs.length - 1;
      if (nextIdx === -1) return;
      ev.preventDefault();
      const target = tabs[nextIdx];
      target.click();
      target.focus();
    });

    /* ---------- Resizable activity log drawer ---------- */
    function setConsole(open) {
      consoleDrawerEl.classList.toggle("open", open);
      consoleToggleEl.setAttribute("aria-expanded", String(open));
    }
    consoleToggleEl.addEventListener("click", () => {
      setConsole(!consoleDrawerEl.classList.contains("open"));
    });
    document.getElementById("clearlogs").addEventListener("click", clearLog);

    let resizing = false;
    consoleResizeEl.addEventListener("pointerdown", (ev) => {
      resizing = true;
      consoleDrawerEl.classList.add("resizing");
      consoleResizeEl.setPointerCapture(ev.pointerId);
    });
    consoleResizeEl.addEventListener("pointermove", (ev) => {
      if (!resizing) return;
      const maxH = Math.round(window.innerHeight * 0.72);
      const nextH = Math.max(120, Math.min(maxH, window.innerHeight - ev.clientY));
      consoleDrawerEl.style.setProperty("--drawer-height", nextH + "px");
    });
    const stopResize = () => {
      if (!resizing) return;
      resizing = false;
      consoleDrawerEl.classList.remove("resizing");
    };
    consoleResizeEl.addEventListener("pointerup", stopResize);
    consoleResizeEl.addEventListener("pointercancel", stopResize);

    /* ---------- Boot ---------- */
    refreshJobs();
    refreshHistory();
  </script>
</body>
</html>
"""

@app.route("/")
def index():
    return render_template_string(
        INDEX_HTML,
        default_base=DEFAULT_BASE_SAVE,
        ffmpeg_available=bool(FFMPEG_PATH),
        js_runtimes=list(JS_RUNTIMES.keys()),
    )

@app.route("/start_job", methods=["POST"])
def start_job():
    data = request.get_json() or {}
    urls = data.get("urls", [])
    if not urls:
        return {"error":"No URLs provided"}, 400
    options = {
        "best": bool(data.get("best")),
        "audio_only": bool(data.get("audio_only")),
        "download_playlist": bool(data.get("download_playlist")),
        "format_code": data.get("format_code") or None,
        "base_dir": data.get("base_dir") or DEFAULT_BASE_SAVE,
        "convert_mp4": bool(data.get("convert_mp4"))
    }
    job_id = str(uuid.uuid4())
    jobs[job_id] = queue.Queue()
    job_status[job_id] = {
        "status": "queued",
        "urls": urls,
        "options": options,
        "retries_left": DEFAULT_RETRIES,
        "cancel_event": threading.Event(),
        "cancelled": False,
    }
    # immediately enqueue to pending manager
    ensure_manager_started()
    pending_queue.put(job_id)
    return {"job_id": job_id}

@app.route("/queue_job", methods=["POST"])
def queue_job():
    # like start_job but don't open SSE immediately; same as start_job on server
    return start_job()

@app.route("/cancel_job/<job_id>", methods=["POST"])
def cancel_job(job_id):
    meta = job_status.get(job_id)
    if not meta:
        return {"ok": False, "error": "Job not found"}, 404
    if meta.get("kind") == "upload_conversion":
        return {"ok": False, "error": "Upload conversions cannot be cancelled once started"}, 400
    status = meta.get("status")
    if status in ("done", "cancelled"):
        return {"ok": True, "status": status, "already_finished": True}

    meta["cancelled"] = True
    event = meta.get("cancel_event")
    if event is not None:
        event.set()

    q = jobs.get(job_id)
    if status == "queued":
        meta["status"] = "cancelled"
        save_history({
            "id": job_id,
            "timestamp": int(time.time()),
            "options": meta.get("options", {}),
            "results": [{"url": u, "cancelled": True} for u in meta.get("urls", [])],
        })
        if q is not None:
            q.put("=== JOB CANCELLED ===")
            q.put(None)
        return {"ok": True, "status": "cancelled"}

    if q is not None:
        q.put("Cancellation requested...")
    return {"ok": True, "status": "cancelling"}

@app.route("/pending_jobs")
def pending_jobs():
    # Only unfinished jobs belong in the queue endpoint.
    arr = []
    for jid, meta in job_status.items():
        if meta.get("status") in ("done", "cancelled"):
            continue
        arr.append({
            "id": jid,
            "status": "cancelling" if is_job_cancelled(jid) else meta.get("status", "queued"),
            "urls": meta.get("urls", []),
            "kind": meta.get("kind", "download"),
            "title": meta.get("title") or "",
        })
    return {"jobs": arr}

@app.route("/stream/<job_id>")
def stream(job_id):
    q = jobs.get(job_id)
    if q is None:
        return {"error":"Job not found"}, 404

    def event_stream(q):
        last_sent = time.time()
        heartbeat = 10.0
        while True:
            try:
                msg = q.get(timeout=0.5)
            except queue.Empty:
                # send heartbeat occasionally
                if time.time() - last_sent > heartbeat:
                    yield f"data: {json.dumps({'msg':'[heartbeat]'})}\n\n"
                    last_sent = time.time()
                continue

            if msg is None:
                yield f"data: {json.dumps({'msg': None})}\n\n"
                break

            # send JSON-encoded message (no jsonify, no app context)
            yield f"data: {json.dumps({'msg': str(msg)})}\n\n"
            last_sent = time.time()

    return Response(event_stream(q), mimetype="text/event-stream")

@app.route("/list_formats", methods=["POST"])
def list_formats():
    data = request.get_json() or {}
    url = data.get("url")
    if not url:
        return {"ok": False, "error": "No URL provided"}, 400
    try:
        with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
            info = ydl.extract_info(url, download=False)
            formats = info.get("formats", [])
            simplified = []
            for f in formats:
                simplified.append({
                    "format_id": f.get("format_id"),
                    "ext": f.get("ext"),
                    "format_note": f.get("format_note"),
                    "width": f.get("width"),
                    "height": f.get("height"),
                    "filesize": f.get("filesize") or f.get("filesize_approx")
                })
            return {"ok": True, "formats": simplified}
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500

@app.route("/history")
def history_route():
    """
    Download history, newest first.

    Supports pagination so the UI can render the list a page at a time
    instead of dumping every entry at once:
        GET /history                  -> every entry (backwards compatible)
        GET /history?offset=0&limit=10 -> a single page
    """
    data = load_history()
    total = len(data)
    offset = max(0, request.args.get("offset", 0, type=int) or 0)
    limit = request.args.get("limit", type=int)
    if limit is None or limit <= 0:
        items = data[offset:]
    else:
        items = data[offset:offset + limit]
    return {
        "history": items,
        "total": total,
        "offset": offset,
        "has_more": offset + len(items) < total,
    }

@app.route("/export_history")
def export_history():
    file_path = HISTORY_FILE
    if not os.path.exists(file_path):
        return {"error":"No history yet"}, 404
    return send_file(file_path, as_attachment=True, download_name="download_history.json")

# A small endpoint to clear temp files (optional)
@app.route("/cleanup_temp", methods=["POST"])
def cleanup_temp():
    base_dir = request.json.get("base_dir", DEFAULT_BASE_SAVE)
    removed = 0
    for root, _dirs, files in os.walk(base_dir):
        for f in files:
            if f.endswith(".part"):
                try:
                    os.remove(os.path.join(root, f))
                    removed += 1
                except Exception:
                    pass
    return {"removed": removed}

@app.errorhandler(413)
def upload_too_large(error):
    limit_gb = MAX_UPLOAD_BYTES // (1024 ** 3)
    return {"ok": False, "error": f"Upload exceeds the {limit_gb} GB limit"}, 413

@app.route("/convert_upload", methods=["POST"])
def convert_upload():
    """Accept an existing video file and convert it to MP4 in the background."""
    files = [f for f in request.files.getlist("video") if f and f.filename]
    if not files:
        return {"ok": False, "error": "No video file provided"}, 400

    unsupported = [f.filename for f in files if not is_supported_upload(f.filename)]
    if unsupported:
        allowed = ", ".join(sorted(UPLOAD_VIDEO_EXTENSIONS))
        return {
            "ok": False,
            "error": f"Unsupported file type: {', '.join(unsupported)}. Allowed: {allowed}",
        }, 400

    if not FFMPEG_PATH:
        return {"ok": False, "error": "ffmpeg not found in PATH; cannot convert"}, 503

    base_dir = (request.form.get("base_dir") or DEFAULT_BASE_SAVE).strip() or DEFAULT_BASE_SAVE
    try:
        output_folder = build_save_folder(base_dir, "Uploads")
    except OSError as e:
        return {"ok": False, "error": f"Cannot create output folder: {e}"}, 400
    if not os.access(output_folder, os.W_OK):
        return {"ok": False, "error": f"Output folder is not writable: {output_folder}"}, 400

    temp_dir = tempfile.mkdtemp(prefix="web_downloader_upload_")
    saved_files = []
    try:
        for upload in files:
            # The client filename is only a display name and output stem: the
            # temporary path is generated here so it cannot escape the folder.
            ext = Path(upload.filename).suffix.lower()
            temp_path = os.path.join(temp_dir, uuid.uuid4().hex + ext)
            upload.save(temp_path)
            saved_files.append({
                "temp_path": temp_path,
                "original_name": os.path.basename(upload.filename),
            })
    except (OSError, ValueError) as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return {"ok": False, "error": f"Could not store upload: {e}"}, 500

    job_id = str(uuid.uuid4())
    jobs[job_id] = queue.Queue()
    job_status[job_id] = {
        "status": "running",
        "urls": [],
        "kind": "upload_conversion",
        "options": {"base_dir": base_dir},
        "retries_left": 0,
        "converted": [],
        "failed": [],
    }
    threading.Thread(
        target=run_upload_conversion,
        args=(job_id, saved_files, temp_dir, output_folder),
        daemon=True,
    ).start()
    return {
        "ok": True,
        "job_id": job_id,
        "files": [item["original_name"] for item in saved_files],
        "output_folder": output_folder,
    }

@app.route("/convert_result/<job_id>")
def convert_result(job_id):
    status = job_status.get(job_id)
    if status is None or status.get("kind") != "upload_conversion":
        return {"error": "Job not found"}, 404
    converted = [
        {"index": index, "name": os.path.basename(path), "path": path}
        for index, path in enumerate(status.get("converted") or [])
    ]
    return {
        "status": status.get("status", "unknown"),
        "converted": converted,
        "failed": status.get("failed") or [],
    }

@app.route("/converted_file/<job_id>/<int:index>")
def converted_file(job_id, index):
    status = job_status.get(job_id)
    if status is None or status.get("kind") != "upload_conversion":
        return {"error": "Job not found"}, 404
    converted = status.get("converted") or []
    if index < 0 or index >= len(converted):
        return {"error": "Converted file not found"}, 404
    path = converted[index]
    if not os.path.isfile(path):
        return {"error": "Converted file is no longer on disk"}, 404
    return send_file(path, as_attachment=True, download_name=os.path.basename(path))

if __name__ == "__main__":
    host = os.environ.get("HOST", DEFAULT_HOST)
    port_raw = os.environ.get("PORT", str(DEFAULT_PORT))
    try:
        port = int(port_raw)
    except ValueError:
        sys.exit(f"Invalid PORT value: {port_raw!r}")

    os.makedirs(DEFAULT_BASE_SAVE, exist_ok=True)
    ensure_manager_started()

    url = f"http://{host}:{port}"
    print(f"Starting Web Downloader C3 at {url}")
    print(f"Default save folder: {DEFAULT_BASE_SAVE}")
    print(
        f"yt-dlp {yt_dlp.version.__version__}  |  "
        f"JS runtime: {', '.join(JS_RUNTIMES) or 'NONE (YouTube downloads may fail with HTTP 403)'}  |  "
        f"ffmpeg: {'ok' if FFMPEG_PATH else 'missing (MP4 conversion disabled)'}"
    )
    # Warn about an outdated yt-dlp without blocking startup.
    threading.Thread(target=check_ytdlp_version, daemon=True).start()

    no_browser = os.environ.get("NO_BROWSER", "").lower() in ("1", "true", "yes")
    if not no_browser:
        timer = threading.Timer(0.8, webbrowser.open, args=[url])
        timer.daemon = True
        timer.start()

    app.run(host=host, port=port, debug=False, threaded=True)
