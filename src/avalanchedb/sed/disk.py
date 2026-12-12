"""Disk SED fit: a modified blackbody fitted to the flux left over after the stellar model is subtracted.

Three fits are made for every disk, differing in what fixes the dust temperature (see
`avalanchedb.models.SedFit`):

    free              temperature fitted; radius is the blackbody radius R_bb = (278.3 / T)^2 sqrt(L) au
    assumed_radius    temperature from R = R0 (L / Lsun)^gamma (Matra et al. 2025: R0 = 92 +- 6 au,
                      gamma = 0.14 +- 0.03)
    resolved_radius   temperature from the spatially resolved radius, when one exists

with T = 278.3 K * L^0.25 / sqrt(R / au) for blackbody grains. The emission is Omega * B_nu(T), times
(lambda0 / lambda)^beta beyond lambda0. Fitting uses lmfit; errors are percentiles of draws from the fit
covariance together with the errors on the stellar luminosity, the radius and the distance.

Each fit may add a second, warmer blackbody (free temperature and amplitude), fitted jointly with the cold
component. It is kept only when it improves the Bayesian information criterion by WARM_BIC_IMPROVEMENT and is
clearly warmer than the cold component; the fixed-radius fits need it most, because their cold temperature
cannot move to follow warm emission at 10-30 micron.
"""

import logging
from dataclasses import dataclass, field

import numpy as np
from lmfit import Parameters, minimize

from avalanchedb.sed.errors import UNPHYSICAL_NOTE, ShapeParameter, beyond_the_star, error_draws
from avalanchedb.sed.stellar import (
    L_SUN_W,
    PARSEC_M,
    SAMPLES,
    STELLAR_MAX_UM,
    Photometer,
    Quantity,
    effective_errors,
    percentile_errors,
)

logger = logging.getLogger(__name__)

PLANCK = 6.62607015e-34
BOLTZMANN = 1.380649e-23
LIGHT_SPEED = 2.99792458e8
EARTH_MASS_KG = 5.9722e24
AU_PER_BLACKBODY = 278.3  # K au^0.5 L^-0.25: T = 278.3 L^0.25 / sqrt(R)

# Radius-luminosity relation of the REASONS belts (Matra et al. 2025): R = R0 * L**gamma, in au
R0_AU, R0_ERR_AU = 92.0, 6.0
GAMMA, GAMMA_ERR = 0.14, 0.03

DEFAULT_LAMBDA0_UM, DEFAULT_BETA = 100.0, 1.0  # used when the data cannot constrain the shape
KAPPA_850_CM2_G = 1.7  # dust opacity at 850 micron (Pollack et al. 1994; Dent et al. 2000)
MIN_LONG_POINTS = 2  # detections beyond 100 micron needed to fit lambda0 and beta
MIN_FREE_SHAPE_POINTS = 5
EXCESS_MIN_UM = 12.0  # an excess must be seen at or beyond this wavelength ...
EXCESS_MIN_SIGMA = 3.0  # ... at this significance for a disk to be fitted
MASS_MIN_UM = 800.0  # dust mass needs a measurement at millimetre wavelengths
CALIBRATION_FLOOR = 0.05
WARM_MIN_POINTS = 8  # detections beyond 4 micron needed to try a second component (it adds two parameters)
WARM_TEMPERATURE_RANGE_K = (50.0, 500.0)
WARM_MIN_TEMPERATURE_RATIO = 1.3  # warm over cold temperature, or it is not a distinct second component
WARM_BIC_IMPROVEMENT = 10.0  # decrease of the BIC needed to keep the second component

TEMPERATURE_RANGE_K = (8.0, 400.0)  # of the modified blackbody, before the Wien limit raises the bottom
WIEN_UM_K = 2897.8  # Wien's displacement law: peak wavelength (micron) x temperature (K)

KINDS = ("free", "assumed_radius", "resolved_radius")


def planck_nu(wave_um: np.ndarray, temperature: float) -> np.ndarray:
    """Planck B_nu in W / m^2 / Hz / sr."""
    wave_m = np.asarray(wave_um, dtype=float) * 1e-6
    frequency = LIGHT_SPEED / wave_m
    exponent = np.minimum(PLANCK * frequency / (BOLTZMANN * temperature), 700.0)
    return 2 * PLANCK * frequency**3 / LIGHT_SPEED**2 / np.expm1(exponent)


