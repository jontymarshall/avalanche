"""Disk SED fits with the artefact radiative transfer model, for the assumed-radius and resolved-radius belts.

A single temperature at the belt radius cannot reproduce a real belt, whose small grains are hotter than a
blackbody there and whose size distribution sets the slope at long wavelengths. artefact
(https://github.com/jontymarshall/artefact, Marshall et al. 2023) computes the thermal emission of dust in the
optically thin limit: Mie absorption efficiencies of astronomical silicate grains, the temperature each grain
size reaches at each radius of the belt (heating by the star's own spectrum balanced against re-emission), and
the emission summed over a belt of rings. This module drives it in three steps.

    build_basis      artefact's own code runs once per star and belt, for one unit of every grain size
    disc_flux_jy     any size distribution is then a weighted sum of those spectra (so fitting is fast)
    fit_disk_dust    lmfit finds the dust mass, the size exponent q and the smallest grain size

The size distribution is dn/da ~ a^q between `amin` and 3 mm (Dohnanyi's collisional cascade is q = -3.5), the
same q as artefact 0.0.7 and later (0.1.0 is the version in uv.lock). Scattered light is left out (it is
faint beyond 4 micron, where the disk is fitted). The belt is a uniform-density annulus of the given radius
and width.

q and the smallest size are weakly constrained by photometry, so the fit has Gaussian priors, as the stellar
fit has for log g: q = -3.5 +- 0.5, and log10(amin) around the radiation blow-out size of the star (about
0.8 (L / Lsun)^0.75 micron for silicate, taking M ~ L^0.25) +- 0.5 dex. Read their errors against the priors.
"""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from lmfit import Parameters, minimize
from scipy.interpolate import interp1d

from avalanchedb.sed.disk import (
    GAMMA,
    GAMMA_ERR,
    L_SUN_W,
    LIGHT_SPEED,
    PARSEC_M,
    R0_AU,
    R0_ERR_AU,
    DiskFit,
    DiskInputs,
    InnerBelt,
    _excess,
    assumed_radius_au,
    has_excess,
)
from avalanchedb.sed.errors import UNPHYSICAL_NOTE, ShapeParameter, beyond_the_star, error_draws
from avalanchedb.sed.stellar import SAMPLES, Quantity, percentile_errors, reddening_factor

logger = logging.getLogger(__name__)

# miepython's compiled (numba) code is off by default: Mie takes a minute without it, 0.3 s with
os.environ.setdefault("MIEPYTHON_USE_JIT", "1")

OPTICAL_CONSTANTS = Path(__file__).resolve().parents[3] / "config" / "optical_constants" / "astrosil"
DENSITY_G_CM3 = 3.3  # grain density of astronomical silicate (artefact's default)
GRAIN_MIN_UM, GRAIN_MAX_UM = 0.1, 3000.0  # grain sizes in the basis; amax of every fit is the upper edge
N_GRAINS = 67  # about 15 sizes per decade: the emission is interpolated between them
N_RINGS = 15  # annuli across the belt
WAVE_MIN_UM, WAVE_MAX_UM, N_WAVES = 0.1, 3000.0, 301
SIZE_INTEGRAL_POINTS = 96  # points of the size integral for a given amin
DEFAULT_WIDTH_OVER_RADIUS = 0.7  # belt width / radius when unresolved: the median of the REASONS belts (58)
MAX_WIDTH_OVER_RADIUS = 1.8  # keeps the inner edge outside 0.1 of the radius
Q_PRIOR = (-3.5, 0.5)  # dn/da ~ a^q
AMIN_PRIOR_DEX = 0.5
M_EARTH_KG = 5.9722e24
UM_M = 1e-6
FITS_FIXED_MIN_POINTS = 3
INNER_MIN_POINTS = 8  # detections beyond 4 micron needed to try an inner belt (it adds two parameters)
INNER_BIC_IMPROVEMENT = 10.0  # decrease of the BIC needed to keep it
INNER_PEAK_MAX_UM = 40.0  # the inner belt's start mass comes from the largest residual shortward of this
INNER_RINGS = 5  # annuli across an inner belt (fewer than the main belt: it is narrow and only interpolated)
N_INNER_RADII = 7  # radii (log-spaced) at which artefact is run; the inner belt's flux is interpolated
WAVE_UM = np.geomspace(WAVE_MIN_UM, WAVE_MAX_UM, N_WAVES)


