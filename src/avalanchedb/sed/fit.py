"""Fit a star's SED and store the results: stellar parameters, mass, age source and the three disk fits.

    fit_star_sed(session, star)     stellar fit, mass, then the free / assumed / resolved radius disk fits
    fit_all_stars(session)          the same for every star in the database

The fitted values replace anything stored by an earlier fit. Values are never taken from papers: these
parameters come only from this code (see CLAUDE.md).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from avalanchedb.filters.bands import BandResponse, load_mapping, missing_bands, response_for
from avalanchedb.models import Disk, Measurement, Photometry, SedFit, Star
from avalanchedb.models import StellarFit as StellarFitRow
from avalanchedb.sed import mist
from avalanchedb.sed.colour import CORRECTED_BANDS, correction_for_band, load_tables, local_index
from avalanchedb.sed.disk import KINDS, DiskFit, DiskInputs, fit_disk
from avalanchedb.sed.dust import fit_disk_dust
from avalanchedb.sed.grids import load_grid
from avalanchedb.sed.mist import MistResult
from avalanchedb.sed.phoenix import PhoenixGrid
from avalanchedb.sed.stellar import (
    FEH_PRIOR,
    LOGG_PRIOR,
    LOGG_PRIOR_SIGMA_GAIA,
    POOR_FIT_REDUCED_CHI2,
    STELLAR_MAX_UM,
    STELLAR_MIN_UM,
    Photometer,
    Quantity,
    StellarFit,
    bad_w2_position,
    fit_star_without_bad_points,
    main_sequence_mass,
    percentile_errors,
)

logger = logging.getLogger(__name__)

# Regimes searched, in order, for a spatially resolved radius to fix the dust temperature
RESOLVED_RADIUS_REGIMES = ["mm", "far_ir"]
# Catalogs with arcminute beams, blended with neighbours and cirrus, and superseded by later missions (WISE,
# Spitzer, AKARI, Herschel): they stay in the data and on the plots; no fit uses them (decided 2026-11-17).
LOW_RESOLUTION_CATALOGS = {"iras_psc"}
# Pan-STARRS1 saturates on bright stars: its magnitudes can then be wrong by factors of several with tiny
# quoted errors, which pins the stellar fit to a single bad point. Kept and plotted, never fitted
# (decided 2026-12-10).
SATURATING_CATALOGS = {"panstarrs1"}
NOT_FITTED_CATALOGS = LOW_RESOLUTION_CATALOGS | SATURATING_CATALOGS
COMPILATION_CATALOG = "ducati2002"  # left out of a fit that is only good without it
GAIA_CATALOG = "gaia_dr3"
# the band averages of Chen et al. (2014) are made from the IRS spectrum; where the binned spectrum itself is
# stored (`IRS.<wavelength>um` points) they would count the same data twice
SPECTRUM_BAND_PREFIX = "IRS."
SUPERSEDED_BY_SPECTRUM = ("Spitzer.IRS13", "Spitzer.IRS31")
# A literature compilation (Cotten & Song 2016): its fluxes are copied from other catalogs and papers. See
# `drop_compiled_copies` for which of them take part in a fit.
COMPILED_CATALOG = "cotten2016"
COMPILED_NEVER_FITTED = ("WISE.", "IRAS.")  # copies of AllWISE and IRAS, which have their own rules
POINT_SOURCE_CATALOG_PREFIX = "herschel_"  # too faint for a resolved disk, so a paper's value is preferred
SAME_VALUE_TOLERANCE = 0.03  # two fluxes this close (as a fraction) are taken to be one measurement
SAME_WAVELENGTH_TOLERANCE = 0.05  # two filters this close in wavelength should see the same flux
FLAME_CATALOG = "gaia_dr3_apsis"  # Gaia FLAME mass and age (astrophysical parameters)


@dataclass
class SedReport:
    star: str
    stellar_status: str = "not_run"
    stellar_message: str = ""
    mass_source: str | None = None
    disk_status: dict[str, str] = field(default_factory=dict)  # kind -> status
    warnings: list[str] = field(default_factory=list)  # bands with no filter, fitted at one wavelength


# --- inputs ---


# bands that hold only the star's own flux at a wavelength where the belt is measured separately
STAR_ONLY_BAND_PREFIXES = ("ALMA.star",)


def drop_where_a_paper_measured_the_band(rows: list[Photometry]) -> list[Photometry]:
    """Leave out catalog fluxes in a filter where a paper gives its own detection.

    A catalog's point-source flux (Herschel PACS and SPIRE, Spitzer MIPS) is too low for a resolved disk, and
    a paper that measures the whole disk (aperture photometry) is the better value. Two bands are the same
    filter when `config/filters.yaml` maps them to the same one (PACS.70 and PACS.70um, SPIRE.250 and
    SPIRE.249um, ...). A paper's upper limit never replaces a catalog detection."""
    rules = load_tables().sources
    mapping = load_mapping()

    def filter_of(row: Photometry) -> str | None:
        spec = mapping.spec_for(row.band)
        return None if spec is None else spec.filter

    measured = {
        filter_of(p)
        for p in rows
        if rules.is_paper(p.catalog) and not p.is_upper_limit and filter_of(p) is not None
    }
    return [p for p in rows if rules.is_paper(p.catalog) or filter_of(p) not in measured]


