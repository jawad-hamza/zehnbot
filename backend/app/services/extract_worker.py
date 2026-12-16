"""Reads ONE uploaded document in a process of its own: document on stdin, plain text on stdout.

A small .docx or .pdf can unpack into gigabytes. Reading it inside the API used to take the whole service
down, so it happens here instead: this process has a hard memory and CPU limit, and if a file is built to
break the reader, only this process dies. It is started by file_extract.py with no environment, so it never
holds a database address or a key. It must not import anything from `app` for the same reason."""
import io
import sys
import zipfile

MEMORY_LIMIT = 384 * 1024 * 1024
CPU_SECONDS = 25
MAX_ENTRIES = 5_000                        # files inside the .docx (pictures count)
MAX_UNPACKED_BYTES = 60 * 1024 * 1024      # everything inside, unpacked
MAX_XML_BYTES = 20 * 1024 * 1024           # the text parts alone, unpacked: thousands of pages
MAX_TEXT_CHARS = 5_000_000                 # more than any bot can store

EXIT_UNREADABLE = 3
EXIT_TOO_LARGE = 4


class TooLarge(Exception):
    pass


def limit_this_process() -> None:
    try:
        import resource
    except ImportError:      # Windows, development only
        return
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")  # if the container still runs out of memory, this process goes first, not the API
    except OSError:
        pass


def check_unpacked_size(data: bytes) -> None:
    """The sizes come from the archive's own index, which is enough: Python never unpacks an entry past them."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
    if len(entries) > MAX_ENTRIES or sum(e.file_size for e in entries) > MAX_UNPACKED_BYTES:
        raise TooLarge()
    if sum(e.file_size for e in entries if e.filename.lower().endswith((".xml", ".rels"))) > MAX_XML_BYTES:
        raise TooLarge()


def read_docx(data: bytes) -> str:
    from docx import Document
    check_unpacked_size(data)
    doc = Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
            if row_text:
                parts.append(row_text)
    return "\n".join(parts)


def read_pdf(data: bytes) -> str:
    from pypdf import PdfReader
    pages, length = [], 0
    for page in PdfReader(io.BytesIO(data)).pages:
        text = page.extract_text() or ""
        pages.append(text)
        length += len(text)
        if length > MAX_TEXT_CHARS:
            break
    return "\n\n".join(pages)


def main() -> int:
    limit_this_process()
    data = sys.stdin.buffer.read()
    try:
        text = {"docx": read_docx, "pdf": read_pdf}[sys.argv[1]](data)
        sys.stdout.buffer.write(text[:MAX_TEXT_CHARS].encode("utf-8", errors="replace"))
        sys.stdout.buffer.flush()
        return 0
    except (TooLarge, MemoryError, RecursionError):
        return EXIT_TOO_LARGE
    except Exception:
        return EXIT_UNREADABLE


if __name__ == "__main__":
    sys.exit(main())
