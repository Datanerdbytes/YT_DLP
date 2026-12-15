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
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, render_template_string, request, Response, send_file

import yt_dlp

# ---------- CONFIG ----------
DEFAULT_BASE_SAVE = os.path.join(Path.home(), "Downloads", "VideoDownloader")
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

# Ensure base dir exists
os.makedirs(DEFAULT_BASE_SAVE, exist_ok=True)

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
def progress_hook(d, job_id):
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
    for idx, url in enumerate(urls, start=1):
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

        while attempt <= retry_allowed and not success:
            attempt += 1
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    q.put("Fetching metadata...")
                    info = ydl.extract_info(url, download=False)
                    title = info.get("title") or info.get("id") or "video"
                    vid_id = str(info.get("id") or "")
                    q.put(f"Title: {title}")
                    q.put("Downloading...")
                    # perform download
                    ydl.download([url])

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

            except Exception as e:
                last_err = str(e)
                q.put(f"❌ ERROR (attempt {attempt}/{retry_allowed+1}): {last_err}")
                # cleanup partial files (.part) for this id
                try:
                    if vid_id:
                        for fname in os.listdir(save_folder):
                            if fname.startswith(vid_id) and fname.endswith(".part"):
                                try:
                                    os.remove(os.path.join(save_folder, fname))
                                except Exception:
                                    pass
                except Exception:
                    pass
                # small backoff
                time.sleep(1)

        if not success:
            results.append({"url": url, "error": last_err})

    q.put("=== JOB COMPLETE ===")
    # store history
    history_entry = {
        "id": job_id,
        "timestamp": int(time.time()),
        "options": options,
        "results": results
    }
    save_history(history_entry)
    # send sentinel None to indicate finished
    q.put(None)
    # mark job_status done
    job_status[job_id]["status"] = "done"

