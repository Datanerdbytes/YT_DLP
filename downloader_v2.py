import yt_dlp
import os
import re
import unicodedata
import shutil

# =============================
#  SAFE FILENAME SANITIZER
# =============================
def sanitize_filename(title, ext, save_path, max_filename_total=255, reserved=10):
    """
    Sanitize and shorten filename to fit filesystem limits.
    Prevents 'File name too long' errors on macOS.
    """

    # Normalize unicode
    title = unicodedata.normalize("NFKD", title)

    # Remove illegal characters (Windows/macOS/Linux safe)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)

    # Replace weird unicode punctuation
    title = title.replace("·", "-").replace("｜", "-").replace("＂", '"')

    # Condense whitespace
    title = re.sub(r'\s+', " ", title).strip()

    # Collapse spaces/underscores
    title = re.sub(r'[_\s]+', "_", title)

    # Remove trailing periods or underscores
    title = title.rstrip("._ ")

    # Calculate max title length based on path & extension
    abs_path = os.path.abspath(save_path)
    ext_dot = "." + ext.lstrip(".")
    max_len = max_filename_total - len(abs_path) - len(ext_dot) - 1
    if max_len < 20:
        max_len = 20  # minimum length safety

    # Trim title if necessary
    if len(title) > (max_len - reserved):
        title = title[: (max_len - reserved - 3)].rstrip("_") + "..."

    safe = f"{title}{ext_dot}"
    return safe


# =============================
#  DOWNLOAD FUNCTION
# =============================
def download_video(url, save_path=".", format_code=None, audio_only=False, best=False):
    os.makedirs(save_path, exist_ok=True)

    if best:
        fmt = "bestvideo+bestaudio/best"
    elif audio_only:
        fmt = "bestaudio/best"
    elif format_code:
        fmt = format_code
    else:
        fmt = "best"

    # TEMPORARY SHORT FILENAME (prevents long-title error)
    tmp_outtmpl = os.path.join(save_path, "%(id)s.%(ext)s")

    ydl_opts = {
        "format": fmt,
        "outtmpl": tmp_outtmpl,
        "noplaylist": True,
        "merge_output_format": "mp4",
    }

    if audio_only:
        ydl_opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            # Fetch metadata
            info = ydl.extract_info(url, download=False)

            # Prepare filename for temporary download
            tmp_filename = ydl.prepare_filename(info)

            print(f"\n📥 Downloading (temporary filename): {os.path.basename(tmp_filename)}\n")
            ydl.download([url])

        # Detect downloaded file
        downloaded_files = [
            os.path.join(save_path, f)
            for f in os.listdir(save_path)
            if f.startswith(info.get("id", ""))
        ]

        if not downloaded_files:
            print("⚠️ Download failed or temp file not found.")
            return

        # Pick actual final file
        downloaded_files.sort(key=lambda p: (not p.endswith(".part"), len(p)), reverse=True)
        actual_path = downloaded_files[0]

        # Determine final extension
        _, ext = os.path.splitext(actual_path)
        ext = ext.lstrip(".") or info.get("ext", "mp4")

        # Build safe final name
        title = info.get("title", info.get("id"))
        safe_filename = sanitize_filename(title, ext, save_path)
        final_path = os.path.join(save_path, safe_filename)

        # Avoid overwriting
        if os.path.exists(final_path):
            final_path = os.path.join(
                save_path,
                f"{sanitize_filename(title, ext, save_path).rsplit('.',1)[0]}_{info.get('id')}.{ext}"
            )

        # Rename file
        shutil.move(actual_path, final_path)
        print(f"\n✅ Saved as: {final_path}\n")

    except Exception as e:
        print(f"\n❌ ERROR: {e}\n")


# =============================
#  LIST FORMATS
# =============================
def list_formats(url):
    print("\n🔍 Fetching available formats...\n")
    try:
        with yt_dlp.YoutubeDL({"listformats": True}) as ydl:
            ydl.extract_info(url, download=False)
        return True
    except Exception as e:
        print(f"\n❌ Error fetching formats: {e}")
        return False


# =============================
#  BATCH DOWNLOAD
# =============================
def batch_download():
    print("\n📦 Paste multiple URLs (one per line). Type 'done' to finish:\n")

    urls = []
    while True:
        u = input("URL: ").strip()
        if u.lower() == "done":
            break
        if u:
            urls.append(u)

    print(f"\n🚀 Downloading {len(urls)} videos...\n")

    for u in urls:
        print(f"\n--------------------------------------")
        print(f"⬇️  Downloading: {u}")
        print(f"--------------------------------------")
        download_video(u, best=True)


# =============================
#  MENU
# =============================
def menu():
    print("""
=========================================
   🎬 ULTIMATE VIDEO DOWNLOADER (yt-dlp)
=========================================

1. Download BEST quality
2. Download — SELECT FORMAT
3. Download AUDIO ONLY (MP3)
4. Batch download (multiple URLs)
5. Exit

=========================================
""")


# =============================
#  MAIN LOOP
# =============================
def main():
    while True:
        menu()
        choice = input("Enter choice (1–5): ").strip()

        if choice == "1":
            url = input("\nPaste video URL: ").strip()
            download_video(url, best=True)

        elif choice == "2":
            url = input("\nPaste video URL: ").strip()
            if list_formats(url):
                fmt = input("\nEnter format code to download: ").strip()
                download_video(url, format_code=fmt)

        elif choice == "3":
            url = input("\nPaste video URL: ").strip()
            download_video(url, audio_only=True)

        elif choice == "4":
            batch_download()

        elif choice == "5":
            print("\n👋 Exiting. Enjoy your videos!\n")
            break

        else:
            print("\n❌ Invalid choice — try again.\n")


if __name__ == "__main__":
    main()