def modified_blackbody_jy(
    wave_um: np.ndarray, temperature: float, log_omega: float, lambda0: float, beta: float
) -> np.ndarray:
    """Disk flux density in Jy: Omega * B_nu(T), falling as (lambda0 / lambda)^beta beyond lambda0."""
    wave = np.asarray(wave_um, dtype=float)
    shape = np.where(wave > lambda0, (lambda0 / wave) ** beta, 1.0)
    return 10**log_omega * planck_nu(wave, temperature) * shape * 1e26


def warm_blackbody_jy(wave_um: np.ndarray, temperature: float, log_omega: float) -> np.ndarray:
    """A plain blackbody component in Jy: Omega * B_nu(T)."""
    return 10**log_omega * planck_nu(np.asarray(wave_um, dtype=float), temperature) * 1e26


def blackbody_temperature(radius_au: np.ndarray, luminosity_lsun: np.ndarray) -> np.ndarray:
    """Equilibrium temperature of blackbody grains at `radius_au` from a star: 278.3 K L^0.25 / sqrt(R)."""
    return AU_PER_BLACKBODY * np.asarray(luminosity_lsun) ** 0.25 / np.sqrt(radius_au)


def blackbody_radius_au(temperature: np.ndarray, luminosity_lsun: np.ndarray) -> np.ndarray:
    """R_bb = (278.3 / T)^2 sqrt(L) in au (Wyatt 2008)."""
    return (AU_PER_BLACKBODY / np.asarray(temperature)) ** 2 * np.sqrt(luminosity_lsun)


def assumed_radius_au(luminosity_lsun: np.ndarray, r0: float = R0_AU, gamma: float = GAMMA) -> np.ndarray:
    """The size-luminosity relation R = R0 * L^gamma (au)."""
    return r0 * np.asarray(luminosity_lsun) ** gamma


def best_log_omega(phot: Photometer, excess: np.ndarray, sigma: np.ndarray, temperature: float,
                   lambda0: float, beta: float) -> float:  # fmt: skip
    """The amplitude that best fits `excess` (weighted least squares) for a given temperature and shape.

    `phot` holds the bands the excess was measured in: the model is integrated over each band's filter."""
    unit = phot.evaluate(lambda wave: modified_blackbody_jy(wave, temperature, 0.0, lambda0, beta))
    omega = np.sum(unit * excess / sigma**2) / max(np.sum(unit**2 / sigma**2), 1e-300)
    return float(np.log10(max(omega, 1e-30)))


def dust_luminosity_lsun(
    distance_pc: float, temperature: float, log_omega: float, lambda0: float, beta: float
) -> float:
    """Integrated disk luminosity 4 pi d^2 * integral(F_nu dnu), in solar luminosities."""
    wave = np.logspace(0.0, 3.8, 600)  # 1 micron to 6 mm
    flux_si = modified_blackbody_jy(wave, temperature, log_omega, lambda0, beta) * 1e-26  # W / m^2 / Hz
    frequency = LIGHT_SPEED / (wave * 1e-6)
    integral = np.trapezoid(flux_si[::-1], frequency[::-1])  # frequency ascending
    return float(4 * np.pi * (distance_pc * PARSEC_M) ** 2 * integral / L_SUN_W)


def dust_mass_mearth(
    flux_jy: float, wave_um: float, distance_pc: float, temperature: float, beta: float
) -> float:
    """Optically thin dust mass M = F d^2 / (kappa B_nu(T)); kappa = 1.7 cm^2/g (850 micron / lambda)^beta."""
    kappa = KAPPA_850_CM2_G * 0.1 * (850.0 / wave_um) ** beta  # m^2 / kg
    mass_kg = flux_jy * 1e-26 * (distance_pc * PARSEC_M) ** 2 / (kappa * planck_nu(wave_um, temperature))
    return float(mass_kg / EARTH_MASS_KG)


@dataclass
class WarmComponent:
    """The second, warmer blackbody of a disk fit (the radius is its blackbody radius)."""

    temperature_k: Quantity
    radius_au: Quantity
    fractional_luminosity: Quantity
    bic_improvement: float


@dataclass
class InnerBelt:
    """The inner belt of an artefact dust fit: the main belt's grains, its own radius and mass."""

    temperature_k: Quantity
    radius_au: Quantity
    width_au: float
    fractional_luminosity: Quantity
    dust_mass_mearth: Quantity
    bic_improvement: float
    disk_mass_mearth: Quantity | None = None