def drop_compiled_copies(rows: list[Photometry]) -> list[Photometry]:
    """Count each measurement once where a compilation repeats values that are also stored on their own.

    The compilation's WISE and IRAS values are never fitted. Its Spitzer and Herschel values come from papers:
    a detection replaces the Herschel point-source catalogs in the same filter, and it is left out where
    another source has a detection in that filter or the same value (whatever that source calls it), or where
    it is only a limit and another source has anything there."""
    mapping = load_mapping()

    def filter_of(row: Photometry) -> str:
        spec = mapping.spec_for(row.band)
        return row.band if spec is None else spec.filter

    compiled = [
        p for p in rows if p.catalog == COMPILED_CATALOG and not p.band.startswith(COMPILED_NEVER_FITTED)
    ]
    measured = {filter_of(p) for p in compiled if not p.is_upper_limit}
    others = [
        p
        for p in rows
        if p.catalog != COMPILED_CATALOG
        and not (p.catalog.startswith(POINT_SOURCE_CATALOG_PREFIX) and filter_of(p) in measured)
    ]

    def is_repeat(row: Photometry) -> bool:
        return any(
            filter_of(other) == filter_of(row)
            and (
                row.is_upper_limit
                or not other.is_upper_limit
                or abs(other.flux_jy - row.flux_jy) <= SAME_VALUE_TOLERANCE * row.flux_jy
            )
            for other in others
        )

    return others + [p for p in compiled if not is_repeat(p)]


def drop_limits_where_the_band_was_measured(rows: list[Photometry]) -> list[Photometry]:
    """Leave out upper limits that a detection makes wrong or useless, whatever the two sources are: any
    limit in a filter that also has a detection, and a limit below a detection at nearly the same wavelength
    (within `SAME_WAVELENGTH_TOLERANCE`) in another filter.

    A limit below the measured flux would otherwise pull the model away from the data (HD 110058: a 15 mJy
    limit at 70 micron beside a 337 mJy measurement; HD 53143: an 83 mJy MIPS limit beside 195 mJy from
    PACS)."""
    mapping = load_mapping()

    def filter_of(row: Photometry) -> str:
        spec = mapping.spec_for(row.band)
        return row.band if spec is None else spec.filter

    detections = [p for p in rows if not p.is_upper_limit]
    measured = {filter_of(p) for p in detections}

    def is_contradicted(limit: Photometry) -> bool:
        return any(
            abs(p.wavelength_um - limit.wavelength_um) <= SAME_WAVELENGTH_TOLERANCE * limit.wavelength_um
            and p.flux_jy > limit.flux_jy
            for p in detections
        )

    return [p for p in rows if not (p.is_upper_limit and (filter_of(p) in measured or is_contradicted(p)))]


