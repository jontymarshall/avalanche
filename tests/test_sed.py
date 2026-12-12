import numpy as np
import pytest
from sqlalchemy import select

from avalanchedb.db import wide_table
from avalanchedb.models import Disk, DiskObservation, Measurement, Photometry, SedFit, Star
from avalanchedb.models import StellarFit as StellarFitRow
from avalanchedb.sed import disk as disk_module
from avalanchedb.sed import fit as fit_module
from avalanchedb.sed.curves import sed_curves
from avalanchedb.sed.disk import (
    DiskInputs,
    assumed_radius_au,
    blackbody_radius_au,
    blackbody_temperature,
    dust_mass_mearth,
    fit_disk,
    modified_blackbody_jy,
    planck_nu,
    wien_limit,
)
from avalanchedb.sed.fit import fit_all_stars, fit_photometry_rows, fit_star_sed, photometer_for
from avalanchedb.sed.phoenix import PhoenixGrid
from avalanchedb.sed.stellar import (
    Photometer,
    Quantity,
    StellarFit,
    _model_flux,
    bad_w2_position,
    extinction_av,
    fit_star,
    fit_star_without_bad_points,
    main_sequence_mass,
    reddening_factor,
    stellar_luminosity_lsun,
)

STAR_BANDS = [0.44, 0.55, 0.64, 0.76, 1.235, 1.662, 2.159, 3.35]
DISK_BANDS = [12.0, 24.0, 60.0, 70.0, 100.0, 160.0, 450.0, 850.0]


def blackbody_grid() -> PhoenixGrid:
    """A stand-in for PHOENIX: surface flux pi * B_nu(T) (Jy) at each temperature node."""
    teff = np.arange(3000.0, 12001.0, 250.0)
    wave = np.logspace(np.log10(0.05), np.log10(5.4), 400)
    flux = np.array([np.pi * planck_nu(wave, t) * 1e26 for t in teff])
    return PhoenixGrid(teff, np.array([4.5]), np.array([0.0]), wave, np.log10(flux)[None, None])


GRID = blackbody_grid()
TEFF, RADIUS, DISTANCE = 5800.0, 1.0, 20.0
LOG_OMEGA = (
    -12.5
)  # a fractional luminosity of a few 1e-4 around a sun-like star at 20 pc (test_disk_flux_scale)


def star_flux(wave: np.ndarray) -> np.ndarray:
    return _model_flux(GRID, np.asarray(wave, float), TEFF, RADIUS, DISTANCE, 4.5, 0.0, 0.0)


def photometry(disk_temperature: float | None = None, with_limit: bool = False) -> Photometer:
    wave = np.array(STAR_BANDS + (DISK_BANDS if disk_temperature else [12.0, 24.0, 60.0]))
    flux = star_flux(wave)
    if disk_temperature:
        mask = wave >= 12.0
        flux[mask] += modified_blackbody_jy(wave[mask], disk_temperature, LOG_OMEGA, 100.0, 1.0)
    err = 0.03 * flux
    limit = np.zeros(len(wave), dtype=bool)
    if with_limit:  # an upper limit far above the model must not change the fit
        wave, flux, err, limit = (
            np.append(a, v) for a, v in [(wave, 1000.0), (flux, 1e3), (err, 0.0), (limit, True)]
        )
    return Photometer(wave, flux, err, limit)


def star_fit(phot: Photometer | None = None):
    return fit_star(phot or photometry(), DISTANCE, GRID, teff_start=5500.0)


# --- model grid, extinction, mass ---


def test_surface_flux_interpolates_between_temperature_nodes() -> None:
    wave = np.array([0.55, 1.2])
    at_nodes = [GRID.surface_flux_jy(wave, t)[0] for t in (5750.0, 6000.0)]
    mid = GRID.surface_flux_jy(wave, 5875.0)[0]
    assert at_nodes[0] < mid < at_nodes[1]
    assert GRID.surface_flux_jy(wave, 5750.0)[0] == pytest.approx(
        np.pi * planck_nu(0.55, 5750.0) * 1e26, rel=0.02
    )


def test_rayleigh_jeans_tail_beyond_the_model() -> None:
    f10, f100 = GRID.surface_flux_jy(np.array([10.0, 100.0]), 5800.0)
    assert f10 / f100 == pytest.approx(100.0, rel=1e-6)  # F_nu ~ lambda^-2


def test_extinction_none_within_100_pc_then_one_magnitude_per_kpc() -> None:
    assert extinction_av(99.0) == 0.0 and extinction_av(100.0) == 0.0
    assert extinction_av(400.0) == pytest.approx(0.4)
    wave = np.array([0.44, 0.55, 2.2, 10.0])
    assert np.all(reddening_factor(wave, 0.0) == 1.0)
    factor = reddening_factor(wave, 1.0)
    assert factor[0] < factor[1] < factor[2] <= 1.0 and factor[3] == 1.0
    assert factor[1] == pytest.approx(10 ** (-0.4), rel=0.05)  # A_V = 1 at 0.55 micron


def test_main_sequence_mass_relation() -> None:
    mass = main_sequence_mass(np.array([1.0, 16.0, 0.0334, 1.4 * 3.0**3.5, 32000.0 * 60.0]))
    assert mass[0] == pytest.approx(1.0) and mass[1] == pytest.approx(2.0, rel=0.01)
    assert mass[2] == pytest.approx(0.43, rel=0.03)
    assert mass[3] == pytest.approx(3.0) and mass[4] == pytest.approx(60.0)
    luminosities = np.logspace(-3, 5, 200)
    assert np.all(np.diff(main_sequence_mass(luminosities)) > 0)  # monotonic across the segments


def scaled_bands(factors: dict[float, float]) -> Photometer:
    """The test star's photometry with the flux at some wavelengths multiplied."""
    phot = photometry()
    flux = phot.flux_jy * np.array([factors.get(float(w), 1.0) for w in phot.wave_um])
    return Photometer(phot.wave_um, flux, 0.03 * flux, phot.is_limit)


