"""Database engine, sessions and read helpers."""

import os
from pathlib import Path

import pandas as pd
from sqlalchemy import Engine, create_engine, event, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker

from avalanchedb.catalogs import load_catalogs
from avalanchedb.models import (
    Alias,
    Base,
    Disk,
    DiskObservation,
    Measurement,
    SedFit,
    Star,
    normalize_name,
)
from avalanchedb.names import name_key

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "avalanchedb.sqlite"
# this machine's PostgreSQL address, from scripts/switch_to_postgres.py (holds a password; not in git)
LOCAL_URL_FILE = DEFAULT_DB_PATH.parent / "database.url"

# Star fields shown in the group view (adopted astrometry and fitted stellar parameters)
STAR_FIELDS = [
    "main_id",
    "ra_deg",
    "dec_deg",
    "spectral_type",
    "parallax_mas",
    "parallax_err_lo_mas",
    "parallax_err_hi_mas",
    "parallax_source",
    "distance_pc",
    "distance_err_lo_pc",
    "distance_err_hi_pc",
    "pm_ra_masyr",
    "pm_ra_err_lo_masyr",
    "pm_ra_err_hi_masyr",
    "pm_dec_masyr",
    "pm_dec_err_lo_masyr",
    "pm_dec_err_hi_masyr",
    "lstar",
    "lstar_err_lo",
    "lstar_err_hi",
    "rstar",
    "rstar_err_lo",
    "rstar_err_hi",
    "tstar",
    "tstar_err_lo",
    "tstar_err_hi",
    "logg",
    "logg_err_lo",
    "logg_err_hi",
    "feh",
    "feh_err_lo",
    "feh_err_hi",
    "mstar",
    "mstar_err_lo",
    "mstar_err_hi",
    "age_myr",
    "age_err_lo_myr",
    "age_err_hi_myr",
    "age_source",
    "moving_group",
    "mstar_source",
]

# Disk fields exposed as disk_* columns in the group view
PRIMARY_DISK_FIELDS = [
    "component",
    "method",
    "fractional_luminosity",
    "fractional_luminosity_err_lo",
    "fractional_luminosity_err_hi",
    "dust_temperature_k",
    "dust_temperature_err_lo_k",
    "dust_temperature_err_hi_k",
    "blackbody_radius_au",
    "blackbody_radius_err_lo_au",
    "blackbody_radius_err_hi_au",
    "dust_mass_mearth",
    "dust_mass_err_lo_mearth",
    "dust_mass_err_hi_mearth",
    "inclination_deg",
    "inclination_err_lo_deg",
    "inclination_err_hi_deg",
    "inclination_is_upper_limit",
    "inclination_is_lower_limit",
    "position_angle_deg",
    "position_angle_err_lo_deg",
    "position_angle_err_hi_deg",
    "lambda0_um",
    "lambda0_err_lo_um",
    "lambda0_err_hi_um",
    "beta",
    "beta_err_lo",
    "beta_err_hi",
    "eccentricity",
    "eccentricity_err_lo",
    "eccentricity_err_hi",
    "orientation_angle_deg",
    "orientation_angle_err_lo_deg",
    "orientation_angle_err_hi_deg",
]

# The disk fields our own SED fit sets (its `method="sed_fit"` disk row). The group table takes them from that
# row, whichever disk is the primary one: a star whose primary disk is a literature one (REASONS, SONS) has no
# fitted values there, so the sample plots would be empty.
FITTED_DISK_FIELDS = [
    "fractional_luminosity",
    "fractional_luminosity_err_lo",
    "fractional_luminosity_err_hi",
    "dust_temperature_k",
    "dust_temperature_err_lo_k",
    "dust_temperature_err_hi_k",
    "blackbody_radius_au",
    "blackbody_radius_err_lo_au",
    "blackbody_radius_err_hi_au",
    "dust_mass_mearth",
    "dust_mass_err_lo_mearth",
    "dust_mass_err_hi_mearth",
    "lambda0_um",
    "lambda0_err_lo_um",
    "lambda0_err_hi_um",
    "beta",
    "beta_err_lo",
    "beta_err_hi",
]

