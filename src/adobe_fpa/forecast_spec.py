"""Frozen forecasting specification. Its hash is stored with every result.

Fixed before the full backtest was run. Do not change it in response to backtest or FY2026 results:
a changed hash means a different experiment. An exploratory check on FY2019-FY2025 informed the
candidate list, so the backtest is a selection exercise, not a blind trial.
"""

import hashlib
import json

SPEC = {
    "series": "USD millions per week; forecasts are multiplied by the weeks in the target quarter",
    "targets": ["revenue", "operating_income_adjusted"],
    "adjustment": "reported operating income + acquisition termination fee",
    "min_history_quarters": 12,
    "season_length": 4,
    "horizon_quarters": 4,
    "first_origin": [2021, "Q4"],
    "last_backtest_origin": [2024, "Q4"],
    "holdout_origin": [2025, "Q4"],
    "forecast_origin": [2026, "Q4"],
    "benchmark": "seasonal_naive",
    # Order is from simplest to most complex and decides near ties.
    "methods": {
        "seasonal_naive": "same quarter of the last known year",
        "seasonal_growth": "seasonal naive x (latest 2 quarters / the same 2 quarters a year earlier)",
        "revenue_x_margin": "operating income only: selected revenue forecast x margin of the latest 4 quarters",
        "log_trend_seasonal": "least squares on log values: intercept, linear trend, 3 quarter dummies",
        "damped_ets": "exponential smoothing on log values: additive damped trend, additive seasonality, "
                      "estimated initial states, statsmodels default optimiser; no bias correction on exp()",
    },
    "growth_quarters": 2,
    "margin_quarters": 4,
    "selection": "lowest backtest WAPE over all origin-horizon pairs; the simplest method within the tolerance "
                 "wins; must beat the benchmark; any invalid backtest forecast disqualifies the method",
    "selection_tolerance": 0.0025,
    # Validity limits, on the log scale for seasonal effects.
    "max_seasonal_effect": 0.25,
    "max_seasonal_drift": 0.10,
    "max_annual_change": 1.0,
    "range": "minimum and maximum of actual / forecast across the backtest origins",
}

SPEC_HASH = hashlib.sha256(json.dumps(SPEC, sort_keys=True).encode()).hexdigest()