def test_near_infrared_excess_is_left_out_of_the_stellar_fit() -> None:
    phot = scaled_bands({2.159: 1.6, 3.35: 2.5})  # hot dust in Ks and W1
    fit = fit_star_without_bad_points(phot, DISTANCE, GRID, teff_start=5500.0)
    assert fit.max_um == 1.9 and fit.n_points == 6
    assert fit.teff.value == pytest.approx(TEFF, rel=0.02)


def test_one_discrepant_suspect_point_is_left_out_if_another_optical_point_can_check_it() -> None:
    phot = scaled_bands({0.64: 0.5})  # one "Gaia" band far too faint
    suspects = np.isin(phot.wave_um, [0.64, 0.76])
    fit = fit_star_without_bad_points(phot, DISTANCE, GRID, suspects=suspects, teff_start=5500.0)
    assert fit.left_out == (list(phot.wave_um).index(0.64),) and fit.max_um == 4.0
    assert fit.teff.value == pytest.approx(TEFF, rel=0.02)

    every_optical = phot.wave_um < 1.0  # nothing independent: no single band can be singled out
    assert fit_star_without_bad_points(phot, DISTANCE, GRID, suspects=every_optical).left_out == ()


def wise_case(w1: float, w2: float, w3: float, chi2: float = 100.0) -> int | None:
    """`bad_w2_position` for WISE fluxes given as multiples of the star; the fit has this chi2 (dof 5)."""
    bands = ["WISE.W1", "WISE.W2", "WISE.W3"]
    wave = np.array([3.35, 4.6, 11.6])
    flux = star_flux(wave) * np.array([w1, w2, w3])
    phot = Photometer(wave, flux, 0.03 * flux, np.zeros(3, dtype=bool))
    quantity = Quantity(1.0)
    fit = StellarFit(quantity, quantity, quantity, chi2, 5, 7, 0.0, "test", flux_at=star_flux)
    return bad_w2_position(bands, phot, fit)


def test_w2_is_dropped_only_when_it_looks_wrong() -> None:
    assert wise_case(3.0, 2.0, 1.2) == 1  # falls towards W3: not dust
    assert wise_case(2.0, 4.3, 20.0) is None  # rising excess: real dust
    assert wise_case(1.0, 2.0, 1.2) is None  # W1 is not too bright
    assert wise_case(3.0, 2.0, 1.2, chi2=5.0) is None  # the fit is good


def test_a_compilation_is_left_out_only_if_the_fit_is_good_without_it() -> None:
    phot = scaled_bands({0.55: 2.0, 0.76: 2.0})  # two wrong points from one compilation
    compilation = np.isin(phot.wave_um, [0.55, 0.76])
    fit = fit_star_without_bad_points(phot, DISTANCE, GRID, compilation=compilation, teff_start=5500.0)
    assert fit.left_out == tuple(np.flatnonzero(compilation)) and fit.n_points == len(STAR_BANDS) - 2
    good = fit_star_without_bad_points(photometry(), DISTANCE, GRID, compilation=compilation[:11])
    assert good.left_out == ()


def test_a_good_fit_or_a_near_infrared_deficit_keeps_every_band() -> None:
    assert fit_star_without_bad_points(photometry(), DISTANCE, GRID).max_um == 4.0
    low = scaled_bands({3.35: 0.4})  # poor, but nothing is above the star: not an excess
    fit = fit_star_without_bad_points(low, DISTANCE, GRID)
    assert fit.max_um == 4.0 and fit.n_points == len(STAR_BANDS)


# --- stellar fit ---


def test_stellar_fit_recovers_the_star() -> None:
    fit = star_fit()
    assert fit.teff.value == pytest.approx(TEFF, rel=0.02)
    assert fit.radius_rsun.value == pytest.approx(RADIUS, rel=0.05)
    expected = float(stellar_luminosity_lsun(RADIUS, TEFF))
    assert fit.luminosity_lsun.value == pytest.approx(expected, rel=0.1)
    assert fit.av == 0.0 and fit.n_points == len(STAR_BANDS) and fit.chi2 < 3
    assert fit.luminosity_lsun.err_lo is not None and fit.luminosity_lsun.err_hi is not None
    assert fit.luminosity_lsun.err_lo >= 0 and fit.luminosity_lsun.err_hi >= 0


def test_stellar_fit_without_a_start_temperature_and_with_noise() -> None:
    rng = np.random.default_rng(3)
    phot = photometry()
    noisy = Photometer(
        phot.wave_um,
        phot.flux_jy * (1 + 0.02 * rng.standard_normal(len(phot.wave_um))),
        phot.err_jy,
        phot.is_limit,
    )
    fit = fit_star(noisy, DISTANCE, GRID)
    assert fit.teff.value == pytest.approx(TEFF, rel=0.05)


def test_distance_error_widens_the_radius_error() -> None:
    narrow = fit_star(photometry(), DISTANCE, GRID, teff_start=5500.0)
    wide = fit_star(photometry(), DISTANCE, GRID, distance_err_pc=2.0, teff_start=5500.0)
    assert (wide.radius_rsun.err_hi or 0) > (narrow.radius_rsun.err_hi or 0)


def test_stellar_fit_needs_enough_photometry() -> None:
    phot = photometry()
    few = phot.select(np.arange(len(phot.wave_um)) < 3)
    with pytest.raises(ValueError, match="need 4"):
        fit_star(few, DISTANCE, GRID)


def test_stars_beyond_100_pc_are_reddened() -> None:
    far = _model_flux(GRID, np.array([0.55]), TEFF, 1.0, 200.0, 4.5, 0.0, extinction_av(200.0))
    unreddened = _model_flux(GRID, np.array([0.55]), TEFF, 1.0, 200.0, 4.5, 0.0, 0.0)
    assert far[0] < unreddened[0]


# --- disk formulas ---


def test_blackbody_radius_matches_the_sons_paper() -> None:
    # HD 10647: T = 44 K, L = 1.6 Lsun; the paper lists R_BB = 49 +- 6 au
    assert float(blackbody_radius_au(44.0, 1.6)) == pytest.approx(50.6, abs=0.2)