# Manager thread consumes pending_queue and launches download_task threads
def manager_worker():
    while True:
        try:
            job_id = pending_queue.get()
            if job_id is None:
                break
            job_status[job_id]["status"] = "running"
            t = threading.Thread(target=download_task, args=(job_id,), daemon=True)
            t.start()
            time.sleep(0.2)
        except Exception:
            time.sleep(0.5)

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
<html>
<head>
  <meta charset="utf-8" />
  <title>Universal Web Video Downloader — C3</title>
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="color-scheme" content="light dark" />
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet" />
  <style>
    :root {
      --color-primary: #2563EB;
      --color-on-primary: #FFFFFF;
      --color-secondary: #3B82F6;
      --color-on-secondary: #FFFFFF;
      --color-accent: #EA580C;
      --color-on-accent: #FFFFFF;
      --color-background: #F8FAFC;
      --color-foreground: #1E293B;
      --color-card: rgba(255, 255, 255, 0.8);
      --color-card-foreground: #1E293B;
      --color-field: #FFFFFF;
      --color-muted: #E9EFF8;
      --color-muted-foreground: #475569;
      --color-border: #E2E8F0;
      --color-destructive: #DC2626;
      --color-on-destructive: #FFFFFF;
      --color-ring: #2563EB;

      --radius-sm: 8px;
      --radius-md: 12px;
      --radius-lg: 16px;
      --shadow-sm: 0 1px 2px 0 rgb(15 23 42 / 0.05);
      --shadow-md: 0 8px 24px rgba(15, 23, 42, 0.08);
      --shadow-lg: 0 16px 40px rgba(15, 23, 42, 0.12);
      --transition: 180ms ease;
      --space-1: 4px;
      --space-2: 8px;
      --space-3: 12px;
      --space-4: 16px;
      --space-6: 24px;
    }

    [data-theme="dark"] {
      --color-primary: #3B82F6;
      --color-secondary: #60A5FA;
      --color-accent: #F97316;
      --color-background: #0B1220;
      --color-foreground: #E2E8F0;
      --color-card: rgba(15, 23, 42, 0.8);
      --color-card-foreground: #E2E8F0;
      --color-field: #0F172A;
      --color-muted: #1E293B;
      --color-muted-foreground: #94A3B8;
      --color-border: rgba(148, 163, 184, 0.28);
      --color-ring: #60A5FA;
      --shadow-md: 0 8px 24px rgba(0, 0, 0, 0.35);
      --shadow-lg: 0 16px 40px rgba(0, 0, 0, 0.45);
    }

    *, *::before, *::after { box-sizing: border-box; }

    [hidden] { display: none !important; }

    body {
      margin: 0;
      padding-bottom: 64px;
      background:
        radial-gradient(1100px 520px at 8% -10%, rgba(37, 99, 235, 0.14), transparent 60%),
        radial-gradient(900px 480px at 92% -18%, rgba(234, 88, 12, 0.12), transparent 60%),
        var(--color-background);
      background-attachment: fixed;
      color: var(--color-foreground);
      font-family: Inter, system-ui, -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }

    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after { animation: none !important; transition: none !important; }
    }

    .skip-link {
      position: absolute; left: 12px; top: -48px; z-index: 100;
      background: var(--color-primary); color: var(--color-on-primary);
      padding: 8px 14px; border-radius: var(--radius-sm); text-decoration: none;
      transition: top var(--transition);
    }
    .skip-link:focus { top: 12px; }

    /* ---------- Navbar ---------- */
    .navbar {
      position: sticky; top: 0; z-index: 60;
      background: var(--color-background);
      background: color-mix(in srgb, var(--color-background) 78%, transparent);
      -webkit-backdrop-filter: blur(14px);
      backdrop-filter: blur(14px);
      border-bottom: 1px solid var(--color-border);
    }
    .navbar-inner {
      max-width: 1440px; margin: 0 auto;
      display: flex; align-items: center; gap: var(--space-4);
      padding: 10px 20px;
    }
    .brand { display: flex; align-items: center; gap: 10px; min-width: 0; }
    .brand h1 {
      font-size: 1.05rem; font-weight: 700; letter-spacing: -0.02em;
      margin: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .brand-mark {
      flex: none; width: 34px; height: 34px; border-radius: 10px;
      display: grid; place-items: center; color: #fff;
      background: linear-gradient(135deg, var(--color-primary), var(--color-accent));
      box-shadow: 0 4px 12px rgba(37, 99, 235, 0.35);
    }
    .brand-mark .lucide { width: 18px; height: 18px; }

    .tabs {
      flex: 1; display: flex; justify-content: center;
    }
    .tabs-inner {
      display: inline-flex; gap: 2px; padding: 3px;
      background: var(--color-muted);
      border: 1px solid var(--color-border);
      border-radius: 999px;
    }
    button.tab {
      display: inline-flex; align-items: center; gap: 8px;
      min-height: 38px; padding: 6px 20px;
      border: none; border-radius: 999px;
      background: transparent; color: var(--color-muted-foreground);
      font-weight: 600; font-size: 0.9rem; cursor: pointer;
      box-shadow: none;
      transition: background var(--transition), color var(--transition), box-shadow var(--transition);
    }
    button.tab:hover:not(:disabled) { opacity: 1; color: var(--color-foreground); transform: none; }
    button.tab[aria-selected="true"] {
      background: var(--color-primary); color: var(--color-on-primary);
      box-shadow: 0 2px 10px rgba(37, 99, 235, 0.4);
    }
    button.tab[aria-selected="true"]:hover:not(:disabled) { color: var(--color-on-primary); }
    button.tab .lucide { width: 16px; height: 16px; }

    .navbar-actions { display: flex; align-items: center; gap: var(--space-2); }
    .icon-btn {
      width: 42px; height: 42px; min-height: 42px; padding: 0;
      display: inline-grid; place-items: center;
      border-radius: 50%;
      background: var(--color-muted); color: var(--color-foreground);
      border: 1px solid var(--color-border);
    }
    .icon-btn .lucide { width: 19px; height: 19px; }

    /* ---------- Page + shared output-folder bar ---------- */
    .page { max-width: 1440px; margin: 0 auto; padding: var(--space-4) 20px; }

    .shared-bar {
      display: flex; align-items: center; gap: var(--space-3);
      padding: 10px 14px; margin-bottom: var(--space-4);
      background: var(--color-card);
      -webkit-backdrop-filter: blur(12px); backdrop-filter: blur(12px);
      border: 1px solid var(--color-border);
      border-radius: var(--radius-lg);
      box-shadow: var(--shadow-sm);
    }
    .shared-bar-icon { color: var(--color-primary); display: inline-flex; }
    .shared-bar-icon .lucide { width: 19px; height: 19px; }
    .shared-bar label { font-weight: 600; font-size: 0.9rem; white-space: nowrap; }
    .shared-bar input[type=text] { flex: 1; min-width: 0; }
    .shared-bar-hint { white-space: nowrap; }

    /* ---------- Three-column layout ---------- */
    .wrap {
      display: grid;
      grid-template-columns: 2fr 1fr 1.1fr;
      gap: var(--space-4);
      align-items: start;
    }
    .col-form { grid-column: 1; }
    .col-activity { grid-column: 2; }
    .col-side { grid-column: 3; }

    @media (max-width: 1279px) {
      .wrap { grid-template-columns: 1fr 1fr; }
      .col-form { grid-column: 1 / -1; }
      .col-activity { grid-column: 1; }
      .col-side { grid-column: 2; }
    }
    @media (max-width: 767px) {
      .wrap { grid-template-columns: 1fr; }
      .col-form, .col-activity, .col-side { grid-column: 1; }
    }

    @keyframes panel-in {
      from { opacity: 0; transform: translateY(6px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .panel-in { animation: panel-in 220ms ease-out; }

    /* ---------- Cards & type ---------- */
    .card {
      background: var(--color-card);
      color: var(--color-card-foreground);
      -webkit-backdrop-filter: blur(12px);
      backdrop-filter: blur(12px);
      padding: 20px;
      border-radius: var(--radius-lg);
      border: 1px solid var(--color-border);
      box-shadow: var(--shadow-md);
    }
    .flexcol { display: flex; flex-direction: column; gap: var(--space-3); }
    .side-section { border-top: 1px solid var(--color-border); padding-top: var(--space-4); }

    h2 { font-size: 1.05rem; font-weight: 650; letter-spacing: -0.015em; margin: 0 0 2px; }
    h3 { font-size: 0.95rem; font-weight: 650; margin: 0 0 var(--space-2); }

    .small { font-size: 0.8125rem; color: var(--color-muted-foreground); }
    .helper-text { font-size: 0.75rem; color: var(--color-muted-foreground); margin: var(--space-1) 0 0; }
    .error-inline { color: var(--color-destructive); font-size: 0.8125rem; display: none; }

    .field-label { display: block; font-size: 0.875rem; font-weight: 600; margin-bottom: var(--space-1); }

    /* ---------- Forms ---------- */
    .dropzone {
      border: 2px dashed var(--color-border);
      padding: var(--space-4);
      border-radius: var(--radius-md);
      text-align: center;
      color: var(--color-muted-foreground);
      cursor: pointer;
      display: flex; flex-direction: column; align-items: center; gap: var(--space-2);
      transition: border-color var(--transition), background var(--transition), color var(--transition);
    }
    .dropzone .lucide { width: 22px; height: 22px; }
    .dropzone:hover { border-color: var(--color-primary); color: var(--color-foreground); }
    .dropzone.drag-over { border-color: var(--color-primary); background: var(--color-muted); color: var(--color-foreground); }

    textarea {
      width: 100%;
      height: 124px;
      padding: var(--space-3);
      border-radius: var(--radius-md);
      border: 1px solid var(--color-border);
      background: var(--color-field);
      color: var(--color-card-foreground);
      font-family: inherit;
      font-size: 0.9375rem;
      resize: vertical;
      transition: border-color var(--transition), box-shadow var(--transition);
    }
    textarea:focus, input[type=text]:focus, select:focus {
      outline: none; border-color: var(--color-ring);
      box-shadow: 0 0 0 3px color-mix(in srgb, var(--color-ring) 25%, transparent);
    }

    input[type=text], select {
      padding: 10px var(--space-3);
      border-radius: var(--radius-sm);
      border: 1px solid var(--color-border);
      background: var(--color-field);
      color: var(--color-card-foreground);
      font-size: 0.9375rem;
      font-family: inherit;
      min-height: 44px;
      transition: border-color var(--transition), box-shadow var(--transition);
    }

    .options-grid {
      display: grid; grid-template-columns: 1fr 1fr;
      gap: 10px var(--space-4);
    }
    @media (max-width: 480px) { .options-grid { grid-template-columns: 1fr; } }

    label.toggle {
      display: inline-flex; align-items: center; gap: 10px;
      font-size: 0.9rem; font-weight: 500; cursor: pointer;
    }
    label.toggle input[type=checkbox] {
      appearance: none; -webkit-appearance: none;
      flex: none; width: 42px; height: 24px; margin: 0;
      border-radius: 999px; position: relative; cursor: pointer;
      background: var(--color-muted);
      border: 1px solid var(--color-border);
      transition: background var(--transition), border-color var(--transition), box-shadow var(--transition);
    }
    label.toggle input[type=checkbox]::after {
      content: ""; position: absolute; top: 2px; left: 2px;
      width: 18px; height: 18px; border-radius: 50%;
      background: #fff; box-shadow: 0 1px 3px rgba(15, 23, 42, 0.3);
      transition: transform var(--transition);
    }
    label.toggle input[type=checkbox]:checked { background: var(--color-primary); border-color: var(--color-primary); }
    label.toggle input[type=checkbox]:checked::after { transform: translateX(18px); }
    label.toggle input[type=checkbox]:focus-visible {
      outline: none; box-shadow: 0 0 0 3px color-mix(in srgb, var(--color-ring) 35%, transparent);
    }

    /* ---------- Buttons ---------- */
    button {
      display: inline-flex; align-items: center; justify-content: center; gap: 8px;
      padding: 10px 18px;
      border-radius: var(--radius-sm);
      border: 1px solid transparent;
      background: var(--color-primary);
      color: var(--color-on-primary);
      font-weight: 600;
      font-size: 0.9375rem;
      cursor: pointer;
      transition: background var(--transition), box-shadow var(--transition), transform var(--transition), opacity var(--transition);
      min-height: 44px;
      font-family: inherit;
    }
    button .lucide { width: 17px; height: 17px; flex: none; }
    button:focus-visible { outline: none; box-shadow: 0 0 0 3px color-mix(in srgb, var(--color-ring) 40%, transparent); }
    button:hover:not(:disabled) {
      transform: translateY(-1px);
      box-shadow: 0 6px 16px rgba(37, 99, 235, 0.35);
    }
    button:active:not(:disabled) { transform: translateY(0) scale(0.98); box-shadow: none; }
    button:disabled { opacity: 0.5; cursor: not-allowed; }

    button.secondary {
      background: var(--color-muted); color: var(--color-foreground);
      border-color: var(--color-border);
    }
    button.secondary:hover:not(:disabled) { box-shadow: var(--shadow-sm); }

    .accent { background: var(--color-accent); color: var(--color-on-accent); }
    .accent:hover:not(:disabled) { box-shadow: 0 6px 16px rgba(234, 88, 12, 0.35); }

    .controls { display: flex; gap: var(--space-2); flex-wrap: wrap; }
    .controls button { flex: 1; }
    .row { display: flex; gap: var(--space-2); align-items: center; flex-wrap: wrap; }

    /* ---------- Platform chips ---------- */
    .platform-chips { display: flex; flex-wrap: wrap; gap: var(--space-2); }
    .platform-chip {
      display: inline-flex; align-items: center; gap: var(--space-2);
      padding: 2px 10px; background: var(--color-muted); color: var(--color-muted-foreground);
      border-radius: 999px; font-size: 0.75rem; font-weight: 600;
    }
    .platform-chip.youtube { background: #e6f0ff; color: #1a3a8c; }
    .platform-chip.x { background: #fff3e0; color: #8a4a00; }
    .platform-chip.facebook { background: #e8f0fe; color: #1a4a9c; }
    .platform-chip.instagram { background: #fde9e0; color: #8a3a00; }
    .platform-chip.reddit { background: #ffe9e9; color: #8a1a1a; }
    .platform-chip.tiktok { background: #f0e6ff; color: #4a1a8c; }
    .platform-chip.other { background: var(--color-muted); color: var(--color-muted-foreground); }
    [data-theme="dark"] .platform-chip { background: var(--color-muted); }
    [data-theme="dark"] .platform-chip.youtube { color: #93c5fd; }
    [data-theme="dark"] .platform-chip.x { color: #fdba74; }
    [data-theme="dark"] .platform-chip.facebook { color: #93c5fd; }
    [data-theme="dark"] .platform-chip.instagram { color: #fda4af; }
    [data-theme="dark"] .platform-chip.reddit { color: #fca5a5; }
    [data-theme="dark"] .platform-chip.tiktok { color: #c4b5fd; }

    /* ---------- Console drawer (shared live log) ---------- */
    .console-drawer {
      position: fixed; left: 0; right: 0; bottom: 0; z-index: 55;
      height: min(340px, 48vh);
      display: flex; flex-direction: column;
      background: var(--color-background);
      background: color-mix(in srgb, var(--color-card) 94%, transparent);
      -webkit-backdrop-filter: blur(14px); backdrop-filter: blur(14px);
      border-top: 1px solid var(--color-border);
      box-shadow: 0 -10px 30px rgba(2, 6, 23, 0.14);
      transform: translateY(calc(100% - 47px));
      transition: transform 240ms ease;
    }
    .console-drawer.open { transform: translateY(0); }
    .console-head {
      flex: none; height: 47px;
      display: flex; align-items: center; gap: var(--space-2);
      padding: 4px 12px;
    }
    #console-toggle {
      flex: 1; justify-content: flex-start;
      min-height: 40px; padding: 6px 10px;
      background: transparent; color: var(--color-foreground);
      font-size: 0.9rem;
    }
    #console-toggle:hover:not(:disabled) { transform: none; box-shadow: none; background: var(--color-muted); }
    .console-chevron { margin-left: auto; display: inline-flex; transition: transform var(--transition); }
    .console-drawer.open .console-chevron { transform: rotate(180deg); }
    .console-clear { min-height: 36px; padding: 4px 12px; font-size: 0.8125rem; }

    #log {
      flex: 1; min-height: 0;
      margin: 0 12px 12px;
      background: var(--color-muted);
      color: var(--color-card-foreground);
      overflow: auto;
      padding: var(--space-3);
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 0.8125rem;
      white-space: pre-wrap;
      border-radius: var(--radius-sm);
      border: 1px solid var(--color-border);
      scrollbar-width: thin;
    }

    /* ---------- Jobs ---------- */
    #active-jobs { display: flex; flex-direction: column; gap: var(--space-3); }
    .job-card {
      border: 1px solid var(--color-border);
      border-radius: var(--radius-md);
      padding: var(--space-3);
      background: var(--color-field);
      box-shadow: var(--shadow-sm);
      transition: transform var(--transition), box-shadow var(--transition);
    }
    .job-card:hover { transform: translateY(-2px); box-shadow: var(--shadow-md); }
    .job-card-header { display: flex; justify-content: space-between; align-items: start; gap: var(--space-2); margin-bottom: var(--space-2); }
    .job-id { font-family: ui-monospace, monospace; font-size: 0.75rem; color: var(--color-muted-foreground); }
    .job-urls { font-size: 0.8125rem; color: var(--color-card-foreground); word-break: break-all; margin-bottom: var(--space-2); }
    .job-progress { width: 100%; height: 6px; background: var(--color-muted); border-radius: 3px; overflow: hidden; margin-bottom: var(--space-2); }
    .job-progress-bar { height: 100%; background: var(--color-primary); width: 0%; transition: width 200ms ease; border-radius: 3px; }
    .job-status { display: inline-flex; align-items: center; gap: var(--space-1); padding: 2px 8px; border-radius: 999px; font-size: 0.75rem; font-weight: 600; white-space: nowrap; }
    .job-status.running { background: #e6f0ff; color: #1a3a8c; }
    .job-status.done { background: #e6f7ee; color: #1a5c3a; }
    .job-status.error { background: #fdeeee; color: #8a1a1a; }
    [data-theme="dark"] .job-status.running { background: #172554; color: #93c5fd; }
    [data-theme="dark"] .job-status.done { background: #052e16; color: #86efac; }
    [data-theme="dark"] .job-status.error { background: #450a0a; color: #fca5a5; }
    .job-actions { display: flex; gap: var(--space-2); margin-top: var(--space-2); flex-wrap: wrap; }
    .job-actions button { padding: 6px 12px; font-size: 0.75rem; min-height: 36px; }
    .job-saved { font-size: 0.8125rem; color: var(--color-accent); word-break: break-all; margin-top: var(--space-2); }
    .job-saved a { color: var(--color-accent); text-decoration: underline; cursor: pointer; }

    .empty-state {
      text-align: center; padding: var(--space-6) var(--space-4);
      color: var(--color-muted-foreground);
      border: 1px dashed var(--color-border);
      border-radius: var(--radius-md);
      background: color-mix(in srgb, var(--color-muted) 55%, transparent);
      font-size: 0.875rem;
    }
    .empty-state:only-child { margin: 0; }

    #jobs { display: flex; flex-direction: column; gap: var(--space-2); }
    .job-item {
      padding: var(--space-3); border: 1px solid var(--color-border);
      border-radius: var(--radius-md); background: var(--color-field);
      display: flex; justify-content: space-between; align-items: center; gap: var(--space-2);
    }
    .job-item-info { display: flex; flex-direction: column; gap: var(--space-1); min-width: 0; }
    .job-item strong { font-size: 0.875rem; }
    .job-item .small { font-size: 0.75rem; }
    .job-item button { padding: 6px 12px; font-size: 0.75rem; min-height: 36px; flex: none; }

    /* ---------- History ---------- */
    #history { display: flex; flex-direction: column; gap: var(--space-2); }
    .history-pagination {
      display: flex; align-items: center; justify-content: space-between;
      gap: var(--space-2); margin-top: var(--space-3);
    }
    .history-pagination button { padding: 6px 12px; font-size: 0.8125rem; min-height: 36px; flex-shrink: 0; }
    .history-entry {
      padding: var(--space-3); border: 1px solid var(--color-border);
      border-radius: var(--radius-md); background: var(--color-field);
    }
    .history-entry-header { display: flex; justify-content: space-between; align-items: start; gap: var(--space-2); margin-bottom: var(--space-2); }
    .history-entry strong { font-size: 0.875rem; word-break: break-all; }
    .history-entry .small { font-size: 0.75rem; }
    .history-results { margin-top: var(--space-2); font-size: 0.8125rem; }
    .history-warning { color: var(--color-destructive); margin-top: var(--space-2); font-size: 0.8125rem; }

    /* ---------- Responsive chrome ---------- */
    @media (max-width: 900px) {
      .brand h1 { font-size: 0.95rem; }
      .shared-bar-hint { display: none; }
    }
    @media (max-width: 767px) {
      .page { padding: var(--space-3) var(--space-3); }
      .navbar-inner { flex-wrap: wrap; padding: 10px 12px; }
      .brand { flex: 1; }
      .navbar-actions { order: 2; }
      .tabs { order: 3; flex-basis: 100%; justify-content: stretch; }
      .tabs-inner { display: flex; width: 100%; }
      button.tab { flex: 1; justify-content: center; }
      .shared-bar { flex-wrap: wrap; }
      .shared-bar label { flex-basis: 100%; }
      .controls { flex-direction: column; }
      .controls button { width: 100%; }
      .card { padding: var(--space-4); }
      textarea { height: 100px; }
    }
</style>
</head>
<body>
  <a class="skip-link" href="#view-download">Skip to download form</a>

  <header class="navbar">
    <div class="navbar-inner">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true"><i data-lucide="arrow-down-to-line"></i></span>
        <h1>Universal Web Video Downloader — C3</h1>
      </div>

      <nav class="tabs" aria-label="Features">
        <div class="tabs-inner" role="tablist">
          <button id="tab-download" class="tab" type="button" role="tab" aria-selected="true" aria-controls="view-download">
            <i data-lucide="download" aria-hidden="true"></i><span>Download</span>
          </button>
          <button id="tab-convert" class="tab" type="button" role="tab" aria-selected="false" aria-controls="view-convert" tabindex="-1">
            <i data-lucide="file-video" aria-hidden="true"></i><span>Convert to MP4</span>
          </button>
        </div>
      </nav>

      <div class="navbar-actions">
        <button id="theme-toggle" class="icon-btn" type="button" aria-label="Toggle dark mode" title="Toggle dark mode">
          <span id="theme-icon"><i data-lucide="moon" aria-hidden="true"></i></span>
        </button>
      </div>
    </div>
  </header>

  <div class="page">
    <section id="shared-bar" class="shared-bar" aria-label="Output folder">
      <span class="shared-bar-icon" aria-hidden="true"><i data-lucide="folder-open"></i></span>
      <label for="base_dir">Output folder</label>
      <input type="text" id="base_dir" placeholder="Output folder" value="{{ default_base }}">
      <span class="small shared-bar-hint">Downloads and conversions are saved here.</span>
    </section>

    <div class="wrap">
      <!-- Column 1: Download form -->
      <section id="view-download" class="card flexcol col-form" role="tabpanel" aria-labelledby="tab-download">
        <div>
          <h2>Download videos</h2>
          <div class="small">Paste URLs (one per line). Drag &amp; drop is supported. You can also paste from clipboard.</div>
        </div>

        <div class="dropzone" id="dropzone" role="button" aria-label="Drop URLs here" tabindex="0">
          <i data-lucide="link" aria-hidden="true"></i>
          <span>Drop URLs here or paste into the textarea below</span>
        </div>

        <textarea id="urls" placeholder="https://www.youtube.com/watch?v=...
https://x.com/...
https://www.facebook.com/...
https://www.instagram.com/...
https://www.reddit.com/...
https://www.tiktok.com/..." aria-label="Video URLs"></textarea>

        <div id="platform-chips" class="platform-chips" aria-label="Detected platforms"></div>

        <div id="url-validation" class="error-inline" role="alert">Please enter at least one URL.</div>

        <div class="options-grid">
          <label class="toggle"><input type="checkbox" id="best" checked><span>Auto best quality</span></label>
          <label class="toggle"><input type="checkbox" id="audio_only"><span>Audio (MP3)</span></label>
          <label class="toggle"><input type="checkbox" id="download_playlist"><span>Allow playlist</span></label>
          <label class="toggle"><input type="checkbox" id="convert_mp4"><span>Convert to MP4</span></label>
        </div>

        <div>
          <label class="field-label" for="format_code">Format code (optional)</label>
          <input type="text" id="format_code" placeholder="leave blank to auto-select best" style="width:100%">
          <p class="helper-text">e.g. <code>248+251</code> or <code>best</code>. Leave blank to auto-select best quality.</p>
        </div>

        <div class="row">
          <button id="choose_clipboard" type="button" class="secondary"><i data-lucide="clipboard-paste" aria-hidden="true"></i>Paste from clipboard</button>
          <button id="list_formats" type="button" class="secondary"><i data-lucide="list-video" aria-hidden="true"></i>List formats (first URL)</button>
        </div>

        <div class="controls">
          <button id="start" type="button"><i data-lucide="play" aria-hidden="true"></i>Start Download</button>
          <button id="batch" type="button" class="secondary"><i data-lucide="layers" aria-hidden="true"></i>Queue Job</button>
        </div>
      </section>

      <!-- Column 1 (alt): Convert an existing video to MP4 -->
      <section id="view-convert" class="card flexcol col-form" role="tabpanel" aria-labelledby="tab-convert" hidden>
        <div>
          <h2>Convert to MP4</h2>
          <div class="small">Already have a video (for example a <code>.webm</code> downloaded with another app)? Upload it here and it is converted to MP4 with ffmpeg. Results are saved to <code>&lt;output folder&gt;/Uploads</code>; your original file stays untouched.</div>
        </div>

        <div class="dropzone" id="upload-dropzone" role="button" tabindex="0" aria-label="Drop video files here or click to choose files">
          <i data-lucide="upload-cloud" aria-hidden="true"></i>
          <span>Drop video files here or click to choose files</span>
        </div>
        <input type="file" id="upload_files" multiple accept=".webm,.mkv,.mov,.avi,.m4v,.flv,.wmv,.mpg,.mpeg,.ts,.ogv,video/*" hidden>
        <div class="small" id="upload-selection">No files selected.</div>

        <div class="controls">
          <button id="convert_upload" class="accent" type="button"><i data-lucide="repeat" aria-hidden="true"></i>Convert Uploaded Files to MP4</button>
        </div>
      </section>

      <!-- Column 2: activity for the active feature -->
      <section id="activity-download" class="card flexcol col-activity" aria-label="Active download jobs">
        <h2>Active Jobs</h2>
        <div id="active-jobs">
          <div class="empty-state" id="active-jobs-empty">No active jobs.</div>
        </div>
      </section>

      <section id="activity-convert" class="card flexcol col-activity" aria-label="Conversion results" hidden>
        <h2>Conversion Results</h2>
        <div id="upload-results" class="flexcol">
          <div class="empty-state">No conversions yet. Converted files will appear here.</div>
        </div>
      </section>

      <!-- Column 3: queue + history (shared by both features) -->
      <aside id="side-panel" class="card flexcol col-side">
        <section>
          <h2>Pending Jobs</h2>
          <div id="jobs" class="jobs"></div>
        </section>

        <section class="side-section flexcol">
          <h2>Download history</h2>
          <div id="history" class="history"></div>
          <div id="history-pagination" class="history-pagination" hidden>
            <span id="history-count" class="small"></span>
            <button id="history_load_more" type="button" class="secondary">Load more</button>
          </div>
          <div class="row">
            <button id="refresh_history" type="button" class="secondary"><i data-lucide="refresh-cw" aria-hidden="true"></i>Refresh History</button>
            <button id="download_history" type="button" class="secondary"><i data-lucide="download" aria-hidden="true"></i>Export History</button>
          </div>
        </section>
      </aside>
    </div>
  </div>

  <!-- Shared live log: collapsible console drawer, reachable from both features -->
  <div id="console-drawer" class="console-drawer">
    <div class="console-head">
      <button id="console-toggle" type="button" aria-expanded="false" aria-controls="console-drawer">
        <i data-lucide="terminal" aria-hidden="true"></i><span>Live Log</span>
        <span class="console-chevron" aria-hidden="true"><i data-lucide="chevron-up"></i></span>
      </button>
      <button id="clearlogs" type="button" class="secondary console-clear"><i data-lucide="eraser" aria-hidden="true"></i><span>Clear</span></button>
    </div>
    <div id="log" aria-live="polite" aria-label="Live download log">No job started yet.</div>
  </div>

  <script src="https://unpkg.com/lucide@latest/dist/umd/lucide.min.js"></script>
<script>
  const logEl = document.getElementById("log");
  const jobsEl = document.getElementById("jobs");
  const historyEl = document.getElementById("history");
  const activeJobsEl = document.getElementById("active-jobs");
  const activeJobsEmptyEl = document.getElementById("active-jobs-empty");

  let sse = null;
  let currentJob = null;
  const jobCards = {};
  const jobState = {};   // job_id -> {error: bool, saved: bool}
  const HISTORY_PAGE_SIZE = 5;    // history entries rendered per page
  let historyOffset = 0;          // history entries currently on screen
  let historyTotal = 0;           // total history entries available

  function appendLog(text){
    logEl.textContent += text + "\n";
    logEl.scrollTop = logEl.scrollHeight;
  }
  function clearLog(){
    logEl.textContent = "";
  }

  function escapeHtml(s){
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  // Copy helper: prefers the async Clipboard API and falls back to the
  // legacy execCommand path, which still works when the permission prompt
  // is denied. Reports the result in the log instead of using alert(),
  // which would block the browser tab.
  function copyToClipboard(text){
    const fallback = ()=>{
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly","");
      ta.style.position = "fixed";
      ta.style.top = "-1000px";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      let ok = false;
      try { ok = document.execCommand("copy"); } catch(e){ ok = false; }
      document.body.removeChild(ta);
      return ok;
    };
    const done = (ok)=> appendLog(ok ? "Copied path to clipboard." : "Could not copy path to clipboard.");
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(text)
        .then(()=> done(true))
        .catch(()=> done(fallback()));
    } else {
      done(fallback());
    }
  }

  document.getElementById("theme-toggle").addEventListener("click", (e)=>{
    const html = document.documentElement;
    const isDark = html.getAttribute("data-theme") === "dark";
    if(isDark) html.removeAttribute("data-theme");
    else html.setAttribute("data-theme","dark");
    const themeIconEl = document.getElementById("theme-icon");
    themeIconEl.innerHTML = '<i data-lucide="' + (isDark ? "moon" : "sun") + '" aria-hidden="true"></i>';
    refreshIcons();
  });

  // Drag & drop
  const drop = document.getElementById("dropzone");
  drop.addEventListener("dragover", (ev)=>{ ev.preventDefault(); drop.classList.add("drag-over"); });
  drop.addEventListener("dragleave", (ev)=>{ ev.preventDefault(); drop.classList.remove("drag-over"); });
  drop.addEventListener("drop", (ev)=>{
    ev.preventDefault();
    drop.classList.remove("drag-over");
    const items = ev.dataTransfer.items;
    for(let i=0;i<ev.dataTransfer.items.length;i++){
      const it = ev.dataTransfer.items[i];
      if(it.kind === 'string'){
        it.getAsString(s => {
          document.getElementById("urls").value += s + "\n";
          updatePlatformChips();
        });
      }
    }
  });
  drop.addEventListener("keydown", (e)=>{ if(e.key==="Enter"||e.key===" "){ e.preventDefault(); drop.click(); } });

  // Real-time platform detection
  function detectPlatform(url){
    try { var host = (new URL(url)).hostname.toLowerCase(); } catch(e){ return "Other"; }
    const platforms = {
      "YouTube": ["youtube.com","youtu.be"],
      "X": ["x.com","twitter.com","t.co"],
      "Facebook": ["facebook.com","fb.watch","m.facebook.com"],
      "Instagram": ["instagram.com","www.instagram.com","instagr.am"],
      "Reddit": ["reddit.com","v.redd.it"],
      "TikTok": ["tiktok.com","www.tiktok.com"]
    };
    for(const [platform, domains] of Object.entries(platforms)){
      for(const d of domains){ if(host.includes(d)) return platform; }
    }
    return "Other";
  }

  function updatePlatformChips(){
    const container = document.getElementById("platform-chips");
    const urls = document.getElementById("urls").value.split("\n").map(s=>s.trim()).filter(Boolean);
    const seen = new Set();
    container.innerHTML = "";
    urls.forEach(u=>{
      const p = detectPlatform(u);
      if(seen.has(p)) return;
      seen.add(p);
      const chip = document.createElement("span");
      chip.className = "platform-chip " + p.toLowerCase();
      chip.textContent = p;
      container.appendChild(chip);
    });
  }

  document.getElementById("urls").addEventListener("input", ()=>{
    updatePlatformChips();
    const valErr = document.getElementById("url-validation");
    valErr.style.display = "none";
  });

  // clipboard paste
  document.getElementById("choose_clipboard").addEventListener("click", async ()=>{
    try {
      const txt = await navigator.clipboard.readText();
      document.getElementById("urls").value += txt + "\n";
      updatePlatformChips();
    } catch (e) {
      alert("Failed to read clipboard. Paste manually.");
    }
  });

  // List formats for first URL
  document.getElementById("list_formats").addEventListener("click", async ()=>{
    const urls = document.getElementById("urls").value.split("\n").map(s=>s.trim()).filter(Boolean);
    if(!urls.length){ alert("Paste at least one URL"); return; }
    const first = urls[0];
    appendLog("Fetching formats for: " + first);
    try {
      const resp = await fetch("/list_formats", {
        method:"POST", headers: {'Content-Type':'application/json'}, body: JSON.stringify({url:first})
      });
      const data = await resp.json();
      if(data.ok){
        let out = "Formats (format_id - ext - note - size)\n\n";
        data.formats.forEach(f=>{
          out += `${f.format_id} — ${f.ext} — ${f.format_note || ''} ${f.height||''} ${f.filesize ? '('+f.filesize+' bytes)':''}\n`;
        });
        alert(out);
      } else {
        alert("Failed: "+(data.error||"unknown"));
      }
    } catch (e) {
      alert("Error listing formats: "+e);
    }
  });

  function createJobCard(job_id, urls){
    if(jobCards[job_id]) return jobCards[job_id];
    const card = document.createElement("div");
    card.className = "job-card";
    card.id = "job-card-" + job_id;
    const shortId = job_id.length > 8 ? job_id.slice(0,8) : job_id;
    const urlList = urls.map(u=>`<div>${u}</div>`).join("");
    card.innerHTML = `
      <div class="job-card-header">
        <div>
          <div class="job-id">Job ${shortId}</div>
          <div class="job-urls">${urlList}</div>
        </div>
        <div class="job-status running" id="job-status-${job_id}">● Running</div>
      </div>
      <div class="job-progress"><div class="job-progress-bar" id="job-progress-${job_id}"></div></div>
      <div class="job-actions">
        <button type="button" onclick="startStream('${job_id}')" aria-label="View live log for job ${shortId}">View log</button>
      </div>
      <div class="job-saved" id="job-saved-${job_id}"></div>
    `;
    activeJobsEl.insertBefore(card, activeJobsEmptyEl);
    activeJobsEmptyEl.style.display = "none";
    jobCards[job_id] = card;
    jobState[job_id] = {error: false, saved: false};
    return card;
  }

  function updateJobCard(job_id, msg){
    const card = jobCards[job_id];
    if(!card) return;
    const statusEl = document.getElementById("job-status-" + job_id);
    const progressBar = document.getElementById("job-progress-" + job_id);
    const savedEl = document.getElementById("job-saved-" + job_id);

    const lower = msg.toLowerCase();
    if(lower.includes("downloading:") && lower.includes("%")){
      const m = msg.match(/([0-9.]+)%/);
      if(m && progressBar){ progressBar.style.width = m[1] + "%"; }
      if(statusEl){ statusEl.className = "job-status running"; statusEl.textContent = "● Downloading"; }
    } else if(lower.includes("✅ saved:") || lower.includes("saved:")){
      if(jobState[job_id]) jobState[job_id].saved = true;
      if(statusEl){ statusEl.className = "job-status done"; statusEl.textContent = "● Completed"; }
      if(progressBar){ progressBar.style.width = "100%"; progressBar.style.background = "var(--color-accent)"; }
      const path = msg.replace(/.*✅[ ]*Saved:[ ]*/i, "").replace(/.*Saved:[ ]*/i, "").trim();
      if(savedEl && path){
        savedEl.innerHTML = "💾 Saved: <a href='#' class='copy-path' data-path='" + escapeHtml(path) + "'>" + escapeHtml(path) + "</a>";
        const link = savedEl.querySelector(".copy-path");
        if(link){
          link.addEventListener("click", (ev)=>{
            ev.preventDefault();
            copyToClipboard(link.getAttribute("data-path"));
          });
        }
      }
    } else if(lower.includes("❌ error") || lower.includes("error:")){
      if(jobState[job_id]) jobState[job_id].error = true;
      if(statusEl){ statusEl.className = "job-status error"; statusEl.textContent = "● Error"; }
      if(progressBar){ progressBar.style.background = "var(--color-destructive)"; }
    } else if(msg === "=== JOB COMPLETE ==="){
      // The completion message must not overwrite a real failure.
      const st = jobState[job_id] || {error: false, saved: false};
      if(statusEl){
        if(st.error && !st.saved){
          statusEl.className = "job-status error";
          statusEl.textContent = "● Failed";
        } else if(st.error && st.saved){
          statusEl.className = "job-status done";
          statusEl.textContent = "● Completed (some failed)";
        } else {
          statusEl.className = "job-status done";
          statusEl.textContent = "● Completed";
        }
      }
      if(progressBar){ progressBar.style.width = "100%"; }
    }
  }

  // Start immediate download (spawn job and open SSE)
  document.getElementById("start").addEventListener("click", async ()=>{
    const valErr = document.getElementById("url-validation");
    const payload = collectForm();
    if(!payload.urls.length){
      valErr.style.display = "block";
      return;
    }
    valErr.style.display = "none";
    const resp = await fetch("/start_job", { method:"POST", body: JSON.stringify(payload), headers:{'Content-Type':'application/json'} });
    const data = await resp.json();
    if(data.job_id){
      appendLog("Started job: "+data.job_id);
      createJobCard(data.job_id, payload.urls);
      setConsole(true);
      openSSE(data.job_id);
      refreshJobs();
    } else {
      alert("Failed to start job");
    }
  });

  // Queue job (adds to pending jobs list but doesn't start SSE)
  document.getElementById("batch").addEventListener("click", async ()=>{
    const valErr = document.getElementById("url-validation");
    const payload = collectForm();
    if(!payload.urls.length){
      valErr.style.display = "block";
      return;
    }
    valErr.style.display = "none";
    const resp = await fetch("/queue_job", { method:"POST", body: JSON.stringify(payload), headers:{'Content-Type':'application/json'} });
    const data = await resp.json();
    if(data.job_id){
      appendLog("Queued job: "+data.job_id);
      createJobCard(data.job_id, payload.urls);
      refreshJobs();
    } else alert("Failed to queue job");
  });

  document.getElementById("clearlogs").addEventListener("click", ()=> clearLog());

  // ---- Upload an existing video and convert it to MP4 ----
  const uploadInput = document.getElementById("upload_files");
  const uploadDrop = document.getElementById("upload-dropzone");
  const uploadSelection = document.getElementById("upload-selection");
  const uploadResults = document.getElementById("upload-results");

  function describeUploads(){
    const files = Array.from(uploadInput.files || []);
    uploadSelection.textContent = files.length
      ? files.map(f => `${f.name} (${(f.size / 1048576).toFixed(1)} MB)`).join(", ")
      : "No files selected.";
  }

  uploadDrop.addEventListener("click", ()=> uploadInput.click());
  uploadDrop.addEventListener("keydown", (ev)=>{
    if(ev.key === "Enter" || ev.key === " "){ ev.preventDefault(); uploadInput.click(); }
  });
  uploadInput.addEventListener("change", describeUploads);
  uploadDrop.addEventListener("dragover", (ev)=>{ ev.preventDefault(); uploadDrop.classList.add("drag-over"); });
  uploadDrop.addEventListener("dragleave", (ev)=>{ ev.preventDefault(); uploadDrop.classList.remove("drag-over"); });
  uploadDrop.addEventListener("drop", (ev)=>{
    ev.preventDefault();
    uploadDrop.classList.remove("drag-over");
    if(ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files.length){
      uploadInput.files = ev.dataTransfer.files;
      describeUploads();
    }
  });

  // Rendered once a conversion job finishes; silently does nothing for
  // download jobs, which have no converted files.
  async function renderUploadResults(jobId){
    try {
      const resp = await fetch("/convert_result/" + encodeURIComponent(jobId));
      if(!resp.ok) return;
      const data = await resp.json();
      const converted = data.converted || [];
      const failed = data.failed || [];
      if(!converted.length && !failed.length) return;
      let html = "";
      if(converted.length){
        html += "<div><strong>Converted files</strong></div>";
        converted.forEach(item=>{
          html += `<div class="job-item"><div class="job-item-info"><div><a href="/converted_file/${encodeURIComponent(jobId)}/${item.index}">${escapeHtml(item.name)}</a></div><div class="small">${escapeHtml(item.path)}</div></div></div>`;
        });
      }
      if(failed.length){
        html += "<div><strong>Failed</strong></div>";
        failed.forEach(item=>{
          html += `<div class="error-inline" style="display:block">${escapeHtml(item.name)} — ${escapeHtml(item.error)}</div>`;
        });
      }
      uploadResults.innerHTML = html;
    } catch(e){ /* results are optional; the log already has the details */ }
  }

  document.getElementById("convert_upload").addEventListener("click", async ()=>{
    const files = Array.from(uploadInput.files || []);
    if(!files.length){
      appendLog("Choose at least one video file to convert.");
      return;
    }
    const fd = new FormData();
    files.forEach(f => fd.append("video", f, f.name));
    fd.append("base_dir", (document.getElementById("base_dir").value || "").trim() || {{ default_base | tojson }});
    uploadResults.innerHTML = "";
    appendLog(`Uploading ${files.length} file(s) for MP4 conversion...`);
    try {
      const resp = await fetch("/convert_upload", { method:"POST", body: fd });
      const data = await resp.json().catch(()=>({}));
      if(!resp.ok || !data.ok){
        const message = data.error || "Upload failed";
        appendLog("❌ " + message);
        alert(message);
        return;
      }
      appendLog(`Conversion job ${data.job_id} started. Output folder: ${data.output_folder}`);
      setConsole(true);
      openSSE(data.job_id);
    } catch(e){
      appendLog("❌ Upload error: " + e);
    }
  });

  // Export history
  document.getElementById("download_history").addEventListener("click", ()=> {
    window.location = "/export_history";
  });
  document.getElementById("refresh_history").addEventListener("click", refreshHistory);
  document.getElementById("history_load_more").addEventListener("click", ()=> loadHistoryPage(false));

  function collectForm(){
    return {
      urls: document.getElementById("urls").value.split("\n").map(s=>s.trim()).filter(Boolean),
      best: document.getElementById("best").checked,
      audio_only: document.getElementById("audio_only").checked,
      download_playlist: document.getElementById("download_playlist").checked,
      convert_mp4: document.getElementById("convert_mp4").checked,
      format_code: (document.getElementById("format_code").value || "").trim(),
      base_dir: (document.getElementById("base_dir").value || "").trim() || {{ default_base | tojson }}
    };
  }

  // SSE stream
  function openSSE(job_id){
    if(sse) sse.close();
    sse = new EventSource("/stream/" + job_id);
    currentJob = job_id;
    sse.onmessage = function(e){
      try {
        const data = JSON.parse(e.data);
        if(data.msg === null){
          appendLog("=== JOB FINISHED ===");
          sse.close();
          refreshJobs();
          refreshHistory();
          renderUploadResults(job_id);
        } else {
          appendLog(data.msg);
          updateJobCard(currentJob, data.msg);
        }
      } catch (err){
        appendLog(e.data);
      }
    };
    sse.onerror = function(e){
      appendLog("[Connection error - SSE probably closed]");
      // do not auto-reconnect here; user can start another job
    };
  }

  // refresh pending jobs
  async function refreshJobs(){
    const resp = await fetch("/pending_jobs");
    const data = await resp.json();
    jobsEl.innerHTML = "";
    if(data.jobs && data.jobs.length){
      data.jobs.forEach(j=>{
        const div = document.createElement("div");
        div.className = "job-item";
        const detail = j.kind === "upload_conversion" ? "upload → MP4" : `${j.urls.length} urls`;
        div.innerHTML = `<div class="job-item-info"><div><strong>${j.id}</strong></div><div class="small">${j.status} • ${detail}</div></div>
                         <div><button type="button" onclick="startStream('${j.id}')" aria-label="View live log for job ${j.id}">View</button></div>`;
        jobsEl.appendChild(div);
      });
    } else {
      jobsEl.innerHTML = "<div class='empty-state' style='padding:var(--space-2); text-align:center;'>No pending jobs</div>";
    }
  }
  window.startStream = function(job_id){
    openSSE(job_id);
  }

  function buildHistoryEntry(h){
    const results = h.results || [];
    const d = new Date(h.timestamp*1000);
    const entry = document.createElement("div");
    entry.className = "history-entry";
    const platforms = new Set();
    results.forEach(r=>{
      if(r.url) platforms.add(detectPlatform(r.url));
    });
    const platformBadges = Array.from(platforms).map(p=>`<span class="platform-chip ${p.toLowerCase()}">${p}</span>`).join("");
    const warnings = results.filter(r=>r.conversion_warning).map(r=>
      `<div class="history-warning">⚠️ ${escapeHtml(r.conversion_warning)}</div>`
    ).join("");
    entry.innerHTML = `<div class="history-entry-header">
      <div><strong>${h.id}</strong></div><div class="small">${d.toLocaleString()}</div>
    </div>
    <div style="margin-bottom:var(--space-2);">${platformBadges}</div>
    <div class="history-results">Results: ${results.length} ${results.some(r=>r.error) ? "• Some failed" : ""}</div>${warnings}`;
    return entry;
  }

  function updateHistoryPagination(){
    const wrap = document.getElementById("history-pagination");
    const countEl = document.getElementById("history-count");
    const btn = document.getElementById("history_load_more");
    if(historyTotal === 0){
      wrap.hidden = true;
      return;
    }
    wrap.hidden = false;
    countEl.textContent = "Showing " + historyOffset + " of " + historyTotal;
    btn.hidden = historyOffset >= historyTotal;
  }

  // Loads one page of history. reset=true starts over from the newest entry,
  // otherwise the next page is appended to what is already on screen.
  async function loadHistoryPage(reset){
    const btn = document.getElementById("history_load_more");
    const offset = reset ? 0 : historyOffset;
    btn.disabled = true;
    try {
      const resp = await fetch("/history?offset=" + offset + "&limit=" + HISTORY_PAGE_SIZE);
      const data = await resp.json();
      const list = data.history || [];
      historyTotal = data.total || 0;
      if(reset){
        historyEl.innerHTML = "";
        historyOffset = 0;
      }
      if(historyOffset === 0 && list.length === 0){
        historyEl.innerHTML = "<div class='empty-state'>No download history yet.</div>";
      } else {
        list.forEach(h => historyEl.appendChild(buildHistoryEntry(h)));
        historyOffset += list.length;
      }
    } finally {
      btn.disabled = false;
      updateHistoryPagination();
    }
  }

  async function refreshHistory(){
    await loadHistoryPage(true);
  }


  // ---- Navbar feature tabs (Download / Convert to MP4) ----
  const tabDownloadEl = document.getElementById("tab-download");
  const tabConvertEl = document.getElementById("tab-convert");
  const viewDownloadEl = document.getElementById("view-download");
  const viewConvertEl = document.getElementById("view-convert");
  const activityDownloadEl = document.getElementById("activity-download");
  const activityConvertEl = document.getElementById("activity-convert");

  function refreshIcons(){
    if(window.lucide) lucide.createIcons();
  }

  function switchView(name){
    const isDownload = name === "download";
    viewDownloadEl.hidden = !isDownload;
    viewConvertEl.hidden = isDownload;
    activityDownloadEl.hidden = !isDownload;
    activityConvertEl.hidden = isDownload;
    tabDownloadEl.setAttribute("aria-selected", String(isDownload));
    tabConvertEl.setAttribute("aria-selected", String(!isDownload));
    tabDownloadEl.tabIndex = isDownload ? 0 : -1;
    tabConvertEl.tabIndex = isDownload ? -1 : 0;
    [isDownload ? viewDownloadEl : viewConvertEl,
     isDownload ? activityDownloadEl : activityConvertEl].forEach((panel)=>{
      panel.classList.remove("panel-in");
      void panel.offsetWidth;  // restart the entrance animation
      panel.classList.add("panel-in");
    });
  }

  tabDownloadEl.addEventListener("click", ()=> switchView("download"));
  tabConvertEl.addEventListener("click", ()=> switchView("convert"));
  document.querySelector('[role="tablist"]').addEventListener("keydown", (e)=>{
    if(e.key !== "ArrowRight" && e.key !== "ArrowLeft" && e.key !== "Home" && e.key !== "End") return;
    e.preventDefault();
    const downloadSelected = tabDownloadEl.getAttribute("aria-selected") === "true";
    const toDownload = e.key === "Home" ? true
      : e.key === "End" ? false
      : !downloadSelected;
    switchView(toDownload ? "download" : "convert");
    (toDownload ? tabDownloadEl : tabConvertEl).focus();
  });

  // ---- Live Log console drawer (shared by both features) ----
  const consoleDrawerEl = document.getElementById("console-drawer");
  const consoleToggleEl = document.getElementById("console-toggle");
  function setConsole(open){
    consoleDrawerEl.classList.toggle("open", open);
    consoleToggleEl.setAttribute("aria-expanded", String(open));
  }
  consoleToggleEl.addEventListener("click", ()=>{
    setConsole(!consoleDrawerEl.classList.contains("open"));
  });

  refreshIcons();

  async function boot(){
    refreshJobs();
    refreshHistory();
  }
  boot();
</script>
</body>
</html>
"""

@app.route("/")
def index():
    return render_template_string(INDEX_HTML, default_base=DEFAULT_BASE_SAVE)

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
    job_status[job_id] = {"status":"queued", "urls": urls, "options": options, "retries_left": DEFAULT_RETRIES}
    # immediately enqueue to pending manager
    pending_queue.put(job_id)
    return {"job_id": job_id}

@app.route("/queue_job", methods=["POST"])
def queue_job():
    # like start_job but don't open SSE immediately; same as start_job on server
    return start_job()

@app.route("/pending_jobs")
def pending_jobs():
    # Only unfinished jobs belong in the "Pending Jobs" panel.
    arr = []
    for jid, meta in job_status.items():
        if meta.get("status") == "done":
            continue
        arr.append({"id": jid, "status": meta.get("status","queued"), "urls": meta.get("urls",[]), "kind": meta.get("kind","download")})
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
    for root, dirs, files in os.walk(base_dir):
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
    print(f"Starting Web Downloader C3. Default save folder: {DEFAULT_BASE_SAVE}")
    print(f"yt-dlp {yt_dlp.version.__version__}  |  JS runtime: {', '.join(JS_RUNTIMES) or 'NONE (YouTube downloads may fail with HTTP 403)'}")
    # Warn about an outdated yt-dlp without blocking startup.
    threading.Thread(target=check_ytdlp_version, daemon=True).start()
    # start manager already launched above
    app.run(debug=False, threaded=True)
