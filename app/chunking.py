"""Line-aware chunking: a chunk never crosses a page, and always knows its first/last line."""
from dataclasses import dataclass


@dataclass
class Chunk:
    page: int
    line_start: int
    line_end: int
    text: str  # one physical line per '\n', so line number = line_start + index


def make_chunks(lines: list[tuple[int, int, str]], max_chars: int = 900, overlap_lines: int = 2) -> list[Chunk]:
    """lines: (page, line_no, text) sorted by page, line_no."""
    by_page: dict[int, list[tuple[int, str]]] = {}
    for page, line_no, text in lines:
        by_page.setdefault(page, []).append((line_no, text))

    chunks: list[Chunk] = []
    for page, rows in by_page.items():
        i = 0
        while i < len(rows):
            j, size = i, 0
            while j < len(rows) and (j == i or size + len(rows[j][1]) + 1 <= max_chars):
                size += len(rows[j][1]) + 1
                j += 1
            chunks.append(Chunk(page, rows[i][0], rows[j - 1][0], "\n".join(r[1] for r in rows[i:j])))
            if j >= len(rows):
                break
            i = max(j - overlap_lines, i + 1)
    return chunks
