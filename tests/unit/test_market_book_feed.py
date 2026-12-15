"""MarketBookFeed book normalize / age helpers (no live WS)."""

import time

from src.market_book_feed import MarketBookFeed, _normalize_book


def test_normalize_book_dict_levels():
    book = _normalize_book({
        "bids": [{"price": "0.40", "size": "5"}],
        "asks": [{"price": "0.42", "size": "8"}],
    })
    assert book["bids"][0]["price"] == "0.4"
    assert book["asks"][0]["size"] == "8.0"


def test_store_and_age():
    feed = MarketBookFeed()
    feed._store("tok", {"bids": [{"price": "0.1", "size": "1"}], "asks": [{"price": "0.2", "size": "1"}]})
    book, ts = feed.book("tok")
    assert book is not None and ts is not None
    age = feed.age_ms("tok")
    assert age is not None and age < 1000
    assert feed.age_ms("missing") is None


def test_subscribe_tracks_want():
    feed = MarketBookFeed()
    feed.subscribe(["a", "b"])
    assert "a" in feed._want and "b" in feed._want
    feed.unsubscribe(["a"])
    assert "a" not in feed._want
