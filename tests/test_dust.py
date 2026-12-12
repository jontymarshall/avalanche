import numpy as np
import pytest
from sqlalchemy import select
from test_sed import DISTANCE, GRID, RADIUS, TEFF, make_star, star_flux

from avalanchedb.models import SedFit
from avalanchedb.sed import dust
from avalanchedb.sed.curves import sed_curves
from avalanchedb.sed.disk import DiskInputs
from avalanchedb.sed.fit import fit_star_sed
from avalanchedb.sed.stellar import Photometer, Quantity, stellar_luminosity_lsun

LUMINOSITY = float(stellar_luminosity_lsun(RADIUS, TEFF))
SMALL = {"n_grains": 25, "n_rings": 7}  # a coarse basis keeps the tests quick
AU = 1.495978707e11
BANDS = np.array(
    [0.55, 1.235, 2.159, 3.35, 12.0, 24.0, 35.0, 70.0, 100.0, 160.0, 250.0, 450.0, 850.0, 1300.0]
)


def basis_for(radius_au: float = 50.0, width_au: float | None = 20.0) -> dust.DustBasis:
    return dust.build_basis(
        star_flux(dust.WAVE_UM), teff_k=TEFF, radius_rsun=RADIUS, luminosity_lsun=LUMINOSITY,
        distance_pc=DISTANCE, belt_radius_au=radius_au, belt_width_au=width_au, **SMALL,
    )  # fmt: skip


@pytest.fixture(scope="module")
def basis() -> dust.DustBasis:
    return basis_for()


# --- the physics ---


def test_the_mass_scales_to_another_largest_grain_size() -> None:
    mass = 0.0234
    assert dust.mass_for_largest_grain(mass, -3.5, 4.0, 3000.0, 3000.0) == pytest.approx(mass)
    one_mm = dust.mass_for_largest_grain(mass, -3.5, 4.0, 3000.0, 1000.0)
    ten_mm = dust.mass_for_largest_grain(mass, -3.5, 4.0, 3000.0, 10000.0)
    assert one_mm < mass < ten_mm
    assert one_mm / mass == pytest.approx((1000.0**0.5 - 4.0**0.5) / (3000.0**0.5 - 4.0**0.5))
    assert dust.mass_for_largest_grain(mass, -4.0, 4.0, 3000.0, 3000.0 / 2) > 0  # the q + 4 = 0 branch
    with pytest.raises(ValueError):
        dust.mass_for_largest_grain(mass, -3.5, 4.0, 3000.0, 3.0)


def test_grain_temperatures_follow_size_big_grains_are_blackbody_small_ones_hotter(basis) -> None:  # noqa: ANN001
    blackbody = 278.3 / 50.0**0.5 * LUMINOSITY**0.25
    assert basis.temperature_k[-1] == pytest.approx(blackbody, rel=0.1)
    assert basis.temperature_k[0] > 1.5 * blackbody  # sub-micron grains emit badly and run hot


def test_a_belt_of_big_grains_re_emits_what_it_absorbs(basis) -> None:  # noqa: ANN001
    """Energy balance: with 300-1000 micron grains the dust luminosity is the geometric cross-section over
    4 pi r^2 (times Qabs, about 0.9 for large silicate spheres, which is why it is not exact)."""
    mass = 0.01
    log_a, weights, grain_mass = dust.size_weights(basis, -3.5, 300.0)
    grains = mass * dust.M_EARTH_KG / np.sum(weights * grain_mass)
    cross_section = grains * np.sum(weights * np.pi * (np.exp(log_a) * 1e-6) ** 2)
    expected = cross_section / (4 * np.pi * (50.0 * AU) ** 2)
    flux = dust.disc_flux_jy(basis, mass, -3.5, 300.0)
    assert dust.fractional_luminosity(basis, flux, LUMINOSITY) == pytest.approx(expected, rel=0.2)


def test_the_flux_is_linear_in_the_dust_mass(basis) -> None:  # noqa: ANN001
    one = dust.disc_flux_jy(basis, 0.01, -3.5, 1.0)
    assert np.allclose(dust.disc_flux_jy(basis, 0.03, -3.5, 1.0), 3 * one)


def test_q_is_the_exponent_of_dn_da_not_of_the_log_bins(basis) -> None:  # noqa: ANN001
    log_a, weights, _ = dust.size_weights(basis, -3.5, 1.0)
    sizes = np.exp(log_a)
    per_size = weights / np.gradient(log_a) / sizes  # number per unit a: dn/da
    assert per_size[-1] / per_size[0] == pytest.approx((sizes[-1] / sizes[0]) ** -3.5)