_QABS: dict[tuple, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}  # Mie efficiencies, once per grain grid


MIN_ARTEFACT_VERSION = (0, 0, 7)  # 0.0.7 fixed the size exponent and the emission scale factor


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(".")[:3] if part.isdigit())


class DustModelError(RuntimeError):
    """artefact could not model this star and belt (for example no dust temperature solution)."""


@dataclass
class DustBasis:
    """artefact's emission for one grain of every size in a belt, to be weighted by a size distribution."""

    wave_um: np.ndarray
    grain_um: np.ndarray
    emission_jy: (
        np.ndarray
    )  # (grain, wavelength): flux density in Jy of the whole belt per grain of that size
    temperature_k: np.ndarray  # per grain size, averaged over the belt's rings
    power: np.ndarray  # per grain size: the integral of the emission over frequency, W m^-2
    belt_radius_au: float
    belt_width_au: float
    distance_pc: float
    _log_grain: np.ndarray = field(init=False, repr=False)
    _emission: interp1d = field(init=False, repr=False)
    _temperature: interp1d = field(init=False, repr=False)
    _power: interp1d = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._log_grain = np.log(self.grain_um)
        self._emission = interp1d(self._log_grain, self.emission_jy, axis=0)
        self._temperature = interp1d(self._log_grain, self.temperature_k)
        self._power = interp1d(self._log_grain, self.power)


def belt_geometry(radius_au: float, width_au: float | None) -> tuple[float, float]:
    """(inner edge, outer edge) in au of a belt; an unknown width is DEFAULT_WIDTH_OVER_RADIUS * radius."""
    width = width_au or DEFAULT_WIDTH_OVER_RADIUS * radius_au
    width = min(width, MAX_WIDTH_OVER_RADIUS * radius_au)
    return radius_au - width / 2, radius_au + width / 2


def build_basis(
    star_flux_jy: np.ndarray,
    *,
    teff_k: float,
    radius_rsun: float,
    luminosity_lsun: float,
    distance_pc: float,
    belt_radius_au: float,
    belt_width_au: float | None,
    n_grains: int = N_GRAINS,
    n_rings: int = N_RINGS,
    wave_um: np.ndarray = WAVE_UM,
) -> DustBasis:
    """Run artefact for one grain of each size in the belt.

    `star_flux_jy` is the star's spectrum at the distance, without reddening, on `wave_um`. artefact finds the
    Mie efficiencies and the grain temperatures; it is told there is one grain of each size, so what
    comes back
    for each size is the emission per grain. Raises DustModelError if it cannot solve a temperature.
    """
    import artefact  # imported here: it compiles with numba on first use

    if _version(artefact.__version__) < MIN_ARTEFACT_VERSION:
        raise ImportError(
            f"artefact {artefact.__version__} is too old: before 0.0.7 its emission did not conserve energy "
            "(run `uv lock --upgrade-package artefact`)"
        )

    inner, outer = belt_geometry(belt_radius_au, belt_width_au)
    model = artefact.RTModel()
    model.parameters.update(
        composition=str(OPTICAL_CONSTANTS), density=DENSITY_G_CM3, amin=GRAIN_MIN_UM, amax=GRAIN_MAX_UM,
        ngrain=n_grains, q=0.0, mdust=1.0, lmin=float(wave_um[0]), lmax=float(wave_um[-1]), nwav=len(wave_um),
        stype="spectrum", lstar=luminosity_lsun, rstar=radius_rsun, tstar=teff_k, dstar=distance_pc,
        dtype="onepl", nring=n_rings, rin=inner, rout=outer, alpha_out=0.0,
    )  # fmt: skip
    model.make_dust()
    model.ng = np.ones(n_grains)
    model.sed_wave = np.asarray(wave_um, dtype=float)
    # artefact keeps the star as F_lambda x 1e29 until flam_to_fnu turns it into mJy
    model.sed_star = np.asarray(star_flux_jy, dtype=float) * 1e3 * LIGHT_SPEED / (model.sed_wave * UM_M) ** 2
    model._in_fnu = False
    model.read_optical_constants()
    model.make_disc()
    model.calculate_surface_density()
    key = (n_grains, len(wave_um), float(wave_um[0]), float(wave_um[-1]))
    if key not in _QABS:  # the efficiencies depend on the grains and the wavelengths, not on the star or belt
        model.calculate_qabs()
        _QABS[key] = (model.qext, model.qsca, model.qabs)
    model.qext, model.qsca, model.qabs = _QABS[key]
    try:
        model.calculate_dust_emission(mode="full")
    except ValueError as error:
        raise DustModelError(f"no dust temperature solution: {error}") from error
    model.flam_to_fnu()  # the star and every ring's emission, now in mJy
    emission_jy = model.sed_ringe.sum(axis=0) * 1e-3  # per grain of each size, the rings added; mJy -> Jy
    ring_weight = model.scale / np.sum(model.scale)
    temperature = ring_weight @ model.tdust
    frequency = LIGHT_SPEED / (model.sed_wave * UM_M)
    power = np.trapezoid(emission_jy[:, ::-1] * 1e-26, frequency[::-1], axis=1)
    return DustBasis(
        model.sed_wave, model.ag, emission_jy, temperature, power, belt_radius_au,
        outer - inner, distance_pc,
    )  # fmt: skip