@dataclass
class DiskFit:
    kind: str
    status: str  # "ok", "no_excess", "no_data", "failed"
    message: str = ""
    n_points: int = 0
    chi2: float | None = None
    dof: int | None = None
    shape_free: bool = False
    temperature_k: Quantity | None = None
    radius_au: Quantity | None = None
    fractional_luminosity: Quantity | None = None
    dust_mass_mearth: Quantity | None = None
    disk_mass_mearth: Quantity | None = None  # dust model only: extrapolated to planetesimals
    lambda0_um: Quantity | None = None
    beta: Quantity | None = None
    warm: WarmComponent | None = None
    size_exponent: Quantity | None = None  # the artefact dust model: q in dn/da ~ a^q
    amin_um: Quantity | None = None
    amax_um: float | None = None
    width_au: float | None = None
    model: str | None = None  # "artefact" for the dust model, None for a modified blackbody
    inner: InnerBelt | None = None  # a second belt inside the main one (dust model only)
    model_wave_um: np.ndarray = field(repr=False, default_factory=lambda: np.array([]))
    model_flux_jy: np.ndarray = field(repr=False, default_factory=lambda: np.array([]))
    model_warm_flux_jy: np.ndarray = field(repr=False, default_factory=lambda: np.array([]))
    model_inner_flux_jy: np.ndarray = field(repr=False, default_factory=lambda: np.array([]))


@dataclass
class DiskInputs:
    """Everything a disk fit needs from the star."""

    phot: Photometer
    star_flux_at: object  # callable: wavelength (micron) -> stellar flux (Jy)
    distance_pc: float
    distance_err_pc: float | None
    luminosity_lsun: float
    luminosity_samples: np.ndarray
    star_teff_k: float | None = None  # the dust model heats grains with the star's spectrum and needs these
    star_radius_rsun: float | None = None
    star_av: float = 0.0  # extinction already in `star_flux_at`


def _excess(inputs: DiskInputs) -> tuple[Photometer, np.ndarray, np.ndarray]:
    """Photometry beyond the stellar window, the stellar flux there, and the effective errors."""
    far = inputs.phot.select((inputs.phot.wave_um > STELLAR_MAX_UM) & (inputs.phot.flux_jy > 0))
    star = far.evaluate(inputs.star_flux_at)  # type: ignore[arg-type]
    return far, star, effective_errors(far.flux_jy, far.err_jy, CALIBRATION_FLOOR)


def has_excess(inputs: DiskInputs) -> bool:
    """True if some band at or beyond 12 micron lies at least 3 sigma above the stellar model."""
    far, star, sigma = _excess(inputs)
    mask = (far.wave_um >= EXCESS_MIN_UM) & ~far.is_limit
    return bool(np.any(((far.flux_jy - star)[mask] / sigma[mask]) >= EXCESS_MIN_SIGMA))


def wien_limit(inputs: DiskInputs) -> tuple[float, float]:
    """(lowest temperature in K, wavelength in micron) allowed for the fitted modified blackbody.

    The wavelength is that of the longest detection at least 3 sigma above the stellar model, and the
    temperature is the one Wien's law gives it, T = 2898 / wavelength. Data that stop short of a colder
    disk's peak cannot measure it, and a fit left free there runs off to a very cold, impossibly luminous
    disk. Needs `has_excess(inputs)`.
    """
    far, star, sigma = _excess(inputs)
    significant = ~far.is_limit & ((far.flux_jy - star) / sigma >= EXCESS_MIN_SIGMA)
    longest = float(far.wave_um[significant].max())
    return max(WIEN_UM_K / longest, TEMPERATURE_RANGE_K[0]), longest


