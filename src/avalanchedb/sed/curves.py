"""Model spectra of a fitted star for plotting, rebuilt from the values stored in the database.

    sed_curves(session, star, grid)    photometry points and the fitted curves, as plain JSON-ready data

The stellar curve is the PHOENIX model for the stored Teff and radius. A disk curve is the stored modified
blackbody (T, lambda0, beta) scaled so that its integrated luminosity is the stored fractional luminosity,
which is the same amplitude the fit found; an artefact dust fit is rebuilt from its stored mass, size
exponent, smallest grain size and belt (a second or two the first time, cached after). The warm component
is a plain blackbody scaled the same way. Nothing is refitted here.
"""

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from avalanchedb.models import SedFit, Star
from avalanchedb.models import StellarFit as StellarFitRow
from avalanchedb.sed import dust
from avalanchedb.sed.colour import correction_for_band, local_index
from avalanchedb.sed.disk import dust_luminosity_lsun, modified_blackbody_jy, warm_blackbody_jy
from avalanchedb.sed.fit import GAIA_CATALOG, _measurement, fit_photometry_rows
from avalanchedb.sed.phoenix import PhoenixGrid
from avalanchedb.sed.stellar import STELLAR_MAX_UM, _model_flux, extinction_av

MAX_CACHED_BASES = 8
DISK_MIN_UM = 4.0  # the disk is fitted beyond the stellar window
WAVE_UM = np.logspace(np.log10(0.3), np.log10(3000.0), 400)


def _short(values: np.ndarray) -> list[float]:
    return [float(f"{v:.4g}") for v in values]


_BASES: dict[tuple, dust.DustBasis] = {}  # artefact's grain spectra, rebuilt once per star and belt


def _dust_curve(
    fit: SedFit,
    star: Star,
    grid: PhoenixGrid,
    logg: float,
) -> np.ndarray | None:
    """An artefact dust fit in Jy on `WAVE_UM`: the stored mass, size exponent and smallest grain size in a
    belt of the stored radius and width, around the star's PHOENIX spectrum (rebuilt, not refitted)."""
    if (
        None in (fit.dust_mass_mearth, fit.size_exponent, fit.amin_um, fit.radius_au, fit.width_au)
        or not star.lstar
    ):
        return None
    feh = 0.0 if star.feh is None else star.feh
    key = (star.id, star.tstar, star.rstar, logg, feh, star.distance_pc, fit.radius_au, fit.width_au)
    basis = _BASES.get(key)
    if basis is None:
        star_jy = _model_flux(grid, dust.WAVE_UM, star.tstar, star.rstar, star.distance_pc, logg, feh, 0.0)
        try:
            basis = dust.build_basis(
                star_jy, teff_k=star.tstar, radius_rsun=star.rstar, luminosity_lsun=star.lstar,
                distance_pc=star.distance_pc, belt_radius_au=fit.radius_au, belt_width_au=fit.width_au,
            )  # fmt: skip
        except dust.DustModelError:
            return None
        if len(_BASES) >= MAX_CACHED_BASES:
            _BASES.pop(next(iter(_BASES)))
        _BASES[key] = basis
    flux = dust.disc_flux_jy(
        basis, fit.dust_mass_mearth, fit.size_exponent, fit.amin_um, fit.amax_um or 1000.0
    )
    curve = np.exp(np.interp(np.log(WAVE_UM), np.log(basis.wave_um), np.log(np.maximum(flux, 1e-300))))
    return np.where(WAVE_UM >= DISK_MIN_UM, curve, 0.0)


def _disk_curve(fit: SedFit, star: Star, grid: PhoenixGrid, logg: float) -> np.ndarray | None:
    """The cold component of a stored fit in Jy on `WAVE_UM` (zero inside the stellar window)."""
    if fit.model == "artefact":
        return _dust_curve(fit, star, grid, logg)
    if fit.temperature_k is None or fit.fractional_luminosity is None or not star.lstar:
        return None
    lambda0 = fit.lambda0_um or 100.0
    beta = 1.0 if fit.beta is None else fit.beta
    per_unit = dust_luminosity_lsun(star.distance_pc, fit.temperature_k, 0.0, lambda0, beta)
    if per_unit <= 0:
        return None
    log_omega = float(np.log10(fit.fractional_luminosity * star.lstar / per_unit))
    curve = modified_blackbody_jy(WAVE_UM, fit.temperature_k, log_omega, lambda0, beta)
    return np.where(WAVE_UM >= DISK_MIN_UM, curve, 0.0)