def test_small_grains_make_the_dust_hotter_and_a_steeper_distribution_has_less_mm_emission(basis) -> None:  # noqa: ANN001
    assert dust.mean_temperature(basis, -3.5, 0.5) > dust.mean_temperature(basis, -3.5, 20.0)
    far_ir, mm = (int(np.argmin(abs(basis.wave_um - w))) for w in (70.0, 850.0))
    steep = dust.disc_flux_jy(basis, 0.01, -4.5, 1.0)
    shallow = dust.disc_flux_jy(basis, 0.01, -3.0, 1.0)
    assert steep[far_ir] / steep[mm] > shallow[far_ir] / shallow[mm]


def test_the_belt_width_defaults_to_the_reasons_median_and_is_limited() -> None:
    assert dust.belt_geometry(100.0, None) == (100.0 - 35.0, 100.0 + 35.0)
    assert dust.belt_geometry(100.0, 20.0) == (90.0, 110.0)
    inner, outer = dust.belt_geometry(100.0, 500.0)
    assert inner == pytest.approx(10.0) and outer == pytest.approx(190.0)


def test_the_blowout_size_grows_with_luminosity() -> None:
    assert dust.blowout_size_um(1.0) == pytest.approx(0.8)
    assert dust.blowout_size_um(10.0) > dust.blowout_size_um(1.0)


# --- the fit ---


def synthetic_inputs(
    basis: dust.DustBasis, mass: float, q: float, amin: float, with_excess: bool = True
) -> DiskInputs:
    flux = star_flux(BANDS)
    if with_excess:
        disc = dust.disc_flux_jy(basis, mass, q, amin)
        flux = flux + np.where(BANDS >= 4.0, np.interp(BANDS, basis.wave_um, disc), 0.0)
    phot = Photometer(BANDS, flux, 0.05 * flux, np.zeros(len(BANDS), dtype=bool))
    return DiskInputs(
        phot=phot, star_flux_at=star_flux, distance_pc=DISTANCE, distance_err_pc=None,
        luminosity_lsun=LUMINOSITY, luminosity_samples=np.array([]),
        star_teff_k=TEFF, star_radius_rsun=RADIUS, star_av=0.0,
    )  # fmt: skip


def test_the_fit_recovers_the_mass_of_a_belt_it_made() -> None:
    truth = basis_for(50.0, None)  # the fit's belt: the default width
    inputs = synthetic_inputs(truth, mass=0.05, q=-3.5, amin=2.0)
    fit = dust.fit_disk_dust(inputs, "resolved_radius", radius_au=Quantity(50.0, 2.0, 2.0), **SMALL)
    assert fit.status == "ok" and fit.model == "artefact"
    assert fit.dust_mass_mearth.value == pytest.approx(0.05, rel=0.3)
    assert fit.chi2 / fit.dof < 2.0
    assert fit.size_exponent.value == pytest.approx(-3.5, abs=0.6) and fit.size_exponent.err_hi > 0
    assert fit.amin_um.value > 0 and fit.amax_um == 3000.0
    assert fit.radius_au.value == 50.0 and fit.width_au == pytest.approx(35.0)
    assert 20 < fit.temperature_k.value < 90 and fit.fractional_luminosity.value > 0
    assert len(fit.model_wave_um) == len(fit.model_flux_jy) == len(dust.WAVE_UM)


def test_an_observed_width_is_used_and_an_assumed_radius_follows_the_luminosity_relation() -> None:
    inputs = synthetic_inputs(basis_for(50.0, 12.0), mass=0.05, q=-3.5, amin=2.0)
    resolved = dust.fit_disk_dust(inputs, "resolved_radius", radius_au=Quantity(50.0), width_au=12.0, **SMALL)
    assert resolved.width_au == pytest.approx(12.0) and "observed width" in resolved.message
    assumed = dust.fit_disk_dust(inputs, "assumed_radius", **SMALL)
    assert assumed.radius_au.value == pytest.approx(92.0 * LUMINOSITY**0.14) and assumed.radius_au.err_hi > 0
    assert "assumed belt" in assumed.message


def test_the_fit_reports_why_it_did_not_run() -> None:
    inputs = synthetic_inputs(basis_for(), 0.05, -3.5, 2.0)
    assert dust.fit_disk_dust(inputs, "resolved_radius", **SMALL).status == "no_radius"
    flat = synthetic_inputs(basis_for(), 0.05, -3.5, 2.0, with_excess=False)
    assert dust.fit_disk_dust(flat, "assumed_radius", **SMALL).status == "no_excess"
    few = synthetic_inputs(basis_for(), 0.05, -3.5, 2.0)
    few.phot = few.phot.select(few.phot.wave_um < 30.0)
    assert dust.fit_disk_dust(few, "assumed_radius", **SMALL).status == "no_data"
    inputs.star_teff_k = None
    assert dust.fit_disk_dust(inputs, "assumed_radius", **SMALL).status == "failed"
    with pytest.raises(ValueError, match="no fit kind"):
        dust.fit_disk_dust(inputs, "free")


