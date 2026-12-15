"""Extract a filing sample or a bounded full report in a short-lived child."""

import asyncio
import json
import os
import sys
from pathlib import Path

MAX_BYTES = 3 * 1024 * 1024
MAX_PAGES = 5
MAX_REPORT_PAGES = 64
MEMORY = 384 * 1024 * 1024


async def sample(raw, *, full=False):
    if not raw.startswith(b"%PDF-") or len(raw) > MAX_BYTES:
        raise ValueError("invalid_pdf")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(Path(__file__).resolve()), *(["--full"] if full else []),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(raw), 18 if full else 8)
    except TimeoutError:
        raise ValueError("pdf_timeout") from None
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    if proc.returncode or not stdout:
        raise ValueError("pdf_unreadable")
    result = json.loads(stdout)
    if not result["pages"]:
        raise ValueError("pdf_no_text")
    if full and (len(result["pages"]) != result["page_count"] or result.get("truncated")):
        raise ValueError("pdf_incomplete")
    return result


def _bounds(full):
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (12, 13) if full else (4, 5))
    if sys.platform == "darwin":
        # Darwin rejects RLIMIT_AS for its large reserved address space.
        # Monitor the child's resident set (bytes on macOS) instead.
        import threading
        import time

        def check_rss():
            while True:
                if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss > MEMORY:
                    os._exit(1)
                time.sleep(0.02)

        threading.Thread(target=check_rss, daemon=True).start()
    else:
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))


def _read():
    full = sys.argv[1:] == ["--full"]
    _bounds(full)
    from io import BytesIO

    from pypdf import PdfReader

    raw = sys.stdin.buffer.read(MAX_BYTES + 1)
    if not raw.startswith(b"%PDF-") or len(raw) > MAX_BYTES:
        raise ValueError
    reader = PdfReader(BytesIO(raw))
    if reader.is_encrypted:
        raise ValueError
    count = len(reader.pages)
    pages = []
    truncated = False
    for number in range(min(count, MAX_REPORT_PAGES if full else MAX_PAGES)):
        value = reader.pages[number].extract_text() or ""
        truncated |= len(value) > 12000
        lines = [" ".join(line.split()) for line in value[:12000].splitlines() if line.strip()]
        if lines:
            pages.append({"page": number + 1, "text": "\n".join(lines)})
    print(json.dumps({"pages": pages, "page_count": count, "truncated": truncated}))


if __name__ == "__main__":
    _read()
