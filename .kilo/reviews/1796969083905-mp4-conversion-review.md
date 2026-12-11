# Review: post-download MP4 conversion

**Commit reviewed:** `b4a1af2` — "feat: add post-download MP4 conversion with ffmpeg"
**Parent:** `8f194a3` ("Fix web UI download flow, YouTube 403s, and paginate download history")
**Diff:** `git diff b4a1af2^...b4a1af2` — `web_downloader.py` only (+110 / −2)
**Plan under review:** `.kilo/plans/1796969083905-mp4-conversion-plan.md`
**Reviewed:** 2026-12-11
**Review type:** two-axis (Standards / Spec), run as independent sub-agents and aggregated without merging or re-ranking.

---

## Context

The commit adds an optional post-download conversion of the downloaded file to MP4 via ffmpeg, triggered by a new per-job "Convert to MP4" checkbox.

**Documented standards sources: none.** The repository tracks only `.gitignore`, `downloader.py`, `downloader_v2.py`, `web_downloader.py`. There is no `CODING_STANDARDS.md`, `CONTRIBUTING.md`, `AGENTS.md`, `README`, `STYLE_GUIDE`, `pyproject.toml`, `setup.cfg`, `.flake8`, `ruff.toml`, `mypy.ini`, `pytest.ini`, or `requirements.txt`, and no linter/formatter configuration. The Standards axis therefore assessed internal consistency with the surrounding code in `web_downloader.py` plus a fixed Fowler smell baseline.

**Spec source:** the plan file above. There is no external issue tracker — the repository has no git remote — and the commit message contains no issue reference.

### Checks run during this review

