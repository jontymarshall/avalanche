"""The BT-NextGen grid: file names, binning, gap filling, saving and which grid is used (synthetic files)."""

import numpy as np
import pytest

from avalanchedb.sed import btnextgen, grids
from avalanchedb.sed.phoenix import LIGHT_SPEED_CM_S, PhoenixGrid, read_cache, save_grid

WAVE_ANGSTROM = np.logspace(np.log10(500.0), np.log10(9.9e6), 20000)


def test_file_names_give_the_model_and_only_the_wanted_alpha_is_used() -> None:
    assert btnextgen.parse_name("lte052-4.0-0.0a+0.0.BT-NextGen.7.dat.txt") == (5200.0, 4.0, 0.0, 0.0)
    assert btnextgen.parse_name("models/lte130-4.5-0.5a+0.2.BT-NextGen.7.dat.txt") == (
        13000.0,
        4.5,
        -0.5,
        0.2,
    )
    assert btnextgen.parse_name("readme.txt") is None
    assert btnextgen.wanted("lte058-4.5-0.5a+0.2.BT-NextGen.7.dat.txt") == (
        5800.0,
        4.5,
        -0.5,
    )  # [M/H] -0.5: alpha +0.2
    assert btnextgen.wanted("lte058-4.5-0.5a+0.0.BT-NextGen.7.dat.txt") is None
    assert btnextgen.wanted("lte058-4.5+0.5a+0.0.BT-NextGen.7.dat.txt") == (5800.0, 4.5, 0.5)
    assert (
        btnextgen.wanted("lte058-4.5+0.3a+0.0.BT-NextGen.7.dat.txt") is None
    )  # [M/H] +0.3 is not on the grid
    assert btnextgen.wanted("lte052-4.0-0.0a-0.2.BT-NextGen.7.dat.txt") is None


def test_binning_turns_surface_flux_per_angstrom_into_jansky() -> None:
    flat = np.full_like(WAVE_ANGSTROM, 1e6)  # F_lambda constant, erg/s/cm^2/Angstrom
    log_flux = btnextgen.bin_spectrum(WAVE_ANGSTROM, flat)
    centres = np.sqrt(btnextgen.BIN_EDGES_UM[:-1] * btnextgen.BIN_EDGES_UM[1:])
    expected = 1e6 * 1e8 * (centres * 1e-4) ** 2 / LIGHT_SPEED_CM_S * 1e23
    inside = (centres > 0.1) & (centres < 900)
    assert np.allclose(10 ** log_flux[inside], expected[inside], rtol=0.02)
    assert np.all(np.isfinite(log_flux))  # bins with no sample are filled in


def write_model(folder, teff: int, logg: float, mh: float, alpha: float, level: float) -> None:  # noqa: ANN001
    name = f"lte{teff // 100:03d}-{logg:.1f}{mh:+.1f}a{alpha:+.1f}.BT-NextGen.7.dat.txt"
    lines = ["# BT-NextGen (AGSS2009)", "# column 1: WAVELENGTH (ANGSTROM)"]
    lines += [f"{w:.3f} {level * (teff / 5000) ** 4:.6e}" for w in WAVE_ANGSTROM]
    (folder / name).write_text("\n".join(lines) + "\n")


@pytest.fixture
def folder(tmp_path):  # noqa: ANN001, ANN201
    """Three metallicities, two Teff, three log g; log g 5.0 only for the cool Teff (as in the real files)."""
    for mh, alpha in btnextgen.METALLICITY_ALPHA.items():
        for teff in (5000, 12000):
            for logg in (4.0, 4.5, 5.0):
                if logg == 5.0 and teff == 12000:
                    continue
                write_model(tmp_path, teff, logg, mh, alpha, level=1e6 * 10 ** (-0.2 * (logg - 4.0)))
        write_model(tmp_path, 5000, 4.0, mh, alpha + 0.4, level=9e9)  # a model of another alpha: ignored
    (tmp_path / "notes.txt").write_text("not a model")
    return tmp_path