# The extrapolated disk mass, from our fit's disk row (the resolved-radius dust model); its column names are
# already `disk_*`, so they are not prefixed
DISK_MASS_FIELDS = ["disk_mass_mearth", "disk_mass_err_lo_mearth", "disk_mass_err_hi_mearth"]

# The grain properties of the dust model (`sed_fits`), exposed as disk_* columns. The resolved-radius belt
# is used where that fit exists, else the assumed-radius belt; `disk_model_radius` says which.
DUST_MODEL_FIELDS = [
    "size_exponent",
    "size_exponent_err_lo",
    "size_exponent_err_hi",
    "amin_um",
    "amin_err_lo_um",
    "amin_err_hi_um",
]
DUST_MODEL_KINDS = {"resolved_radius": "resolved", "assumed_radius": "assumed"}  # first choice first

# Resolved-geometry fields of a disk observation, exposed per regime as disk_<regime>_* columns
OBSERVATION_FIELDS = [
    "instrument",
    "wavelength_um",
    "source",
    "bibcode",
    "radius_au",
    "radius_err_lo_au",
    "radius_err_hi_au",
    "radius_is_upper_limit",
    "width_au",
    "width_err_lo_au",
    "width_err_hi_au",
    "width_is_upper_limit",
    "peak_radius_au",
    "peak_radius_err_lo_au",
    "peak_radius_err_hi_au",
    "inner_slope",
    "inner_slope_err_lo",
    "inner_slope_err_hi",
    "outer_slope",
    "outer_slope_err_lo",
    "outer_slope_err_hi",
    "aspect_ratio",
    "aspect_ratio_err_lo",
    "aspect_ratio_err_hi",
    "aspect_ratio_is_upper_limit",
    "inclination_deg",
    "inclination_err_lo_deg",
    "inclination_err_hi_deg",
    "inclination_is_upper_limit",
    "inclination_is_lower_limit",
    "position_angle_deg",
    "position_angle_err_lo_deg",
    "position_angle_err_hi_deg",
]
WIDE_REGIMES = ["scattered_light", "far_ir", "mm"]  # thermal_ir observations stay in the table only
# Regimes tried in order when choosing the disk's adopted inclination and position angle
ORIENTATION_REGIMES = ["mm", "scattered_light"]
INCLINATION_FIELDS = [
    "inclination_deg",
    "inclination_err_lo_deg",
    "inclination_err_hi_deg",
    "inclination_is_upper_limit",
    "inclination_is_lower_limit",
]
POSITION_ANGLE_FIELDS = ["position_angle_deg", "position_angle_err_lo_deg", "position_angle_err_hi_deg"]


def update_disk_orientation(disk: Disk, catalog_priority: list[str] | None = None) -> None:
    """Set the disk's inclination and position angle from observations: mm first, then scattered light.

    Observations of every disk of the star with the same `component` count, since each survey may store its
    own disk row. Each quantity is taken from the first regime that has a value. Within a regime the adopted
    observation wins, else the `source` earliest in `catalog_priority` (default: config/catalogs.yaml order),
    ties going to the most recent. The fields are cleared when no observation has a value. Caller commits.
    """
    if catalog_priority is None:
        catalog_priority = [catalog.key for catalog in load_catalogs()]
    rank = {key: position for position, key in enumerate(catalog_priority)}
    siblings = disk.star.disks if disk.star is not None else [disk]
    observations = [o for d in siblings if d.component == disk.component for o in d.observations]

    def preference(observation: DiskObservation) -> tuple[bool, int, float]:
        updated = observation.updated_at.timestamp() if observation.updated_at else 0.0
        return (not observation.is_adopted, rank.get(observation.source, len(rank)), -updated)

    for value_field, fields in [
        ("inclination_deg", INCLINATION_FIELDS),
        ("position_angle_deg", POSITION_ANGLE_FIELDS),
    ]:
        chosen = None
        for regime in ORIENTATION_REGIMES:
            candidates = [
                o for o in observations if o.regime == regime and getattr(o, value_field) is not None
            ]
            if candidates:
                chosen = min(candidates, key=preference)
                break
        for name in fields:
            cleared = False if name.endswith("_limit") else None
            setattr(disk, name, getattr(chosen, name) if chosen else cleared)


