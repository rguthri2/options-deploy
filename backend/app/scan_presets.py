"""Preset "views" for the RG Profit Options Screener, shown as clickable tabs above the scan
filters -- modeled on Think-or-Swim/TradingView's own screener presets (e.g. "Most capitalized",
"Highest net income", "Healthy growth technology stocks").

IMPORTANT HONESTY NOTE: TradingView does not publish the exact numeric thresholds behind its own
preset screens, so these are RG's own reconstruction of the same ideas using the fields this
screener's registry already exposes -- not a verified replica of TradingView's formulas. Treat the
thresholds below (e.g. "revenue growth >= 10%" for "healthy growth") as reasonable, documented
judgment calls, the same way the rest of this screener already flags its own assumptions (the
20-day ADV lookback, the 14-day ATR period), not as TradingView's actual cutoffs.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .scan_fields import ScanFilter


@dataclass(frozen=True)
class ScanPreset:
    key: str
    label: str
    filters: list[ScanFilter] = field(default_factory=list)
    sort_field: str = "relative_volume"
    sort_dir: str = "desc"  # "desc" | "asc"


SCAN_PRESETS: list[ScanPreset] = [
    ScanPreset("all", "All stocks"),
    ScanPreset("most_capitalized", "Most capitalized", sort_field="market_cap"),
    ScanPreset("highest_net_income", "Highest net income", sort_field="net_income"),
    ScanPreset("highest_cash", "Highest cash", sort_field="total_cash"),
    ScanPreset(
        "new_high_undervalued",
        "Close to new-high and undervalued",
        # Within 10% of the 52-week high, judged "undervalued" here by a simple P/E ceiling --
        # not a real valuation model (no DCF, no sector-relative comparison).
        filters=[ScanFilter("pct_from_high_pct", min=-10.0, max=0.0), ScanFilter("pe_ratio", min=0.0, max=25.0)],
        sort_field="pct_from_high_pct",
    ),
    ScanPreset(
        "healthy_growth_tech",
        "Healthy growth technology stocks",
        filters=[
            ScanFilter("sector", equals="Technology"),
            ScanFilter("revenue_growth_pct", min=10.0),
            ScanFilter("profit_margin_pct", min=0.0),
        ],
        sort_field="revenue_growth_pct",
    ),
    ScanPreset(
        "high_capital_efficiency",
        "High capital efficiency stocks",
        # Return on equity is the efficiency measure this screener can actually compute; real
        # capital-efficiency screens often use ROIC instead, which needs balance-sheet data (debt,
        # invested capital) this app's providers don't expose.
        filters=[ScanFilter("return_on_equity_pct", min=20.0)],
        sort_field="return_on_equity_pct",
    ),
    ScanPreset(
        "large_efficient_innovative",
        "Large, efficient and innovative",
        # "Innovative" has no quantifiable proxy here -- this combines size + profitability +
        # growth as a reasonable stand-in, not a measure of innovation itself.
        filters=[
            ScanFilter("market_cap", min=10e9),
            ScanFilter("return_on_equity_pct", min=15.0),
            ScanFilter("revenue_growth_pct", min=5.0),
        ],
        sort_field="market_cap",
    ),
]

SCAN_PRESETS_BY_KEY: dict[str, ScanPreset] = {p.key: p for p in SCAN_PRESETS}
