from avalanchedb.ingest import stored_sources
from avalanchedb.models import Alias, Photometry, Star
from avalanchedb.sed.fit import drop_where_a_paper_measured_the_band, fit_photometry_rows


def row(band: str, catalog: str, flux: float = 1.0, limit: bool = False) -> Photometry:
    return Photometry(
        band=band, wavelength_um=100.0, flux_jy=flux, flux_err_jy=0.1, is_upper_limit=limit, catalog=catalog
    )


def kept(*rows: Photometry) -> list[tuple[str, str]]:
    return [(p.band, p.catalog) for p in drop_where_a_paper_measured_the_band(list(rows))]


def test_a_paper_flux_replaces_the_catalog_flux_in_the_same_filter() -> None:
    result = kept(
        row("PACS.70", "herschel_pacs70", 0.9), row("PACS.70um", "paper_a", 1.0),  # same filter: PACS blue
        row("SPIRE.250", "herschel_spire250", 0.25), row("SPIRE.249um", "paper_b", 0.31),
        row("Spitzer.MIPS24", "spitzer_chen2014", 0.19), row("MIPS.24um", "paper_a", 0.2),
        row("WISE.W1", "allwise"),  # no paper measured it
    )  # fmt: skip
    assert result == [
        ("PACS.70um", "paper_a"), ("SPIRE.249um", "paper_b"), ("MIPS.24um", "paper_a"), ("WISE.W1", "allwise")
    ]  # fmt: skip


def test_bands_in_other_filters_and_papers_in_the_same_filter_are_kept() -> None:
    result = kept(
        row("PACS.100", "herschel_pacs100"), row("PACS.160um", "paper_a"),  # different filters
        row("PACS.70um", "paper_a"), row("PACS.70um", "paper_b"),  # two papers: neither replaces the other
        row("Unmapped.1", "somewhere"), row("Unmapped.1", "paper_a"),  # no filter: no way to tell
    )  # fmt: skip
    assert result == [
        ("PACS.100", "herschel_pacs100"), ("PACS.160um", "paper_a"), ("PACS.70um", "paper_a"),
        ("PACS.70um", "paper_b"), ("Unmapped.1", "somewhere"), ("Unmapped.1", "paper_a"),
    ]  # fmt: skip


def test_a_paper_upper_limit_never_replaces_a_catalog_detection() -> None:
    assert kept(row("PACS.100", "herschel_pacs100", 0.9), row("PACS.100um", "paper_a", 1.5, limit=True)) == [
        ("PACS.100", "herschel_pacs100"),
        ("PACS.100um", "paper_a"),
    ]


def test_the_fit_uses_the_papers_herschel_fluxes_for_hd_10647(session) -> None:  # noqa: ANN001
    star = Star(simbad_oid=1, main_id="* q01 Eri", ra_deg=0.0, dec_deg=0.0)
    star.aliases.append(Alias(name="HD 10647"))
    star.photometry += [
        row("SPIRE.250", "herschel_spire250", 0.25),
        row("SPIRE.350", "herschel_spire350", 0.1327),
    ]
    session.add(star)
    session.flush()
    stored_sources.apply_paper_csvs(session, star)
    session.flush()
    used = {p.band: p.flux_jy for p in fit_photometry_rows(star) if p.band.startswith("SPIRE")}
    assert used == {
        "SPIRE.249um": 0.312,
        "SPIRE.350um": 0.1421,
        "SPIRE.504um": 0.0674,
    }  # not the point-source values