# --- the extrapolated disk mass ---


def test_the_disk_mass_follows_krivov_and_wyatt_2021() -> None:
    mass, q, amin = 0.05, -3.5, 2.0
    # the dust mass rescaled to grains up to 1 mm, then Eq. 9 with breaks at 1 mm, 1 km and 200 km
    below_1mm = mass * (1000.0**0.5 - amin**0.5) / (3000.0**0.5 - amin**0.5)
    expected = below_1mm * (0.5 / 1.2) * (1e9 / 1e3) ** 0.3 * (2e11 / 1e9) ** 1.2
    assert dust.disk_masses_mearth(mass, q, amin)[0] == pytest.approx(expected)
    # one value per draw; a slope of -4 or steeper is beyond the law and counts as its limit, 0
    draws = dust.disk_masses_mearth(np.array([mass, 2 * mass, mass]), np.array([q, q, -4.2]), amin)
    assert draws == pytest.approx([expected, 2 * expected, 0.0])
    rng = np.random.default_rng(1)
    spread = (rng.normal(mass, 0.005, 200), np.full(200, q), np.full(200, amin))
    value = dust.disk_mass_quantity(mass, q, amin, spread)
    assert value.value == pytest.approx(expected) and value.err_lo == pytest.approx(0.1 * expected, rel=0.3)
    assert dust.disk_mass_quantity(mass, q, amin, None).err_hi is None
    assert dust.disk_mass_quantity(mass, -4.0, amin, spread).value is None


# --- storage and plotting ---


def test_the_pipeline_stores_dust_fits_and_leaves_the_free_fit_a_blackbody(session) -> None:  # noqa: ANN001
    star = make_star(session)
    report = fit_star_sed(session, star, grid=GRID)
    session.commit()
    assert report.disk_status["assumed_radius"] == "ok"
    rows = {r.kind: r for r in session.scalars(select(SedFit).where(SedFit.component == "cold"))}
    assert rows["free"].model is None and rows["free"].size_exponent is None
    row = rows["assumed_radius"]
    assert row.model == "artefact" and row.amax_um == 3000.0 and row.width_au > 0
    assert row.size_exponent is not None and row.amin_um is not None
    assert row.dust_mass_mearth > 0 and "artefact" in row.message
    if row.size_exponent > -4.0:
        assert row.disk_mass_mearth > row.dust_mass_mearth and row.disk_mass_err_hi_mearth > 0
    else:  # the size law of the disk mass stops at q = -4, and the fit says why there is none
        assert row.disk_mass_mearth is None and "no disk mass" in row.message
    assert rows["free"].disk_mass_mearth is None  # a blackbody has no size distribution to extrapolate
    disk = next(d for d in star.disks if d.method == "sed_fit")
    assert disk.disk_mass_mearth is None  # no resolved radius here, and the assumed radius is not used
    warm = session.scalars(select(SedFit).where(SedFit.kind == "assumed_radius", SedFit.component == "warm"))
    assert warm.all() == []  # no second blackbody is added to the dust model


def test_the_curves_rebuild_the_dust_fit_from_the_stored_values(session) -> None:  # noqa: ANN001
    star = make_star(session)
    fit_star_sed(session, star, grid=GRID)
    session.commit()
    curves = sed_curves(session, star, GRID)
    assert curves is not None
    cold = np.array(curves["fits"]["assumed_radius"]["cold"])
    wave = np.array(curves["wave_um"])
    assert cold[wave < 4.0].max() == 0.0 and cold.max() > 0
    assert cold[np.argmin(abs(wave - 70.0))] > cold[np.argmin(abs(wave - 1000.0))]  # a far-infrared peak


# --- the inner belt ---


def two_belt_inputs(inner_mass: float) -> DiskInputs:
    outer, inner = basis_for(50.0, None), basis_for(4.0, None)
    inputs = synthetic_inputs(outer, mass=0.05, q=-3.5, amin=2.0)
    inner_flux = dust.disc_flux_jy(inner, inner_mass, -3.5, 2.0)
    flux = inputs.phot.flux_jy + np.where(BANDS >= 4.0, np.interp(BANDS, inner.wave_um, inner_flux), 0.0)
    inputs.phot = Photometer(BANDS, flux, 0.05 * flux, np.zeros(len(BANDS), dtype=bool))
    return inputs


