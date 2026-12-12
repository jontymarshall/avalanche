"""SQLAlchemy schema.

Tables:
    stars           one row per astronomical object (canonical identity = SIMBAD oid)
    aliases         every known name for a star, used to resolve user queries
    catalog_fetches one row per (star, catalog) query: matched / no_match / error, plus crossmatch details
    measurements    long-format scalar values (parameter, value, error, unit) with provenance
    photometry      long-format fluxes for SEDs (always Jy and microns)
    disks           disk properties from SED fits or the literature (f_d, T_dust, R_bb, dust mass)
    disk_observations resolved sizes and orientation: one row per instrument/source and regime
    users           accounts of the dashboard and API (role: user or admin); guests have no account
    surveys         named samples (a survey, or a subset of one through `parent_id`)
    survey_members  the stars of a survey; survey_unresolved: names a survey lists that have no star yet

Convention (stars, disks): a value with an uncertainty has separate lower and upper 1-sigma errors,
stored as positive numbers in the same unit, so the interval is [value - err_lo, value + err_hi], e.g.
`parallax_mas` / `parallax_err_lo_mas` / `parallax_err_hi_mas`, `lstar` / `lstar_err_lo` / `lstar_err_hi`.
Catalog values in `measurements` and `photometry` keep a single symmetric error, as the catalogs supply.
"""

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from avalanchedb.names import name_key


def utc_now() -> datetime:
    return datetime.now(UTC)


def normalize_name(name: str) -> str:
    """Canonical form of an identifier for alias lookup: collapse whitespace, upper-case.

    "hd  10647" and "HD 10647" both become "HD 10647".
    """
    return " ".join(name.split()).upper()


class Base(DeclarativeBase):
    pass