def _warm_curve(fit: SedFit, star: Star) -> np.ndarray | None:
    if fit.temperature_k is None or fit.fractional_luminosity is None or not star.lstar:
        return None
    per_unit = dust_luminosity_lsun(star.distance_pc, fit.temperature_k, 0.0, 1e9, 0.0)
    if per_unit <= 0:
        return None
    log_omega = float(np.log10(fit.fractional_luminosity * star.lstar / per_unit))
    return np.where(WAVE_UM >= DISK_MIN_UM, warm_blackbody_jy(WAVE_UM, fit.temperature_k, log_omega), 0.0)


def sed_curves(session: Session, star: Star, grid: PhoenixGrid) -> dict[str, object] | None:
    """Photometry points and fitted curves for plotting; None if the star has no stellar fit or distance.

    `points` lists every flux (`used` says whether the fit used it; `corrected_jy` is the colour-corrected
    flux the fit saw, equal to `flux_jy` where there is no correction). `fits` has, for each fit kind, the
    cold disk curve, the warm curve (or None) and the total including the star, all in Jy on `wave_um`.
    """
    if star.tstar is None or star.rstar is None or not star.distance_pc:
        return None
    logg = star.logg if star.logg is not None else _measurement(session, star, GAIA_CATALOG, "logg_gspphot")
    star_jy = _model_flux(
        grid, WAVE_UM, star.tstar, star.rstar, star.distance_pc, 4.5 if logg is None else logg,
        0.0 if star.feh is None else star.feh, extinction_av(star.distance_pc),
    )  # fmt: skip

    stored = session.scalars(
        select(SedFit).where(SedFit.star_id == star.id, SedFit.status == "ok").order_by(SedFit.kind)
    ).all()
    fits: dict[str, dict[str, object]] = {}
    for fit in stored:
        entry = fits.setdefault(fit.kind, {"cold": None, "warm": None})
        slot = "warm" if fit.component == "inner" else fit.component  # an inner belt is the second component
        curve = (
            _warm_curve(fit, star)
            if fit.component == "warm"
            else _disk_curve(fit, star, grid, 4.5 if logg is None else logg)
        )
        if curve is not None:
            entry[slot] = curve
    total = {}
    for kind, entry in fits.items():
        total[kind] = star_jy + (entry["cold"] if entry["cold"] is not None else 0.0)
        total[kind] = total[kind] + (entry["warm"] if entry["warm"] is not None else 0.0)

    # the spectrum the colour corrections were taken from: the star plus the free fit when there is one
    model_kind = "free" if "free" in total else next(iter(total), None)
    model = total[model_kind] if model_kind else star_jy

    def model_at(wave_um: np.ndarray) -> np.ndarray:
        return np.exp(np.interp(np.log(wave_um), np.log(WAVE_UM), np.log(np.maximum(model, 1e-300))))

    used = {id(p) for p in fit_photometry_rows(star)}
    stellar_row = session.scalars(select(StellarFitRow).where(StellarFitRow.star_id == star.id)).first()
    if stellar_row is not None and stellar_row.max_wavelength_um is not None:
        # near-infrared excess: neither the stellar fit nor the disk fits (beyond 4 um) took these points
        cut = stellar_row.max_wavelength_um
        used -= {id(p) for p in star.photometry if cut < p.wavelength_um <= STELLAR_MAX_UM}
    if stellar_row is not None and stellar_row.left_out_bands:
        left_out = set(stellar_row.left_out_bands.split(","))
        used -= {id(p) for p in star.photometry if p.band in left_out or f"{p.catalog}:*" in left_out}
    points = []
    for p in sorted(star.photometry, key=lambda p: p.wavelength_um):
        if p.flux_jy is None or p.flux_jy <= 0:
            continue
        factor = 1.0
        if id(p) in used:
            factor = correction_for_band(p.band, local_index(p.wavelength_um, model_at), catalog=p.catalog)
        points.append(
            {
                "band": p.band, "catalog": p.catalog, "wavelength_um": p.wavelength_um, "flux_jy": p.flux_jy,
                "error_jy": p.flux_err_jy, "is_upper_limit": bool(p.is_upper_limit), "used": id(p) in used,
                "corrected_jy": p.flux_jy / factor, "correction": factor,
            }
        )  # fmt: skip
    return {
        "wave_um": _short(WAVE_UM),
        "star_jy": _short(star_jy),
        "model_grid": grid.name,  # the grid the star curve was drawn from
        "fits": {
            kind: {
                "cold": None if entry["cold"] is None else _short(entry["cold"]),
                "warm": None if entry["warm"] is None else _short(entry["warm"]),
                "total_jy": _short(total[kind]),
            }
            for kind, entry in fits.items()
        },
        "points": points,
    }