def fit_photometry_rows(star: Star) -> list[Photometry]:
    """The photometry rows the fit uses: positive fluxes, minus saturated magnitudes (no error), star-only
    fluxes, all points of the catalogs that are never fitted (IRAS, Pan-STARRS1), and upper limits in a filter
    that also has a detection or below one at nearly the same wavelength."""
    rows = [
        p
        for p in star.photometry
        if p.flux_jy is not None
        and p.flux_jy > 0
        and not (p.magnitude is not None and p.magnitude_err is None)
        and not p.band.startswith(STAR_ONLY_BAND_PREFIXES)
    ]
    rows = drop_where_a_paper_measured_the_band(rows)
    rows = drop_compiled_copies([p for p in rows if p.catalog not in NOT_FITTED_CATALOGS])
    if any(p.band.startswith(SPECTRUM_BAND_PREFIX) for p in rows):
        rows = [p for p in rows if p.band not in SUPERSEDED_BY_SPECTRUM]
    return drop_limits_where_the_band_was_measured(rows)


def integration_for(row: Photometry) -> BandResponse | None:
    """The filter response to integrate the model over for this photometry row, or None to compare at the
    band's wavelength: catalog fluxes and flat-reference bands are integrated (see `photometer_for`)."""
    response = response_for(row.band)
    if response is None:
        return None
    return response if response.flat or not load_tables().sources.already_corrected(row.catalog) else None


def photometer_for(star: Star, model_flux_at: Callable[[np.ndarray], np.ndarray] | None = None) -> Photometer:
    """The star's photometry as arrays: positive fluxes only.

    A band with a filter (`avalanchedb.filters`) is compared with the model integrated over that filter, using
    the reference spectrum its catalog assumes, which is the colour correction done exactly. That applies to
    catalog fluxes, and to every band whose reference spectrum is flat (2MASS, Gaia, ALMA, ...), whatever its
    source; fluxes from papers in other bands are taken as already colour corrected and compared at the band's
    wavelength. A band without a filter is fitted at its wavelength as before, and with `model_flux_at` (the
    fitted star + disk spectrum, wavelength in micron -> Jy) it is colour corrected from the spectrum's slope
    at the band if it has a table (`avalanchedb.sed.colour`). Such bands go in `Photometer.missing_filters`.

    Points of `NOT_FITTED_CATALOGS` (IRAS, Pan-STARRS1) are never used. A magnitude
    with no error is left out: catalogs leave the error empty for saturated sources and
    limits (e.g. AllWISE W1/W2 of a bright star), and such fluxes can be wrong by large factors.
    Star-only fluxes (the ALMA stellar point source of REASONS) are left out: the belt flux is a separate
    component, and as a total flux the star's would pin the model to almost nothing at that wavelength.
    """
    rows = fit_photometry_rows(star)
    responses: list[BandResponse | None] = []
    factors: list[float] = []
    for p in rows:
        response = integration_for(p)
        responses.append(response)
        if response is not None or model_flux_at is None:
            factors.append(1.0)
        else:
            index = local_index(p.wavelength_um, model_flux_at)
            factors.append(correction_for_band(p.band, index, catalog=p.catalog))
    divide = np.array(factors, dtype=float)
    missing = missing_bands(p.band for p in rows if p.wavelength_um >= STELLAR_MIN_UM)
    return Photometer(
        wave_um=np.array([p.wavelength_um for p in rows], dtype=float),
        flux_jy=np.array([p.flux_jy for p in rows], dtype=float) / divide,
        err_jy=np.array([p.flux_err_jy if p.flux_err_jy is not None else np.nan for p in rows], dtype=float)
        / divide,
        is_limit=np.array([bool(p.is_upper_limit) for p in rows], dtype=bool),
        responses=responses,
        missing_filters=tuple(missing),
    )


def _measurement(session: Session, star: Star, catalog: str, parameter: str) -> float | None:
    row = session.scalars(
        select(Measurement)
        .where(
            Measurement.star_id == star.id, Measurement.catalog == catalog, Measurement.parameter == parameter
        )
        .order_by(Measurement.fetched_at.desc())
    ).first()
    return None if row is None else row.value


def resolved_radius(star: Star) -> Quantity | None:
    """A spatially resolved belt radius (not a limit), from the first regime in `RESOLVED_RADIUS_REGIMES`."""
    for regime in RESOLVED_RADIUS_REGIMES:
        candidates = [
            o
            for disk in star.disks
            for o in disk.observations
            if o.regime == regime and o.radius_au is not None and not o.radius_is_upper_limit
        ]
        if candidates:
            best = min(candidates, key=lambda o: (not o.is_adopted, o.radius_err_hi_au or float("inf")))
            return Quantity(best.radius_au, best.radius_err_lo_au, best.radius_err_hi_au)  # type: ignore[arg-type]
    return None