def fit_disk(
    inputs: DiskInputs,
    kind: str,
    *,
    radius_au: Quantity | None = None,
    r0: tuple[float, float] = (R0_AU, R0_ERR_AU),
    gamma: tuple[float, float] = (GAMMA, GAMMA_ERR),
) -> DiskFit:
    """One disk fit of the given `kind`. `radius_au` is required for "resolved_radius"."""
    far, star, sigma = _excess(inputs)
    if len(far.wave_um) < 3:
        return DiskFit(kind, "no_data", f"only {len(far.wave_um)} photometry points beyond 4 micron")
    if not has_excess(inputs):
        return DiskFit(kind, "no_excess", "no band at or beyond 12 micron is 3 sigma above the stellar model")

    luminosity, distance = inputs.luminosity_lsun, inputs.distance_pc
    limit_sigma = 3.0
    excess = far.flux_jy - star
    n_long = int(np.sum((far.wave_um >= 100.0) & ~far.is_limit))
    shape_free = n_long >= MIN_LONG_POINTS and int(np.sum(~far.is_limit)) >= MIN_FREE_SHAPE_POINTS

    fixed_temperature: float | None = None
    if kind == "assumed_radius":
        radius = float(assumed_radius_au(luminosity, r0[0], gamma[0]))
        fixed_temperature = float(blackbody_temperature(radius, luminosity))
    elif kind == "resolved_radius":
        if radius_au is None:
            return DiskFit(kind, "no_radius", "no resolved radius is known for this disk")
        radius = radius_au.value
        fixed_temperature = float(blackbody_temperature(radius, luminosity))
    elif kind != "free":
        raise ValueError(f"unknown fit kind {kind!r}")

    def residual(p: Parameters) -> np.ndarray:
        model = far.evaluate(
            lambda wave: modified_blackbody_jy(
                wave, p["temperature"].value, p["log_omega"].value, p["lambda0"].value, p["beta"].value
            )
        )
        if "warm_temperature" in p:
            model = model + far.evaluate(
                lambda wave: warm_blackbody_jy(wave, p["warm_temperature"].value, p["warm_log_omega"].value)
            )
        res = (excess - model) / sigma
        # an upper limit only counts against the model when the model exceeds it
        limit_room = np.maximum(far.flux_jy - star, 0.0)
        over = np.maximum(model - limit_room, 0.0) / np.maximum(far.flux_jy / limit_sigma, 1e-30)
        return np.where(far.is_limit, over, res)

    # a fixed temperature comes from a radius, so only a fitted one is limited
    low, high = TEMPERATURE_RANGE_K
    limit_um = 0.0
    if fixed_temperature is None:
        low, limit_um = wien_limit(inputs)

    def run(start_temperature: float) -> object:
        params = Parameters()
        params.add("temperature", value=start_temperature, min=low, max=high, vary=fixed_temperature is None)
        params.add("log_omega", value=-12.0, min=-20.0, max=-5.0)
        params.add("lambda0", value=DEFAULT_LAMBDA0_UM, min=10.0, max=1000.0, vary=shape_free)
        params.add("beta", value=DEFAULT_BETA, min=0.0, max=3.0, vary=shape_free)
        # start the amplitude so the model roughly matches the brightest excess
        peak = int(np.argmax(excess / sigma))
        unit = far.select(np.arange(len(far.wave_um)) == peak).evaluate(
            lambda wave: modified_blackbody_jy(wave, start_temperature, 0.0, DEFAULT_LAMBDA0_UM, DEFAULT_BETA)
        )[0]
        params["log_omega"].set(value=float(np.clip(np.log10(max(excess[peak], 1e-9) / unit), -20, -5)))
        return minimize(residual, params)

    if fixed_temperature is not None:
        starts = [fixed_temperature]
    else:
        starts = sorted({min(max(t, low * 1.05), high) for t in (30.0, 60.0, 100.0, 150.0, 250.0)})
    fits = [run(t) for t in starts]
    best = min(fits, key=lambda r: float(np.sum(r.residual**2)))  # type: ignore[attr-defined]

    def run_with_warm(single: object, warm_start: float) -> object:
        params = single.params.copy()  # type: ignore[attr-defined]
        low, high = WARM_TEMPERATURE_RANGE_K
        params.add("warm_temperature", value=warm_start, min=low, max=high)
        params.add("warm_log_omega", value=-14.0, min=-22.0, max=-5.0)
        # start the amplitude from the largest mid-infrared residual of the single-component fit
        left = excess - far.evaluate(
            lambda wave: modified_blackbody_jy(
                wave, params["temperature"].value, params["log_omega"].value, params["lambda0"].value,
                params["beta"].value,
            )
        )  # fmt: skip
        usable = (far.wave_um < 40.0) & ~far.is_limit
        if np.any(usable):
            index = int(np.argmax(np.where(usable, left, -np.inf)))
            unit = float(
                far.select(np.arange(len(far.wave_um)) == index).evaluate(
                    lambda wave: warm_blackbody_jy(wave, warm_start, 0.0)
                )[0]
            )
            if left[index] > 0:
                params["warm_log_omega"].set(value=float(np.clip(np.log10(left[index] / unit), -22, -5)))
        return minimize(residual, params)

    def chi2_of(result: object) -> float:
        return float(np.sum(result.residual**2))  # type: ignore[attr-defined]

    bic_gain = 0.0
    if int(np.sum(~far.is_limit)) >= WARM_MIN_POINTS:
        joint = min((run_with_warm(best, t) for t in (80.0, 120.0, 200.0, 300.0)), key=chi2_of)
        gain = chi2_of(best) - chi2_of(joint) - 2.0 * np.log(len(far.wave_um))
        jp = joint.params  # type: ignore[attr-defined]
        distinct = jp["warm_temperature"].value >= WARM_MIN_TEMPERATURE_RATIO * jp["temperature"].value
        if gain >= WARM_BIC_IMPROVEMENT and distinct:
            best, bic_gain = joint, float(gain)
    has_warm = bic_gain > 0.0
    p = best.params  # type: ignore[attr-defined]
    temperature = p["temperature"].value
    log_omega, lambda0, beta = p["log_omega"].value, p["lambda0"].value, p["beta"].value
    chi2 = float(np.sum(best.residual**2))  # type: ignore[attr-defined]
    n_free = sum(par.vary for par in p.values())
    dof = max(len(far.wave_um) - n_free, 1)

    # derived values at the best fit
    r_value = float(blackbody_radius_au(temperature, luminosity)) if kind == "free" else float(radius)
    f_d = dust_luminosity_lsun(distance, temperature, log_omega, lambda0, beta) / luminosity
    mm = (far.wave_um >= MASS_MIN_UM) & ~far.is_limit
    mass_wave = float(far.wave_um[mm].max()) if np.any(mm) else None

    def mass_for(t: float, lo: float, l0: float, b: float, d: float) -> float:
        flux = float(modified_blackbody_jy(np.array([mass_wave]), t, lo, l0, b)[0])
        return dust_mass_mearth(flux, mass_wave, d, t, b)  # type: ignore[arg-type]

    mass_value = mass_for(temperature, log_omega, lambda0, beta, distance) if mass_wave else None

    # errors: draw the shape parameters and solve the amplitudes for each (`avalanchedb.sed.errors`), and draw
    # the star / radius quantities from theirs
    rng = np.random.default_rng(1)

    def unit_models(shape: dict[str, float]) -> np.ndarray:
        value = {name: shape.get(name, p[name].value) for name in p}
        units = [
            far.evaluate(
                lambda wave: modified_blackbody_jy(
                    wave, value["temperature"], 0.0, value["lambda0"], value["beta"]
                )
            )
        ]
        if has_warm:
            units.append(far.evaluate(lambda wave: warm_blackbody_jy(wave, value["warm_temperature"], 0.0)))
        return np.array(units)

    amplitude_names = ["log_omega"] + (["warm_log_omega"] if has_warm else [])
    spread = error_draws(
        {
            name: ShapeParameter(par.value, par.min, par.max)
            for name, par in p.items()
            if par.vary and name not in amplitude_names
        },
        np.array([10 ** p[name].value for name in amplitude_names]),
        unit_models,
        excess,
        sigma,
        ~far.is_limit,
        float(best.redchi),  # type: ignore[attr-defined]
        rng,
        SAMPLES,
    )
    draws = {name: np.full(SAMPLES, p[name].value) for name in p}
    draws.update(spread.shape)
    for column, name in enumerate(amplitude_names):
        draws[name] = np.log10(np.maximum(spread.amplitudes[:, column], 1e-30))
    unknown = set(spread.unconstrained)
    lum_draws = (
        np.resize(inputs.luminosity_samples, SAMPLES)
        if len(inputs.luminosity_samples)
        else np.full(SAMPLES, luminosity)
    )
    dist_draws = np.full(SAMPLES, distance)
    if inputs.distance_err_pc:
        dist_draws = np.abs(rng.normal(distance, inputs.distance_err_pc, SAMPLES))
    if kind == "assumed_radius":
        radius_draws = assumed_radius_au(
            lum_draws, rng.normal(r0[0], r0[1], SAMPLES), rng.normal(gamma[0], gamma[1], SAMPLES)
        )
        draws["temperature"] = blackbody_temperature(radius_draws, lum_draws)
    elif kind == "resolved_radius":
        spread = max(radius_au.err_lo or 0.0, radius_au.err_hi or 0.0) if radius_au else 0.0  # type: ignore[union-attr]
        radius_draws = np.abs(rng.normal(radius, spread, SAMPLES))
        draws["temperature"] = blackbody_temperature(radius_draws, lum_draws)
    else:
        radius_draws = blackbody_radius_au(draws["temperature"], lum_draws)
    if kind != "free":
        # the temperature is not fitted, so a different temperature draw needs its own best amplitude;
        # reusing the best-fit amplitude would pair it with the wrong flux level and inflate the errors
        det = ~far.is_limit

        def warm_at(i: int) -> np.ndarray | float:
            if not has_warm:
                return 0.0
            return far.select(det).evaluate(
                lambda wave: warm_blackbody_jy(wave, draws["warm_temperature"][i], draws["warm_log_omega"][i])
            )

        draws["log_omega"] = np.array(
            [
                best_log_omega(
                    far.select(det), excess[det] - warm_at(i), sigma[det],
                    draws["temperature"][i], draws["lambda0"][i], draws["beta"][i],
                )
                for i in range(SAMPLES)
            ]
        )  # fmt: skip

    f_draws = np.array(
        [
            dust_luminosity_lsun(
                dist_draws[i],
                draws["temperature"][i],
                draws["log_omega"][i],
                draws["lambda0"][i],
                draws["beta"][i],
            )
            / lum_draws[i]
            for i in range(0, SAMPLES, 4)  # integration is the slow part: a quarter of the draws is enough
        ]
    )
    mass_q = None
    if mass_wave and mass_value is not None:
        mass_draws = np.array(
            [
                mass_for(
                    draws["temperature"][i],
                    draws["log_omega"][i],
                    draws["lambda0"][i],
                    draws["beta"][i],
                    dist_draws[i],
                )
                for i in range(0, SAMPLES, 4)
            ]
        )
        mass_q = percentile_errors(mass_value, mass_draws)

    notes = []
    if fixed_temperature is None and temperature <= low * 1.001 and limit_um:
        notes.append(f"temperature at its lower limit, {low:.0f} K (Wien's law at {limit_um:g} um)")
    if unknown:
        notes.append(f"no error for {', '.join(sorted(unknown))}: not constrained by the data")

    def quantity(value: float, samples: np.ndarray, *needs: str) -> Quantity:
        """`value` with errors, or without when a parameter it depends on is not constrained."""
        return Quantity(value) if unknown & set(needs) else percentile_errors(value, samples)

    if beyond_the_star(float(f_d), f_draws):
        notes.append(UNPHYSICAL_NOTE)
        unknown |= {"luminosity_and_mass"}
        mass_q = Quantity(mass_q.value) if mass_q else None

    warm = None
    wave = np.logspace(np.log10(4.0), 3.5, 200)
    warm_model = np.zeros_like(wave)
    if has_warm:
        warm_t, warm_lo = p["warm_temperature"].value, p["warm_log_omega"].value
        warm_f = np.array(
            [
                dust_luminosity_lsun(
                    dist_draws[i], draws["warm_temperature"][i], draws["warm_log_omega"][i], 1e9, 0.0
                )
                / lum_draws[i]
                for i in range(0, SAMPLES, 4)
            ]
        )
        warm = WarmComponent(
            temperature_k=quantity(float(warm_t), draws["warm_temperature"], "warm_temperature"),
            radius_au=quantity(
                float(blackbody_radius_au(warm_t, luminosity)),
                blackbody_radius_au(draws["warm_temperature"], lum_draws),
                "warm_temperature",
            ),
            fractional_luminosity=quantity(
                float(dust_luminosity_lsun(distance, warm_t, warm_lo, 1e9, 0.0) / luminosity),
                warm_f,
                "warm_temperature",
            ),
            bic_improvement=bic_gain,
        )
        warm_model = warm_blackbody_jy(wave, warm_t, warm_lo)
    return DiskFit(
        kind=kind,
        status="ok",
        message="; ".join(notes),
        n_points=len(far.wave_um),
        chi2=chi2,
        dof=dof,
        shape_free=shape_free,
        temperature_k=quantity(float(temperature), draws["temperature"], "temperature"),
        radius_au=quantity(r_value, radius_draws, "temperature"),
        fractional_luminosity=quantity(float(f_d), f_draws, "temperature", "luminosity_and_mass"),
        dust_mass_mearth=Quantity(mass_q.value) if mass_q and "temperature" in unknown else mass_q,
        lambda0_um=quantity(float(lambda0), draws["lambda0"], "lambda0")
        if shape_free
        else Quantity(float(lambda0)),
        beta=quantity(float(beta), draws["beta"], "beta") if shape_free else Quantity(float(beta)),
        warm=warm,
        model_wave_um=wave,
        model_flux_jy=modified_blackbody_jy(wave, temperature, log_omega, lambda0, beta),
        model_warm_flux_jy=warm_model,
    )
