"""partial_ratio: rapidfuzz when installed, otherwise a pure-Python equivalent (fuzzywuzzy algorithm)."""
try:  # pragma: no cover - exercised in production
    from rapidfuzz.fuzz import partial_ratio as _pr

    def partial_ratio(a: str, b: str) -> float:
        return float(_pr(a, b))

except ImportError:  # pragma: no cover
    from difflib import SequenceMatcher

    def partial_ratio(a: str, b: str) -> float:
        if not a or not b:
            return 0.0
        short, long_ = (a, b) if len(a) <= len(b) else (b, a)
        blocks = SequenceMatcher(None, short, long_, autojunk=False).get_matching_blocks()
        best = 0.0
        for blk in blocks:
            start = max(blk.b - blk.a, 0)
            window = long_[start:start + len(short)]
            best = max(best, SequenceMatcher(None, short, window, autojunk=False).ratio())
            if best > 0.995:
                break
        return best * 100.0