def resolved_width(star: Star) -> float | None:
    """The width (au) of the resolved belt `resolved_radius` found, when it has one that is not a limit."""
    for regime in RESOLVED_RADIUS_REGIMES:
        candidates = [
            o
            for disk in star.disks
            for o in disk.observations
            if o.regime == regime and o.radius_au is not None and not o.radius_is_upper_limit
        ]
        if candidates:
            best = min(candidates, key=lambda o: (not o.is_adopted, o.radius_err_hi_au or float("inf")))
            if best.width_au and not best.width_is_upper_limit:
                return float(best.width_au)
            return None
    return None


# --- star ---


def _set_quantity(target: object, name: str, quantity: Quantity, suffix: str = "") -> None:
    setattr(target, f"{name}{suffix}", quantity.value)
    setattr(target, f"{name}_err_lo{suffix}", quantity.err_lo)
    setattr(target, f"{name}_err_hi{suffix}", quantity.err_hi)


def _isochrone_result(star: Star) -> MistResult | None:
    """The MIST mass and age for the star's fitted Teff and luminosity (None: no grid, or off the grid)."""
    if star.tstar is None or star.lstar is None or not mist.grid_available():
        return None
    return mist.isochrone_mass_and_age(
        Quantity(star.tstar, star.tstar_err_lo, star.tstar_err_hi),
        Quantity(star.lstar, star.lstar_err_lo, star.lstar_err_hi),
        star.feh,
    )


def adopt_mass_and_age(session: Session, star: Star, luminosity: Quantity, samples: np.ndarray) -> str | None:
    """Mass: Gaia FLAME, else MIST isochrones (`sed.mist`), else the main-sequence relation.

    Age: Gaia FLAME, else MIST (never over an age someone else set, e.g. an uploaded value; a star the
    isochrones cannot place keeps no age). Returns where the mass came from.
    """
    isochrone = _isochrone_result(star)
    mass = _measurement(session, star, FLAME_CATALOG, "mass_flame")
    if mass is not None:
        low = _measurement(session, star, FLAME_CATALOG, "mass_flame_lower")
        high = _measurement(session, star, FLAME_CATALOG, "mass_flame_upper")
        star.mstar, star.mstar_source = mass, "gaia_flame"
        star.mstar_err_lo = None if low is None else max(mass - low, 0.0)
        star.mstar_err_hi = None if high is None else max(high - mass, 0.0)
    elif isochrone is not None:
        _set_quantity(star, "mstar", isochrone.mass)
        star.mstar_source = "mist"
    else:
        value = float(main_sequence_mass(luminosity.value)[0])
        quantity = percentile_errors(value, main_sequence_mass(samples)) if len(samples) else Quantity(value)
        _set_quantity(star, "mstar", quantity)
        star.mstar_source = "main_sequence"

    age = _measurement(session, star, FLAME_CATALOG, "age_flame")  # Gyr
    if age is not None and (star.age_myr is None or star.age_source == "gaia_flame"):
        low = _measurement(session, star, FLAME_CATALOG, "age_flame_lower")
        high = _measurement(session, star, FLAME_CATALOG, "age_flame_upper")
        star.age_myr, star.age_source = age * 1000.0, "gaia_flame"
        star.age_err_lo_myr = None if low is None else max(age - low, 0.0) * 1000.0
        star.age_err_hi_myr = None if high is None else max(high - age, 0.0) * 1000.0
    elif (
        age is None
        and isochrone is not None
        and (star.age_myr is None or star.age_source in ("gaia_flame", "mist"))
    ):
        _set_quantity(star, "age", isochrone.age_myr, "_myr")
        star.age_source = "mist"
    return star.mstar_source


def _stellar_row(session: Session, star: Star) -> StellarFitRow:
    row = session.scalars(select(StellarFitRow).where(StellarFitRow.star_id == star.id)).first()
    if row is None:
        row = StellarFitRow(star_id=star.id, status="pending")
        session.add(row)
    return row


