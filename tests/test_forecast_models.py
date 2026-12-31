"""Models, validity rules and the selection rule. No database needed."""

import numpy as np
import pytest

from adobe_fpa import forecast
from adobe_fpa.forecast import InvalidForecast, choose, predict
from adobe_fpa.forecast_spec import SPEC_HASH

T = np.arange(24)
SEASON = np.array([-0.03, 0.0, 0.01, 0.02])
GROWING = np.exp(5 + 0.02 * T + SEASON[T % 4])
NEXT_YEAR = np.exp(5 + 0.02 * np.arange(24, 28) + SEASON)


def test_specification_is_frozen():
    """Fails if anyone edits the specification: a change is a new experiment and needs a deliberate decision."""
    assert SPEC_HASH == "60640b442e2e35ddf35c42fd397d02b7ec8b8a8ce4c94b41be8687acfecefb0b"


@pytest.mark.parametrize("method, tolerance", [("log_trend_seasonal", 1e-9), ("seasonal_growth", 1e-9), ("damped_ets", 0.02)])
def test_known_growth_and_seasonality_are_recovered(method, tolerance):
    assert np.allclose(predict(method, GROWING), NEXT_YEAR, rtol=tolerance)


def test_benchmark_repeats_the_last_year():
    assert np.array_equal(predict("seasonal_naive", GROWING), GROWING[-4:])


@pytest.mark.parametrize("method", list(forecast.DIRECT))
def test_insufficient_history_is_refused(method):
    with pytest.raises(InvalidForecast, match="insufficient history: 11"):
        predict(method, GROWING[:11])
    predict(method, GROWING[:12])


@pytest.mark.parametrize("bad", [0.0, -5.0, np.nan])
def test_unusable_history_is_refused(bad):
    y = GROWING.copy()
    y[3] = bad
    with pytest.raises(InvalidForecast, match="missing, zero or negative"):
        predict("damped_ets", y)


def test_ets_non_convergence_is_refused(monkeypatch):
    original = forecast.ExponentialSmoothing.fit

    def one_iteration(self, **kwargs):
        return original(self, minimize_kwargs={"options": {"maxiter": 1}}, **kwargs)

    monkeypatch.setattr(forecast.ExponentialSmoothing, "fit", one_iteration)
    noisy = GROWING * np.exp(np.random.default_rng(1).normal(0, 0.03, 24))
    with pytest.raises(InvalidForecast, match="did not converge"):
        predict("damped_ets", noisy)


def test_unstable_seasonal_estimates_are_refused():
    forecast.check_seasonal(np.tile(SEASON, 3))
    with pytest.raises(InvalidForecast, match="unstable"):
        forecast.check_seasonal(np.concatenate([SEASON, SEASON + [0.12, 0, 0, -0.12]]))
    with pytest.raises(InvalidForecast, match="too large"):
        forecast.check_seasonal(np.tile([-0.3, 0.1, 0.1, 0.1], 2))
    with pytest.raises(InvalidForecast, match="not finite"):
        forecast.check_seasonal(np.array([np.nan] * 8))


@pytest.mark.parametrize("scores, expected", [
    ({"seasonal_naive": (0.10, 0), "seasonal_growth": (0.050, 0), "damped_ets": (0.040, 0)}, "damped_ets"),
    ({"seasonal_naive": (0.10, 0), "seasonal_growth": (0.042, 0), "damped_ets": (0.040, 0)}, "seasonal_growth"),
    ({"seasonal_naive": (0.10, 0), "seasonal_growth": (0.050, 0), "damped_ets": (0.040, 1)}, "seasonal_growth"),
    ({"seasonal_naive": (0.03, 0), "seasonal_growth": (0.050, 0), "damped_ets": (0.040, 0)}, "seasonal_naive"),
    ({"seasonal_naive": (0.10, 0), "seasonal_growth": (None, 13), "damped_ets": (0.040, 0)}, "damped_ets"),
])
def test_selection_rule(scores, expected):
    chosen, reasons = choose(scores)
    assert chosen == expected
    assert set(reasons) == set(scores) and reasons[chosen].startswith("selected")
