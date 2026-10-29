"""SQLAlchemy schema.

Tables:
    stars         one row per astronomical object (canonical identity = SIMBAD oid)
    aliases       every known name for a star, used to resolve user queries
    measurements  long-format scalar values (parameter, value, error, unit) with provenance
    photometry    long-format fluxes for SEDs (always Jy and microns)
    disks         disk properties, either fitted from the SED or taken from the literature
"""

from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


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
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    aliases: Mapped[list["Alias"]] = relationship(back_populates="star", cascade="all, delete-orphan")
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

    star: Mapped[Star] = relationship(back_populates="aliases")

    def __init__(self, name: str, **kwargs: object) -> None:
        super().__init__(name=name, name_normalized=normalize_name(name), **kwargs)


class Measurement(Base):
    """One value of one parameter for one star from one catalog."""

    __tablename__ = "measurements"
    __table_args__ = (UniqueConstraint("star_id", "parameter", "catalog"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    parameter: Mapped[str] = mapped_column(String(50), index=True)
    value: Mapped[float | None] = mapped_column(Float)
    error: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(30))
    catalog: Mapped[str] = mapped_column(String(50))
    bibcode: Mapped[str | None] = mapped_column(String(30))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    star: Mapped[Star] = relationship(back_populates="measurements")


class Photometry(Base):
    """One flux point for the SED. Flux in Jy, wavelength in microns."""

    __tablename__ = "photometry"
    __table_args__ = (UniqueConstraint("star_id", "band", "catalog"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    band: Mapped[str] = mapped_column(String(30))
    wavelength_um: Mapped[float] = mapped_column(Float)
    flux_jy: Mapped[float | None] = mapped_column(Float)
    flux_err_jy: Mapped[float | None] = mapped_column(Float)
    is_upper_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    magnitude: Mapped[float | None] = mapped_column(Float)
    magnitude_err: Mapped[float | None] = mapped_column(Float)
    catalog: Mapped[str] = mapped_column(String(50))
    bibcode: Mapped[str | None] = mapped_column(String(30))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    star: Mapped[Star] = relationship(back_populates="photometry")


class Disk(Base):
    """Disk properties. A star may have several components (e.g. warm + cold belts) or sources."""

    __tablename__ = "disks"

    id: Mapped[int] = mapped_column(primary_key=True)
    star_id: Mapped[int] = mapped_column(ForeignKey("stars.id", ondelete="CASCADE"), index=True)
    component: Mapped[str] = mapped_column(String(30), default="single")  # single / warm / cold / ...
    method: Mapped[str] = mapped_column(String(30))  # "sed_fit" or "literature"

    # SED / excess
    fractional_luminosity: Mapped[float | None] = mapped_column(Float)  # L_dust / L_star
    dust_temperature_k: Mapped[float | None] = mapped_column(Float)
    blackbody_radius_au: Mapped[float | None] = mapped_column(Float)
    # (sub)mm
    dust_mass_mearth: Mapped[float | None] = mapped_column(Float)
    dust_mass_err_mearth: Mapped[float | None] = mapped_column(Float)
    # resolved geometry
    radius_au: Mapped[float | None] = mapped_column(Float)
    radius_err_au: Mapped[float | None] = mapped_column(Float)
    width_au: Mapped[float | None] = mapped_column(Float)
    inclination_deg: Mapped[float | None] = mapped_column(Float)
    position_angle_deg: Mapped[float | None] = mapped_column(Float)

    bibcode: Mapped[str | None] = mapped_column(String(30))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    star: Mapped[Star] = relationship(back_populates="disks")