def test_temperature_and_radius_are_inverse_and_assumed_radius_follows_reasons() -> None:
    radius = float(blackbody_radius_au(60.0, 2.0))
    assert float(blackbody_temperature(radius, 2.0)) == pytest.approx(60.0)
    assert float(assumed_radius_au(1.0)) == pytest.approx(92.0)
    assert float(assumed_radius_au(10.0)) == pytest.approx(92.0 * 10**0.14)


def test_dust_mass_formula() -> None:
    mass = dust_mass_mearth(1e-3, 850.0, 50.0, 40.0, 1.0)  # 1 mJy at 850 micron, 50 pc, 40 K
    kappa = 1.7 * 0.1
    expected = 1e-3 * 1e-26 * (50 * 3.0856775814913673e16) ** 2 / (kappa * planck_nu(850.0, 40.0)) / 5.9722e24
    assert mass == pytest.approx(expected)
    assert dust_mass_mearth(2e-3, 850.0, 50.0, 40.0, 1.0) == pytest.approx(2 * mass)


# --- disk fit ---


def disk_inputs(temperature: float | None = 50.0, with_limit: bool = False) -> DiskInputs:
    stellar = star_fit(photometry(None))
    return DiskInputs(
        phot=photometry(temperature, with_limit),
        star_flux_at=stellar.flux_at,
        distance_pc=DISTANCE,
        distance_err_pc=None,
        luminosity_lsun=stellar.luminosity_lsun.value,
        luminosity_samples=stellar.luminosity_samples,
    )


def test_free_fit_recovers_the_disk() -> None:
    fit = fit_disk(disk_inputs(50.0), "free")
    assert fit.status == "ok" and fit.n_points == len(DISK_BANDS)
    assert fit.temperature_k.value == pytest.approx(50.0, rel=0.15)
    lum = star_fit(photometry(None)).luminosity_lsun.value
    assert fit.radius_au.value == pytest.approx(
        float(blackbody_radius_au(fit.temperature_k.value, lum)), rel=1e-3
    )
    assert 1e-6 < fit.fractional_luminosity.value < 1e-2
    assert fit.dust_mass_mearth is not None and fit.dust_mass_mearth.value > 0  # data at 850 micron
    assert fit.shape_free and fit.lambda0_um is not None and fit.beta is not None
    assert fit.temperature_k.err_lo is not None and fit.chi2 is not None


def test_the_temperature_cannot_go_below_wiens_law_for_the_longest_excess() -> None:
    inputs = disk_inputs(50.0)
    assert wien_limit(inputs) == (8.0, 850.0)  # millimetre data leave the usual lower bound
    # a clear excess at 24 micron only (the 60 micron point is the bare star): the true disk could be colder
    # than anything these data can show
    short = inputs.phot.select(inputs.phot.wave_um <= 60.0)
    stars = short.evaluate(inputs.star_flux_at)
    flux = np.where(short.wave_um == 24.0, stars * 1.5, np.where(short.wave_um > 4.0, stars, short.flux_jy))
    inputs.phot = Photometer(short.wave_um, flux, flux * 0.03, short.is_limit)
    limit, longest = wien_limit(inputs)
    assert longest == 24.0 and limit == pytest.approx(2897.8 / 24.0)
    fit = fit_disk(inputs, "free")
    assert fit.status == "ok" and fit.temperature_k.value >= limit * 0.999


def test_disk_flux_scale() -> None:
    lum = float(stellar_luminosity_lsun(RADIUS, TEFF))
    f_d = disk_module.dust_luminosity_lsun(DISTANCE, 50.0, LOG_OMEGA, 100.0, 1.0) / lum
    assert 3e-5 < f_d < 1e-3


def test_assumed_radius_fit_fixes_the_temperature_from_the_size_luminosity_relation() -> None:
    inputs = disk_inputs(50.0)
    fit = fit_disk(inputs, "assumed_radius")
    lum = inputs.luminosity_lsun
    radius = float(assumed_radius_au(lum))
    assert fit.status == "ok" and fit.radius_au.value == pytest.approx(radius)
    assert fit.temperature_k.value == pytest.approx(float(blackbody_temperature(radius, lum)))
    assert fit.temperature_k.err_hi is not None and fit.temperature_k.err_hi > 0  # from R0 and gamma


def test_resolved_radius_fit_uses_the_resolved_size() -> None:
    inputs = disk_inputs(50.0)
    fit = fit_disk(inputs, "resolved_radius", radius_au=Quantity(60.0, 5.0, 8.0))
    assert fit.status == "ok" and fit.radius_au.value == 60.0
    assert fit.temperature_k.value == pytest.approx(
        float(blackbody_temperature(60.0, inputs.luminosity_lsun))
    )
    assert fit_disk(inputs, "resolved_radius").status == "no_radius"


def test_no_excess_and_no_data() -> None:
    inputs = disk_inputs(None)  # star only, plus 12 and 24 micron photospheric points
    assert fit_disk(inputs, "free").status == "no_excess"
    nothing = DiskInputs(
        photometry(None).select(np.array(STAR_BANDS + [12.0, 24.0, 60.0]) < 4.0),
        inputs.star_flux_at,
        DISTANCE,
        None,
        1.0,
        np.array([]),
    )
    assert fit_disk(nothing, "free").status == "no_data"


def test_an_unconstraining_upper_limit_does_not_change_the_fit() -> None:
    plain = fit_disk(disk_inputs(50.0), "free")
    limited = fit_disk(disk_inputs(50.0, with_limit=True), "free")
    assert limited.temperature_k.value == pytest.approx(plain.temperature_k.value, rel=0.02)


def test_unknown_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown fit kind"):
        fit_disk(disk_inputs(50.0), "bogus")


# --- end to end ---