def fit_stellar(
    session: Session, star: Star, grid: PhoenixGrid, phot: Photometer | None = None
) -> StellarFit | None:
    """Fit the star (to `phot`, default the star's photometry), store Teff / R / L / mass and a `stellar_fits`
    row. None if it cannot be fitted."""
    row = _stellar_row(session, star)
    row.max_wavelength_um = row.left_out_bands = None
    if star.distance_pc is None:
        row.status, row.message = (
            "no_distance",
            "the star has no adopted distance (needs a positive parallax)",
        )
        return None
    logg = _measurement(session, star, GAIA_CATALOG, "logg_gspphot")
    teff_start = _measurement(session, star, GAIA_CATALOG, "teff_gspphot")
    # log g and [Fe/H] are fitted with priors: around the Gaia log g if there is one, else for a dwarf
    logg_prior = LOGG_PRIOR if logg is None else (logg, LOGG_PRIOR_SIGMA_GAIA)
    err = max(star.distance_err_lo_pc or 0.0, star.distance_err_hi_pc or 0.0) or None
    rows = fit_photometry_rows(star)  # in the order of the photometer's points
    phot = photometer_for(star) if phot is None else phot
    try:
        fit = fit_star_without_bad_points(
            phot,
            star.distance_pc,
            grid,
            distance_err_pc=err,
            teff_start=teff_start,
            logg=logg_prior[0],
            logg_prior=logg_prior,
            mh_prior=FEH_PRIOR,
            suspects=np.array([p.catalog == GAIA_CATALOG for p in rows], dtype=bool),
            compilation=np.array([p.catalog == COMPILATION_CATALOG for p in rows], dtype=bool),
        )
    except ValueError as error:
        row.status, row.message = "too_few_points", str(error)
        return None
    except Exception as error:  # noqa: BLE001 - one bad star must not stop a batch
        logger.exception("stellar fit failed for %s", star.main_id)
        row.status, row.message = "failed", str(error)[:300]
        return None

    w2 = bad_w2_position([p.band for p in rows], phot, fit)
    if w2 is not None:
        fit.left_out += (w2,)  # beyond the stellar window: this keeps it out of the disk fits

    _set_quantity(star, "tstar", fit.teff)
    _set_quantity(star, "rstar", fit.radius_rsun)
    _set_quantity(star, "lstar", fit.luminosity_lsun)
    _set_quantity(star, "logg", fit.logg)
    _set_quantity(star, "feh", fit.feh)
    adopt_mass_and_age(session, star, fit.luminosity_lsun, fit.luminosity_samples)
    row.status = "ok"
    where = "Gaia GSP-Phot" if logg is not None else "default"
    row.message = (
        f"priors: log g {logg_prior[0]:.2f} +- {logg_prior[1]:.2f} ({where}), "
        f"[Fe/H] {FEH_PRIOR[0]:+.1f} +- {FEH_PRIOR[1]:.1f}"
    )
    if fit.max_um < STELLAR_MAX_UM:
        row.max_wavelength_um = fit.max_um
        row.message += f"; near-infrared excess: points beyond {fit.max_um:g} um left out of the stellar fit"
    if fit.left_out:
        # a whole catalog left out is written "<catalog>:*": its band names are shared with other catalogs
        names = [
            f"{COMPILATION_CATALOG}:*" if rows[i].catalog == COMPILATION_CATALOG else rows[i].band
            for i in fit.left_out
        ]
        row.left_out_bands = ",".join(dict.fromkeys(names))
        row.message += f"; {row.left_out_bands} disagrees with the other photometry and was left out"
    row.model_grid, row.n_points, row.chi2, row.dof, row.extinction_av = (
        fit.model_grid, fit.n_points, fit.chi2, fit.dof, fit.av,
    )  # fmt: skip
    return fit


# --- disk ---


