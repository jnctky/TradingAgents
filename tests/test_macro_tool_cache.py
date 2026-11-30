"""方案 2 (2026-11-30): macro indicators are one answer per batch, not per ticker.

Pinned against the 2026-11-29 concurrency-2 batch, where 23 tickers called
get_macro_indicators 215 times for 79 distinct parameter sets (28 min of serial
vendor time). The cache must be opt-in, must never pin a failed/sentinel reply,
must keep the original vendor in the integrity trace, and must be atomic under
concurrent misses from two children.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tradingagents.dataflows import router, tool_cache

_ARGS = ("cpi", "2026-11-29", 90)
_MARKDOWN = "US CPI inflation (YoY)\nunits: % year-over-year\nlatest: 3.1"


def _enable(monkeypatch, tmp_path, sub: str = "pre"):
    d = tmp_path / "cache" / sub
    monkeypatch.setenv("TA_TOOL_CACHE", "1")
    monkeypatch.setenv("TA_TOOL_CACHE_DIR", str(d))
    return d


def _wire(monkeypatch, impl, records=None):
    """Install a fake vendor through monkeypatch (auto-restored at teardown)."""
    monkeypatch.setattr(router, "get_vendor", lambda cat, method=None: "openbb")
    # Keep the suite off the real trace file: either capture or discard.
    if records is None:
        monkeypatch.setattr(router, "record_call", lambda **kw: None)
    else:
        monkeypatch.setattr(router, "record_call", lambda **kw: records.append(kw))
    monkeypatch.setitem(router.VENDOR_METHODS, "get_macro_indicators",
                        {"openbb": impl})


def _json_files(d: Path):
    return [p for p in d.glob("*.json")] if d.exists() else []


# --------------------------------------------------------------------------- #
# 1. hit: identical bytes back, vendor impl called once, trace keeps provenance
# --------------------------------------------------------------------------- #

def test_second_ticker_reuses_first_fetch_and_keeps_vendor(tmp_path, monkeypatch):
    d = _enable(monkeypatch, tmp_path)
    calls, records = [], []
    _wire(monkeypatch, lambda *a, **k: (calls.append(a), _MARKDOWN)[1], records)

    first = router.route_to_vendor("get_macro_indicators", *_ARGS)
    second = router.route_to_vendor("get_macro_indicators", *_ARGS)

    assert first == second == _MARKDOWN
    assert len(calls) == 1, "second ticker must not hit the vendor again"
    assert len(records) == 2
    # The cached hit is traced as the *same* successful macro_data call.
    assert records[0]["category"] == "macro_data"
    assert records[0]["vendor"] == "openbb"
    assert records[1]["category"] == "macro_data"
    assert records[1]["vendor"] == "openbb"
    assert records[1]["chain"] == ["openbb"]
    assert records[1]["ms"] == 0
    assert records[1]["result"] == _MARKDOWN
    assert len(_json_files(d)) == 1


# --------------------------------------------------------------------------- #
# 2. failures / sentinels are never pinned
# --------------------------------------------------------------------------- #

def test_sentinel_reply_is_not_cached(tmp_path, monkeypatch):
    d = _enable(monkeypatch, tmp_path)
    calls = []
    sentinel = "DATA_UNAVAILABLE: optional macro_data could not be retrieved"
    _wire(monkeypatch, lambda *a, **k: (calls.append(1), sentinel)[1])

    router.route_to_vendor("get_macro_indicators", *_ARGS)
    router.route_to_vendor("get_macro_indicators", *_ARGS)

    assert len(calls) == 2, "a withheld reply must be retried by the next ticker"
    assert _json_files(d) == []


def test_no_data_and_empty_replies_are_not_cached(tmp_path, monkeypatch):
    d = _enable(monkeypatch, tmp_path)
    state = {"value": "NO_DATA_AVAILABLE: nothing"}
    _wire(monkeypatch, lambda *a, **k: state["value"])
    for bad in ("NO_DATA_AVAILABLE: nothing", "NOT_APPLICABLE: crypto", "", "   "):
        state["value"] = bad
        router.route_to_vendor("get_macro_indicators", *_ARGS)
    assert _json_files(d) == []


def test_a_failed_vendor_chain_is_not_cached(tmp_path, monkeypatch):
    d = _enable(monkeypatch, tmp_path)

    def boom(*a, **k):
        raise ValueError("OpenBB 6900 read timed out")

    _wire(monkeypatch, boom)
    out = router.route_to_vendor("get_macro_indicators", *_ARGS)
    assert "DATA_UNAVAILABLE" in out       # optional category degrades
    assert _json_files(d) == []            # and nothing is pinned for later


def test_a_foreign_version_is_ignored(tmp_path, monkeypatch):
    d = _enable(monkeypatch, tmp_path)
    # Pre-seed a stale payload under the exact key the next call would use.
    key = tool_cache._key("get_macro_indicators", _ARGS, {})
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{key}.json").write_text(
        json.dumps({"version": tool_cache.CACHE_VERSION + 1,
                    "result": "STALE", "vendor": "cache", "chain": ["cache"]}),
        encoding="utf-8")
    calls = []
    _wire(monkeypatch, lambda *a, **k: (calls.append(1), _MARKDOWN)[1])
    out = router.route_to_vendor("get_macro_indicators", *_ARGS)
    assert out == _MARKDOWN and len(calls) == 1


# --------------------------------------------------------------------------- #
# 3. opt-in only: default off and explicit off
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("flag", [None, "0", "false"])
def test_cache_stays_off_unless_explicitly_enabled(tmp_path, monkeypatch, flag):
    monkeypatch.setenv("TA_TOOL_CACHE_DIR", str(tmp_path / "cache"))
    if flag is None:
        monkeypatch.delenv("TA_TOOL_CACHE", raising=False)
    else:
        monkeypatch.setenv("TA_TOOL_CACHE", flag)
    calls = []
    _wire(monkeypatch, lambda *a, **k: (calls.append(1), _MARKDOWN)[1])
    router.route_to_vendor("get_macro_indicators", *_ARGS)
    router.route_to_vendor("get_macro_indicators", *_ARGS)
    assert len(calls) == 2
    assert _json_files(tmp_path / "cache") == []


def test_non_whitelisted_method_bypasses_cache(tmp_path, monkeypatch):
    _enable(monkeypatch, tmp_path)
    assert tool_cache.enabled("get_stock_data") is False
    calls = []
    monkeypatch.setattr(router, "get_vendor", lambda cat, method=None: "openbb")
    monkeypatch.setattr(router, "record_call", lambda **kw: None)
    monkeypatch.setitem(router.VENDOR_METHODS, "get_stock_data",
                        {"openbb": lambda *a, **k: (calls.append(1), "BARS")[1]})
    assert router.route_to_vendor("get_stock_data", "AAPL", "2026-11-20", "2026-11-29") == "BARS"
    assert router.route_to_vendor("get_stock_data", "AAPL", "2026-11-20", "2026-11-29") == "BARS"
    assert len(calls) == 2
    assert _json_files(tmp_path / "cache" / "pre") == []


# --------------------------------------------------------------------------- #
# 4. key scope: different args, different (date, slot) directories
# --------------------------------------------------------------------------- #

def test_different_args_are_different_entries(tmp_path, monkeypatch):
    d = _enable(monkeypatch, tmp_path)
    calls = []
    _wire(monkeypatch, lambda *a, **k: (calls.append(a), _MARKDOWN)[1])
    router.route_to_vendor("get_macro_indicators", "cpi", "2026-11-29", 90)
    router.route_to_vendor("get_macro_indicators", "cpi", "2026-11-29", 365)
    router.route_to_vendor("get_macro_indicators", "cpi", "2026-11-29", 90)
    assert len(calls) == 2
    assert len(_json_files(d)) == 2


def test_a_different_slot_directory_is_isolated(tmp_path, monkeypatch):
    pre = _enable(monkeypatch, tmp_path, "pre")
    calls = []
    _wire(monkeypatch, lambda *a, **k: (calls.append(1), _MARKDOWN)[1])
    router.route_to_vendor("get_macro_indicators", *_ARGS)
    # The post-close batch gets its own dir: no pre-open answer may leak in.
    monkeypatch.setenv("TA_TOOL_CACHE_DIR", str(tmp_path / "cache" / "post"))
    router.route_to_vendor("get_macro_indicators", *_ARGS)
    assert len(calls) == 2
    assert len(_json_files(pre)) == 1
    assert len(_json_files(tmp_path / "cache" / "post")) == 1


def test_corrupt_file_is_ignored_not_fatal(tmp_path, monkeypatch):
    d = _enable(monkeypatch, tmp_path)
    key = tool_cache._key("get_macro_indicators", _ARGS, {})
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{key}.json").write_text("{not json", encoding="utf-8")
    calls = []
    _wire(monkeypatch, lambda *a, **k: (calls.append(1), _MARKDOWN)[1])
    assert router.route_to_vendor("get_macro_indicators", *_ARGS) == _MARKDOWN
    assert len(calls) == 1


# --------------------------------------------------------------------------- #
# 5. concurrent writes: a reader never sees a half-written payload
# --------------------------------------------------------------------------- #

def test_concurrent_misses_write_atomically(tmp_path, monkeypatch):
    d = _enable(monkeypatch, tmp_path)
    payloads = [f"macro series v{i} " + "x" * 4000 for i in range(12)]

    def write(text):
        tool_cache.put("get_macro_indicators", _ARGS, {}, text, "openbb", ["openbb", "fred"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(write, payloads))
        # Concurrent readers while writers are still finishing.
        seen = list(pool.map(
            lambda _: tool_cache.get("get_macro_indicators", _ARGS, {}),
            range(12),
        ))
    # Every read either missed or returned one *complete* payload; never a
    # truncated JSON, never a half dict.
    for hit in seen:
        if hit is not None:
            assert hit["result"] in payloads
            assert hit["vendor"] == "openbb"
            assert hit["chain"] == ["openbb", "fred"]
    final = json.loads((d / f"{tool_cache._key('get_macro_indicators', _ARGS, {})}.json")
                       .read_text(encoding="utf-8"))
    assert final["result"] in payloads
    assert not list(d.glob("*.tmp")), "no temp file may be left behind"
