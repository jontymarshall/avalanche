"""Uncertainties of a disk fit: draws of its parameters that stay inside what the data allow.

A disk model is a sum of components, each an amplitude (solid angle or dust mass) times a shape
set by a few other parameters. Drawing every parameter from the fit's covariance goes badly wrong
for that: a parameter the data do not constrain has an enormous variance that spoils the draws of
all the others, and clipping each draw to its bounds on its own pairs, say, the hottest
temperature with the largest amplitude (fractional luminosities of 10^9 resulted). So here:

- the shape parameters are drawn from their covariance; one the data cannot constrain is held at
  its best value (and gets no error), and a draw outside the allowed range is thrown away;
- the amplitudes are solved from the data for each drawn shape (they are linear), plus their own
  noise, and are never negative.
"""

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

# A shape parameter whose 1-sigma uncertainty exceeds its whole allowed range is not constrained at all.
UNCONSTRAINED_FRACTION = 1.0
STEP_FRACTION = 1e-5  # of the allowed range, for the numerical derivatives
MIN_ACCEPTED = 50  # fewer draws inside the bounds than this: no errors on the shape

Shape = dict[str, float]
# A fractional luminosity above 1 means dust brighter than its star: errors reaching there say nothing.
UNPHYSICAL_NOTE = "no error for the luminosity or mass: the data allow more than the star's own luminosity"


@dataclass
class ShapeParameter:
    """A fitted parameter other than an amplitude: its best value and allowed range."""

    value: float
    low: float
    high: float


@dataclass
class ErrorDraws:
    shape: dict[str, np.ndarray]  # one array of draws per shape parameter
    amplitudes: np.ndarray  # (draws, components), never negative
    unconstrained: tuple[str, ...]  # shape parameters held at their best value


def beyond_the_star(value: float, draws: np.ndarray) -> bool:
    """True if a fractional luminosity's upper error (84th percentile of `draws`) is above 1."""
    return bool(max(value, np.percentile(draws, 84)) > 1.0)


def _solve(units: np.ndarray, excess: np.ndarray, sigma: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Weighted least-squares amplitudes of the `units` (components x points), and their covariance.

    Columns are scaled to unit length first, so a component that barely reaches the data keeps a large but
    finite uncertainty."""
    design = (units / sigma).T
    norms = np.linalg.norm(design, axis=0)
    norms = np.where(norms > 0, norms, np.inf)
    scaled = design / norms
    covariance = np.linalg.pinv(scaled.T @ scaled)
    amplitudes = covariance @ (scaled.T @ (excess / sigma))
    return amplitudes / norms, covariance / np.outer(norms, norms)


def error_draws(
    parameters: dict[str, ShapeParameter],
    amplitudes: np.ndarray,
    unit_models: Callable[[Shape], np.ndarray],
    excess: np.ndarray,
    sigma: np.ndarray,
    detected: np.ndarray,
    reduced_chi2: float,
    rng: np.random.Generator,
    count: int,
    priors: Callable[[Shape], np.ndarray] | None = None,
) -> ErrorDraws:
    """`count` draws of a fit's shape parameters and amplitudes.

    `unit_models(shape)` gives each component's flux in every band for an amplitude of 1; `amplitudes` are the
    best-fit values in the same units. Upper limits (`detected` False) do not enter. `priors(shape)` are the
    residuals of any priors on the shape. Like lmfit, the data's errors are scaled by the reduced chi squared.
    """
    best = {name: p.value for name, p in parameters.items()}

    def residual(shape: Shape, amplitude: np.ndarray) -> np.ndarray:
        data = ((excess - amplitude @ unit_models(shape)) / sigma)[detected]
        return data if priors is None else np.append(data, priors(shape))

    # derivatives of the residuals: first by each amplitude (linear), then by each shape parameter
    at_best = residual(best, amplitudes)
    extra = 0 if priors is None else len(priors(best))
    units = unit_models(best)
    columns = [np.append(-(unit / sigma)[detected], np.zeros(extra)) for unit in units]
    names = list(parameters)
    for name in names:
        p = parameters[name]
        step = STEP_FRACTION * (p.high - p.low)
        if p.value + step > p.high:
            step = -step
        columns.append((residual({**best, name: p.value + step}, amplitudes) - at_best) / step)
    jacobian = np.array(columns).T

    # a poor fit widens the data's errors (reduced chi squared), as lmfit does, but never the priors'
    weights = np.ones(len(at_best))
    weights[: len(at_best) - extra] = 1.0 / np.sqrt(max(reduced_chi2, 1e-12))

    def shape_covariance(free: list[str]) -> np.ndarray:
        used = jacobian[:, list(range(len(units))) + [len(units) + names.index(n) for n in free]]
        used = used * weights[:, None]
        norms = np.linalg.norm(used, axis=0)
        norms = np.where(norms > 0, norms, np.inf)
        scaled = used / norms
        values, vectors = np.linalg.eigh(scaled.T @ scaled)
        inverse = (vectors / np.maximum(values, 1e-12)) @ vectors.T
        return (inverse / np.outer(norms, norms))[len(units) :, len(units) :]

    # hold, one at a time, the parameter furthest from being constrained
    free = [
        n for n in names if np.linalg.norm(jacobian[:, len(units) + names.index(n)]) > 0
    ]  # a parameter the model does not depend on at all is held at once
    covariance = np.zeros((0, 0))
    while free:
        covariance = shape_covariance(free)
        widths = np.array([parameters[n].high - parameters[n].low for n in free])
        spread = np.sqrt(np.abs(np.diag(covariance))) / widths
        if np.max(spread) <= UNCONSTRAINED_FRACTION:
            break
        free.pop(int(np.argmax(spread)))

    shape = {n: np.full(count, best[n]) for n in names}
    accepted_names = free
    if free:
        draws = rng.multivariate_normal([best[n] for n in free], covariance, count * 4, check_valid="ignore")
        low = np.array([parameters[n].low for n in free])
        high = np.array([parameters[n].high for n in free])
        inside = draws[np.all((draws >= low) & (draws <= high), axis=1)]
        if len(inside) >= MIN_ACCEPTED:
            inside = np.resize(inside, (count, len(free)))
            for column, name in enumerate(free):
                shape[name] = inside[:, column]
        else:
            accepted_names = []

    solved = np.zeros((count, len(units)))
    noise = rng.standard_normal((count, len(units)))
    for i in range(count):
        units_i = unit_models({n: shape[n][i] for n in names})
        value, cov = _solve(units_i[:, detected], excess[detected], sigma[detected])
        solved[i] = value + noise[i] * np.sqrt(np.abs(np.diag(cov)) * reduced_chi2)
    held = tuple(n for n in names if n not in accepted_names)
    return ErrorDraws(shape=shape, amplitudes=np.maximum(solved, 0.0), unconstrained=held)