| Check | Result |
| --- | --- |
| `python3 -m py_compile web_downloader.py` | PASS |
| `shutil.which("ffmpeg")` | `/opt/homebrew/bin/ffmpeg` (matches the plan's Context section) |
| `git status` after review | clean apart from untracked `.kilo/`; no project files modified by this review |

---

## Standards

No documented standard can be breached, because none exists. Findings below are internal-consistency and correctness defects, plus judgement-call smells.

### Confirmed defects (HARD)

**S1. Existing MP4 silently overwritten — data loss.**
`web_downloader.py:390` builds `mp4_path` with no existence check, unlike `final_path`, which is de-duplicated at `:373-374`. `os.replace(tmp_output_path, output_path)` (`:195`) has POSIX rename semantics and clobbers any existing file. Trigger: the same title/video already converted in that platform folder (a re-run of the same job, or two same-titled videos) → the earlier `.mp4` is destroyed.

**S2. UI surfaces a path the code then deletes.**
`:377` emits `✅ Saved: {original}` *before* conversion, and `:395` deletes that original. The JS parser only recognises messages containing `"saved:"` (`:1029`), so the new `✅ Converted to MP4:` (`:400`) never refreshes the link. The user's copy-path link points to a deleted file, and the real `.mp4` path is never shown. The history UI renders no paths (`:1189`), so there is no fallback.

**S3. Unhandled decode exception → whole video re-downloaded + temp leak.**
`:191` uses `text=True`; non-UTF-8 bytes in ffmpeg stderr raise `UnicodeDecodeError`, a `ValueError` — not matched by `except (subprocess.SubprocessError, OSError)` (`:222`). It escapes to `:412`, which marks the URL failed and re-downloads the entire video, leaving the tmp `.mp4` orphaned in `save_folder`.

### Judgement calls

- **Duplicated Code** — identical temp-cleanup block repeated 4×: `:198-201`, `:209-212`, `:217-220`, `:225-228`.
- **Speculative Generality** — `job_queue=None` with a `print` fallback (`:183-187`); the sole call site (`:391`) always passes a queue, so that branch is dead.
- **Primitive Obsession / magic number** — `timeout=3600` (`:191`) and the hard-coded `(1 hour)` (`:215), while the file keeps tunables in the CONFIG block (`:20-38`).
- **Divergent Change** — `download_task` now also owns conversion and result assembly (`:379-409`).
- **Internal inconsistency** — `import tempfile` inside the function (`:168`) vs top-level stdlib imports (`:2-18`); partial precedent at `:120-121`.
- **Duplicate reporting** — `:203`/`:400` and `:207`/`:402` each announce the same event twice.

**Consistent with local convention:** module-level `FFMPEG_PATH` (`:41`) mirrors `JS_RUNTIMES` (`:109`); the ✅/❌/⚠️ message style matches the file.

**Verdict: FAIL** — no documented-standard breaches (none exist), but three confirmed correctness defects.

---

## Spec

**Spec-compliant:** conversion runs after `shutil.move` (376→379); `mp4_path` (390) equals *"final_path with .mp4 extension"* because `final_path` is always built inside `save_folder` (371/374); the skip branches audio-only / already-mp4 / ffmpeg-missing (382-388) all keep the original; *"Conversion failure: keep original file, record error in results"* holds (401-408); `results["saved"]` is correct on every path (406); the checkbox defaults off (777), `collectForm` carries it (1121), and `/start_job` reads it (1263).

### (c) Implemented but wrong

**P1. Medium — UI saved path dangles at a deleted file.**
Spec: *"on success remove original… update `final_path`/results saved path."* The queue emits `✅ Saved: {final_path}` **before** conversion (`web_downloader.py:377`), and the JS branch at `web_downloader.py:1029` matches only `"saved:"`; the later `✅ Converted to MP4:` (400) matches no branch. So the card keeps showing and offering to copy the `.webm` path that `:395` deleted. `results["saved"]` (406) is right; the on-screen path is not.

**P2. Medium — MP4 target bypasses collision avoidance.**
The app guards clobbering with a `_vid_id` suffix (373-374), but `mp4_path` (390) has no such guard and `os.replace` (195) overwrites silently — an existing `Title.mp4` belonging to a different video is destroyed.

**P3. Low — permissions.**
`mkstemp` (169) creates the file with mode 0600 and `os.replace` preserves the source mode, so the converted MP4 is owner-only, unlike the original it replaced.

**P4. Low — `conversion_warning` is never surfaced.**
Recorded at `:408`, but the history view checks only `results.some(r=>r.error)` (1189), so the spec's *"record error in results"* is invisible to users.

### (b) Scope creep

**P5.** Commit-message bullet *"Reverts unrelated port change (scope creep)"* is unsupported: the diff contains no port change. `app.run(debug=False, threaded=True)` is identical (1393 vs parent 1285), and no `port=` line has ever existed in this file.

**P6.** Unrequested 1-hour timeout (191, 214); the helper deviates from the spec's signature *"`convert_to_mp4(input_path, output_path)`"* by adding `job_queue` (159) — justified by the spec's *"Log conversion progress to job queue"*; an extra "conversion succeeded but original not removed" branch (398) beyond *"on success remove original"*.

### (a) Missing / partial

**P7.** The spec's Validation step — *"Run app, download a webm video with checkbox on, verify MP4 output and original removed"* — has no evidence in the commit; only `web_downloader.py` changed. **Unverified**: the download path could not be executed in a read-only session, so end-to-end conversion remains unproven.

**Verdict: PARTIAL** — the logic largely matches the spec; the runtime validation in the spec's Validation section is neither evidenced in the commit nor executable here.

---

## Appendix — per-finding remediation (axes kept separate)

### Standards axis

| ID | Finding | Suggested fix |
| --- | --- | --- |
| S1 | Silent overwrite of an existing `.mp4` | Before converting, check `os.path.exists(mp4_path)` and apply the same collision-avoidance suffixing the download path already uses at `:373-374`; or open the temp file and `os.link`/`os.rename` only into a free path. |
| S2 | UI shows a deleted path | Emit `✅ Saved:` *after* conversion completes, using the final path; or add a `saved:` branch to the JS parser (`:1029`) that handles the converted path. |
| S3 | `UnicodeDecodeError` escapes the handler | Either use `text=False` and decode stderr with `errors="replace"`, or widen the `except` clause at `:222` to include `ValueError`; and ensure the temp file is removed on *every* exit path (prefer `try/finally`). |

### Spec axis

| ID | Finding | Suggested fix |
| --- | --- | --- |
| P1 | Dangling UI saved path | Same fix as S2 — emit the saved path after conversion, or extend the JS parser to recognise the converted-path message. |
| P2 | Collision avoidance bypassed | Same fix as S1 — reuse the existing `_vid_id` de-duplication logic for `mp4_path` (390). |
| P3 | Owner-only permissions on the MP4 | Apply the source file's mode to the temp file before `os.replace`, or `os.chmod(tmp_output_path, 0o644)`. |
| P4 | `conversion_warning` invisible | Render `conversion_warning` in the history entry (history rendering is around `:1189`, which currently checks only `r.error`). |
| P5 | Unsupported "reverts port change" claim | Drop the bullet from the commit message, or add the port change it refers to. |
| P6 | Unrequested timeout / signature deviation | Move the 3600s timeout into the CONFIG block (`:20-38`); no action needed for `job_queue` (required by the spec's queue-logging line). |
| P7 | Runtime validation not evidenced | Run the app, download a webm with the checkbox on, and confirm the MP4 output, the original's removal, and the path shown in the UI. |

### Cross-axis note

S1 and P2 are the same defect seen from both axes; S2 and P1 are the same defect seen from both axes. Fixing those two items addresses findings on both axes.

### Suggested verification once fixes land

1. `python3 -m py_compile web_downloader.py`
2. Download a webm source with "Convert to MP4" checked → confirm the `.mp4` exists, the original is gone, and the UI's saved path resolves to the `.mp4`.
3. Re-run the same job → confirm no existing file is clobbered.
4. Force an ffmpeg failure (e.g. an invalid input path) → confirm the original is kept and a `conversion_warning` appears in the history entry.
5. Point `FFMPEG_PATH` at a binary that emits non-UTF-8 stderr → confirm no re-download and no orphaned temp file.