def test_an_inner_belt_is_found_when_the_data_need_one() -> None:
    fit = dust.fit_disk_dust(two_belt_inputs(3e-4), "resolved_radius", radius_au=Quantity(50.0), **SMALL)
    assert fit.status == "ok" and fit.inner is not None and fit.inner.bic_improvement >= 10
    assert 1.0 < fit.inner.radius_au.value < 15.0 and fit.inner.temperature_k.value > 100
    assert fit.inner.dust_mass_mearth.value > 0 and fit.inner.fractional_luminosity.value > 0
    assert fit.model_inner_flux_jy.max() > 0 and "inner belt" in fit.message
    assert fit.dust_mass_mearth.value == pytest.approx(0.05, rel=0.5)  # the main belt is still the main belt


def test_no_inner_belt_is_added_when_one_belt_will_do() -> None:
    inputs = synthetic_inputs(basis_for(50.0, None), mass=0.05, q=-3.5, amin=2.0)
    fit = dust.fit_disk_dust(inputs, "resolved_radius", radius_au=Quantity(50.0), **SMALL)
    assert fit.inner is None and not fit.model_inner_flux_jy.any()


def test_there_is_no_room_for_an_inner_belt_around_a_tiny_belt() -> None:
    assert dust.inner_radius_range(1.0, 0.5) is None
    low, high = dust.inner_radius_range(1.0, 100.0)
    assert 10**low == pytest.approx(0.5) and 10**high == pytest.approx(60.0)


def test_the_inner_belt_is_stored_as_its_own_row_and_removed_when_it_goes(session) -> None:  # noqa: ANN001
    from avalanchedb.sed.fit import _store_disk_fit

    star = make_star(session)
    fit = dust.fit_disk_dust(two_belt_inputs(3e-4), "resolved_radius", radius_au=Quantity(50.0), **SMALL)
    _store_disk_fit(session, star, fit)
    session.commit()
    rows = {r.component: r for r in session.scalars(select(SedFit).where(SedFit.kind == "resolved_radius"))}
    assert set(rows) == {"cold", "inner"}
    inner = rows["inner"]
    assert inner.model == "artefact" and inner.radius_au == pytest.approx(fit.inner.radius_au.value)
    assert inner.size_exponent == pytest.approx(fit.size_exponent.value)  # the grains are shared
    assert inner.width_au == pytest.approx(fit.inner.width_au) and "BIC" in inner.message
    assert inner.disk_mass_mearth == pytest.approx(fit.inner.disk_mass_mearth.value)
    fit.inner = None
    _store_disk_fit(session, star, fit)
    session.commit()
    kinds = session.scalars(select(SedFit.component).where(SedFit.kind == "resolved_radius")).all()
    assert kinds == ["cold"]


def test_the_model_continues_past_3_mm_for_centimetre_data(basis) -> None:  # noqa: ANN001
    flux = dust.disc_flux_jy(basis, 0.01, -3.5, 1.0)
    at = dust._model_at(basis, flux)
    last_slope = np.log(flux[-1] / flux[-2]) / np.log(basis.wave_um[-1] / basis.wave_um[-2])
    values = at(np.array([0.01, basis.wave_um[0], 3000.0, 6760.0, 30000.0]))
    assert values[0] == 0.0 and values[1] > 0  # nothing shortward of the grid
    assert values[3] == pytest.approx(flux[-1] * (6760.0 / basis.wave_um[-1]) ** last_slope, rel=1e-6)
    assert 0 < values[4] < values[3] < values[2]  # a falling tail, not zero


def test_the_resolved_models_disk_mass_goes_on_the_disk_row_and_in_the_sample_table(session) -> None:  # noqa: ANN001
    from avalanchedb.db import wide_table
    from avalanchedb.sed.fit import _write_sed_fit_disk

    star = make_star(session)
    inputs = synthetic_inputs(basis_for(50.0, None), mass=0.05, q=-3.5, amin=2.0)
    resolved = dust.fit_disk_dust(inputs, "resolved_radius", radius_au=Quantity(50.0), **SMALL)
    free = dust.DiskFit("free", "ok")
    _write_sed_fit_disk(session, star, free, resolved)
    session.commit()
    row = wide_table(session).iloc[0]
    assert row["disk_mass_mearth"] == pytest.approx(resolved.disk_mass_mearth.value)
    assert row["disk_mass_err_lo_mearth"] > 0
