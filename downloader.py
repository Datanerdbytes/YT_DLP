import yt_dlp

def download_from_x(url, save_path="."):
    ydl_opts = {
         "format": "bv*+ba/b",
         "outtmpl": f"{save_path}/%(title)s.%(ext)s"
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])
        print("✅ Download complete!")
    except Exception as e:
        print(f"❌ Error: {e}")

if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python x_video_downloader.py <X_URL> [save_path]")
        sys.exit(1)

    url = sys.argv[1]
    save_path = sys.argv[2] if len(sys.argv) > 2 else "."
    download_from_x(url, save_path)