def refresh_star_orientation(star: Star, catalog_priority: list[str] | None = None) -> None:
    """Recompute the adopted orientation of every disk of the star. Caller commits."""
    for disk in star.disks:
        update_disk_orientation(disk, catalog_priority)


def normalize_url(url: str) -> str:
    """A database URL SQLAlchemy can use with the installed driver: `postgres://` and `postgresql://` (what
    hosts hand out) become `postgresql+psycopg://`."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url.removeprefix(prefix)
    return url


def database_url(variable: str = "DATABASE_URL") -> str | None:
    """The database to use: DATABASE_URL (PostgreSQL), else a SQLite file named by AVALANCHEDB_DB, else the
    address in `data/database.url`, else None (the default file in `data/`). `variable` names another URL (the
    read-only one), which comes from the environment only."""
    url = os.environ.get(variable)
    if url:
        return normalize_url(url)
    if variable != "DATABASE_URL":
        return None
    path = os.environ.get("AVALANCHEDB_DB")
    if path:
        return f"sqlite:///{path}"
    if LOCAL_URL_FILE.exists():
        return normalize_url(LOCAL_URL_FILE.read_text(encoding="utf-8").strip())
    return None


def pool_size() -> int:
    """Connections kept open to PostgreSQL (AVALANCHEDB_DB_POOL, default 10); as many more at peaks."""
    try:
        return max(int(os.environ.get("AVALANCHEDB_DB_POOL", "10")), 1)
    except ValueError:
        return 10


def make_engine(url: str | None = None) -> Engine:
    """Create an engine. Defaults to the local SQLite file in `data/`."""
    if url is None:
        DEFAULT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite:///{DEFAULT_DB_PATH}"
    url = normalize_url(url)
    if url.startswith("sqlite"):
        engine = create_engine(url)
    else:  # a server database: test a pooled connection before use, so a database restart fails no request
        engine = create_engine(url, pool_pre_ping=True, pool_size=pool_size(), max_overflow=pool_size())

    if engine.dialect.name == "sqlite":
        # SQLite ignores foreign keys (and ON DELETE CASCADE) unless switched on per connection.
        @event.listens_for(engine, "connect")
        def _enable_foreign_keys(dbapi_connection, _record) -> None:  # noqa: ANN001
            dbapi_connection.execute("PRAGMA foreign_keys=ON")
            dbapi_connection.execute("PRAGMA busy_timeout=30000")  # wait for another writer, not fail at once
            if engine.url.database not in (None, "", ":memory:"):
                dbapi_connection.execute("PRAGMA journal_mode=WAL")  # readers do not wait for a writer

    return engine


def add_missing_columns(engine: Engine) -> list[str]:
    """Add columns that the models have and an existing table lacks, so an older database keeps working.

    Only nullable columns can be added to a table that already holds rows; a missing required column raises.
    Returns "table.column" for each column added.
    """
    added = []
    inspector = inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        present = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in present:
                continue
            if not column.nullable:
                raise RuntimeError(
                    f"{table.name}.{column.name} is required but missing: rebuild the database"
                )
            kind = column.type.compile(dialect=engine.dialect)
            with engine.begin() as connection:
                connection.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{column.name}" {kind}'))
            added.append(f"{table.name}.{column.name}")
    return added


def init_db(engine: Engine) -> None:
    """Make a SQLite database ready: create the tables that do not exist yet and add any columns an older file
    lacks. A server database (PostgreSQL) is never changed here: it must already be at the current migration
    (`python -m avalanchedb.migrate upgrade`), or this raises RuntimeError saying so."""
    if engine.dialect.name == "sqlite":
        Base.metadata.create_all(engine)
        add_missing_columns(engine)
        with engine.begin() as connection:  # an older file has the column now but not its index
            connection.execute(text("CREATE INDEX IF NOT EXISTS ix_aliases_name_key ON aliases (name_key)"))
        backfill_name_keys(engine)
    else:
        from avalanchedb.migrate import require_current

        require_current(engine)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def backfill_name_keys(engine: Engine) -> int:
    """Fill `aliases.name_key` where it is empty (rows from before the column); returns how many were set."""
    with engine.begin() as connection:
        rows = connection.execute(text("SELECT id, name FROM aliases WHERE name_key IS NULL")).all()
        for alias_id, name in rows:
            connection.execute(
                text("UPDATE aliases SET name_key = :key WHERE id = :id"),
                {"key": name_key(name), "id": alias_id},
            )
    return len(rows)


def find_star_by_name(session: Session, name: str) -> Star | None:
    """Look up a star by any stored alias, ignoring the small differences that do not change the star.

    An alias that matches as typed (case and white space aside) wins. Otherwise the forgiving `name_key`
    decides, so "HD10647", "hd 010647" and "* HD 10647" all find "HD 10647", "alpha Lyrae" finds "* alf Lyr"
    and "q1 Eri" finds "* q01 Eri" (see `avalanchedb.names`). None for an empty name or an unknown one.
    """
    if not name.strip():
        return None
    exact = session.scalars(
        select(Star).join(Alias).where(Alias.name_normalized == normalize_name(name))
    ).first()
    if exact is not None:
        return exact
    key = name_key(name)
    if not key:
        return None
    return session.scalars(select(Star).join(Alias).where(Alias.name_key == key).order_by(Star.id)).first()


def wide_table(session: Session, catalog_priority: list[str] | None = None) -> pd.DataFrame:
    """One row per star: star fields, one column per measured parameter, and the primary disk's fields.

    When several catalogs provide the same parameter, the catalog earliest in `catalog_priority` wins
    (default: order of config/catalogs.yaml). Catalogs not in the list rank last; ties go to the most
    recent fetch. Disk fields are prefixed `disk_`. Used by the group view for filtering on any field.
    """
    if catalog_priority is None:
        catalog_priority = [catalog.key for catalog in load_catalogs()]

    star_columns = [getattr(Star, name) for name in STAR_FIELDS]
    stars = pd.DataFrame(
        session.execute(select(Star.id, *star_columns)).all(),
        columns=["star_id", *STAR_FIELDS],
    ).set_index("star_id")

    long = pd.DataFrame(
        session.execute(
            select(
                Measurement.star_id,
                Measurement.parameter,
                Measurement.value,
                Measurement.catalog,
                Measurement.fetched_at,
            )
        ).all(),
        columns=["star_id", "parameter", "value", "catalog", "fetched_at"],
    )
    if not long.empty:
        rank = {key: position for position, key in enumerate(catalog_priority)}
        long["rank"] = long["catalog"].map(rank).fillna(len(rank))
        best = long.sort_values(["rank", "fetched_at"], ascending=[True, False]).drop_duplicates(
            ["star_id", "parameter"]
        )
        measured = best.pivot(index="star_id", columns="parameter", values="value")
        measured.columns.name = None
        stars = stars.join(measured)

    disk_columns = [getattr(Disk, name) for name in PRIMARY_DISK_FIELDS]
    disks = pd.DataFrame(
        session.execute(select(Disk.star_id, *disk_columns).where(Disk.is_primary)).all(),
        columns=["star_id", *(f"disk_{name}" for name in PRIMARY_DISK_FIELDS)],
    ).set_index("star_id")
    fitted_columns = [getattr(Disk, name) for name in FITTED_DISK_FIELDS]
    fitted = (
        pd.DataFrame(
            session.execute(
                select(Disk.star_id, *fitted_columns)
                .where(Disk.method == "sed_fit")
                .order_by(Disk.is_primary.desc(), Disk.id)
            ).all(),
            columns=["star_id", *(f"disk_{name}" for name in FITTED_DISK_FIELDS)],
        )
        .drop_duplicates("star_id", keep="first")
        .set_index("star_id")
    )
    disks = fitted.combine_first(disks)[disks.columns]  # our fit's values win over the primary disk's
    from avalanchedb.surveys import membership_columns  # here, because surveys uses this module

    return (
        stars.join(disks)
        .join(_disk_mass_columns(session))
        .join(_dust_model_columns(session))
        .join(_observation_columns(session, catalog_priority))
        .join(membership_columns(session))
    )


def _disk_mass_columns(session: Session) -> pd.DataFrame:
    """Per star, the extrapolated disk mass stored on our fit's disk row."""
    columns = [getattr(Disk, name) for name in DISK_MASS_FIELDS]
    rows = session.execute(select(Disk.star_id, *columns).where(Disk.method == "sed_fit").order_by(Disk.id))
    table = pd.DataFrame(rows.all(), columns=["star_id", *DISK_MASS_FIELDS])
    return table.drop_duplicates("star_id").set_index("star_id").astype(float)


