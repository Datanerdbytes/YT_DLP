#!/usr/bin/env python3
"""Render INDEX_HTML via Flask's test client and syntax-check inline <script> blocks."""

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    node = shutil.which("node")
    if not node:
        print("node not found in PATH; cannot syntax-check inline JS", file=sys.stderr)
        return 1

    import web_downloader as wd

    html = wd.app.test_client().get("/").get_data(as_text=True)
    scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.DOTALL | re.IGNORECASE)
    if not scripts:
        print("No inline <script> blocks found in rendered INDEX_HTML", file=sys.stderr)
        return 1

    failed = 0
    for idx, body in enumerate(scripts):
        if not body.strip():
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(body)
            tmp_path = Path(tf.name)
        try:
            proc = subprocess.run([node, "--check", str(tmp_path)], capture_output=True, text=True)
            if proc.returncode != 0:
                print(f"[FAIL] inline <script>[{idx}]:\n{proc.stderr.strip()}", file=sys.stderr)
                failed += 1
        finally:
            tmp_path.unlink(missing_ok=True)

    if failed:
        return 1
    print(f"OK: {len(scripts)} inline <script> block(s) passed node --check")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
