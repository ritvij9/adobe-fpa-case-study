"""Forecast models, rolling-origin backtest, method selection, FY2026 test and FY2027 forecast."""

import warnings

import numpy as np
from psycopg2.extras import execute_values
from statsmodels.tools.sm_exceptions import ConvergenceWarning
from statsmodels.tsa.holtwinters import ExponentialSmoothing

from .forecast_spec import SPEC, SPEC_HASH

SEASON = SPEC["season_length"]
HORIZON = SPEC["horizon_quarters"]


class InvalidForecast(ValueError):
    """The method cannot give a trustworthy forecast; the message says why. Nothing is substituted."""


def check_history(y) -> np.ndarray:
    y = np.asarray(y, dtype=float)
    if len(y) < SPEC["min_history_quarters"]:
        raise InvalidForecast(f"insufficient history: {len(y)} quarters, {SPEC['min_history_quarters']} needed")
    if not np.all(np.isfinite(y)) or np.any(y <= 0):
        raise InvalidForecast("history has missing, zero or negative values")
    return y


def seasonal_naive(y):
    return y[-SEASON:][:HORIZON]


def seasonal_growth(y):
    n = SPEC["growth_quarters"]
    return seasonal_naive(y) * y[-n:].sum() / y[-n - SEASON:-SEASON].sum()


def log_trend_seasonal(y):
    t = np.arange(len(y) + HORIZON)
    x = np.column_stack([np.ones(len(t)), t] + [(t % SEASON == k).astype(float) for k in range(1, SEASON)])
    coefficients, _, rank, _ = np.linalg.lstsq(x[:len(y)], np.log(y), rcond=None)
    if rank < x.shape[1]:
        raise InvalidForecast("trend and seasonal effects cannot be separated")
    return np.exp(x[len(y):] @ coefficients)


def damped_ets(y):
    with warnings.catch_warnings():
        warnings.simplefilter("error", ConvergenceWarning)
        try:
            fit = ExponentialSmoothing(np.log(y), trend="add", damped_trend=True, seasonal="add",
                                       seasonal_periods=SEASON, initialization_method="estimated").fit()
        except (ConvergenceWarning, np.linalg.LinAlgError, ValueError) as error:
            raise InvalidForecast(f"ETS did not converge: {error}") from error
    if not fit.mle_retvals.success:
        raise InvalidForecast(f"ETS did not converge: {fit.mle_retvals.message}")
    check_seasonal(np.asarray(fit.season))
    return np.exp(np.asarray(fit.forecast(HORIZON)))


def check_seasonal(season: np.ndarray) -> None:
    """Reject implausibly large seasonal effects, or ones that moved sharply over the last year."""
    if not np.all(np.isfinite(season)):
        raise InvalidForecast("ETS seasonal estimates are not finite")
    size = np.abs(season[-SEASON:]).max()
    drift = np.abs(season[-SEASON:] - season[-2 * SEASON:-SEASON]).max()
    if size > SPEC["max_seasonal_effect"]:
        raise InvalidForecast(f"ETS seasonal effect too large: {size:.3f}")
    if drift > SPEC["max_seasonal_drift"]:
        raise InvalidForecast(f"ETS seasonal estimates unstable: moved {drift:.3f} in a year")


DIRECT = {"seasonal_naive": seasonal_naive, "seasonal_growth": seasonal_growth,
          "log_trend_seasonal": log_trend_seasonal, "damped_ets": damped_ets}


def predict(method: str, y) -> np.ndarray:
    """Forecast the next four quarters of a weekly series, or raise InvalidForecast."""
    y = check_history(y)
    result = DIRECT[method](y)
    if not np.all(np.isfinite(result)) or np.any(result <= 0):
        raise InvalidForecast("forecast has missing, zero or negative values")
    if abs(result.mean() / y[-SEASON:].mean() - 1) > SPEC["max_annual_change"]:
        raise InvalidForecast("forecast level is implausible against the latest year")
    return result