def make_star(session, with_disk: bool = True, distance: float | None = DISTANCE) -> Star:
    star = Star(simbad_oid=1, main_id="HD 1", ra_deg=1.0, dec_deg=1.0, distance_pc=distance)
    phot = photometry(50.0 if with_disk else None)
    for wave, flux, err, limit in zip(phot.wave_um, phot.flux_jy, phot.err_jy, phot.is_limit, strict=True):
        star.photometry.append(
            Photometry(
                band=f"b{wave}",
                wavelength_um=float(wave),
                flux_jy=float(flux),
                flux_err_jy=float(err),
                is_upper_limit=bool(limit),
                catalog="t",
            )
        )
    session.add(star)
    session.commit()
    return star


def test_fit_star_sed_stores_star_and_disk_results(session) -> None:
    star = make_star(session)
    report = fit_star_sed(session, star, grid=GRID)
    session.commit()

    assert report.stellar_status == "ok" and report.mass_source == "mist"
    assert report.disk_status == {"free": "ok", "assumed_radius": "ok", "resolved_radius": "no_radius"}
    assert star.tstar == pytest.approx(TEFF, rel=0.03) and star.rstar == pytest.approx(RADIUS, rel=0.06)
    assert star.lstar_err_lo is not None and star.tstar_err_hi is not None
    assert star.mstar == pytest.approx(float(main_sequence_mass(star.lstar)[0]), rel=0.15)
    assert star.mstar_source == "mist" and star.age_source == "mist" and star.moving_group == "field"
    assert star.age_myr > 0 and star.age_err_lo_myr is not None and star.mstar_err_hi is not None

    row = session.scalars(select(StellarFitRow)).one()
    assert row.status == "ok" and row.extinction_av == 0.0 and "PHOENIX" in row.model_grid
    fits = {f.kind: f for f in session.scalars(select(SedFit))}
    assert set(fits) == {"free", "assumed_radius", "resolved_radius"}
    assert fits["free"].status == "ok" and fits["resolved_radius"].status == "no_radius"
    disk = next(d for d in star.disks if d.method == "sed_fit")
    assert disk.is_primary and disk.dust_temperature_k == fits["free"].temperature_k
    assert disk.blackbody_radius_au == fits["free"].radius_au and disk.fractional_luminosity is not None
    assert disk.lambda0_um is not None and disk.beta is not None


def test_a_resolved_radius_from_observations_gives_the_third_fit(session) -> None:
    star = make_star(session)
    star.disks.append(Disk(component="cold", method="literature", bibcode="X"))
    star.disks[0].observations.append(
        DiskObservation(regime="mm", source="s", radius_au=80.0, radius_err_lo_au=5.0, radius_err_hi_au=6.0)
    )
    session.commit()
    report = fit_star_sed(session, star, grid=GRID)
    assert report.disk_status["resolved_radius"] == "ok"
    fit = session.scalars(
        select(SedFit).where(SedFit.kind == "resolved_radius", SedFit.component == "cold")
    ).one()
    assert fit.radius_au == 80.0


def test_a_radius_limit_is_not_a_resolved_radius(session) -> None:
    star = make_star(session)
    star.disks.append(Disk(component="cold", method="literature", bibcode="X"))
    star.disks[0].observations.append(
        DiskObservation(regime="mm", source="s", radius_au=80.0, radius_is_upper_limit=True)
    )
    session.commit()
    assert fit_star_sed(session, star, grid=GRID).disk_status["resolved_radius"] == "no_radius"


def test_fitting_again_replaces_results(session) -> None:
    star = make_star(session)
    for _ in range(2):
        fit_star_sed(session, star, grid=GRID)
        session.commit()
    assert len(session.scalars(select(SedFit).where(SedFit.component == "cold")).all()) == 3
    assert len(session.scalars(select(StellarFitRow)).all()) == 1
    assert len([d for d in star.disks if d.method == "sed_fit"]) == 1


def test_star_without_disk_excess_gets_stellar_values_only(session) -> None:
    star = make_star(session, with_disk=False)
    report = fit_star_sed(session, star, grid=GRID)
    assert report.stellar_status == "ok" and set(report.disk_status.values()) == {"no_excess"}
    assert star.lstar is not None and not [d for d in star.disks if d.method == "sed_fit"]


def test_star_without_distance_is_reported(session) -> None:
    star = make_star(session, distance=None)
    report = fit_star_sed(session, star, grid=GRID)
    assert report.stellar_status == "no_distance" and star.lstar is None and report.disk_status == {}


def test_without_the_isochrone_grid_the_main_sequence_relation_gives_the_mass(session, monkeypatch) -> None:
    monkeypatch.setattr(fit_module.mist, "grid_available", lambda: False)
    star = make_star(session)
    fit_star_sed(session, star, grid=GRID)
    assert star.mstar_source == "main_sequence" and star.age_myr is None


def test_gaia_flame_mass_and_age_come_first(session) -> None:
    star = make_star(session)
    for name, value in [
        ("mass_flame", 1.1), ("mass_flame_lower", 1.0), ("mass_flame_upper", 1.25),
        ("age_flame", 4.0), ("age_flame_lower", 3.0), ("age_flame_upper", 5.5),
    ]:  # fmt: skip
        star.measurements.append(Measurement(parameter=name, value=value, catalog="gaia_dr3_apsis"))
    session.commit()
    fit_star_sed(session, star, grid=GRID)
    assert star.mstar == 1.1 and star.mstar_source == "gaia_flame"
    assert star.mstar_err_lo == pytest.approx(0.1) and star.mstar_err_hi == pytest.approx(0.15)
    assert star.age_myr == pytest.approx(4000.0) and star.age_source == "gaia_flame"
    assert (star.age_err_lo_myr, star.age_err_hi_myr) == (pytest.approx(1000.0), pytest.approx(1500.0))


def test_an_uploaded_age_is_not_overwritten(session) -> None:
    star = make_star(session)
    star.age_myr, star.age_source = 45.0, "paper"
    star.measurements.append(Measurement(parameter="age_flame", value=4.0, catalog="gaia_dr3_apsis"))
    session.commit()
    fit_star_sed(session, star, grid=GRID)
    assert star.age_myr == 45.0 and star.age_source == "paper"


