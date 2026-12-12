"""Stellar SED fit: effective temperature, radius and luminosity from photometry, plus mass relations.

The photosphere is a PHOENIX model scaled by (R / d)^2 and reddened by a Fitzpatrick (1999) curve. Stars
within 100 pc get no extinction; beyond that the pysed rule applies (Av = distance in kpc, Rv = 3.1).
Fitting uses lmfit; asymmetric errors come from sampling the fit covariance (plus the distance error) and
taking the
16th and 84th percentiles of each fitted or derived quantity.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from lmfit import Parameters, minimize

from avalanchedb.filters.bands import BandResponse
from avalanchedb.sed.phoenix import PhoenixGrid

logger = logging.getLogger(__name__)

SIGMA_SB = 5.670374419e-8  # W / m^2 / K^4
L_SUN_W = 3.828e26
R_SUN_M = 6.957e8
PARSEC_M = 3.0856775814913673e16
NO_EXTINCTION_WITHIN_PC = 100.0
RV = 3.1

STELLAR_MIN_UM = 0.3  # shortward of this, chromospheric / UV excess
STELLAR_MAX_UM = 4.0  # longward of this, disks start to contribute
MIN_STELLAR_POINTS = 4
# Hot dust (young disks, extreme debris disks) adds light in H, Ks and W1, which a fit of the star alone takes
# for starlight. A poor fit is therefore retried up to shorter wavelengths: drop W1; then Ks too; then H too.
NEAR_IR_CUTS_UM = (3.0, 1.9, 1.4)
POOR_FIT_REDUCED_CHI2 = 10.0
EXCESS_RATIO = 1.2  # a retry needs a left-out point at least this far above its model ...
DEFICIT_RATIO = 0.9  # ... and none below this one, so that only excess is ever left out
# A single suspect point (a Gaia band) is left out only while another optical point is there to check it with
OPTICAL_MAX_UM = 1.0
MISSING_ERROR_FRACTION = 0.20  # assumed uncertainty of a flux whose catalog gives no error (e.g. IRAS)
ERROR_FLOOR = 0.03  # photometry errors are never smaller than 3% of the flux (calibration, saturation)
SAMPLES = 2000
# Priors on log g and [Fe/H] for the fit (mean, sigma). Photometry alone barely constrains them and, left
# free, they inflate the errors of Teff and the radius tenfold; these keep the fit physical for a nearby star.
LOGG_PRIOR_SIGMA_GAIA = 0.3  # around the Gaia GSP-Phot log g, when there is one
LOGG_PRIOR = (4.4, 0.5)  # dwarfs and subgiants, when there is no Gaia value
FEH_PRIOR = (0.0, 0.3)  # solar neighbourhood


@dataclass
class Photometer:
    """Photometry as arrays: wavelength (micron), flux and error (Jy), upper-limit flag."""

    wave_um: np.ndarray
    flux_jy: np.ndarray
    err_jy: np.ndarray
    is_limit: np.ndarray
    # per point: the band's filter response, or None to compare the model at the point's wavelength
    responses: list[BandResponse | None] | None = None
    missing_filters: tuple[str, ...] = ()  # fitted bands that have no filter (set on the whole data set)

    def select(self, mask: np.ndarray) -> "Photometer":
        responses = None
        if self.responses is not None:
            responses = [self.responses[i] for i in np.flatnonzero(mask)]
        return Photometer(
            self.wave_um[mask], self.flux_jy[mask], self.err_jy[mask], self.is_limit[mask], responses
        )

    def evaluate(self, model: Callable[[np.ndarray], np.ndarray]) -> np.ndarray:
        """What the instrument would report at each point for `model` (wavelength in micron -> Jy).

        Points with a filter response get the model integrated over the band, as the catalog defines its
        flux; the others get the model at the point's wavelength. The model is called once.
        """
        if not self.responses or all(r is None for r in self.responses):
            return np.asarray(model(self.wave_um), dtype=float)
        grids = [r.wave_um for r in self.responses if r is not None]
        values = np.asarray(model(np.concatenate([self.wave_um, *grids])), dtype=float)
        result = values[: len(self.wave_um)].copy()
        start = len(self.wave_um)
        for i, response in enumerate(self.responses):
            if response is not None:
                stop = start + len(response.wave_um)
                result[i] = response.apply(values[start:stop])
                start = stop
        return result


@dataclass
class Quantity:
    """A value with positive lower and upper 1-sigma errors (None when not determined)."""

    value: float
    err_lo: float | None = None
    err_hi: float | None = None


@dataclass
class StellarFit:
    teff: Quantity
    radius_rsun: Quantity
    luminosity_lsun: Quantity
    chi2: float
    dof: int
    n_points: int
    av: float
    model_grid: str
    logg: Quantity = field(default_factory=lambda: Quantity(4.5))  # log10 g in cgs, from the model grid
    feh: Quantity = field(default_factory=lambda: Quantity(0.0))  # [Fe/H] = the grid's [M/H]
    luminosity_samples: np.ndarray = field(repr=False, default_factory=lambda: np.array([]))
    flux_at: "callable" = field(repr=False, default=None)  # wavelength (micron) -> best-fit stellar flux (Jy)
    max_um: float = (
        STELLAR_MAX_UM  # longest wavelength fitted; shorter when near-infrared excess was left out
    )
    left_out: tuple[int, ...] = ()  # positions in the photometry of single points left out


def extinction_av(distance_pc: float) -> float:
    """Visual extinction assumed for a star: none within 100 pc, else 1 mag per kpc (the pysed rule)."""
    return 0.0 if distance_pc <= NO_EXTINCTION_WITHIN_PC else distance_pc / 1000.0


def reddening_factor(wave_um: np.ndarray, av: float) -> np.ndarray:
    """Multiplicative flux factor 10^(-0.4 A_lambda) from a Fitzpatrick (1999) curve.

    The curve is defined for 0.1-3.3 micron; longward of that the extinction is taken as zero (it is below 4%
    of Av there) and shortward of it the 0.1 micron value is used.
    """
    wave = np.asarray(wave_um, dtype=float)
    if av <= 0:
        return np.ones_like(wave)
    from dust_extinction.parameter_averages import F99

    model = F99(Rv=RV)
    x = 1.0 / np.clip(wave, 0.1, None)  # inverse micron
    inside = (x >= 0.3) & (x <= 10.0)
    a_lambda = np.zeros_like(wave)
    a_lambda[inside] = av * model.evaluate(x[inside], RV)
    return 10 ** (-0.4 * a_lambda)


def effective_errors(flux: np.ndarray, err: np.ndarray, floor: float = ERROR_FLOOR) -> np.ndarray:
    """Errors with the calibration floor applied; a flux without an error counts as 20% uncertain."""
    err = np.where(np.isfinite(err) & (err > 0), err, MISSING_ERROR_FRACTION * flux)
    return np.maximum(err, floor * flux)


def sample_covariance(
    mean: list[float], covar: np.ndarray | None, rng: np.random.Generator
) -> np.ndarray | None:
    """Draws from a normal distribution with the fit's covariance, or None when there is no usable covariance.

    A covariance that is not quite positive semi-definite (common when a parameter sits on a bound) is
    repaired by clipping its negative eigenvalues to zero.
    """
    if covar is None or not np.all(np.isfinite(covar)):
        return None
    symmetric = (covar + covar.T) / 2
    values, vectors = np.linalg.eigh(symmetric)
    repaired = (vectors * np.clip(values, 0.0, None)) @ vectors.T
    return rng.multivariate_normal(mean, repaired, SAMPLES, check_valid="ignore")


def percentile_errors(value: float, samples: np.ndarray) -> Quantity:
    """`value` with lower/upper errors from the 16th and 84th percentiles of `samples` (never negative)."""
    samples = samples[np.isfinite(samples)]
    if len(samples) < 20:
        return Quantity(value)
    low, high = np.percentile(samples, [16, 84])
    return Quantity(value, max(value - low, 0.0), max(high - value, 0.0))


def stellar_luminosity_lsun(radius_rsun: np.ndarray, teff: np.ndarray) -> np.ndarray:
    """L = 4 pi R^2 sigma Teff^4 in solar luminosities."""
    return 4 * np.pi * (radius_rsun * R_SUN_M) ** 2 * SIGMA_SB * np.asarray(teff, dtype=float) ** 4 / L_SUN_W


def _model_flux(
    grid: PhoenixGrid, wave_um: np.ndarray, teff: float, radius_rsun: float, distance_pc: float,
    logg: float, mh: float, av: float,
) -> np.ndarray:  # fmt: skip
    solid = (radius_rsun * R_SUN_M / (distance_pc * PARSEC_M)) ** 2
    return grid.surface_flux_jy(wave_um, teff, logg, mh) * solid * reddening_factor(wave_um, av)


def fit_star(
    phot: Photometer,
    distance_pc: float,
    grid: PhoenixGrid,
    *,
    distance_err_pc: float | None = None,
    teff_start: float | None = None,
    logg: float = 4.5,
    mh: float = 0.0,
    fit_surface: bool = True,
    logg_prior: tuple[float, float] | None = None,
    mh_prior: tuple[float, float] | None = None,
    max_um: float = STELLAR_MAX_UM,
) -> StellarFit:
    """Fit Teff, radius, log g and [Fe/H] to the photometry from 0.3 micron to `max_um` (limits excluded).

    The start temperature is the best node of the grid (each with its best scale) unless `teff_start` is
    given; `logg` and `mh` are the start values of log g and [Fe/H] (the Gaia log g is a good start). Both are
    fitted within the grid's range, between its nodes, unless `fit_surface` is False or the grid has a single
    node on that axis. Photometry constrains them weakly, so their errors are wide and a fit that reaches the
    edge of the grid has no error on that side. `logg_prior` and `mh_prior` are (mean, sigma) Gaussian priors
    that pull the fitted value towards the mean; with a prior the errors are those of the combined fit. Raises
    ValueError when fewer than four usable points are available.
    """
    keep = (phot.wave_um >= STELLAR_MIN_UM) & (phot.wave_um <= max_um) & ~phot.is_limit & (phot.flux_jy > 0)
    data = phot.select(keep)
    if len(data.wave_um) < MIN_STELLAR_POINTS:
        raise ValueError(
            f"only {len(data.wave_um)} photometry points between 0.3 and {max_um:g} micron; "
            f"need {MIN_STELLAR_POINTS}"
        )
    sigma = effective_errors(data.flux_jy, data.err_jy)
    av = extinction_av(distance_pc)
    logg = float(np.clip(logg, grid.logg[0], grid.logg[-1]))
    mh = float(np.clip(mh, grid.mh[0], grid.mh[-1]))

    def chi2_for_node(teff: float) -> tuple[float, float]:
        shape = data.evaluate(  # per solar radius
            lambda wave: _model_flux(grid, wave, teff, 1.0, distance_pc, logg, mh, av)
        )
        scale = np.sum(data.flux_jy * shape / sigma**2) / np.sum(shape**2 / sigma**2)  # best (R/Rsun)^2
        return float(np.sum(((data.flux_jy - scale * shape) / sigma) ** 2)), float(np.sqrt(max(scale, 1e-12)))

    if teff_start is None:
        scores = [(chi2_for_node(t)[0], t) for t in grid.teff]
        teff_start = min(scores)[1]
    radius_start = chi2_for_node(teff_start)[1]

    params = Parameters()
    params.add("teff", value=teff_start, min=float(grid.teff[0]), max=float(grid.teff[-1]))
    params.add("radius", value=radius_start, min=0.02, max=1000.0)
    for name, value, axis in (("logg", logg, grid.logg), ("mh", mh, grid.mh)):
        if fit_surface and len(axis) > 1:
            params.add(name, value=value, min=float(axis[0]), max=float(axis[-1]))
        else:  # a one-node axis (or a fixed surface): the start value stays, with no bounds to violate
            params.add(name, value=value, vary=False)

    def model_for(p: Parameters, wave_um: np.ndarray) -> np.ndarray:
        return _model_flux(
            grid, wave_um, p["teff"].value, p["radius"].value, distance_pc, p["logg"].value, p["mh"].value, av
        )

    def data_residual(p: Parameters) -> np.ndarray:
        return (data.flux_jy - data.evaluate(lambda wave: model_for(p, wave))) / sigma

    def residual(p: Parameters) -> np.ndarray:
        extra = [
            (p[name].value - prior[0]) / prior[1]
            for name, prior in (("logg", logg_prior), ("mh", mh_prior))
            if prior is not None and p[name].vary
        ]  # a Gaussian prior is one more residual
        return np.append(data_residual(p), extra)

    result = minimize(residual, params)
    fitted = result.params
    teff, radius = fitted["teff"].value, fitted["radius"].value
    best_logg, best_mh = fitted["logg"].value, fitted["mh"].value
    luminosity = float(stellar_luminosity_lsun(radius, teff))

    # draws from the covariance of the parameters that were fitted (in lmfit's order)
    rng = np.random.default_rng(0)
    names = list(result.var_names)
    sampled = sample_covariance([fitted[n].value for n in names], result.covar, rng)
    draws = {n: np.full(SAMPLES, fitted[n].value) for n in ("teff", "radius", "logg", "mh")}
    if sampled is not None:
        for column, name in enumerate(names):
            draws[name] = sampled[:, column]
    draws["teff"] = np.clip(draws["teff"], grid.teff[0], grid.teff[-1])
    draws["radius"] = np.abs(draws["radius"])
    draws["logg"] = np.clip(draws["logg"], grid.logg[0], grid.logg[-1])
    draws["mh"] = np.clip(draws["mh"], grid.mh[0], grid.mh[-1])
    # R follows from the angular size and the distance, so the distance error widens R and L
    distance_draws = np.full(SAMPLES, distance_pc)
    if distance_err_pc:
        distance_draws = np.abs(rng.normal(distance_pc, distance_err_pc, SAMPLES))
    radii = draws["radius"] * distance_draws / distance_pc
    luminosities = stellar_luminosity_lsun(radii, draws["teff"])

    def surface_quantity(name: str, value: float) -> Quantity:
        if name not in names or sampled is None:  # not fitted, or no usable covariance: no error to give
            return Quantity(value)
        return percentile_errors(value, draws[name])

    def flux_at(wave_um: np.ndarray) -> np.ndarray:
        return model_for(fitted, np.asarray(wave_um, dtype=float))

    return StellarFit(
        teff=percentile_errors(teff, draws["teff"]),
        radius_rsun=percentile_errors(radius, radii),
        luminosity_lsun=percentile_errors(luminosity, luminosities),
        chi2=float(np.sum(data_residual(fitted) ** 2)),  # the data only, not the priors
        dof=max(len(data.wave_um) - len(names), 1),
        n_points=len(data.wave_um),
        av=av,
        model_grid=grid.describe(best_logg, best_mh),
        logg=surface_quantity("logg", best_logg),
        feh=surface_quantity("mh", best_mh),
        luminosity_samples=luminosities,
        flux_at=flux_at,
        max_um=max_um,
    )


def _without_one_suspect(
    phot: Photometer, distance_pc: float, grid: PhoenixGrid, suspects: np.ndarray, full_reduced: float,
    **options: object,
) -> StellarFit | None:  # fmt: skip
    """The best fit that leaves out one suspect point and is good (and halves chi2), or None."""
    optical = (phot.wave_um >= STELLAR_MIN_UM) & (phot.wave_um < OPTICAL_MAX_UM) & ~phot.is_limit
    if not (optical & ~suspects).any():  # nothing independent to say which of the suspects is wrong
        return None
    best: tuple[float, StellarFit] | None = None
    for index in np.flatnonzero(suspects & optical):
        keep = np.arange(len(phot.wave_um)) != index
        try:
            trial = fit_star(phot.select(keep), distance_pc, grid, **options)
        except ValueError:  # too few points left
            continue
        reduced = trial.chi2 / trial.dof
        good = reduced <= POOR_FIT_REDUCED_CHI2 and reduced < full_reduced / 2
        if good and (best is None or reduced < best[0]):
            trial.left_out = (int(index),)
            best = (reduced, trial)
    return None if best is None else best[1]


def fit_star_without_bad_points(
    phot: Photometer,
    distance_pc: float,
    grid: PhoenixGrid,
    *,
    suspects: np.ndarray | None = None,
    compilation: np.ndarray | None = None,
    **options: object,
) -> StellarFit:
    """`fit_star`, retried without points that do not belong to the star when the full fit is poor.

    Only a fit with a reduced chi2 above `POOR_FIT_REDUCED_CHI2` is retried. First, all `compilation` points
    (a mask: Ducati's photometry, which can be of a whole binary or simply wrong) are left out together, if
    the fit is good without them. Then one `suspects` point (a
    mask over `phot`: the Gaia bands, which can be wrong for close pairs and bright stars) is left out, if
    that alone gives a good fit. Otherwise the longest near-infrared bands are left out when they carry excess
    over the star: every point left out must lie above its model or close to it, at least one well above, and
    the reduced chi2 must halve; the longest cut that gives a good fit wins, else the best accepted one.
    `options` are those of `fit_star`.
    """
    full = fit_star(phot, distance_pc, grid, **options)
    full_reduced = full.chi2 / full.dof
    if full_reduced <= POOR_FIT_REDUCED_CHI2:
        return full
    if compilation is not None and compilation.any():
        try:
            trial = fit_star(phot.select(~compilation), distance_pc, grid, **options)
        except ValueError:  # nothing else to fit
            pass
        else:
            if trial.chi2 / trial.dof <= min(POOR_FIT_REDUCED_CHI2, full_reduced / 2):
                trial.left_out = tuple(int(i) for i in np.flatnonzero(compilation))
                return trial
    if suspects is not None:
        single = _without_one_suspect(phot, distance_pc, grid, suspects, full_reduced, **options)
        if single is not None:
            return single
    accepted: list[tuple[float, StellarFit]] = []
    for cut in NEAR_IR_CUTS_UM:
        left_out = (
            (phot.wave_um > cut) & (phot.wave_um <= STELLAR_MAX_UM) & ~phot.is_limit & (phot.flux_jy > 0)
        )
        if not left_out.any():
            continue
        try:
            trial = fit_star(phot, distance_pc, grid, max_um=cut, **options)
        except ValueError:  # too few points left
            continue
        data = phot.select(left_out)
        ratio = data.flux_jy / data.evaluate(trial.flux_at)
        reduced = trial.chi2 / trial.dof
        if ratio.min() >= DEFICIT_RATIO and ratio.max() >= EXCESS_RATIO and reduced < full_reduced / 2:
            if reduced <= POOR_FIT_REDUCED_CHI2:
                return trial
            accepted.append((reduced, trial))
    return min(accepted, key=lambda pair: pair[0])[1] if accepted else full


def bad_w2_position(bands: list[str], phot: Photometer, fit: StellarFit) -> int | None:
    """Where WISE W2 is in the photometry when it should not be used, else None.

    Only for a poor fit (reduced chi2 above `POOR_FIT_REDUCED_CHI2`, or one that had to leave points out)
    whose W1 is too bright. Dust excess grows with wavelength, so W2 is taken to be wrong when it lies much
    further above the star than W3 does. `bands` names the points of `phot`, in order.
    """
    poor = fit.max_um < STELLAR_MAX_UM or fit.left_out or fit.chi2 / fit.dof > POOR_FIT_REDUCED_CHI2
    wise = ("WISE.W1", "WISE.W2", "WISE.W3")
    if not poor or not all(band in bands for band in wise):
        return None
    w1, w2, w3 = (bands.index(band) for band in wise)
    if phot.is_limit[[w1, w2, w3]].any():
        return None
    ratio = phot.flux_jy / phot.evaluate(fit.flux_at)
    bad = ratio[w1] >= EXCESS_RATIO and ratio[w2] >= EXCESS_RATIO and ratio[w2] >= EXCESS_RATIO * ratio[w3]
    return w2 if bad else None


# --- mass ---


def main_sequence_mass(luminosity_lsun: np.ndarray) -> np.ndarray:
    """Mass (solar) of a main-sequence star from its luminosity (inverts Salaris & Cassisi 2005).

    L = 0.23 M^2.3 (M < 0.43), M^4 (0.43 <= M < 2), 1.4 M^3.5 (2 <= M < 55), 32000 M (M >= 55).
    """
    lum = np.atleast_1d(np.asarray(luminosity_lsun, dtype=float))
    mass = np.empty_like(lum)
    low, mid_high = 0.23 * 0.43**2.3, 2.0**4  # luminosity at the segment boundaries (0.43 and 2 Msun)
    top = 1.4 * 55.0**3.5
    mass[lum < low] = (lum[lum < low] / 0.23) ** (1 / 2.3)
    sel = (lum >= low) & (lum < mid_high)
    mass[sel] = lum[sel] ** 0.25
    sel = (lum >= mid_high) & (lum < top)
    mass[sel] = (lum[sel] / 1.4) ** (1 / 3.5)
    mass[lum >= top] = lum[lum >= top] / 32000.0
    return mass