def load_origins(cur) -> list[tuple[int, str, int, str]]:
    """Create the origins and what each could see. Returns (origin_id, purpose, year, period)."""
    index = lambda origin: origin[0] * 4 + int(origin[1][1]) - 1
    first, last = index(SPEC["first_origin"]), index(SPEC["last_backtest_origin"])
    origins = [("backtest", i) for i in range(first, last + 1)]
    origins += [("holdout", index(SPEC["holdout_origin"])), ("forecast", index(SPEC["forecast_origin"]))]
    rows = [(i, purpose, i // 4, f"Q{i % 4 + 1}", SPEC_HASH) for purpose, i in origins]
    execute_values(cur, """
        INSERT INTO forecast.run_origin
        SELECT v.id, v.purpose, v.y, v.p,
               coalesce(min(fl.filing_date) FILTER (WHERE fl.form LIKE '10-%%'), min(fl.filing_date)), v.spec
        FROM (VALUES %s) v (id, purpose, y, p, spec)
        JOIN core.fiscal_period p ON p.fiscal_year = v.y AND p.period_type = v.p
        JOIN raw.reported_fact f ON f.period_end = p.period_end AND f.dimension = '{}'
        JOIN core.metric_tag_map t ON t.taxonomy = f.taxonomy AND t.tag = f.tag AND t.metric_code = 'revenue'
        JOIN raw.filing fl ON fl.accession = f.accession
        GROUP BY v.id, v.purpose, v.y, v.p, v.spec""", rows)
    cur.execute("""
        INSERT INTO forecast.training_series
        SELECT o.origin_id, r.fiscal_year, r.period_type, p.weeks, r.value_usd_m, i.value_usd_m, f.value_usd_m,
               i.value_usd_m + CASE WHEN f.value_usd_m IS NULL THEN 0 ELSE f.value_usd_m END, s.filed
        FROM forecast.run_origin o
        CROSS JOIN LATERAL (
            SELECT fiscal_year, period_type,
                   max(value_usd_m) FILTER (WHERE metric_code = 'revenue') AS revenue,
                   max(value_usd_m) FILTER (WHERE metric_code = 'operating_income') AS income,
                   max(value_usd_m) FILTER (WHERE metric_code = 'acquisition_termination_fee') AS fee,
                   array_agg(fact_id_1) || array_agg(fact_id_2) AS facts
            FROM core.facts_as_of(o.as_of_date)
            WHERE metric_code IN ('revenue','operating_income','acquisition_termination_fee') AND period_type LIKE 'Q_'
            GROUP BY fiscal_year, period_type
        ) k
        CROSS JOIN LATERAL (SELECT k.fiscal_year, k.period_type, k.revenue AS value_usd_m) r
        CROSS JOIN LATERAL (SELECT k.income AS value_usd_m) i
        CROSS JOIN LATERAL (SELECT k.fee AS value_usd_m) f
        CROSS JOIN LATERAL (SELECT max(fl.filing_date) AS filed FROM raw.reported_fact rf JOIN raw.filing fl USING (accession)
                            WHERE rf.fact_id = ANY (k.facts)) s
        JOIN core.fiscal_period p ON p.fiscal_year = r.fiscal_year AND p.period_type = r.period_type
        WHERE (r.fiscal_year, r.period_type) <= (o.origin_year, o.origin_period)""")
    return [(i, purpose, year, period) for i, purpose, year, period, _ in rows]


def store(cur, origin, target: str, method: str, series, weeks_ahead, revenue_method: str | None) -> None:
    """Run one method at one origin and store four forecasts, or four blanks with the reason."""
    origin_id, _, year, period = origin
    weeks, revenue, income = series
    try:
        if method == "revenue_x_margin":
            n = SPEC["margin_quarters"]
            check_history(income / weeks)
            values = predict(revenue_method, revenue / weeks) * income[-n:].sum() / revenue[-n:].sum()
        else:
            values = predict(method, (revenue if target == "revenue" else income) / weeks)
        results = [(round(float(v * w), 6), None) for v, w in zip(values, weeks_ahead)]
    except InvalidForecast as error:
        results = [(None, str(error))] * HORIZON
    rows = []
    for h, (value, reason) in enumerate(results, start=1):
        i = origin_id + h
        rows.append((origin_id, target, method, h, i // 4, f"Q{i % 4 + 1}", value, reason))
    execute_values(cur, """INSERT INTO forecast.prediction (origin_id, target, method, horizon, fiscal_year, period_type,
                                                            forecast_usd_m, invalid_reason) VALUES %s""", rows)


def choose(scores: dict[str, tuple[float | None, int]]) -> tuple[str, dict[str, str]]:
    """Apply the frozen rule to {method: (WAPE, invalid count)}. Returns the choice and a reason per method."""
    benchmark, order = SPEC["benchmark"], list(SPEC["methods"])
    if scores[benchmark][1]:
        raise InvalidForecast("the benchmark itself is invalid, so no method can be selected")
    limit = scores[benchmark][0]
    eligible = {m: w for m, (w, invalid) in scores.items() if m != benchmark and not invalid and w < limit}
    reasons = {m: f"disqualified: {bad} invalid backtest forecasts" if bad else "does not beat the benchmark"
               for m, (_, bad) in scores.items() if m != benchmark and m not in eligible}
    if not eligible:
        return benchmark, {**reasons, benchmark: "selected: no method beats the benchmark"}
    best = min(eligible.values())
    close = [m for m in order if m in eligible and eligible[m] <= best + SPEC["selection_tolerance"]]
    chosen = close[0]
    reasons |= {m: "higher WAPE" for m in eligible}
    reasons |= {m: "within tolerance, but a simpler method is too" for m in close[1:]}
    reasons[benchmark] = "benchmark"
    reasons[chosen] = "selected: lowest WAPE" if eligible[chosen] == best else "selected: simplest within tolerance of the lowest WAPE"
    return chosen, reasons


def select(cur, target: str) -> str:
    """Select on backtest accuracy only; FY2026 is never read here."""
    cur.execute("""SELECT method, wape, invalid FROM forecast.accuracy
                   WHERE purpose = 'backtest' AND target = %s AND scope = 'all_horizons'""", (target,))
    scores = {m: (None if w is None else float(w), invalid) for m, w, invalid in cur.fetchall()}
    chosen, reasons = choose(scores)
    order = list(SPEC["methods"])
    execute_values(cur, "INSERT INTO forecast.selection VALUES %s",
                   [(target, m, order.index(m) + 1, w, bad, m == chosen, reasons[m]) for m, (w, bad) in scores.items()])
    return chosen


def build(cur) -> None:
    """Fill the forecast schema created by 08_forecast.sql."""
    origins = load_origins(cur)
    series = {}
    cur.execute("""SELECT origin_id, weeks, revenue, operating_income_adjusted FROM forecast.training_series
                   ORDER BY origin_id, fiscal_year, period_type""")
    for origin_id, *values in cur.fetchall():
        series.setdefault(origin_id, []).append([float(v) for v in values])
    series = {k: np.array(v).T for k, v in series.items()}
    cur.execute("SELECT fiscal_year * 4 + right(period_type, 1)::integer - 1, weeks FROM forecast.calendar")
    weeks = dict(cur.fetchall())
    ahead = lambda origin_id: [weeks[origin_id + h] for h in range(1, HORIZON + 1)]

    chosen: dict[str, str] = {}
    for target in SPEC["targets"]:
        methods = [m for m in SPEC["methods"] if target != "revenue" or m != "revenue_x_margin"]
        for origin in (o for o in origins if o[1] == "backtest"):
            for method in methods:
                store(cur, origin, target, method, series[origin[0]], ahead(origin[0]), chosen.get("revenue"))
        chosen[target] = select(cur, target)

    # Selection is final from here on.
    for origin in (o for o in origins if o[1] != "backtest"):
        for target in SPEC["targets"]:
            methods = [chosen[target]]
            if origin[1] == "holdout" and SPEC["benchmark"] not in methods:
                methods.append(SPEC["benchmark"])
            for method in methods:
                store(cur, origin, target, method, series[origin[0]], ahead(origin[0]), chosen["revenue"])
