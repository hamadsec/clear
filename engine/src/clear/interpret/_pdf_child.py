"""The PDF text reader, run as its own process by `readers.pdf_text` (Architecture 6.6).

Run by file path under `python -I`: it imports only the standard library and pypdf, never
`clear` (pre-flight F3). It caps itself before pypdf is imported: the kernel's OOM killer takes
it first (`oom_score_adj` 1000, pre-flight F17), its address space, CPU time and output are
bounded, so a hostile PDF ends this process and never the worker.

    python -I _pdf_child.py <path> <memory bytes> <max pages> <max chars> <cpu seconds>

It writes one JSON object to stdout: {"pages", "scanned", "text", "truncated"} or {"error"}.
Nothing else goes to stdout, and the parent discards stderr, so no content reaches a log.
"""

import json
import os
import resource
import sys

# A page with fewer non-space characters than this is taken to be a scan (or a picture).
SCANNED_BELOW = 20
EXIT_TOO_LARGE = 3


def _limit(memory: int, max_chars: int, seconds: int) -> None:
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as f:
            f.write("1000")
    except OSError:
        pass  # no /proc (not Linux): the address-space cap below still holds
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds))
    # Output: the text and its JSON escaping. Past this the kernel ends the process (SIGXFSZ).
    cap = max_chars * 4 + 65536
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))


def _emit(obj: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.stdout.flush()


def main(argv: list[str]) -> int:
    path, memory, max_pages, max_chars = argv[1], int(argv[2]), int(argv[3]), int(argv[4])
    seconds = int(argv[5]) if len(argv) > 5 else 60
    _limit(memory, max_chars, seconds)
    try:
        import pypdf

        reader = pypdf.PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            _emit({"error": "encrypted"})
            return 0
        pages = len(reader.pages)
        parts: list[str] = []
        size = 0
        scanned = 0
        truncated = pages > max_pages
        for n in range(min(pages, max_pages)):
            text = reader.pages[n].extract_text() or ""
            if sum(1 for c in text if not c.isspace()) < SCANNED_BELOW:
                scanned += 1
            if size < max_chars:
                piece = ("\n\n" if parts else "") + text
                if size + len(piece) > max_chars:
                    piece = piece[: max_chars - size]
                    truncated = True
                parts.append(piece)
                size += len(piece)
            elif text:
                truncated = True
        _emit({"pages": pages, "scanned": scanned, "text": "".join(parts), "truncated": truncated})
        return 0
    except MemoryError, RecursionError:
        return EXIT_TOO_LARGE
    except Exception as exc:  # any failure to parse is "could not be read"
        if type(exc).__name__ in {"FileNotDecryptedError", "DependencyError"}:
            _emit({"error": "encrypted"})
        else:
            _emit({"error": "unreadable"})
        return 0


if __name__ == "__main__":
    os._exit(main(sys.argv))