class Star(Base):
    __tablename__ = "stars"

    id: Mapped[int] = mapped_column(primary_key=True)
    simbad_oid: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    main_id: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    ra_deg: Mapped[float] = mapped_column(Float)
    dec_deg: Mapped[float] = mapped_column(Float)
    object_type: Mapped[str | None] = mapped_column(String(50))
    spectral_type: Mapped[str | None] = mapped_column(String(50))

    # Adopted astrometry (raw per-catalog values stay in `measurements`).
    # Parallax from Gaia DR3, else Hipparcos; distance implied by the adopted parallax.
    parallax_mas: Mapped[float | None] = mapped_column(Float)
    parallax_err_lo_mas: Mapped[float | None] = mapped_column(Float)
    parallax_err_hi_mas: Mapped[float | None] = mapped_column(Float)
    parallax_source: Mapped[str | None] = mapped_column(String(50))  # catalog key, e.g. "gaia_dr3"
    distance_pc: Mapped[float | None] = mapped_column(Float)
    distance_err_lo_pc: Mapped[float | None] = mapped_column(Float)
    distance_err_hi_pc: Mapped[float | None] = mapped_column(Float)
    # Proper motions from Gaia DR3 (pm_ra includes the cos(dec) factor)
    pm_ra_masyr: Mapped[float | None] = mapped_column(Float)
    pm_ra_err_lo_masyr: Mapped[float | None] = mapped_column(Float)
    pm_ra_err_hi_masyr: Mapped[float | None] = mapped_column(Float)
    pm_dec_masyr: Mapped[float | None] = mapped_column(Float)
    pm_dec_err_lo_masyr: Mapped[float | None] = mapped_column(Float)
    pm_dec_err_hi_masyr: Mapped[float | None] = mapped_column(Float)
    # SIMBAD's proper motion, used only to move catalog search positions when Gaia gave none (not adopted)
    simbad_pm_ra_masyr: Mapped[float | None] = mapped_column(Float)
    simbad_pm_dec_masyr: Mapped[float | None] = mapped_column(Float)

    # Stellar parameters calculated internally (least-squares fit of photometry to stellar models)
    lstar: Mapped[float | None] = mapped_column(Float)  # L_sun
    lstar_err_lo: Mapped[float | None] = mapped_column(Float)
    lstar_err_hi: Mapped[float | None] = mapped_column(Float)
    rstar: Mapped[float | None] = mapped_column(Float)  # R_sun
    rstar_err_lo: Mapped[float | None] = mapped_column(Float)
    rstar_err_hi: Mapped[float | None] = mapped_column(Float)
    tstar: Mapped[float | None] = mapped_column(Float)  # K
    tstar_err_lo: Mapped[float | None] = mapped_column(Float)
    tstar_err_hi: Mapped[float | None] = mapped_column(Float)
    logg: Mapped[float | None] = mapped_column(Float)  # log10 g (cgs), from the PHOENIX fit
    logg_err_lo: Mapped[float | None] = mapped_column(Float)
    logg_err_hi: Mapped[float | None] = mapped_column(Float)
    feh: Mapped[float | None] = mapped_column(Float)  # [Fe/H] (the PHOENIX grid's [M/H]), from the fit
    feh_err_lo: Mapped[float | None] = mapped_column(Float)
    feh_err_hi: Mapped[float | None] = mapped_column(Float)
    mstar: Mapped[float | None] = mapped_column(Float)  # M_sun
    mstar_err_lo: Mapped[float | None] = mapped_column(Float)
    mstar_err_hi: Mapped[float | None] = mapped_column(Float)
    # Age, e.g. from Gaia DR3 stellar models (GSP-Phot) or cluster/moving-group membership
    age_myr: Mapped[float | None] = mapped_column(Float)
    age_err_lo_myr: Mapped[float | None] = mapped_column(Float)
    age_err_hi_myr: Mapped[float | None] = mapped_column(Float)
    age_source: Mapped[str | None] = mapped_column(String(50))  # catalog key or reference
    # Moving group / association the star belongs to; "field" when it belongs to no known group
    moving_group: Mapped[str] = mapped_column(String(50), default="field")
    mstar_source: Mapped[str | None] = mapped_column(String(50))  # "gaia_flame", "mist" or "main_sequence"

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    aliases: Mapped[list["Alias"]] = relationship(back_populates="star", cascade="all, delete-orphan")
    fetches: Mapped[list["CatalogFetch"]] = relationship(back_populates="star", cascade="all, delete-orphan")
    measurements: Mapped[list["Measurement"]] = relationship(
        back_populates="star", cascade="all, delete-orphan"
    )
    photometry: Mapped[list["Photometry"]] = relationship(back_populates="star", cascade="all, delete-orphan")
    disks: Mapped[list["Disk"]] = relationship(back_populates="star", cascade="all, delete-orphan")

    def __repr__(self) -> str:
        return f"Star(id={self.id}, main_id={self.main_id!r})"


class Alias(Base):
    __tablename__ = "aliases"

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    name_normalized: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    # forgiving comparison key (`avalanchedb.names.name_key`): "HD10647" and "HD 10647" share one. Null only
    # in a database from before the column existed, until `db.backfill_name_keys` fills it.
    name_key: Mapped[str | None] = mapped_column(String(100), index=True)

    star: Mapped[Star] = relationship(back_populates="aliases")

    def __init__(self, name: str, **kwargs: object) -> None:
        super().__init__(name=name, name_normalized=normalize_name(name), name_key=name_key(name), **kwargs)


