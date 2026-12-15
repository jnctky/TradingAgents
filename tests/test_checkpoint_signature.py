"""Checkpoint signature must depend on stable run identity, not live prompt text."""

from __future__ import annotations

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.graph.trading_graph import TradingAgentsGraph


def _signature(config):
    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    graph.selected_analysts = ("market", "social", "news", "fundamentals")
    graph.config = config
    return graph._run_signature("stock")


def test_live_context_does_not_invalidate_checkpoint():
    base = _signature(DEFAULT_CONFIG.copy())
    with_context = DEFAULT_CONFIG.copy()
    with_context["session_context"] = "ES 7085.00 (+0.44%); snapshot 20:46"
    with_context["prior_call"] = "Underweight, target 159.18, confidence 0.60"
    assert _signature(with_context) == base


def test_slot_is_part_of_the_stable_run_identity():
    pre = DEFAULT_CONFIG.copy()
    pre["slot"] = "pre"
    post = DEFAULT_CONFIG.copy()
    post["slot"] = "post"
    assert _signature(pre) != _signature(post)


def test_memory_scope_is_part_of_the_signature():
    ticker = DEFAULT_CONFIG.copy()
    ticker["memory_settle_scope"] = "ticker"
    all_tickers = DEFAULT_CONFIG.copy()
    all_tickers["memory_settle_scope"] = "all"
    assert _signature(ticker) != _signature(all_tickers)