def size_weights(basis: DustBasis, q: float, amin_um: float, amax_um: float = GRAIN_MAX_UM):
    """Grain sizes (micron), the weights of a dn/da ~ a^q distribution on them, and the grain mass (kg).

    The weights are trapezoid weights of the number per logarithmic bin, a^(q+1); they are not normalised.
    """
    amin = float(np.clip(amin_um, basis.grain_um[0], amax_um * 0.999))
    log_a = np.linspace(np.log(amin), np.log(amax_um), SIZE_INTEGRAL_POINTS)
    step = np.gradient(log_a)
    sizes = np.exp(log_a)
    weights = step * sizes ** (q + 1.0)
    mass = DENSITY_G_CM3 * 1e3 * (4.0 / 3.0) * np.pi * (sizes * UM_M) ** 3
    return log_a, weights, mass


def disc_flux_jy(
    basis: DustBasis, mass_mearth: float, q: float, amin_um: float, amax_um: float = GRAIN_MAX_UM
) -> np.ndarray:
    """The belt's flux density (Jy, on `basis.wave_um`) for a dust mass in Earth masses, size exponent q
    (dn/da ~ a^q) and grain sizes between `amin_um` and `amax_um`."""
    log_a, weights, mass = size_weights(basis, q, amin_um, amax_um)
    scale = mass_mearth * M_EARTH_KG / np.sum(weights * mass)  # grains per unit weight
    return scale * (weights @ basis._emission(log_a))


def mean_temperature(basis: DustBasis, q: float, amin_um: float, amax_um: float = GRAIN_MAX_UM) -> float:
    """The grain temperature averaged over the belt, weighted by the power each grain size emits (K)."""
    log_a, weights, _ = size_weights(basis, q, amin_um, amax_um)
    emitted = weights * basis._power(log_a)
    return float(np.sum(emitted * basis._temperature(log_a)) / np.sum(emitted))


def fractional_luminosity(basis: DustBasis, flux_jy: np.ndarray, luminosity_lsun: float) -> float:
    """L_dust / L_star from a disc spectrum on the basis wavelengths."""
    frequency = LIGHT_SPEED / (basis.wave_um * UM_M)
    integral = np.trapezoid(flux_jy[::-1] * 1e-26, frequency[::-1])  # W m^-2
    return float(4 * np.pi * (basis.distance_pc * PARSEC_M) ** 2 * integral / (luminosity_lsun * L_SUN_W))


