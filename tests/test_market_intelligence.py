from intelligence.feature_extractor import infer_category, infer_timeframe
from intelligence.segment_analyzer import _wilson

def test_category_and_timeframe():
    assert infer_category("btc-updown-15m-123") == "crypto"
    assert infer_timeframe("btc-updown-15m-123") == "15m"

def test_wilson_bounds():
    low, high = _wilson(7, 10)
    assert 0 <= low <= high <= 100