def _store_warm_fit(session: Session, star: Star, fit: DiskFit) -> None:
    """The second blackbody of a fit as a `sed_fits` row with component "warm"; removed when there is none."""
    row = session.scalars(
        select(SedFit).where(SedFit.star_id == star.id, SedFit.kind == fit.kind, SedFit.component == "warm")
    ).first()
    if fit.warm is None:
        if row is not None:
            session.delete(row)
        return
    if row is None:
        row = SedFit(star_id=star.id, kind=fit.kind, component="warm")
        session.add(row)
    row.status, row.message = "ok", f"second blackbody; BIC improved by {fit.warm.bic_improvement:.0f}"
    row.n_points, row.chi2, row.dof, row.shape_free = fit.n_points, fit.chi2, fit.dof, False
    for name, suffix, quantity in [
        ("temperature", "_k", fit.warm.temperature_k),
        ("radius", "_au", fit.warm.radius_au),
        ("fractional_luminosity", "", fit.warm.fractional_luminosity),
    ]:
        _set_quantity(row, name, quantity, suffix)
    for name, suffix in [
        ("dust_mass", "_mearth"),
        ("disk_mass", "_mearth"),
        ("lambda0", "_um"),
        ("beta", ""),
    ]:
        _set_quantity(row, name, Quantity(None), suffix)  # type: ignore[arg-type]


def _store_inner_fit(session: Session, star: Star, fit: DiskFit) -> None:
    """The inner belt of a dust-model fit as a `sed_fits` row (component "inner"); removed when there is none.

    It shares the main belt's size exponent and smallest grain size, which are stored on it too, so the row
    alone is enough to rebuild its curve."""
    row = session.scalars(
        select(SedFit).where(SedFit.star_id == star.id, SedFit.kind == fit.kind, SedFit.component == "inner")
    ).first()
    if fit.inner is None:
        if row is not None:
            session.delete(row)
        return
    if row is None:
        row = SedFit(star_id=star.id, kind=fit.kind, component="inner")
        session.add(row)
    row.status = "ok"
    row.message = f"inner belt; BIC improved by {fit.inner.bic_improvement:.0f}"
    row.n_points, row.chi2, row.dof, row.shape_free = fit.n_points, fit.chi2, fit.dof, False
    for name, suffix, quantity in [
        ("temperature", "_k", fit.inner.temperature_k),
        ("radius", "_au", fit.inner.radius_au),
        ("fractional_luminosity", "", fit.inner.fractional_luminosity),
        ("dust_mass", "_mearth", fit.inner.dust_mass_mearth),
        ("disk_mass", "_mearth", fit.inner.disk_mass_mearth),
        ("size_exponent", "", fit.size_exponent),
        ("lambda0", "_um", Quantity(None)),  # type: ignore[arg-type]
        ("beta", "", Quantity(None)),  # type: ignore[arg-type]
    ]:
        _set_quantity(row, name, quantity or Quantity(None), suffix)  # type: ignore[arg-type]
    _set_quantity(row, "amin", fit.amin_um or Quantity(None), "_um")  # type: ignore[arg-type]
    row.model, row.amax_um, row.width_au = fit.model, fit.amax_um, fit.inner.width_au


def _store_disk_fit(session: Session, star: Star, fit: DiskFit) -> None:
    _store_warm_fit(session, star, fit)
    _store_inner_fit(session, star, fit)
    row = session.scalars(
        select(SedFit).where(SedFit.star_id == star.id, SedFit.kind == fit.kind, SedFit.component == "cold")
    ).first()
    if row is None:
        row = SedFit(star_id=star.id, kind=fit.kind, component="cold")
        session.add(row)
    row.status, row.message = fit.status, fit.message or None
    row.n_points, row.chi2, row.dof, row.shape_free = fit.n_points, fit.chi2, fit.dof, fit.shape_free
    for name, suffix, quantity in [
        ("temperature", "_k", fit.temperature_k),
        ("radius", "_au", fit.radius_au),
        ("fractional_luminosity", "", fit.fractional_luminosity),
        ("dust_mass", "_mearth", fit.dust_mass_mearth),
        ("disk_mass", "_mearth", fit.disk_mass_mearth),
        ("lambda0", "_um", fit.lambda0_um),
        ("beta", "", fit.beta),
        ("size_exponent", "", fit.size_exponent),
    ]:
        _set_quantity(row, name, quantity or Quantity(None), suffix)  # type: ignore[arg-type]
    _set_quantity(row, "amin", fit.amin_um or Quantity(None), "_um")  # type: ignore[arg-type]
    row.model, row.amax_um, row.width_au = fit.model, fit.amax_um, fit.width_au


