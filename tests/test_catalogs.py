import pytest
from pydantic import ValidationError

from stardb.catalogs import ColumnMapping, load_catalogs


def test_shipped_config_is_valid() -> None:
    catalogs = load_catalogs()
    keys = {c.key for c in catalogs}
    assert {"gaia_dr3", "twomass", "allwise", "iras_psc", "akari_irc", "tycho2"} <= keys


def test_photometry_column_requires_band_and_wavelength() -> None:
    with pytest.raises(ValidationError):
        ColumnMapping(column="W1mag", kind="photometry")


def test_measurement_column_requires_parameter() -> None:
    with pytest.raises(ValidationError):
        ColumnMapping(column="Plx", kind="measurement")


def test_duplicate_keys_rejected(tmp_path) -> None:
    entry = "{key: a, name: A, vizier_id: X, bibcode: B, match_radius_arcsec: 1}"
    path = tmp_path / "catalogs.yaml"
    path.write_text(f"catalogs:\n  - {entry}\n  - {entry}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_catalogs(path)
