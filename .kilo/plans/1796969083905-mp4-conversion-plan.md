# Plan: Add post-download format conversion to MP4

## Goal
After a download completes, optionally convert the resulting file to MP4 using ffmpeg, replacing the original.

## Context
- `web_downloader.py` Flask app; downloads via yt-dlp into `save_folder`.
- ffmpeg available at `/opt/homebrew/bin/ffmpeg`.
- yt-dlp already merges to mp4 via `merge_output_format`, but source container may differ (webm/mkv).

## Decisions
- Conversion runs after download (not during).
- Target format: MP4 only.
- Original file replaced on success.
- Audio-only jobs skip conversion.
- Conversion triggered by a per-job checkbox "Convert to MP4" (default off).

## Changes

### Backend
- Add `FFMPEG_PATH = shutil.which("ffmpeg")`.
- Add `convert_to_mp4(input_path, output_path)` helper using subprocess with `-c:v libx264 -c:a aac -movflags +faststart`, overwriting output.
- Add `convert_mp4` boolean to job options and form payload (`/start_job`).
- In `download_task`: after `shutil.move(actual, final_path)`, if `options.get("convert_mp4")` and not audio_only and ext != "mp4" and ffmpeg available:
  - compute `mp4_path = final_path with .mp4 extension`
  - run conversion; on success remove original, rename mp4 to final_path's stem + .mp4; update `final_path`/results saved path.
  - on failure, log and keep original.
- Log conversion progress to job queue.

### Frontend
- Add checkbox `<input type="checkbox" id="convert_mp4"> Convert to MP4` in options row.
- Include `convert_mp4` in `collectForm()`.

### Edge cases
- ffmpeg missing: log warning, skip conversion, keep original.
- Already mp4: skip.
- Audio-only: skip.
- Conversion failure: keep original file, record error in results.

## Validation
- Run app, download a webm video with checkbox on, verify MP4 output and original removed.
- Typecheck not applicable (Python); run `python -m py_compile web_downloader.py`.