def _write_sed_fit_disk(
    session: Session, star: Star, fit: DiskFit | None, resolved: DiskFit | None = None
) -> None:
    """Keep one `method="sed_fit"` disk row, filled from the free fit (removed without a usable fit). Its disk
    mass comes from the resolved-radius dust model: the blackbody has no size distribution to extrapolate."""
    for disk in [d for d in star.disks if d.method == "sed_fit" and d.component == "cold"]:
        star.disks.remove(disk)
    session.flush()  # delete the old row before a new primary one is inserted
    if fit is None or fit.status != "ok":
        return
    disk = Disk(component="cold", method="sed_fit")
    disk.is_primary = not any(d.is_primary for d in star.disks)
    for name, suffix, quantity in [
        ("fractional_luminosity", "", fit.fractional_luminosity),
        ("dust_temperature", "_k", fit.temperature_k),
        ("blackbody_radius", "_au", fit.radius_au),
        ("dust_mass", "_mearth", fit.dust_mass_mearth),
        ("disk_mass", "_mearth", resolved.disk_mass_mearth if resolved and resolved.status == "ok" else None),
        ("lambda0", "_um", fit.lambda0_um),
        ("beta", "", fit.beta),
    ]:
        if quantity is not None:
            _set_quantity(disk, name, quantity, suffix)
    star.disks.append(disk)


def _disk_inputs(star: Star, fit: StellarFit, phot: Photometer | None) -> DiskInputs:
    phot = photometer_for(star) if phot is None else phot
    if fit.left_out:
        phot = phot.select(~np.isin(np.arange(len(phot.wave_um)), fit.left_out))
    return DiskInputs(
        phot=phot,
        star_flux_at=fit.flux_at,
        distance_pc=float(star.distance_pc),  # type: ignore[arg-type]
        distance_err_pc=max(star.distance_err_lo_pc or 0.0, star.distance_err_hi_pc or 0.0) or None,
        luminosity_lsun=fit.luminosity_lsun.value,
        luminosity_samples=fit.luminosity_samples,
        star_teff_k=fit.teff.value,
        star_radius_rsun=fit.radius_rsun.value,
        star_av=fit.av,
    )


def star_too_cool_for_the_grid(fit: StellarFit, grid: PhoenixGrid) -> bool:
    """True for a very poor stellar fit resting on the coolest model of the grid.

    The star is then cooler than any model, and what the model misses would be read as dust."""
    at_coolest_model = fit.teff.value <= grid.teff[0] + 1.0
    return at_coolest_model and fit.dof > 0 and fit.chi2 / fit.dof > POOR_FIT_REDUCED_CHI2


def skip_disk_fits(session: Session, star: Star, message: str) -> dict[str, DiskFit]:
    """Store every disk fit as not made ("poor_star_fit") and remove the values of an earlier one."""
    fits = {kind: DiskFit(kind, "poor_star_fit", message) for kind in KINDS}
    for disk_fit in fits.values():
        _store_disk_fit(session, star, disk_fit)
    session.flush()
    _write_sed_fit_disk(session, star, None)
    return fits


def fit_disks(
    session: Session, star: Star, fit: StellarFit, phot: Photometer | None = None
) -> dict[str, DiskFit]:
    """The three disk fits for a star with a stellar fit; stores the results.

    The free fit is a modified blackbody; the assumed-radius and resolved-radius fits are artefact dust models
    of a belt at that radius (`avalanchedb.sed.dust`)."""
    inputs = _disk_inputs(star, fit, phot)
    radius = resolved_radius(star)
    fits: dict[str, DiskFit] = {}
    for kind in KINDS:
        try:
            if kind == "free":
                fits[kind] = fit_disk(inputs, kind)
            else:
                fits[kind] = fit_disk_dust(inputs, kind, radius_au=radius, width_au=resolved_width(star))
        except Exception as error:  # noqa: BLE001 - record and carry on with the other kinds
            logger.exception("%s disk fit failed for %s", kind, star.main_id)
            fits[kind] = DiskFit(kind, "failed", str(error)[:300])
        _store_disk_fit(session, star, fits[kind])
    session.flush()
    _write_sed_fit_disk(session, star, fits.get("free"), fits.get("resolved_radius"))
    return fits


