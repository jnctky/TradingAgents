"""Batch-scoped cache for ticker-independent tool results (方案 2, 2026-11-30).

Only ``get_macro_indicators`` is whitelisted. Its answer is a historical macro
series keyed by (indicator, as-of date, look-back window) — no ticker, no live
odds — so a 23-name batch asking the same question should hit the provider
once, not 23 times. Global news, the date context and the index-futures tape
already deduplicate inside their own modules; this closes the one remaining gap.

Isolation: the batch runner creates ``state/tool_cache/<date>/<slot>/`` and
exports it as ``TA_TOOL_CACHE_DIR``. The directory IS the isolation boundary —
a pre-open run never reads a post-close run's file, and a new date starts clean.

Disabled by default. Nothing is cached unless ``TA_TOOL_CACHE=1`` is set
explicitly, so a single-ticker A/B and a rollback are one environment variable
away. Failures and sentinels are never cached; writes are atomic so a
concurrent miss cannot be read back half-written.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CACHE_VERSION = 1
ENABLE_ENV = "TA_TOOL_CACHE"
DIR_ENV = "TA_TOOL_CACHE_DIR"

#: Whitelist. Deliberately tiny: a method belongs here only when its answer
#: cannot depend on the ticker or on wall-clock time within one batch.
#: get_global_news already caches in openbb/news.py; get_prediction_markets
#: serves live odds and must NOT be pinned (see the 2026-11-30 investigation).
CACHEABLE_METHODS = frozenset({"get_macro_indicators"})

#: A vendor can answer without raising and still have nothing usable. Pinning
#: such a reply would keep a later ticker blind after the provider recovered.
_UNCACHEABLE_PREFIXES = ("DATA_UNAVAILABLE", "NO_DATA_AVAILABLE", "NOT_APPLICABLE")


def enabled(method: str) -> bool:
    """Opt-in only. A non-whitelisted method or a missing directory disables it."""
    if method not in CACHEABLE_METHODS:
        return False
    if os.environ.get(ENABLE_ENV) != "1":
        return False
    return bool(os.environ.get(DIR_ENV))


def _key(method: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    canonical = json.dumps(
        [method, list(args), dict(sorted(kwargs.items()))],
        ensure_ascii=False, sort_keys=True, default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _path(key: str) -> Path:
    return Path(os.environ[DIR_ENV]) / f"{key}.json"


def _cacheable(result: Any) -> bool:
    if result is None:
        return False
    if isinstance(result, str):
        text = result.strip()
        if not text or text.startswith(_UNCACHEABLE_PREFIXES):
            return False
    return True


def get(method: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """Return the stored payload for this exact call, or None on any doubt."""
    if not enabled(method):
        return None
    try:
        path = _path(_key(method, args, kwargs))
        if not path.is_file():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.info("Ignoring unreadable tool cache: %s", exc)
        return None
    if not isinstance(payload, dict) or payload.get("version") != CACHE_VERSION:
        return None
    if not _cacheable(payload.get("result")):
        return None
    logger.info("[tool-cache] hit %s key=%s", method, path.stem[:8])
    return payload


def put(method: str, args: tuple[Any, ...], kwargs: dict[str, Any],
        result: Any, vendor: str | None, chain: list[str]) -> None:
    """Store a successful answer. Best-effort: a cache failure never breaks a run."""
    if not enabled(method) or not _cacheable(result):
        return
    tmp = None
    try:
        path = _path(_key(method, args, kwargs))
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": CACHE_VERSION,
            "method": method,
            "result": result,
            "vendor": vendor,
            "chain": list(chain),
        }
        text = json.dumps(payload, ensure_ascii=False, default=str)
        # A unique temp name (pid + random) so two children — or two threads —
        # missing the same key cannot clobber each other's half-written file.
        # replace() is atomic on Windows and POSIX: a reader only ever sees the
        # complete JSON. A leftover .tmp is cleaned up on any failure.
        tmp = path.with_name(f".{path.stem}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
        logger.info("[tool-cache] store %s key=%s vendor=%s",
                    method, path.stem[:8], vendor)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("Could not cache %s result: %s", method, exc)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
