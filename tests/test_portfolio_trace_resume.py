"""A resumed checkpoint must keep its accumulated tool trace."""

from __future__ import annotations

import importlib.util

import pytest

_spec = importlib.util.spec_from_file_location(
    "portfolio_run_trace_test",
    r"D:\work\trade\TradingAgents\my_tools\portfolio_run.py",
)
pf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pf)


class _Graph:
    config = {
        "checkpoint_enabled": True,
        "data_cache_dir": r"C:\tmp\cache",
    }

    def _run_signature(self, asset_type):
        return "stable-signature"


def test_trace_is_kept_when_checkpoint_exists(tmp_path, monkeypatch):
    trace = tmp_path / "trace.jsonl"
    trace.write_text("old tool row\n", encoding="utf-8")
    monkeypatch.setattr(
        "tradingagents.graph.checkpointer.checkpoint_step",
        lambda *args, **kwargs: 3,
    )

    pf._clear_trace_if_fresh(trace, _Graph(), "NVDA", "2026-01-01", "stock")

    assert trace.read_text(encoding="utf-8") == "old tool row\n"


def test_trace_is_cleared_for_a_fresh_run(tmp_path, monkeypatch):
    trace = tmp_path / "trace.jsonl"
    trace.write_text("old tool row\n", encoding="utf-8")
    monkeypatch.setattr(
        "tradingagents.graph.checkpointer.checkpoint_step",
        lambda *args, **kwargs: None,
    )

    pf._clear_trace_if_fresh(trace, _Graph(), "NVDA", "2026-01-01", "stock")

    assert not trace.exists()


def test_trace_is_kept_if_checkpoint_state_cannot_be_proven_fresh(tmp_path, monkeypatch):
    trace = tmp_path / "trace.jsonl"
    trace.write_text("old tool row\n", encoding="utf-8")

    def broken(*args, **kwargs):
        raise RuntimeError("checkpoint database is locked")

    monkeypatch.setattr(
        "tradingagents.graph.checkpointer.checkpoint_step",
        broken,
    )

    pf._clear_trace_if_fresh(trace, _Graph(), "NVDA", "2026-01-01", "stock")

    assert trace.read_text(encoding="utf-8") == "old tool row\n"