def mass_for_largest_grain(
    mass_mearth: float, q: float, amin_um: float, amax_um: float, new_amax_um: float = GRAIN_MAX_UM
) -> float:
    """The dust mass (Earth masses) the same size distribution holds with grains up to `new_amax_um`.

    The stored mass is for grains up to the fitted `amax_um` (3 mm). The mass of a distribution dn/da ~ a^q is
    proportional to the integral of a^(q+3) da, so the mass for another largest size follows from the fit's q
    and smallest size without a refit. This assumes the extra (or missing) big grains change the millimetre
    flux little, true while the fit is not driven by them; refit the model if that matters.
    """
    if not 0 < amin_um < min(amax_um, new_amax_um) or amax_um <= 0:
        raise ValueError("grain sizes must satisfy 0 < amin < amax")
    power = q + 4.0

    def integral(upper_um: float) -> float:
        if abs(power) < 1e-9:
            return float(np.log(upper_um / amin_um))
        return float((upper_um**power - amin_um**power) / power)

    return mass_mearth * integral(new_amax_um) / integral(amax_um)


def disk_masses_mearth(
    dust_mass: np.ndarray, q: np.ndarray, amin_um: np.ndarray, amax_um: float = GRAIN_MAX_UM
) -> np.ndarray:
    """Total disk mass (Earth masses) for each set of dust mass, size exponent and smallest grain size.

    artefact's `RTModel.calculate_disc_mass`: the dust is extended to 200 km planetesimals with the
    three-slope size distribution of Krivov & Wyatt (2021, Eq. 9). Their law needs a dust slope shallower
    than q = -4; a steeper one gives 0, the limit the law tends to as q approaches -4.
    """
    import artefact  # imported here: it compiles with numba on first use

    model = artefact.RTModel()
    model.parameters.update(amax=amax_um, density=DENSITY_G_CM3)
    sets = np.broadcast_arrays(*np.atleast_1d(dust_mass, q, amin_um))
    masses = np.zeros(sets[0].shape)
    for index, (mass, slope, amin) in enumerate(zip(*sets, strict=True)):
        if slope > -4.0:
            model.parameters.update(q=float(slope), amin=float(amin))
            masses[index] = model.calculate_disc_mass(mdust=float(mass))
    return masses


def disk_mass_quantity(
    dust_mass: float, q: float, amin_um: float, draws: tuple[np.ndarray, np.ndarray, np.ndarray] | None
) -> Quantity:
    """The disk mass of the fitted dust, with errors from the same draws of dust mass, q and smallest size as
    the dust mass errors (none with `draws` None). No value if the fitted q is -4 or steeper."""
    if q <= -4.0:
        return Quantity(None)  # type: ignore[arg-type]
    value = float(disk_masses_mearth(dust_mass, q, amin_um)[0])
    if draws is None:
        return Quantity(value)
    return percentile_errors(value, disk_masses_mearth(*draws))


def blowout_size_um(luminosity_lsun: float) -> float:
    """Approximate radiation blow-out size of compact silicate grains (micron), taking M ~ L^0.25."""
    return 0.8 * luminosity_lsun**0.75


def _model_at(basis: DustBasis, flux_jy: np.ndarray):  # noqa: ANN202
    """The spectrum as a function of wavelength: log-log interpolation, continued beyond the longest basis
    wavelength (3 mm) along the slope of its last two points, since centimetre data (ATCA, VLA) exist; zero
    shortward of the grid."""
    log_wave, log_flux = np.log(basis.wave_um), np.log(np.maximum(flux_jy, 1e-300))
    tail_slope = (log_flux[-1] - log_flux[-2]) / (log_wave[-1] - log_wave[-2])

    def at(wave_um: np.ndarray) -> np.ndarray:
        wave = np.asarray(wave_um, dtype=float)
        log_w = np.log(np.clip(wave, basis.wave_um[0], None))
        values = np.exp(
            np.interp(log_w, log_wave, log_flux) + tail_slope * np.maximum(log_w - log_wave[-1], 0.0)
        )
        return np.where(wave >= basis.wave_um[0], values, 0.0)

    return at


def inner_radius_range(luminosity_lsun: float, outer_radius_au: float) -> tuple[float, float] | None:
    """(log10 of the smallest, of the largest) radius in au tried for an inner belt; None if no room.

    The smallest is half sqrt(L) au (0.2 au at least), where grains of a few micron stay below sublimation;
    the largest is 0.6 of the main belt's radius."""
    low = max(0.5 * luminosity_lsun**0.5, 0.2)
    high = 0.6 * outer_radius_au
    if high < 2 * low:
        return None
    return float(np.log10(low)), float(np.log10(high))


