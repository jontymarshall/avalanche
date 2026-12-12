from typing import get_args

import pytest
from pydantic import ValidationError

from avalanchedb.catalogs import ColumnMapping, FluxUnit, load_catalogs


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


def photometry_columns(key: str) -> dict:
    catalog = next(c for c in load_catalogs() if c.key == key)
    return {column.band: column for column in catalog.columns if column.kind == "photometry"}


def test_pysed_catalogs_are_defined() -> None:
    keys = {c.key for c in load_catalogs()}
    expected = {
        "asas_kiraga2012",
        "spitzer_chen2014",
        "herschel_pacs70",
        "herschel_pacs100",
        "herschel_pacs160",
    }
    assert expected <= keys


def test_gaia_photometry_matches_pysed() -> None:
    gaia = photometry_columns("gaia_dr3")
    assert {band: (c.wavelength_um, c.zero_point_jy) for band, c in gaia.items()} == {
        "Gaia.BP": (0.504, 3552.0),
        "Gaia.G": (0.637, 3296.0),
        "Gaia.RP": (0.762, 2555.0),
    }


def test_tycho_is_transformed_to_johnson() -> None:
    tycho = photometry_columns("tycho2")
    assert set(tycho) == {"Johnson.B", "Johnson.V"}
    assert {c.transform for c in tycho.values()} == {"tycho2_to_johnson"}


def test_millijansky_catalogs_declare_their_unit() -> None:
    for key in ("spitzer_chen2014", "herschel_pacs70", "herschel_pacs100", "herschel_pacs160"):
        assert all(c.flux_unit == "mJy" for c in photometry_columns(key).values()), key
    assert all(c.flux_unit == "Jy" for c in photometry_columns("akari_irc").values())


def test_akari_requires_positive_flux() -> None:
    assert all(c.require_positive for c in photometry_columns("akari_irc").values())


def test_every_photometry_column_has_a_flux_conversion() -> None:
    """Each photometry column is either a magnitude (zero point) or a flux with a unit: never neither."""
    for catalog in load_catalogs():
        for column in catalog.columns:
            if column.kind == "photometry" and column.zero_point_jy is None:
                assert column.flux_unit in get_args(FluxUnit), (catalog.key, column.column)


def test_flux_unit_rejected_on_magnitude_column() -> None:
    with pytest.raises(ValidationError, match="magnitude"):
        ColumnMapping(
            column="Jmag",
            kind="photometry",
            band="J",
            wavelength_um=1.2,
            zero_point_jy=1594.0,
            flux_unit="mJy",
        )


def test_ps1_glimpse_td1_are_defined() -> None:
    assert {"panstarrs1", "glimpse", "td1"} <= {c.key for c in load_catalogs()}
    assert set(photometry_columns("panstarrs1")) == {"PS1.g", "PS1.r", "PS1.i", "PS1.z", "PS1.y"}
    assert all(c.zero_point_jy == 3631.0 for c in photometry_columns("panstarrs1").values())
    assert all(c.flux_unit == "mJy" for c in photometry_columns("glimpse").values())
    assert all(c.flux_unit == "cW/m2/nm" for c in photometry_columns("td1").values())


def test_flux_to_jy() -> None:
    from avalanchedb.catalogs import flux_to_jy

    assert flux_to_jy(2.0, "mJy", 24.0) == pytest.approx(2e-3)
    assert flux_to_jy(5.0, "uJy", 1300.0) == pytest.approx(5e-6)
    # 1 cW/m2/nm = 1e7 W/m3 at 0.3 um: F_nu = 1e7 * (3e-7)^2 / c in W/m2/Hz -> Jy
    expected = 1e7 * (0.3e-6) ** 2 / 2.99792458e8 * 1e26
    assert flux_to_jy(1.0, "cW/m2/nm", 0.3) == pytest.approx(expected)