def _model_flux_at(star_fit: StellarFit, disk_fit: DiskFit | None) -> Callable[[np.ndarray], np.ndarray]:
    """The fitted star plus (when there is one) the free-fit disk, as a function of wavelength in micron."""

    def flux_at(wave_um: np.ndarray) -> np.ndarray:
        wave = np.asarray(wave_um, dtype=float)
        total = np.asarray(star_fit.flux_at(wave), dtype=float)  # type: ignore[misc]
        if disk_fit is not None and disk_fit.status == "ok" and len(disk_fit.model_wave_um):
            disk = disk_fit.model_flux_jy
            if len(disk_fit.model_warm_flux_jy):
                disk = disk + disk_fit.model_warm_flux_jy
            total = total + np.interp(np.log(wave), np.log(disk_fit.model_wave_um), disk, left=0.0, right=0.0)
        return total

    return flux_at


def clear_fitted_star_values(star: Star) -> None:
    """Forget the stellar values a fit set (Teff, radius, luminosity, log g, [Fe/H]), and the mass and age
    that came from them (MIST or the main-sequence relation); Gaia FLAME's mass and age stay."""
    for name in ("tstar", "rstar", "lstar", "logg", "feh"):
        for suffix in ("", "_err_lo", "_err_hi"):
            setattr(star, name + suffix, None)
    if star.mstar_source in ("mist", "main_sequence"):
        star.mstar = star.mstar_err_lo = star.mstar_err_hi = star.mstar_source = None
    if star.age_source == "mist":
        star.age_myr = star.age_err_lo_myr = star.age_err_hi_myr = star.age_source = None


def fit_star_sed(session: Session, star: Star, *, grid: PhoenixGrid | None = None) -> SedReport:
    """Fit the star and its disk, store everything, and report the outcome of each step. Caller commits."""
    report = SedReport(star=star.main_id)
    grid = grid or load_grid()
    phot = None  # the star's photometry as catalogs quote it
    if any(p.band in CORRECTED_BANDS and integration_for(p) is None for p in fit_photometry_rows(star)):
        # bands without a filter (here the colour-corrected ones) need a correction that depends on the source
        # spectrum: fit once without it, then correct each band for the slope of that fit and fit again.
        first = fit_stellar(session, star, grid)
        if first is not None and not star_too_cool_for_the_grid(first, grid):
            try:
                free = fit_disk(_disk_inputs(star, first, None), "free")
            except Exception:  # noqa: BLE001 - fall back to the star's own spectrum
                logger.exception("first-pass disk fit failed for %s", star.main_id)
                free = None
            phot = photometer_for(star, _model_flux_at(first, free))
        elif first is not None:
            phot = photometer_for(star, _model_flux_at(first, None))
    stellar = fit_stellar(session, star, grid, phot)
    row = _stellar_row(session, star)
    report.warnings = list(photometer_for(star).missing_filters)
    if report.warnings:
        names = ", ".join(report.warnings)
        logger.warning("%s: no filter for %s; fitted at one wavelength (add them: scripts/fetch_filters.py)",
                       star.main_id, names)  # fmt: skip
        row.message = (
            f"{row.message + '; ' if row.message else ''}no filter for {names}: fitted at one wavelength"
        )
    report.stellar_status, report.stellar_message = row.status, row.message or ""
    report.mass_source = star.mstar_source if stellar else None
    if stellar is None:
        for disk in [d for d in star.disks if d.method == "sed_fit"]:
            star.disks.remove(disk)
        clear_fitted_star_values(
            star
        )  # an earlier fit's values must not stay beside a status that says no fit
        return report
    if star_too_cool_for_the_grid(stellar, grid):
        disk_fits = skip_disk_fits(
            session,
            star,
            f"no disk fit: the star is cooler than the coolest model ({grid.teff[0]:.0f} K) and fits badly "
            f"(reduced chi2 {stellar.chi2 / stellar.dof:.0f})",
        )
    else:
        disk_fits = fit_disks(session, star, stellar, phot)
    report.disk_status = {kind: disk_fit.status for kind, disk_fit in disk_fits.items()}
    return report


def fit_all_stars(session: Session, *, grid: PhoenixGrid | None = None) -> list[SedReport]:
    """`fit_star_sed` for every star, committing after each so a failure keeps earlier results."""
    grid = grid or load_grid()
    reports = []
    for star in session.scalars(select(Star)).all():
        reports.append(fit_star_sed(session, star, grid=grid))
        session.commit()
    return reports
