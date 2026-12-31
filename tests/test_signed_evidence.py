from app.verify import numbers_supported, numbers_in


def test_evidence_preserves_sign():
    assert not numbers_supported("500", "Loss of -500")
    assert not numbers_supported("-500", "Profit of 500")
    assert numbers_supported("-1250.5", "Loss of -1,250.50")
    assert numbers_in("2026-02-12") == [2026, 2, 12]