def test_fit_all_stars_and_the_group_view(session) -> None:
    make_star(session)
    reports = fit_all_stars(session, grid=GRID)
    assert [r.stellar_status for r in reports] == ["ok"]
    row = wide_table(session, catalog_priority=[]).iloc[0]
    assert row["moving_group"] == "field" and row["mstar_source"] == "mist"
    assert row["disk_lambda0_um"] > 0 and row["disk_beta"] >= 0 and row["disk_dust_temperature_k"] > 0


def test_photometer_ignores_non_positive_fluxes(session) -> None:
    star = make_star(session)
    star.photometry.append(Photometry(band="bad", wavelength_um=5.0, flux_jy=-1.0, catalog="t"))
    assert -1.0 not in photometer_for(star).flux_jy


def test_saturated_magnitudes_without_an_error_are_left_out(session) -> None:
    star = make_star(session)
    star.photometry.append(
        Photometry(
            band="W1", wavelength_um=3.35, flux_jy=500.0, magnitude=3.0, magnitude_err=None, catalog="allwise"
        )
    )
    star.photometry.append(
        Photometry(band="IRAS.5000", wavelength_um=5000.0, flux_jy=6.0, catalog="iras_psc")
    )
    phot = photometer_for(star)
    assert 500.0 not in phot.flux_jy  # a magnitude with no error is dropped
    assert 6.0 not in phot.flux_jy  # IRAS is never fitted


def test_iras_points_are_never_fitted_but_stay_in_the_database(session) -> None:
    star = make_star(session, with_disk=False)
    star.photometry.append(Photometry(band="IRAS.12", wavelength_um=12.0, flux_jy=9.0, catalog="iras_psc"))
    star.photometry.append(Photometry(band="IRAS.150", wavelength_um=150.0, flux_jy=1.0, catalog="iras_psc"))
    phot = photometer_for(star)
    assert 9.0 not in phot.flux_jy and 1.0 not in phot.flux_jy
    assert sum(p.catalog == "iras_psc" for p in star.photometry) == 2


def test_panstarrs_points_are_never_fitted_but_stay_in_the_database(session) -> None:
    """A saturated Pan-STARRS flux can be far too low with a tiny error, which would pin the stellar fit."""
    star = make_star(session, with_disk=False)
    star.photometry.append(
        Photometry(band="PS1.y", wavelength_um=0.962, flux_jy=1.29, flux_err_jy=0.0015, catalog="panstarrs1")
    )
    assert 1.29 not in photometer_for(star).flux_jy
    assert any(p.catalog == "panstarrs1" for p in star.photometry)


def test_fixed_temperature_fits_have_sensible_dust_mass_errors() -> None:
    """The amplitude is refitted for each temperature draw, so the mass error stays comparable to the mass."""
    fit = fit_disk(disk_inputs(50.0), "assumed_radius")
    mass = fit.dust_mass_mearth
    assert mass is not None and mass.value > 0 and mass.err_hi is not None
    assert mass.err_hi < 5 * mass.value


def point_photometer(wave: np.ndarray, flux: np.ndarray) -> Photometer:
    return Photometer(wave, flux, 0.1 * flux, np.zeros(len(wave), dtype=bool))


def test_best_log_omega_recovers_the_amplitude() -> None:
    wave = np.array([70.0, 160.0, 850.0])
    flux = modified_blackbody_jy(wave, 40.0, -12.0, 100.0, 1.0)
    assert disk_module.best_log_omega(
        point_photometer(wave, flux), flux, 0.1 * flux, 40.0, 100.0, 1.0
    ) == pytest.approx(-12.0)


def test_star_only_alma_point_is_not_a_total_flux() -> None:
    star = Star(simbad_oid=1, main_id="HD 1", ra_deg=0.0, dec_deg=0.0)
    for band, flux in [("ALMA.1.26mm", 5e-3), ("ALMA.star.1.26mm", 4e-5)]:
        star.photometry.append(Photometry(band=band, wavelength_um=1260.0, flux_jy=flux, catalog="reasons"))
    assert photometer_for(star).flux_jy.tolist() == [5e-3]


# --- colour corrections ---


def test_wise_correction_is_unity_for_the_reference_spectrum_and_follows_the_table() -> None:
    from avalanchedb.sed.colour import correction_for_band

    assert correction_for_band("WISE.W3", -2.0) == pytest.approx(1.0)
    assert correction_for_band("WISE.W3", 0.0) == pytest.approx(0.9169)
    assert correction_for_band("WISE.W1", 2.0) == pytest.approx(1.0084)
    assert correction_for_band("WISE.W3", 10.0) == pytest.approx(1.1344)  # beyond the table: clamped
    assert correction_for_band("2MASS.Ks", 1.0) == 1.0


def test_akari_correction_follows_the_blackbody_table() -> None:
    from avalanchedb.sed.colour import blackbody_index, correction_for_band

    # a 100 K black body is read from the table, a hot one tends to the Rayleigh-Jeans value
    slope_100k = float(blackbody_index(18.0, np.array([100.0]))[0])
    assert correction_for_band("AKARI.L18W", slope_100k) == pytest.approx(1.292, abs=1e-3)
    assert correction_for_band("AKARI.S9W", 2.0) == pytest.approx(1.200, abs=0.01)


def test_blackbody_index_limits() -> None:
    from avalanchedb.sed.colour import blackbody_index

    assert blackbody_index(10.0, np.array([1e7]))[0] == pytest.approx(2.0, abs=1e-3)
    assert blackbody_index(10.0, np.array([100.0]))[0] < -10


def test_local_index_of_a_power_law() -> None:
    from avalanchedb.sed.colour import local_index

    # F_nu proportional to nu^1 is proportional to wavelength^-1
    assert local_index(10.0, lambda w: 1.0 / np.asarray(w)) == pytest.approx(1.0)


def wise_star() -> Star:
    star = Star(simbad_oid=1, main_id="HD 1", ra_deg=0.0, dec_deg=0.0)
    star.photometry = [
        Photometry(band="WISE.W3", wavelength_um=11.56, flux_jy=0.10, flux_err_jy=0.01, catalog="allwise"),
        Photometry(band="2MASS.Ks", wavelength_um=2.16, flux_jy=1.0, flux_err_jy=0.02, catalog="twomass"),
    ]
    return star