@dataclass
class InnerBelts:
    """artefact's grain spectra for belts at a grid of radii, interpolated to any radius between them."""

    radii: np.ndarray
    bases: list[DustBasis]

    @classmethod
    def build(
        cls,
        star_flux_jy: np.ndarray,
        inputs: DiskInputs,
        log_range: tuple[float, float],
        *,
        n_grains: int,
        n_rings: int,
    ) -> "InnerBelts":
        radii = 10 ** np.linspace(log_range[0], log_range[1], N_INNER_RADII)
        bases = [
            build_basis(
                star_flux_jy, teff_k=inputs.star_teff_k, radius_rsun=inputs.star_radius_rsun,  # type: ignore[arg-type]
                luminosity_lsun=inputs.luminosity_lsun, distance_pc=inputs.distance_pc,
                belt_radius_au=float(r), belt_width_au=None, n_grains=n_grains, n_rings=n_rings,
            )
            for r in radii
        ]  # fmt: skip
        return cls(radii, bases)

    def _between(self, log_r: float) -> tuple[int, float]:
        position = float(np.interp(log_r, np.log10(self.radii), np.arange(len(self.radii))))
        low = min(int(position), len(self.radii) - 2)
        return low, position - low

    def flux(self, mass_mearth: float, log_r: float, q: float, amin_um: float) -> np.ndarray:
        """The belt's flux density (Jy) at radius 10**log_r: the two nearest radii, log-interpolated."""
        low, weight = self._between(log_r)
        near = disc_flux_jy(self.bases[low], mass_mearth, q, amin_um)
        far = disc_flux_jy(self.bases[low + 1], mass_mearth, q, amin_um)
        return np.exp(
            (1 - weight) * np.log(np.maximum(near, 1e-300)) + weight * np.log(np.maximum(far, 1e-300))
        )

    def temperature(self, q: float, amin_um: float, log_r: float) -> float:
        low, weight = self._between(log_r)
        return (1 - weight) * mean_temperature(self.bases[low], q, amin_um) + weight * mean_temperature(
            self.bases[low + 1], q, amin_um
        )


