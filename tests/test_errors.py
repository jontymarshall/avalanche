import numpy as np

from stardb.sed.errors import ShapeParameter, error_draws

X = np.array([10.0, 20.0, 40.0, 80.0, 160.0])


def power_law(shape: dict[str, float]) -> np.ndarray:
    return np.array([(X / 40.0) ** shape["index"]])


def test_a_parameter_the_data_do_not_constrain_is_held_and_does_not_spoil_the_others() -> None:
    excess = 2.0 * (X / 40.0) ** -1.0
    parameters = {"index": ShapeParameter(-1.0, -4.0, 2.0), "unused": ShapeParameter(5.0, 0.0, 10.0)}
    draws = error_draws(
        parameters, np.array([2.0]), power_law, excess, excess * 0.05, X > 0, 1.0,
        np.random.default_rng(0), 500,
    )  # fmt: skip
    assert draws.unconstrained == ("unused",)
    assert np.all(draws.shape["unused"] == 5.0)
    assert 0.005 < np.std(draws.shape["index"]) < 0.1
    assert 0.02 < np.std(draws.amplitudes[:, 0]) < 0.2  # about 2 +- 0.05, not orders of magnitude


def test_a_component_with_no_signal_gets_a_small_upper_range_not_an_unbounded_one() -> None:
    def two(shape: dict[str, float]) -> np.ndarray:
        return np.array([(X / 40.0) ** shape["index"], np.where(X < 15.0, 1.0, 1e-6)])

    excess = 2.0 * (X / 40.0) ** -1.0
    excess[0] = 8.0
    draws = error_draws(
        {"index": ShapeParameter(-1.0, -4.0, 2.0)}, np.array([2.0, 0.0]), two, excess, excess * 0.05,
        X > 0, 1.0, np.random.default_rng(0), 500,
    )  # fmt: skip
    assert np.all(draws.amplitudes >= 0.0)
    assert np.percentile(draws.amplitudes[:, 1], 84) < 1.0