def _dust_model_columns(session: Session) -> pd.DataFrame:
    """Per star, the main belt's grain size exponent and smallest grain size from its best dust-model fit."""
    columns = [getattr(SedFit, name) for name in DUST_MODEL_FIELDS]
    fits = pd.DataFrame(
        session.execute(
            select(SedFit.star_id, SedFit.kind, *columns).where(
                SedFit.kind.in_(DUST_MODEL_KINDS), SedFit.component == "cold", SedFit.status == "ok"
            )
        ).all(),
        columns=["star_id", "kind", *(f"disk_{name}" for name in DUST_MODEL_FIELDS)],
    )
    order = {kind: position for position, kind in enumerate(DUST_MODEL_KINDS)}
    best = fits.sort_values("kind", key=lambda kinds: kinds.map(order)).drop_duplicates("star_id")
    best["disk_model_radius"] = best.pop("kind").map(DUST_MODEL_KINDS)
    return best.set_index("star_id")


def _observation_columns(session: Session, catalog_priority: list[str]) -> pd.DataFrame:
    """Per star, the best observation of its primary disk's component in each wide regime (disk_<regime>_*).

    Best = the adopted observation if flagged, else the earliest `source` in `catalog_priority` (unlisted
    sources rank last), ties going to the most recently updated.
    """
    columns = [getattr(DiskObservation, name) for name in OBSERVATION_FIELDS]
    long = pd.DataFrame(
        session.execute(
            select(
                Disk.star_id,
                Disk.component,
                DiskObservation.regime,
                DiskObservation.is_adopted,
                DiskObservation.updated_at,
                *columns,
            )
            .join(Disk, Disk.id == DiskObservation.disk_id)
            .where(DiskObservation.regime.in_(WIDE_REGIMES))
        ).all(),
        columns=["star_id", "component", "regime", "is_adopted", "updated_at", *OBSERVATION_FIELDS],
    )
    # Several disk rows can belong to one star (one per survey); use those of the primary disk's component.
    primary_component = dict(
        session.execute(select(Disk.star_id, Disk.component).where(Disk.is_primary)).all()
    )
    long = long[long["component"] == long["star_id"].map(primary_component)]
    if long.empty:
        return pd.DataFrame(index=pd.Index([], name="star_id"))
    rank = {key: position for position, key in enumerate(catalog_priority)}
    long["rank"] = long["source"].map(rank).fillna(len(rank))
    best = long.sort_values(
        ["is_adopted", "rank", "updated_at"], ascending=[False, True, False]
    ).drop_duplicates(["star_id", "regime"])
    wide = best.pivot(index="star_id", columns="regime", values=OBSERVATION_FIELDS)
    wide.columns = [f"disk_{regime}_{field}" for field, regime in wide.columns]
    return wide