class CatalogFetch(Base):
    """Result of querying one catalog for one star.

    Distinguishes "never queried" (no row) from "queried, nothing found" (status="no_match"), and records
    which catalog source was matched so wrong crossmatches can be spotted. Deleting a fetch (e.g. on refresh)
    deletes the measurements and photometry it produced.
    """

    __tablename__ = "catalog_fetches"
    __table_args__ = (UniqueConstraint("star_id", "catalog"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    catalog: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20))  # "matched" / "no_match" / "error"
    source_id: Mapped[str | None] = mapped_column(String(100))  # identifier of the matched catalog row
    separation_arcsec: Mapped[float | None] = mapped_column(Float)
    n_candidates: Mapped[int | None] = mapped_column(Integer)  # sources inside the match radius
    error_message: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    star: Mapped[Star] = relationship(back_populates="fetches")
    # "all" (not delete-orphan): rows are owned by the star; the fetch only deletes them along with itself.
    measurements: Mapped[list["Measurement"]] = relationship(back_populates="fetch", cascade="all")
    photometry: Mapped[list["Photometry"]] = relationship(back_populates="fetch", cascade="all")


class Measurement(Base):
    """One value of one parameter for one star from one catalog."""

    __tablename__ = "measurements"
    __table_args__ = (UniqueConstraint("star_id", "parameter", "catalog"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    # NULL for values not from a catalog query (derived or manually entered)
    fetch_id: Mapped[int | None] = mapped_column(
        ForeignKey("catalog_fetches.id", ondelete="CASCADE"), index=True
    )
    parameter: Mapped[str] = mapped_column(String(50), index=True)
    value: Mapped[float | None] = mapped_column(Float)
    error: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(30))
    catalog: Mapped[str] = mapped_column(String(50))
    bibcode: Mapped[str | None] = mapped_column(String(30))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    star: Mapped[Star] = relationship(back_populates="measurements")
    fetch: Mapped[CatalogFetch | None] = relationship(back_populates="measurements")


class Photometry(Base):
    """One flux point for the SED. Flux in Jy, wavelength in microns."""

    __tablename__ = "photometry"
    __table_args__ = (UniqueConstraint("star_id", "band", "catalog"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    fetch_id: Mapped[int | None] = mapped_column(
        ForeignKey("catalog_fetches.id", ondelete="CASCADE"), index=True
    )
    band: Mapped[str] = mapped_column(String(30))
    wavelength_um: Mapped[float] = mapped_column(Float)
    flux_jy: Mapped[float | None] = mapped_column(Float)
    flux_err_jy: Mapped[float | None] = mapped_column(Float)
    is_upper_limit: Mapped[bool] = mapped_column(Boolean, default=False)  # flux_jy is then the limit itself
    upper_limit_sigma: Mapped[float | None] = mapped_column(Float)  # significance of the limit, e.g. 3
    magnitude: Mapped[float | None] = mapped_column(Float)
    magnitude_err: Mapped[float | None] = mapped_column(Float)
    catalog: Mapped[str] = mapped_column(String(50))
    bibcode: Mapped[str | None] = mapped_column(String(30))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    star: Mapped[Star] = relationship(back_populates="photometry")
    fetch: Mapped[CatalogFetch | None] = relationship(back_populates="photometry")


class Disk(Base):
    """Disk properties. A star may have several components (e.g. warm + cold belts) or sources."""

    __tablename__ = "disks"
    __table_args__ = (
        # At most one primary disk per star (partial unique index; supported by SQLite and PostgreSQL)
        Index(
            "uq_disks_one_primary_per_star",
            "star_id",
            unique=True,
            sqlite_where=text("is_primary"),
            postgresql_where=text("is_primary"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    component: Mapped[str] = mapped_column(String(30), default="single")  # single / warm / cold / ...
    method: Mapped[str] = mapped_column(String(30))  # "sed_fit" or "literature"
    # The primary row's fields appear as disk_* columns in the group view; at most one per star.
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)

    # SED / excess. The dust temperature uncertainty propagates into the R_bb and f_d uncertainties.
    fractional_luminosity: Mapped[float | None] = mapped_column(Float)  # L_dust / L_star
    fractional_luminosity_err_lo: Mapped[float | None] = mapped_column(Float)
    fractional_luminosity_err_hi: Mapped[float | None] = mapped_column(Float)
    dust_temperature_k: Mapped[float | None] = mapped_column(Float)
    dust_temperature_err_lo_k: Mapped[float | None] = mapped_column(Float)
    dust_temperature_err_hi_k: Mapped[float | None] = mapped_column(Float)
    blackbody_radius_au: Mapped[float | None] = mapped_column(Float)
    blackbody_radius_err_lo_au: Mapped[float | None] = mapped_column(Float)
    blackbody_radius_err_hi_au: Mapped[float | None] = mapped_column(Float)
    # (sub)mm
    dust_mass_mearth: Mapped[float | None] = mapped_column(Float)
    dust_mass_err_lo_mearth: Mapped[float | None] = mapped_column(Float)
    dust_mass_err_hi_mearth: Mapped[float | None] = mapped_column(Float)
    # total mass of the disk up to 200 km bodies, extrapolated from the dust mass with the size law of
    # Krivov & Wyatt (2021); from the resolved-radius dust model
    disk_mass_mearth: Mapped[float | None] = mapped_column(Float)
    disk_mass_err_lo_mearth: Mapped[float | None] = mapped_column(Float)
    disk_mass_err_hi_mearth: Mapped[float | None] = mapped_column(Float)
    # Adopted orientation, copied from the observations by `db.update_disk_orientation` (mm first, then
    # scattered light). A limit is the value itself, flagged, with no errors.
    inclination_deg: Mapped[float | None] = mapped_column(Float)
    inclination_err_lo_deg: Mapped[float | None] = mapped_column(Float)
    inclination_err_hi_deg: Mapped[float | None] = mapped_column(Float)
    inclination_is_upper_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    inclination_is_lower_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    position_angle_deg: Mapped[float | None] = mapped_column(Float)
    position_angle_err_lo_deg: Mapped[float | None] = mapped_column(Float)
    position_angle_err_hi_deg: Mapped[float | None] = mapped_column(Float)

    # Shape of an eccentric disk: eccentricity of the belt's ellipse, and the orientation angle of its
    # pericentre direction (degrees, east of north, in the sky plane; same sense as the position angle).
    # Modified-blackbody shape from the SED fit: emission falls as (lambda0 / lambda)**beta beyond lambda0
    lambda0_um: Mapped[float | None] = mapped_column(Float)
    lambda0_err_lo_um: Mapped[float | None] = mapped_column(Float)
    lambda0_err_hi_um: Mapped[float | None] = mapped_column(Float)
    beta: Mapped[float | None] = mapped_column(Float)
    beta_err_lo: Mapped[float | None] = mapped_column(Float)
    beta_err_hi: Mapped[float | None] = mapped_column(Float)

    eccentricity: Mapped[float | None] = mapped_column(Float)
    eccentricity_err_lo: Mapped[float | None] = mapped_column(Float)
    eccentricity_err_hi: Mapped[float | None] = mapped_column(Float)
    orientation_angle_deg: Mapped[float | None] = mapped_column(Float)
    orientation_angle_err_lo_deg: Mapped[float | None] = mapped_column(Float)
    orientation_angle_err_hi_deg: Mapped[float | None] = mapped_column(Float)

    bibcode: Mapped[str | None] = mapped_column(String(30))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    star: Mapped[Star] = relationship(back_populates="disks")
    observations: Mapped[list["DiskObservation"]] = relationship(
        back_populates="disk", cascade="all, delete-orphan"
    )


class StellarFit(Base):
    """How the star's fitted parameters were obtained (one row per star, replaced on each fit)."""

    __tablename__ = "stellar_fits"

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(20))  # "ok", "no_distance", "too_few_points", "failed"
    message: Mapped[str | None] = mapped_column(Text)
    model_grid: Mapped[str | None] = mapped_column(Text)  # e.g. "PHOENIX-ACES logg=4.5 [M/H]=0.0"
    n_points: Mapped[int | None] = mapped_column(Integer)
    chi2: Mapped[float | None] = mapped_column(Float)
    dof: Mapped[int | None] = mapped_column(Integer)
    extinction_av: Mapped[float | None] = mapped_column(Float)  # 0 within 100 pc
    # longest wavelength the stellar fit used when near-infrared excess was left out (else NULL: 4 um)
    max_wavelength_um: Mapped[float | None] = mapped_column(Float)
    left_out_bands: Mapped[str | None] = mapped_column(Text)  # single bands left out (comma-separated)
    fitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    star: Mapped[Star] = relationship()


class SedFit(Base):
    """One disk SED fit. Each disk gets up to three, differing in what fixes the dust temperature:

    "free"             modified blackbody with free temperature; the radius is the blackbody radius R_bb
    "assumed_radius"   belt at the radius R0 * L**gamma (the REASONS size-luminosity relation)
    "resolved_radius"  belt at the spatially resolved radius, when one is known

    The last two are artefact radiative transfer fits (a dust size distribution in a belt at that radius);
    `model` says so. The free fit is a modified blackbody.
    """

    __tablename__ = "sed_fits"
    __table_args__ = (UniqueConstraint("star_id", "kind", "component"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    component: Mapped[str] = mapped_column(String(30), default="cold")
    status: Mapped[str] = mapped_column(String(20))  # ok, no_excess, no_data, no_radius, poor_star_fit...
    message: Mapped[str | None] = mapped_column(Text)
    n_points: Mapped[int | None] = mapped_column(Integer)
    chi2: Mapped[float | None] = mapped_column(Float)
    dof: Mapped[int | None] = mapped_column(Integer)
    shape_free: Mapped[bool] = mapped_column(Boolean, default=False)  # lambda0 and beta fitted, else fixed

    temperature_k: Mapped[float | None] = mapped_column(Float)
    temperature_err_lo_k: Mapped[float | None] = mapped_column(Float)
    temperature_err_hi_k: Mapped[float | None] = mapped_column(Float)
    radius_au: Mapped[float | None] = mapped_column(
        Float
    )  # R_bb for "free", else the radius that was assumed
    radius_err_lo_au: Mapped[float | None] = mapped_column(Float)
    radius_err_hi_au: Mapped[float | None] = mapped_column(Float)
    fractional_luminosity: Mapped[float | None] = mapped_column(Float)
    fractional_luminosity_err_lo: Mapped[float | None] = mapped_column(Float)
    fractional_luminosity_err_hi: Mapped[float | None] = mapped_column(Float)
    dust_mass_mearth: Mapped[float | None] = mapped_column(Float)
    dust_mass_err_lo_mearth: Mapped[float | None] = mapped_column(Float)
    dust_mass_err_hi_mearth: Mapped[float | None] = mapped_column(Float)
    disk_mass_mearth: Mapped[float | None] = mapped_column(Float)  # extrapolated from the dust mass
    disk_mass_err_lo_mearth: Mapped[float | None] = mapped_column(Float)
    disk_mass_err_hi_mearth: Mapped[float | None] = mapped_column(Float)
    lambda0_um: Mapped[float | None] = mapped_column(Float)
    lambda0_err_lo_um: Mapped[float | None] = mapped_column(Float)
    lambda0_err_hi_um: Mapped[float | None] = mapped_column(Float)
    beta: Mapped[float | None] = mapped_column(Float)
    beta_err_lo: Mapped[float | None] = mapped_column(Float)
    beta_err_hi: Mapped[float | None] = mapped_column(Float)

    # the artefact dust model (assumed_radius and resolved_radius fits): `model` is "artefact" (empty for a
    # modified blackbody), `size_exponent` is q in dn/da ~ a^q, and the belt has the given radius and width
    model: Mapped[str | None] = mapped_column(String(20))
    size_exponent: Mapped[float | None] = mapped_column(Float)
    size_exponent_err_lo: Mapped[float | None] = mapped_column(Float)
    size_exponent_err_hi: Mapped[float | None] = mapped_column(Float)
    amin_um: Mapped[float | None] = mapped_column(Float)
    amin_err_lo_um: Mapped[float | None] = mapped_column(Float)
    amin_err_hi_um: Mapped[float | None] = mapped_column(Float)
    amax_um: Mapped[float | None] = mapped_column(Float)
    width_au: Mapped[float | None] = mapped_column(Float)

    fitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    star: Mapped[Star] = relationship()


class DiskObservation(Base):
    """One resolved measurement of a disk's geometry: one instrument/wavelength from one source.

    A disk can be resolved several times with different results (e.g. Herschel and SONS sizes, scattered light
    versus millimetre), so sizes live here, not on `disks`. "Best" for a regime is not stored as a
    judgement: the group view takes the adopted row if one is flagged, else the highest-priority `source`.

    `regime`: "scattered_light", "thermal_ir", "far_ir" or "mm". A scattered-light profile has no width: it is
    described by `peak_radius_au` and the inner/outer power-law slopes (surface brightness ~ r**slope, so
    inner_slope > 0 and outer_slope < 0). Resolved mm/far-IR belts use `radius_au` and `width_au`. A value
    flagged as a limit holds the limit itself, with no errors.
    """

    __tablename__ = "disk_observations"
    __table_args__ = (
        # At most one adopted observation per disk and regime
        Index(
            "uq_disk_observations_one_adopted",
            "disk_id",
            "regime",
            unique=True,
            sqlite_where=text("is_adopted"),
            postgresql_where=text("is_adopted"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    disk_id: Mapped[int] = mapped_column(ForeignKey("disks.id", ondelete="CASCADE"), index=True)
    regime: Mapped[str] = mapped_column(String(20), index=True)
    instrument: Mapped[str | None] = mapped_column(String(50))  # e.g. "ALMA", "SCUBA-2", "SPHERE"
    wavelength_um: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(50))  # catalog / dataset key, ranked like catalogs
    bibcode: Mapped[str | None] = mapped_column(String(30))
    is_adopted: Mapped[bool] = mapped_column(Boolean, default=False)  # manual override of the ranking

    radius_au: Mapped[float | None] = mapped_column(Float)
    radius_err_lo_au: Mapped[float | None] = mapped_column(Float)
    radius_err_hi_au: Mapped[float | None] = mapped_column(Float)
    radius_is_upper_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    width_au: Mapped[float | None] = mapped_column(Float)
    width_err_lo_au: Mapped[float | None] = mapped_column(Float)
    width_err_hi_au: Mapped[float | None] = mapped_column(Float)
    width_is_upper_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    # scattered-light surface brightness profile (broken power law)
    peak_radius_au: Mapped[float | None] = mapped_column(Float)
    peak_radius_err_lo_au: Mapped[float | None] = mapped_column(Float)
    peak_radius_err_hi_au: Mapped[float | None] = mapped_column(Float)
    inner_slope: Mapped[float | None] = mapped_column(Float)
    inner_slope_err_lo: Mapped[float | None] = mapped_column(Float)
    inner_slope_err_hi: Mapped[float | None] = mapped_column(Float)
    outer_slope: Mapped[float | None] = mapped_column(Float)
    outer_slope_err_lo: Mapped[float | None] = mapped_column(Float)
    outer_slope_err_hi: Mapped[float | None] = mapped_column(Float)
    aspect_ratio: Mapped[float | None] = mapped_column(Float)  # scale height / radius
    aspect_ratio_err_lo: Mapped[float | None] = mapped_column(Float)
    aspect_ratio_err_hi: Mapped[float | None] = mapped_column(Float)
    aspect_ratio_is_upper_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    inclination_deg: Mapped[float | None] = mapped_column(Float)
    inclination_err_lo_deg: Mapped[float | None] = mapped_column(Float)
    inclination_err_hi_deg: Mapped[float | None] = mapped_column(Float)
    inclination_is_upper_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    inclination_is_lower_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    position_angle_deg: Mapped[float | None] = mapped_column(Float)
    position_angle_err_lo_deg: Mapped[float | None] = mapped_column(Float)
    position_angle_err_hi_deg: Mapped[float | None] = mapped_column(Float)

    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    disk: Mapped[Disk] = relationship(back_populates="observations")


class JobRecord(Base):
    """One background job (fetch, refresh or fit) and who started it: the job list and the audit trail.

    Kept after the job ends, so a restart loses nothing and the history shows who changed what.
    """

    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    action: Mapped[str] = mapped_column(String(16))  # fetch, refresh or fit
    name: Mapped[str] = mapped_column(String(200))  # the star name as requested
    status: Mapped[str] = mapped_column(String(16), index=True)  # queued, running, done or failed
    message: Mapped[str] = mapped_column(Text, default="")
    progress: Mapped[str | None] = mapped_column(Text, default="")  # what a running job is doing now
    star: Mapped[str | None] = mapped_column(String(200))  # the star's main_id once known
    submitted_by: Mapped[str] = mapped_column(String(100), default="anonymous")  # the token's name
    max_age_days: Mapped[float | None] = mapped_column(
        Float
    )  # refresh only: keep catalogs fetched this recently
    source: Mapped[str | None] = mapped_column(Text)  # ingest only: "catalog:<key>" or "paper:<bibcode>"
    survey: Mapped[str | None] = mapped_column(Text)  # ingest only: the survey the star is added to
    claimed_by: Mapped[str | None] = mapped_column(String(100))  # the worker that runs or ran it
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class User(Base):
    """An account. `role` is "user" (query and download) or "admin" (also refresh, re-fit and ingest); a
    visitor with no account is a guest. The password is kept only as a salted scrypt hash
    (`avalanchedb.auth`)."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(10), default="user")
    disabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Survey(Base):
    """A named sample of stars: a survey, or a subset of one (`parent_id`: DEBRIS and its A-star subset).

    `key` names it uniquely, by first author and year ("Matra+2025") unless it has a name of its own; `alias`
    is that name where the paper gives one ("REASONS"); `bibcodes` lists the papers it comes from, separated
    by commas. A subset's stars are also the stars of every survey above it."""

    __tablename__ = "surveys"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    alias: Mapped[str | None] = mapped_column(String(100), index=True)
    name: Mapped[str | None] = mapped_column(Text)
    bibcodes: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("surveys.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    members: Mapped[list["SurveyMember"]] = relationship(
        back_populates="survey", cascade="all, delete-orphan", passive_deletes=True
    )


class SurveyUnresolved(Base):
    """A name a survey lists that has no star in the database yet (SIMBAD does not know it, or it was never
    fetched): kept so that the survey is complete, to be cross-matched by coordinates or an alternative name.
    It goes when a star with that name is added to the survey."""

    __tablename__ = "survey_unresolved"
    __table_args__ = (UniqueConstraint("survey_id", "name_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    survey_id: Mapped[int] = mapped_column(ForeignKey("surveys.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(200))  # the name as the source gives it
    name_key: Mapped[str] = mapped_column(String(200))  # `avalanchedb.names.name_key` of the label
    bibcode: Mapped[str | None] = mapped_column(String(30))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SurveyMember(Base):
    """A star in a survey, with the paper (bibcode) that lists it when that is known."""

    __tablename__ = "survey_members"
    __table_args__ = (UniqueConstraint("survey_id", "star_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    survey_id: Mapped[int] = mapped_column(ForeignKey("surveys.id", ondelete="CASCADE"), index=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    bibcode: Mapped[str | None] = mapped_column(String(30))

    survey: Mapped[Survey] = relationship(back_populates="members")