def fit_disk_dust(
    inputs: DiskInputs,
    kind: str,
    *,
    radius_au: Quantity | None = None,
    width_au: float | None = None,
    r0: tuple[float, float] = (R0_AU, R0_ERR_AU),
    gamma: tuple[float, float] = (GAMMA, GAMMA_ERR),
    n_grains: int = N_GRAINS,
    n_rings: int = N_RINGS,
    inner_belt: bool = True,
) -> DiskFit:
    """The artefact dust fit of an "assumed_radius" or "resolved_radius" belt.

    The belt radius is R0 L^gamma (assumed) or `radius_au` (resolved; "no_radius" without one), with the given
    width or, unresolved, DEFAULT_WIDTH_OVER_RADIUS of the radius. The dust mass, size exponent and smallest
    grain size are fitted to the excess over the star at 4 micron and beyond, with the priors in the module
    docstring; upper limits count against the model only where it exceeds them. Errors are 16th and 84th
    percentiles of draws from the fit covariance (and, for the mass, the distance). With `inner_belt` False
    only the one main belt is fitted.
    """
    if kind not in ("assumed_radius", "resolved_radius"):
        raise ValueError(f"the dust model has no fit kind {kind!r}")
    far, star, sigma = _excess(inputs)
    if len(far.wave_um) < FITS_FIXED_MIN_POINTS:
        return DiskFit(kind, "no_data", f"only {len(far.wave_um)} photometry points beyond 4 micron")
    if not has_excess(inputs):
        return DiskFit(kind, "no_excess", "no band at or beyond 12 micron is 3 sigma above the stellar model")
    luminosity, distance = inputs.luminosity_lsun, inputs.distance_pc
    if kind == "assumed_radius":
        radius = Quantity(float(assumed_radius_au(luminosity, r0[0], gamma[0])))
        width = None
    else:
        if radius_au is None:
            return DiskFit(kind, "no_radius", "no resolved radius is known for this disk")
        radius, width = radius_au, width_au
    if inputs.star_teff_k is None or inputs.star_radius_rsun is None:
        return DiskFit(kind, "failed", "the dust model needs the star's temperature and radius")

    wave = WAVE_UM
    star_reddened = np.asarray(inputs.star_flux_at(wave), dtype=float)  # type: ignore[operator]
    star_unreddened = star_reddened / reddening_factor(
        wave, inputs.star_av
    )  # the dust sees the star unreddened
    try:
        basis = build_basis(
            star_unreddened, teff_k=inputs.star_teff_k, radius_rsun=inputs.star_radius_rsun,
            luminosity_lsun=luminosity, distance_pc=distance, belt_radius_au=radius.value,
            belt_width_au=width, n_grains=n_grains, n_rings=n_rings,
        )  # fmt: skip
    except DustModelError as error:
        return DiskFit(kind, "failed", str(error)[:300])

    excess = far.flux_jy - star
    limit_room = np.maximum(far.flux_jy - star, 0.0)
    log_amin_prior = (float(np.log10(blowout_size_um(luminosity))), AMIN_PRIOR_DEX)
    belts: list[InnerBelts] = []  # filled only when a second belt is tried

    def outer_flux(p: Parameters) -> np.ndarray:
        return disc_flux_jy(basis, 10 ** p["log_mass"].value, p["q"].value, 10 ** p["log_amin"].value)

    def inner_flux(p: Parameters) -> np.ndarray:
        mass, log_r = 10 ** p["log_mass_in"].value, p["log_r_in"].value
        return belts[0].flux(mass, log_r, p["q"].value, 10 ** p["log_amin"].value)

    def total_flux(p: Parameters) -> np.ndarray:
        return outer_flux(p) + inner_flux(p) if "log_mass_in" in p else outer_flux(p)

    def band_model(p: Parameters) -> np.ndarray:
        return far.evaluate(_model_at(basis, total_flux(p)))

    def residual(p: Parameters) -> np.ndarray:
        model = band_model(p)
        res = (excess - model) / sigma
        over = np.maximum(model - limit_room, 0.0) / np.maximum(far.flux_jy / 3.0, 1e-30)
        data = np.where(far.is_limit, over, res)
        priors = [
            (p["q"].value - Q_PRIOR[0]) / Q_PRIOR[1],
            (p["log_amin"].value - log_amin_prior[0]) / log_amin_prior[1],
        ]
        return np.append(data, priors)

    def chi2_of(result: object) -> float:
        return float(np.sum(result.residual**2))  # type: ignore[attr-defined]

    best = None
    for q_start in (-3.5, -4.0, -3.0):
        for log_amin_start in (log_amin_prior[0], 0.0, 1.0):
            params = Parameters()
            params.add("log_mass", value=-3.0, min=-12.0, max=3.0)
            params.add("q", value=q_start, min=-5.0, max=-2.0)
            params.add("log_amin", value=log_amin_start, min=-1.0, max=2.0)
            peak = int(np.argmax(excess / sigma))
            unit = float(
                band_model(params)[peak]
            )  # the flux of 1e-3 Earth masses at the best-constrained band
            if unit > 0 and excess[peak] > 0:
                params["log_mass"].set(value=float(np.clip(-3.0 + np.log10(excess[peak] / unit), -12.0, 3.0)))
            result = minimize(residual, params)
            if best is None or chi2_of(result) < chi2_of(best):
                best = result

    # a second, inner belt (free radius and mass, the same grains) is kept only if the BIC improves by 10
    inner_gain = 0.0
    r_in_range = inner_radius_range(luminosity, radius.value)
    if inner_belt and int(np.sum(~far.is_limit)) >= INNER_MIN_POINTS and r_in_range is not None:
        try:
            belts.append(
                InnerBelts.build(
                    star_unreddened, inputs, r_in_range, n_grains=n_grains, n_rings=min(n_rings, INNER_RINGS)
                )
            )
        except DustModelError as error:
            logger.warning("no inner belt tried: %s", error)
        if belts:
            joint = None
            for start in belts[0].radii[1:-1:2]:
                params = best.params.copy()  # type: ignore[union-attr]
                params.add("log_mass_in", value=-6.0, min=-12.0, max=1.0)
                params.add("log_r_in", value=float(np.log10(start)), min=r_in_range[0], max=r_in_range[1])
                outer_only = far.evaluate(_model_at(basis, outer_flux(params)))
                left = excess - outer_only
                near = (far.wave_um < INNER_PEAK_MAX_UM) & ~far.is_limit & (left > 0)
                if np.any(near):
                    index = int(np.argmax(np.where(near, left / sigma, -np.inf)))
                    unit = float(band_model(params)[index] - outer_only[index])
                    if unit > 0:
                        guess = -6.0 + np.log10(left[index] / unit)
                        params["log_mass_in"].set(value=float(np.clip(guess, -12.0, 1.0)))
                result = minimize(residual, params)
                if joint is None or chi2_of(result) < chi2_of(joint):
                    joint = result
            gain = chi2_of(best) - chi2_of(joint) - 2.0 * np.log(len(far.wave_um))
            if joint is not None and gain >= INNER_BIC_IMPROVEMENT:
                best, inner_gain = joint, float(gain)
    has_inner = inner_gain > 0.0

    fitted = best.params  # type: ignore[union-attr]
    log_mass, q, log_amin = fitted["log_mass"].value, fitted["q"].value, fitted["log_amin"].value
    amin = 10**log_amin

    rng = np.random.default_rng(2)
    amplitude_names = ["log_mass"] + (["log_mass_in"] if has_inner else [])
    shape_names = [n for n in best.var_names if n not in amplitude_names]  # type: ignore[union-attr]

    def unit_models(shape: dict[str, float]) -> np.ndarray:
        """Each belt's flux in every band for one Earth mass of dust."""
        amin_i = 10 ** shape["log_amin"]
        units = [far.evaluate(_model_at(basis, disc_flux_jy(basis, 1.0, shape["q"], amin_i)))]
        if has_inner:
            warm = belts[0].flux(1.0, shape["log_r_in"], shape["q"], amin_i)
            units.append(far.evaluate(_model_at(basis, warm)))
        return np.array(units)

    spread = error_draws(
        {n: ShapeParameter(fitted[n].value, fitted[n].min, fitted[n].max) for n in shape_names},
        np.array([10 ** fitted[n].value for n in amplitude_names]),
        unit_models,
        excess,
        sigma,
        ~far.is_limit,
        float(best.redchi),  # type: ignore[union-attr]
        rng,
        SAMPLES,
        priors=lambda shape: np.array(
            [
                (shape["q"] - Q_PRIOR[0]) / Q_PRIOR[1],
                (shape["log_amin"] - log_amin_prior[0]) / log_amin_prior[1],
            ]
        ),
    )
    draws = {n: np.full(SAMPLES, fitted[n].value) for n in fitted}
    draws.update(spread.shape)
    for column, name in enumerate(amplitude_names):
        draws[name] = np.log10(np.maximum(spread.amplitudes[:, column], 1e-30))
    unknown = set(spread.unconstrained)
    distance_draws = np.full(SAMPLES, distance)
    if inputs.distance_err_pc:
        distance_draws = np.abs(rng.normal(distance, inputs.distance_err_pc, SAMPLES))
    distance_factor = (distance_draws / distance) ** 2
    mass_draws = 10 ** draws["log_mass"] * distance_factor
    flux = outer_flux(fitted)
    thinned = range(0, SAMPLES, 10)

    def draw_flux(i: int) -> np.ndarray:
        return disc_flux_jy(basis, 10 ** draws["log_mass"][i], draws["q"][i], 10 ** draws["log_amin"][i])

    f_draws = np.array([fractional_luminosity(basis, draw_flux(i), luminosity) for i in thinned])
    t_draws = np.array([mean_temperature(basis, draws["q"][i], 10 ** draws["log_amin"][i]) for i in thinned])
    if kind == "assumed_radius":
        radius_draws = assumed_radius_au(
            np.resize(inputs.luminosity_samples, SAMPLES) if len(inputs.luminosity_samples) else luminosity,
            rng.normal(r0[0], r0[1], SAMPLES), rng.normal(gamma[0], gamma[1], SAMPLES),
        )  # fmt: skip
        radius_quantity = percentile_errors(radius.value, np.atleast_1d(radius_draws))
    else:
        radius_quantity = radius

    inner = None
    inner_model = np.zeros_like(flux)
    if has_inner:
        belt = belts[0]
        log_r = fitted["log_r_in"].value
        inner_model = inner_flux(fitted)

        def draw_inner(i: int) -> np.ndarray:
            return belt.flux(
                10 ** draws["log_mass_in"][i], draws["log_r_in"][i], draws["q"][i], 10 ** draws["log_amin"][i]
            )

        inner = InnerBelt(
            temperature_k=percentile_errors(
                belt.temperature(q, amin, log_r),
                np.array(
                    [
                        belt.temperature(draws["q"][i], 10 ** draws["log_amin"][i], draws["log_r_in"][i])
                        for i in thinned
                    ]
                ),
            ),
            radius_au=Quantity(10**log_r)
            if "log_r_in" in unknown
            else percentile_errors(10**log_r, 10 ** draws["log_r_in"]),
            width_au=DEFAULT_WIDTH_OVER_RADIUS * 10**log_r,
            fractional_luminosity=percentile_errors(
                fractional_luminosity(basis, inner_model, luminosity),
                np.array([fractional_luminosity(basis, draw_inner(i), luminosity) for i in thinned]),
            ),
            dust_mass_mearth=percentile_errors(
                10 ** fitted["log_mass_in"].value, 10 ** draws["log_mass_in"] * distance_factor
            ),
            disk_mass_mearth=disk_mass_quantity(
                10 ** fitted["log_mass_in"].value,
                q,
                amin,
                (10 ** draws["log_mass_in"] * distance_factor, draws["q"], 10 ** draws["log_amin"]),
            ),
            bic_improvement=inner_gain,
        )

    n_free = len(best.var_names)  # type: ignore[union-attr]
    model_at = _model_at(basis, total_flux(fitted))
    chi2 = float(np.sum(((excess - far.evaluate(model_at)) / sigma)[~far.is_limit] ** 2))
    belt_width = basis.belt_width_au
    origin = "assumed" if kind == "assumed_radius" else "resolved"
    shape = "observed width" if width else f"width {DEFAULT_WIDTH_OVER_RADIUS:.2f} R assumed"
    extra = f"; plus an inner belt at {inner.radius_au.value:.1f} au" if inner else ""
    f_value = fractional_luminosity(basis, flux, luminosity)
    meaningless = beyond_the_star(f_value, f_draws)
    extra += f"; {UNPHYSICAL_NOTE}" if meaningless else ""
    extra += "; no disk mass: q is -4 or steeper" if q <= -4.0 else ""
    disk_mass = disk_mass_quantity(
        10**log_mass, q, amin,
        None if meaningless else (mass_draws, draws["q"], 10 ** draws["log_amin"]),
    )  # fmt: skip
    return DiskFit(
        kind=kind,
        status="ok",
        message=(
            f"artefact astrosil, dn/da ~ a^q; {origin} belt at {radius.value:.0f} au, {shape} "
            f"({belt_width:.0f} au); priors q {Q_PRIOR[0]} +- {Q_PRIOR[1]}, "
            f"a_min blow-out +- {AMIN_PRIOR_DEX} dex{extra}"
        ),
        n_points=len(far.wave_um),
        chi2=chi2,
        dof=max(int(np.sum(~far.is_limit)) - n_free, 1),
        temperature_k=percentile_errors(mean_temperature(basis, q, amin), t_draws),
        radius_au=radius_quantity,
        fractional_luminosity=Quantity(f_value) if meaningless else percentile_errors(f_value, f_draws),
        dust_mass_mearth=Quantity(10**log_mass)
        if meaningless
        else percentile_errors(10**log_mass, mass_draws),
        disk_mass_mearth=disk_mass,
        size_exponent=percentile_errors(q, draws["q"]),
        amin_um=percentile_errors(amin, 10 ** draws["log_amin"]),
        amax_um=GRAIN_MAX_UM,
        width_au=belt_width,
        model="artefact",
        inner=inner,
        model_wave_um=wave,
        model_flux_jy=flux,
        model_inner_flux_jy=inner_model,
    )
