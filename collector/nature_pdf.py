"""Extract a single Nature PDF in an isolated, short-lived interpreter."""

import io
import json
import resource
import sys


def pages(raw, engine):
    if engine == "pypdf":
        from pypdf import PdfReader

        doc = PdfReader(io.BytesIO(raw))
        if doc.is_encrypted or not 2 <= len(doc.pages) <= 128:
            raise ValueError
        for page in doc.pages:
            yield page.extract_text()
    elif engine == "pypdfium2":
        import pypdfium2

        with pypdfium2.PdfDocument(raw) as doc:
            if not 2 <= len(doc) <= 128:
                raise ValueError
            for page in doc:
                try:
                    yield page.get_textpage().get_text_bounded()
                finally:
                    page.close()


def main():
    resource.setrlimit(resource.RLIMIT_CPU, (25, 26))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (768 << 20, 768 << 20))
    raw = sys.stdin.buffer.read((64 << 20) + 1)
    if len(raw) > 64 << 20 or not raw.startswith(b"%PDF-") or not raw.rstrip().endswith(b"%%EOF"):
        raise ValueError
    result = []
    size = 0
    for text in pages(raw, sys.argv[1]):
        text = text.replace("\r\n", "\n").strip()
        size += len(text)
        if not text or "\0" in text or size > 2_000_000:
            raise ValueError
        result.append(text)
    json.dump(result, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
