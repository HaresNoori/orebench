"""Token cost accounting and the spend cap.

Prices come from an optional JSON file (``--prices FILE``); none are hard-coded because vendor
prices change. Format: ``{"<model_id or provider:model_id>": {"input": 3.0, "output": 15.0}}``
in USD per million tokens. Mock, replay and CLI-agent providers are metered at zero.
"""
from __future__ import annotations

import json
import threading

from .providers import ProviderError, is_api_spec


class PriceError(RuntimeError):
    pass


class SpendCapReached(ProviderError):
    """Raised instead of making a call once the running spend has reached the cap."""


def load_prices(path: str | None) -> dict[str, dict[str, float]]:
    if not path:
        return {}
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise PriceError("price file must be a JSON object keyed by model id")
    out: dict[str, dict[str, float]] = {}
    for k, v in raw.items():
        try:
            out[k] = {"input": float(v["input"]), "output": float(v["output"])}
        except (KeyError, TypeError, ValueError) as exc:
            raise PriceError(f"price entry {k!r} needs numeric 'input' and 'output' (USD per million tokens)") from exc
    return out


def lookup_price(prices: dict, name: str) -> dict[str, float] | None:
    """Find a price by full ``provider:model`` name, then by bare model id."""
    if name in prices:
        return prices[name]
    model = name.split(":", 1)[1] if ":" in name else name
    return prices.get(model)


def require_prices(specs: list[str], prices: dict) -> None:
    """Fail closed: every API model must have a price before a capped run may start."""
    missing = [s for s in specs if is_api_spec(s) and lookup_price(prices, s) is None]
    if missing:
        raise PriceError("no price for: " + ", ".join(sorted(set(missing)))
                         + " (add them to the --prices file; a --max-spend run refuses to start without prices)")


class SpendTracker:
    """Thread-safe running total of spend, per model name, with an optional cap in USD."""

    def __init__(self, prices: dict | None = None, cap: float | None = None):
        self.prices = prices or {}
        self.cap = cap
        self._lock = threading.Lock()
        self.total = 0.0
        self.by_provider: dict[str, float] = {}
        self.tokens: dict[str, list[int]] = {}

    def cost_of(self, name: str, input_tokens: int | None, output_tokens: int | None) -> float | None:
        price = lookup_price(self.prices, name)
        if price is None or input_tokens is None or output_tokens is None:
            return None
        return (input_tokens * price["input"] + output_tokens * price["output"]) / 1_000_000.0

    def reached(self) -> bool:
        with self._lock:
            return self.cap is not None and self.total >= self.cap

    def check(self) -> None:
        if self.reached():
            raise SpendCapReached("spend cap reached")

    def record(self, name: str, usage) -> tuple[int | None, int | None, float | None]:
        """Add one call's usage; returns (input_tokens, output_tokens, cost_usd)."""
        if not usage:
            return (None, None, None)
        inp, out = usage
        cost = self.cost_of(name, inp, out)
        with self._lock:
            t = self.tokens.setdefault(name, [0, 0])
            t[0] += inp or 0
            t[1] += out or 0
            if cost is not None:
                self.total += cost
                self.by_provider[name] = self.by_provider.get(name, 0.0) + cost
        return (inp, out, None if cost is None else round(cost, 6))

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "total_usd": round(self.total, 6),
                "cap_usd": self.cap,
                "by_provider_usd": {k: round(v, 6) for k, v in sorted(self.by_provider.items())},
                "tokens": {k: {"input": v[0], "output": v[1]} for k, v in sorted(self.tokens.items())},
                "cap_reached": self.cap is not None and self.total >= self.cap,
            }