def test_photometer_corrects_a_band_without_a_filter_by_its_table(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(fit_module, "response_for", lambda band: None)  # no filters: the tables apply
    star = wise_star()
    plain = photometer_for(star)
    flat = photometer_for(star, lambda w: np.ones_like(np.asarray(w, dtype=float)))  # F_nu constant: index 0
    assert plain.flux_jy.tolist() == [0.10, 1.0]
    assert flat.flux_jy[0] == pytest.approx(0.10 / 0.9169)
    assert flat.err_jy[0] == pytest.approx(0.01 / 0.9169)
    assert flat.flux_jy[1] == 1.0


def test_photometer_integrates_bands_that_have_filters_instead_of_correcting_them() -> None:
    photometer = photometer_for(wise_star(), lambda w: np.ones_like(np.asarray(w, dtype=float)))
    assert photometer.flux_jy.tolist() == [0.10, 1.0]  # no division: the integral does the correction
    assert photometer.responses is not None and all(r is not None for r in photometer.responses)
    assert photometer.missing_filters == ()


# --- second (warm) component ---


def two_component_inputs(with_warm: bool) -> DiskInputs:
    stellar = star_fit(photometry(None))
    wave = np.array(STAR_BANDS + [8.0, 10.0, 12.0, 18.0, 24.0, 35.0, 60.0, 70.0, 100.0, 160.0, 450.0, 850.0])
    flux = star_flux(wave)
    mask = wave >= 8.0
    flux[mask] += modified_blackbody_jy(wave[mask], 40.0, -11.8, 100.0, 1.0)
    if with_warm:
        flux[mask] += disk_module.warm_blackbody_jy(wave[mask], 150.0, -14.2)
    phot = Photometer(wave, flux, 0.03 * flux, np.zeros(len(wave), dtype=bool))
    return DiskInputs(
        phot, stellar.flux_at, DISTANCE, None, stellar.luminosity_lsun.value, stellar.luminosity_samples
    )


def test_warm_component_is_found_when_the_data_need_it() -> None:
    fit = fit_disk(two_component_inputs(True), "assumed_radius")
    assert fit.status == "ok" and fit.warm is not None
    assert fit.warm.temperature_k.value == pytest.approx(150.0, rel=0.2)
    assert fit.warm.bic_improvement >= disk_module.WARM_BIC_IMPROVEMENT
    assert len(fit.model_warm_flux_jy) == len(fit.model_wave_um)


def test_no_warm_component_for_a_single_cold_disk() -> None:
    assert fit_disk(two_component_inputs(False), "free").warm is None


def test_every_instrument_has_a_table_and_the_right_direction() -> None:
    from avalanchedb.sed.colour import blackbody_index, correction_for_band

    # a Rayleigh-Jeans source in an IRAS band is divided by K > 1 (power-law table, beyond the black bodies)
    assert correction_for_band("IRAS.12", 2.0) == pytest.approx(1.47)
    # SPIRE factors are multiplied (K_ColP), so the divisor is their inverse
    assert correction_for_band("SPIRE.250", -1.0) == pytest.approx(1.0)
    assert correction_for_band("SPIRE.250", 2.0) == pytest.approx(1 / 0.9454)
    # MIPS: the Rayleigh-Jeans power law is the reference
    assert correction_for_band("Spitzer.MIPS70", 2.0) == pytest.approx(1.001)
    # IRAC: a photosphere (Rayleigh-Jeans) uses the power-law table, 400 K dust the black-body table
    assert correction_for_band("IRAC.3.6", 2.0) == pytest.approx(1.0111)
    assert correction_for_band(
        "IRAC.3.6", float(blackbody_index(3.544, np.array([400.0]))[0])
    ) == pytest.approx(1.0614, abs=1e-3)
    # PACS (black body only): a 10 K source in the 70 micron band
    assert correction_for_band("PACS.70", float(blackbody_index(70.0, np.array([10.0]))[0])) == pytest.approx(
        3.640, abs=1e-2
    )


def test_papers_are_assumed_corrected_and_catalogs_not() -> None:
    from avalanchedb.sed.colour import correction_for_band, load_tables

    rules = load_tables().sources
    assert rules.already_corrected("paper_2018MNRAS.475.3046S") and rules.already_corrected("reasons")
    assert rules.already_corrected("sons")
    assert not rules.already_corrected("herschel_pacs70") and not rules.already_corrected(None)
    assert rules.already_corrected("spitzer_chen2014")  # override: Chen+2014 published corrected MIPS fluxes
    # the same band: a catalog flux is corrected, a paper flux (even with a catalog band name) is not
    assert correction_for_band("PACS.70", 0.0, catalog="herschel_pacs70") != 1.0
    assert correction_for_band("PACS.70", 0.0, catalog="paper_2018MNRAS.475.3046S") == 1.0
    assert correction_for_band("Spitzer.MIPS70", 2.0, catalog="spitzer_chen2014") == 1.0


def test_paper_photometry_names_are_not_corrected() -> None:
    from avalanchedb.sed.colour import CORRECTED_BANDS

    assert "PACS.70" in CORRECTED_BANDS and "PACS.70um" not in CORRECTED_BANDS
    assert "MIPS.24um" not in CORRECTED_BANDS  # published fluxes are used as given


# --- log g and [Fe/H] from the model fit ---


def surface_grid() -> PhoenixGrid:
    """A stand-in grid with two log g and two [M/H] nodes: the blue (< 0.6 micron) flux grows with log g and
    falls with [M/H], the way line blanketing changes the optical colours."""
    teff = np.arange(3000.0, 12001.0, 250.0)
    wave = np.logspace(np.log10(0.05), np.log10(5.4), 400)
    base = np.log10(np.array([np.pi * planck_nu(wave, t) * 1e26 for t in teff]))
    blue = (wave < 0.6).astype(float)
    loggs, mhs = np.array([4.0, 5.0]), np.array([-0.5, 0.5])
    cube = np.array(
        [[base + 0.25 * (g - 4.5) * blue - 0.30 * m * blue for g in loggs] for m in mhs]
    )  # shape (mh, logg, teff, wave)
    return PhoenixGrid(teff, loggs, mhs, wave, cube)


def surface_photometry(grid: PhoenixGrid, logg: float, mh: float) -> Photometer:
    wave = np.array([0.36, 0.44, 0.55, 0.64, 0.79, 1.235, 1.662, 2.159, 3.35])
    solid = (RADIUS * 6.957e8 / (DISTANCE * 3.0856775814913673e16)) ** 2
    flux = grid.surface_flux_jy(wave, TEFF, logg, mh) * solid
    return Photometer(wave, flux, 0.02 * flux, np.zeros(len(wave), dtype=bool))


def test_grid_interpolates_in_logg_and_metallicity() -> None:
    grid = surface_grid()
    wave = np.array([0.4, 2.0])
    low, high = grid.surface_flux_jy(wave, 6000.0, 4.0, 0.0), grid.surface_flux_jy(wave, 6000.0, 5.0, 0.0)
    middle = grid.surface_flux_jy(wave, 6000.0, 4.5, 0.0)
    assert middle[0] == pytest.approx(np.sqrt(low[0] * high[0]))  # linear in log flux
    assert middle[1] == pytest.approx(low[1])  # the red flux does not depend on log g
    # outside the grid the edge is used
    assert grid.surface_flux_jy(wave, 6000.0, 9.0, 0.0)[0] == pytest.approx(high[0])


def test_the_fit_finds_logg_and_feh_between_grid_nodes() -> None:
    grid = surface_grid()
    fit = fit_star(surface_photometry(grid, 4.4, 0.15), DISTANCE, grid, teff_start=5500.0, logg=4.5, mh=0.0)
    assert fit.logg.value == pytest.approx(4.4, abs=0.15) and fit.feh.value == pytest.approx(0.15, abs=0.2)
    assert fit.teff.value == pytest.approx(TEFF, rel=0.04)
    assert fit.logg.err_lo is not None and fit.feh.err_hi is not None  # the errors come from the covariance
    assert "logg=" in fit.model_grid


def test_a_grid_with_one_node_leaves_logg_and_feh_at_their_start_values() -> None:
    fit = star_fit()  # the one-node stand-in grid
    assert (fit.logg.value, fit.feh.value) == (4.5, 0.0)
    assert fit.logg.err_lo is None and fit.feh.err_lo is None


def test_fit_surface_false_keeps_the_start_values() -> None:
    grid = surface_grid()
    fit = fit_star(
        surface_photometry(grid, 4.4, 0.15),
        DISTANCE,
        grid,
        teff_start=5500.0,
        logg=4.7,
        mh=0.2,
        fit_surface=False,
    )
    assert (fit.logg.value, fit.feh.value) == (4.7, 0.2) and fit.logg.err_lo is None


def test_logg_and_feh_are_stored_on_the_star(session) -> None:
    grid = surface_grid()
    star = make_star(session)
    fit_star_sed(session, star, grid=grid)
    session.commit()
    assert star.logg is not None and 4.0 <= star.logg <= 5.0
    assert star.feh is not None and -0.5 <= star.feh <= 0.5
    assert star.logg_err_lo is not None and star.feh_err_hi is not None
    row = session.scalars(select(StellarFitRow)).one()
    assert f"logg={star.logg:.2f}" in row.model_grid


def test_priors_keep_logg_and_feh_sensible_when_the_data_cannot_constrain_them() -> None:
    grid = surface_grid()
    wave = np.array(
        [0.79, 1.235, 1.662, 2.159, 3.35, 3.9]
    )  # red bands only: no sensitivity to log g or [M/H]
    solid = (RADIUS * 6.957e8 / (DISTANCE * 3.0856775814913673e16)) ** 2
    flux = grid.surface_flux_jy(wave, TEFF, 4.4, 0.0) * solid
    phot = Photometer(wave, flux, 0.02 * flux, np.zeros(len(wave), dtype=bool))
    held = fit_star(
        phot, DISTANCE, grid, teff_start=5500.0, logg=4.4, logg_prior=(4.4, 0.3), mh_prior=(0.0, 0.3)
    )
    assert held.logg.value == pytest.approx(4.4, abs=0.1) and abs(held.feh.value) < 0.15
    assert (
        0 < held.logg.err_hi < 0.45 and 0 < held.feh.err_hi < 0.45
    )  # the prior, not the grid edge, sets them
    unconstrained = fit_star(phot, DISTANCE, grid, teff_start=5500.0, logg=4.4)
    assert (
        unconstrained.logg.err_lo is None or unconstrained.logg.err_hi > held.logg.err_hi
    )  # wider or unusable


def test_stellar_fit_row_says_which_priors_were_used(session) -> None:
    star = make_star(session)
    fit_star_sed(session, star, grid=surface_grid())
    session.commit()
    row = session.scalars(select(StellarFitRow)).one()
    assert "priors: log g 4.40 +- 0.50 (default)" in row.message  # no Gaia log g for this star
    session.add(Measurement(star_id=star.id, parameter="logg_gspphot", value=4.2, catalog="gaia_dr3"))
    session.commit()
    fit_star_sed(session, star, grid=surface_grid())
    session.commit()
    assert "log g 4.20 +- 0.30 (Gaia GSP-Phot)" in session.scalars(select(StellarFitRow)).one().message


def test_a_failed_fit_clears_the_values_an_earlier_fit_left(session) -> None:  # noqa: ANN001
    """A star that no longer has enough photometry keeps no stellar values from an older fit."""
    star = make_star(session)
    assert fit_star_sed(session, star, grid=GRID).stellar_status == "ok"
    star.age_myr, star.age_source = 100.0, "mist"
    session.commit()
    assert star.tstar is not None and star.mstar is not None
    for point in list(star.photometry):
        if point.wavelength_um < 4.0:
            point.wavelength_um = 20.0  # nothing left between 0.3 and 4 micron
    session.commit()
    report = fit_star_sed(session, star, grid=GRID)
    assert report.stellar_status == "too_few_points"
    assert all(getattr(star, name) is None for name in ("tstar", "rstar", "lstar", "logg", "feh", "mstar"))
    assert star.tstar_err_lo is None and star.mstar_source is None and star.age_source is None
    assert not [d for d in star.disks if d.method == "sed_fit"]


def test_left_out_near_infrared_points_are_recorded_and_shown_as_unused(session) -> None:
    star = make_star(session, with_disk=False)
    for p in star.photometry:
        if p.wavelength_um in (2.159, 3.35):
            p.flux_jy *= 2.0
    session.commit()
    fit_star_sed(session, star, grid=GRID)
    session.commit()

    row = session.scalars(select(StellarFitRow)).one()
    assert row.max_wavelength_um == 1.9 and "near-infrared excess" in row.message
    used = {p["wavelength_um"]: p["used"] for p in sed_curves(session, star, GRID)["points"]}
    assert not used[2.159] and not used[3.35] and used[1.662] and used[12.0]


def test_compiled_photometry_is_counted_once() -> None:
    def point(catalog: str, band: str, flux: float, limit: bool = False) -> Photometry:
        return Photometry(band=band, wavelength_um=70.0, flux_jy=flux, catalog=catalog, is_upper_limit=limit)

    def used(*rows: Photometry) -> list[str]:
        return sorted(f"{p.catalog}:{p.band}" for p in fit_module.drop_compiled_copies(list(rows)))

    # WISE and IRAS copies are never fitted, even with nothing to replace them
    assert used(point("cotten2016", "WISE.W3", 0.1), point("cotten2016", "IRAS.60", 0.2)) == []
    # a value from a paper we have nothing for is used
    assert used(point("cotten2016", "Spitzer.MIPS70", 0.02)) == ["cotten2016:Spitzer.MIPS70"]
    # the same filter measured by another source: the other source wins
    chen = point("spitzer_chen2014", "Spitzer.MIPS70", 0.025)
    assert used(chen, point("cotten2016", "Spitzer.MIPS70", 0.02)) == ["spitzer_chen2014:Spitzer.MIPS70"]
    # a limit never turns back into a detection when the values are the same
    limit = point("spitzer_chen2014", "Spitzer.MIPS70", 0.020, limit=True)
    assert used(limit, point("cotten2016", "Spitzer.MIPS70", 0.020)) == ["spitzer_chen2014:Spitzer.MIPS70"]
    # but a different, detected value does join an upper limit
    assert len(used(limit, point("cotten2016", "Spitzer.MIPS70", 0.008))) == 2
    # a paper's value replaces the Herschel point-source flux
    herschel = point("herschel_pacs70", "PACS.70", 0.25)
    assert used(herschel, point("cotten2016", "PACS.70", 0.31)) == ["cotten2016:PACS.70"]


def test_a_star_cooler_than_the_grid_gets_no_disk_fit(session) -> None:
    star = make_star(session)
    fit_star_sed(session, star, grid=GRID)  # an earlier fit with disk values, which must not stay
    session.commit()
    for point in star.photometry:  # a 2500 K star, below the grid's 3000 K
        point.flux_jy = float(np.pi * planck_nu(point.wavelength_um, 2500.0) * 1e26 * 1e-17)
        point.flux_err_jy = 0.03 * point.flux_jy
    session.commit()

    report = fit_star_sed(session, star, grid=GRID)
    session.commit()

    assert report.stellar_status == "ok" and star.tstar == pytest.approx(3000.0, abs=1.0)
    assert set(report.disk_status.values()) == {"poor_star_fit"}
    fits = session.scalars(select(SedFit)).all()
    assert len(fits) == 3 and all(f.fractional_luminosity is None for f in fits)
    assert "cooler than the coolest model" in fits[0].message
    assert not [d for d in star.disks if d.method == "sed_fit"]


def test_an_upper_limit_is_left_out_where_the_same_filter_was_measured() -> None:
    def point(catalog: str, band: str, wave: float, flux: float, limit: bool = False) -> Photometry:
        return Photometry(catalog=catalog, band=band, wavelength_um=wave, flux_jy=flux, is_upper_limit=limit)

    star = Star(simbad_oid=1, main_id="HD 1", ra_deg=1.0, dec_deg=1.0)
    star.photometry = [
        point("cotten2016", "Spitzer.MIPS70", 70.0, 0.337),
        point("spitzer_chen2014", "Spitzer.MIPS70", 70.0, 0.015, limit=True),
        point("herschel_pacs100", "PACS.100", 100.0, 0.23),
        point("paper_X", "PACS.100um", 100.0, 0.1, limit=True),  # another name for the same filter
        point("herschel_pacs160", "PACS.160", 160.0, 0.5, limit=True),  # nothing measured here: kept
    ]

    used = {(p.catalog, p.band) for p in fit_photometry_rows(star)}

    assert used == {
        ("cotten2016", "Spitzer.MIPS70"),
        ("herschel_pacs100", "PACS.100"),
        ("herschel_pacs160", "PACS.160"),
    }


def test_a_limit_below_a_detection_at_nearly_the_same_wavelength_is_left_out() -> None:
    def point(band: str, wave: float, flux: float, limit: bool = False) -> Photometry:
        return Photometry(catalog="x", band=band, wavelength_um=wave, flux_jy=flux, is_upper_limit=limit)

    detection = point("PACS.70", 70.0, 0.195)
    below = point("Spitzer.MIPS70", 71.0, 0.083, limit=True)  # contradicted by the PACS detection
    above = point("Spitzer.MIPS70", 70.0, 0.3, limit=True)  # harmless, so kept
    elsewhere = point("Spitzer.MIPS24", 24.0, 0.01, limit=True)  # nothing near it: kept

    used = fit_module.drop_limits_where_the_band_was_measured([detection, below, above, elsewhere])

    assert used == [detection, above, elsewhere]
