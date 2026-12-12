import numpy as np
import pytest

from avalanchedb.sed import phoenix


def tiny_grid() -> phoenix.PhoenixGrid:
    return phoenix.PhoenixGrid(
        np.array([5000.0, 6000.0]),
        np.array([4.5]),
        np.array([0.0]),
        np.array([1.0, 2.0]),
        np.zeros((1, 1, 2, 2)),
    )


def test_the_committed_grid_matches_its_checksum_and_loads_without_the_model_files(tmp_path) -> None:  # noqa: ANN001
    phoenix.verify_shipped_grid()
    grid = phoenix.load_grid(directory=tmp_path / "none", cache=tmp_path / "none.npz")
    assert grid.log_flux_nu.ndim == 4 and len(grid.teff) > 10
    assert phoenix.SHIPPED_PATH.stat().st_size < 5_000_000  # small enough to ship
    assert phoenix.grid_available(directory=tmp_path / "none", cache=tmp_path / "none.npz")


def test_a_changed_grid_is_refused(tmp_path) -> None:  # noqa: ANN001
    path, checksum = tmp_path / "grid.npz", tmp_path / "grid.sha256"
    phoenix.save_grid(tiny_grid(), path)
    checksum.write_text(phoenix.file_checksum(path) + "  grid.npz\n")
    assert phoenix.load_grid(tmp_path / "none", tmp_path / "cache.npz", path, checksum).teff[1] == 6000.0
    path.write_bytes(path.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="changed or damaged"):
        phoenix.load_grid(tmp_path / "none", tmp_path / "cache.npz", path, checksum)


def test_without_any_grid_the_error_says_where_it_looked(tmp_path) -> None:  # noqa: ANN001
    missing = tmp_path / "missing"
    with pytest.raises(FileNotFoundError, match="no PHOENIX grid"):
        phoenix.load_grid(missing, missing / "c.npz", missing / "s.npz", missing / "s.sha256")
    assert not phoenix.grid_available(missing, missing / "c.npz", missing / "s.npz")