def test_a_grid_is_built_from_a_folder_and_missing_nodes_are_filled(folder) -> None:  # noqa: ANN001
    grid = btnextgen.build_grid(folder)
    assert list(grid.mh) == [-0.5, 0.0, 0.5] and list(grid.logg) == [4.0, 4.5, 5.0]
    assert list(grid.teff) == [5000.0, 12000.0] and grid.name == "BT-NextGen"
    assert grid.log_flux_nu.shape == (3, 3, 2, len(grid.wave_um))
    assert grid.filled is not None and grid.filled.sum() == 3  # log g 5.0 at 12000 K, for each [M/H]
    assert grid.filled[:, 2, 1].all() and not grid.filled[:, :, 0].any()
    # filled by linear extrapolation in log g from 4.0 and 4.5: the synthetic flux falls 0.2 dex per dex
    step = grid.log_flux_nu[0, 1, 1] - grid.log_flux_nu[0, 0, 1]
    assert np.allclose(grid.log_flux_nu[0, 2, 1], grid.log_flux_nu[0, 1, 1] + step, atol=1e-4)
    assert not np.isnan(grid.log_flux_nu).any()
    assert 9e9 not in np.unique(10**grid.log_flux_nu)  # the other alpha was not read
    assert "BT-NextGen logg=4.20" in grid.describe(4.2, 0.0)


def test_the_grid_is_interpolated_like_the_phoenix_one(folder) -> None:  # noqa: ANN001
    grid = btnextgen.build_grid(folder)
    wave = np.array([0.5, 1.0, 2.0])
    middle = grid.surface_flux_jy(wave, 8500.0, 4.0, 0.0)
    cool, hot = grid.surface_flux_jy(wave, 5000.0, 4.0, 0.0), grid.surface_flux_jy(wave, 12000.0, 4.0, 0.0)
    assert np.all(middle > np.minimum(cool, hot)) and np.all(middle < np.maximum(cool, hot))
    far = grid.surface_flux_jy(np.array([2000.0, 4000.0]), 5000.0)  # beyond 1000 micron: Rayleigh-Jeans
    assert far[0] / far[1] == pytest.approx(4.0, rel=0.01)


def test_a_saved_grid_keeps_its_name_and_filled_nodes(folder, tmp_path) -> None:  # noqa: ANN001
    grid = btnextgen.build_grid(folder)
    save_grid(grid, tmp_path / "grid.npz")
    again = read_cache(tmp_path / "grid.npz")
    assert again.name == "BT-NextGen" and np.array_equal(again.filled, grid.filled)
    assert np.allclose(again.log_flux_nu, grid.log_flux_nu)
    plain = PhoenixGrid(grid.teff, grid.logg, grid.mh, grid.wave_um, grid.log_flux_nu)
    assert plain.name == "PHOENIX-ACES" and "PHOENIX-ACES logg=4.50" in plain.describe(4.5, 0.0)


def test_an_empty_folder_and_a_damaged_copy_are_refused(tmp_path) -> None:  # noqa: ANN001
    with pytest.raises(FileNotFoundError):
        btnextgen.build_grid(tmp_path)
    (tmp_path / "copy.npz").write_bytes(b"x")
    (tmp_path / "copy.sha256").write_text("0" * 64 + "  copy.npz\n")
    with pytest.raises(ValueError, match="damaged"):
        btnextgen.verify_shipped_grid(tmp_path / "copy.npz", tmp_path / "copy.sha256")


def test_the_grid_in_use_follows_the_setting(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("AVALANCHEDB_MODEL_GRID", raising=False)
    assert grids.grid_name() == "btnextgen"  # the default
    monkeypatch.setenv("AVALANCHEDB_MODEL_GRID", "PHOENIX")
    assert grids.grid_name() == "phoenix"
    assert grids.grid_name("BT-NextGen") == "btnextgen"  # an explicit name wins
    with pytest.raises(ValueError, match="unknown stellar model grid"):
        grids.grid_name("kurucz")


@pytest.mark.skipif(not btnextgen.SHIPPED_PATH.exists(), reason="the committed BT-NextGen grid is not built")
def test_the_committed_grid_matches_its_checksum_and_covers_the_models() -> None:
    btnextgen.verify_shipped_grid()
    grid = read_cache(btnextgen.SHIPPED_PATH)
    assert grid.name == "BT-NextGen" and grid.teff[0] == 3000.0 and grid.teff[-1] == 30000.0
    assert list(grid.logg) == [3.0, 3.5, 4.0, 4.5, 5.0] and list(grid.mh) == [-0.5, 0.0, 0.5]
    assert grid.filled is not None and int(grid.filled.sum()) == 3 * 36  # log g 5.0 above 10000 K
    assert not np.isnan(grid.log_flux_nu).any()
    sun = grid.surface_flux_jy(np.array([0.55]), 5800.0, 4.5, 0.0)[0]  # a surface flux: about 8e18 Jy at V
    assert 1e18 < sun < 2e19
