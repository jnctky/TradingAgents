"""Preflight scope must follow the asset classes of the selected picks."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

MY_TOOLS = Path(__file__).resolve().parents[1] / "my_tools"
if str(MY_TOOLS) not in sys.path:
    sys.path.insert(0, str(MY_TOOLS))

import preflight  # noqa: E402


def test_equity_scope_skips_crypto_units():
    units = preflight._units_for_asset_classes(["equity"])
    assert "quotes_equity" in units
    assert "fundamentals" in units
    assert "quotes_crypto" not in units
    assert "news_crypto" not in units


def test_crypto_scope_skips_equity_only_units():
    units = preflight._units_for_asset_classes(["crypto"])
    assert "quotes_crypto" in units
    assert "news_crypto" in units
    assert "quotes_equity" not in units
    assert "quotes_openbb" not in units
    assert "fundamentals" not in units


def test_full_batch_keeps_all_units():
    assert preflight._units_for_asset_classes(["equity", "crypto"]) == set(preflight.UNIT_LABELS)


def test_empty_scope_keeps_all_units():
    assert preflight._units_for_asset_classes(None) == set(preflight.UNIT_LABELS)
    assert preflight._units_for_asset_classes([]) == set(preflight.UNIT_LABELS)


def test_run_preflight_forwards_asset_classes(tmp_path, monkeypatch):
    monkeypatch.setattr(preflight, "STATE", tmp_path)
    monkeypatch.setattr(preflight, "LATEST", tmp_path / "preflight-latest.json")
    monkeypatch.setattr(
        preflight, "proxy_health",
        lambda *a, **k: {"ok": True, "host": "127.0.0.1", "port": 10808, "error": None},
    )
    seen = {}

    def fake_units(trade_date, asset_classes=None):
        seen["asset_classes"] = asset_classes
        return {unit: (True, None, 1) for unit in preflight.UNIT_LABELS}

    monkeypatch.setattr(preflight, "_probe_units", fake_units)
    payload = preflight.run_preflight("2026-11-13", asset_classes=["equity"])

    assert seen["asset_classes"] == ["equity"]
    assert payload["asset_classes"] == ["equity"]
    assert payload["ok"] is True
    on_disk = (tmp_path / "preflight-latest.json").read_text(encoding="utf-8")
    assert '"asset_classes"' in on_disk


def test_core_only_and_state_dir_are_forwarded(tmp_path, monkeypatch):
    global_state = tmp_path / "global"
    run_state = tmp_path / "run"
    monkeypatch.setattr(preflight, "STATE", global_state)
    monkeypatch.setattr(preflight, "LATEST", global_state / "preflight-latest.json")
    monkeypatch.setattr(
        preflight, "proxy_health",
        lambda *a, **k: {"ok": True, "host": "127.0.0.1", "port": 10808, "error": None},
    )
    seen = {}

    def fake_units(trade_date, asset_classes=None, only_core=False):
        seen.update(asset_classes=asset_classes, only_core=only_core)
        return {"quotes_equity": (True, None, 1)}

    monkeypatch.setattr(preflight, "_probe_units", fake_units)
    payload = preflight.run_preflight(
        "2026-11-13",
        asset_classes=["equity"],
        state_dir=str(run_state),
        only_core=True,
    )

    assert seen == {"asset_classes": ["equity"], "only_core": True}
    assert payload["ok"] is True
    assert [s["id"] for s in payload["sources"]] == ["quotes_equity"]
    assert (run_state / "preflight-2026-11-13.json").is_file()
    assert (run_state / "preflight-latest.json").is_file()
    # The cockpit health panel still sees the global latest verdict.
    assert (global_state / "preflight-latest.json").is_file()
