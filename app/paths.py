"""Field-path helpers: 'experience[0].company' <-> nested dict/list access."""
import re
from typing import Any, Iterator

_TOKEN = re.compile(r"[^.\[\]]+")


def normalize_path(p: str) -> str:
    p = (p or "").strip()
    if p.startswith("data."):
        p = p[5:]
    return re.sub(r"\.(\d+)(?=\.|$|\[)", r"[\1]", p)       # a.0.b -> a[0].b


def tokens(p: str) -> list:
    return [int(t) if t.isdigit() else t for t in _TOKEN.findall(p)]


def join(toks: list) -> str:
    out = ""
    for t in toks:
        out += f"[{t}]" if isinstance(t, int) else (("." if out else "") + t)
    return out


def get_path(data: Any, p: str, default=None):
    cur = data
    for t in tokens(p):
        try:
            cur = cur[t]
        except (KeyError, IndexError, TypeError):
            return default
    return cur


def set_path(data: Any, p: str, value) -> None:
    toks = tokens(p)
    cur = data
    for t in toks[:-1]:
        cur = cur[t]
    cur[toks[-1]] = value


def iter_leaves(obj: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    """Yield (path, value) for every non-empty scalar leaf."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from iter_leaves(v, f"{path}.{k}" if path else k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from iter_leaves(v, f"{path}[{i}]")
    elif obj is not None and obj != "":
        yield path, obj


def parent_paths(p: str) -> list[str]:
    """Ancestors, nearest first: 'a[0].b' -> ['a[0]', 'a']."""
    toks = tokens(p)
    return [join(toks[:i]) for i in range(len(toks) - 1, 0, -1)]
