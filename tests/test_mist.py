import numpy as np
import pytest

from avalanchedb.sed import mist
from avalanchedb.sed.stellar import Quantity


def star(teff: float, lum: float) -> tuple[Quantity, Quantity]:
    return Quantity(teff, 60.0, 60.0), Quantity(lum, 0.05 * lum, 0.05 * lum)


def test_the_committed_grid_matches_its_checksum_and_covers_the_metallicities() -> None:
    mist.verify_shipped_grid()
    grid = mist.load_grid()
    assert grid.feh.min() == -4.0 and grid.feh.max() == 0.5 and len(grid.sets) == len(grid.feh)


def test_a_corrupt_grid_is_refused(tmp_path) -> None:  # noqa: ANN001
    path = tmp_path / "grid.npz"
    path.write_bytes(b"not the grid")
    checksum = tmp_path / "grid.sha256"
    checksum.write_text("0" * 64)
    with pytest.raises(ValueError, match="does not match"):
        mist.verify_shipped_grid(path, checksum)


def test_a_solar_star_has_about_a_solar_mass_and_a_wide_age_range() -> None:
    result = mist.isochrone_mass_and_age(*star(5772.0, 1.0), feh=0.0)
    assert result is not None and result.mass.value == pytest.approx(1.0, abs=0.06)
    assert result.age_myr.err_lo > 500 and result.age_myr.err_hi > 500  # a main-sequence age is loose


def test_a_hotter_more_luminous_star_is_more_massive() -> None:
    masses = [
        mist.isochrone_mass_and_age(*star(t, lum), feh=0.0).mass.value
        for t, lum in [(4500, 0.2), (5800, 1.0), (8500, 20.0)]
    ]
    assert masses == sorted(masses) and masses[-1] == pytest.approx(2.0, abs=0.15)


def test_a_star_far_from_every_isochrone_gets_nothing() -> None:
    assert mist.isochrone_mass_and_age(*star(10000.0, 0.001), feh=0.0) is None  # a white dwarf


def test_the_nearest_metallicity_is_used() -> None:
    result = mist.isochrone_mass_and_age(*star(5772.0, 1.0), feh=-0.6)
    assert result is not None and result.feh_used == -0.5
    assert mist.isochrone_mass_and_age(*star(5772.0, 1.0), feh=None).feh_used == 0.0


def test_weighted_percentiles_follow_the_weights() -> None:
    values = np.array([1.0, 2.0, 3.0])
    heavy = mist.weighted_percentiles(values, np.array([0.01, 1.0, 0.01]), (16, 50, 84))
    assert heavy[1] == pytest.approx(2.0) and heavy[2] - heavy[0] < 1.5
    low, mid, high = mist.weighted_percentiles(values, np.array([1.0, 1.0, 1.0]), (16, 50, 84))
    assert low < mid < high and mid == pytest.approx(2.0)
