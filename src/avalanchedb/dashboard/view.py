"""What the single-star page shows, as plain text and rows built from the API's star record.

Nothing here knows about Dash, so it is tested directly. Values with asymmetric errors are written as
"6249 (-21 / +22)", symmetric ones as "1.07 ± 0.05", limits with "<" or ">".
"""

import math

from avalanchedb.dashboard.labels import DISPLAY_EXPONENTS, power_text

FIT_LABELS = {
    "free": "Modified blackbody",
    "assumed_radius": "Assumed radius (dust model)",
    "resolved_radius": "Resolved radius (dust model)",
}
FD_EXPONENT = DISPLAY_EXPONENTS["fractional_luminosity"]  # f_d is shown in units of 10^-6
FD_HEADING = f"f_d ({power_text(FD_EXPONENT)})"
COMPONENT_LABELS = {"cold": "cold", "warm": "+ warm blackbody", "inner": "+ inner belt"}
DASH = "–"


MAX_DECIMALS = 15  # enough for 1e-12 with four significant digits


def number(value: float | None, digits: int = 4) -> str:
    """A number with up to `digits` significant digits in fixed notation (never "1.5e-05" or "1.2e+04"), or a
    dash when it is missing. Large numbers keep all their integer digits and trailing zeros are dropped."""
    if value is None:
        return DASH
    if value == 0:
        return "0"
    places = min(max(digits - 1 - math.floor(math.log10(abs(value))), 0), MAX_DECIMALS)
    text = f"{value:.{places}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def with_errors(
    value: float | None, low: float | None = None, high: float | None = None, digits: int = 4
) -> str:
    """A value followed by its 1-sigma errors, e.g. "6249 (-21 / +22)"; just the value if there are none."""
    text = number(value, digits)
    if value is None or (low is None and high is None):
        return text
    if low == high:
        return f"{text} ± {number(low, 2)}"
    return f"{text} (-{number(low, 2)} / +{number(high, 2)})"


def limited(value: float | None, upper: bool = False, lower: bool = False, digits: int = 4) -> str:
    """A value that may be an upper (<) or lower (>) limit."""
    text = number(value, digits)
    if value is None:
        return text
    return f"< {text}" if upper else f"> {text}" if lower else text


def scaled(value: float | None, exponent: int) -> float | None:
    """`value` in units of 10^exponent (None stays None)."""
    return None if value is None else value / 10**exponent


def field(record: dict, name: str, unit: str = "", digits: int = 4, exponent: int = 0) -> str:
    """`<name><unit>` of a record with its `<name>_err_lo<unit>` / `_err_hi<unit>` errors, in units of
    10^exponent (the fractional luminosity is shown in 10^-6)."""
    return with_errors(
        scaled(record.get(f"{name}{unit}"), exponent),
        scaled(record.get(f"{name}_err_lo{unit}"), exponent),
        scaled(record.get(f"{name}_err_hi{unit}"), exponent),
        digits,
    )


def limit_field(record: dict, name: str, unit: str = "", digits: int = 3) -> str:
    """Like `field`, but a value flagged `<name>_is_upper_limit` / `_is_lower_limit` is shown as a limit."""
    upper = bool(record.get(f"{name}_is_upper_limit"))
    lower = bool(record.get(f"{name}_is_lower_limit"))
    if upper or lower:
        return limited(record.get(f"{name}{unit}"), upper, lower, digits)
    return field(record, name, unit, digits)


def _tagged(text: str, tag: str | None) -> str:
    return f"{text}  [{tag}]" if tag else text


def summary_rows(detail: dict) -> list[tuple[str, str]]:
    """The star's identity and adopted stellar parameters as (label, text) pairs."""
    star = detail["star"]
    proper_motion = f"{number(star.get('pm_ra_masyr'))}, {number(star.get('pm_dec_masyr'))}"
    return [
        ("Main identifier", star["main_id"]),
        ("Spectral type", star.get("spectral_type") or DASH),
        ("Position (J2000)", f"{star['ra_deg']:.5f}°, {star['dec_deg']:+.5f}°"),
        ("Distance (pc)", field(star, "distance", "_pc")),
        ("Parallax (mas)", _tagged(field(star, "parallax", "_mas"), star.get("parallax_source"))),
        ("Proper motion (mas/yr)", proper_motion),
        ("Teff (K)", field(star, "tstar")),
        ("Radius (R☉)", field(star, "rstar")),
        ("Luminosity (L☉)", field(star, "lstar")),
        ("log g (cgs)", field(star, "logg", "", 3)),
        ("[Fe/H]", field(star, "feh", "", 3)),
        ("Mass (M☉)", _tagged(field(star, "mstar"), star.get("mstar_source"))),
        ("Age (Myr)", _tagged(field(star, "age", "_myr"), star.get("age_source"))),
        ("Moving group", star.get("moving_group") or DASH),
    ]


# Where the star page's disk values come from, best first. The assumed-radius model is never used: its belt
# radius is a guess from the star's luminosity, not something fitted or observed.
DISK_VALUE_KINDS = ("resolved_radius", "free")


def disk_model(detail: dict) -> dict | None:
    """The fit whose main belt gives the star page's disk values: the dust model at the resolved radius,
    else the modified blackbody; None if neither was fitted successfully."""
    for kind in DISK_VALUE_KINDS:
        for fit in detail["sed_fits"]:
            if fit["kind"] == kind and fit["component"] == "cold" and fit["status"] == "ok":
                return fit
    return None


def disk_rows(detail: dict) -> list[tuple[str, str]]:
    """The primary disk as (label, text) pairs (empty if the star has no disk): f_d, temperature, radius and
    dust mass from `disk_model`, the orientation from the observations."""
    disk = next((d for d in detail["disks"] if d["is_primary"]), None)
    if disk is None:
        return []
    source = disk["method"] + (f" ({disk['bibcode']})" if disk.get("bibcode") else "")
    # the adopted orientation can sit on another disk row (a survey's) of the same component
    oriented = next(
        (
            d
            for d in [disk, *detail["disks"]]
            if d["component"] == disk["component"] and d.get("inclination_deg")
        ),
        disk,
    )
    fit = disk_model(detail) or {}
    # the dust model's belt sits at the observed radius; only a blackbody fit has a blackbody radius
    radius_label = "Belt radius (au)" if fit.get("kind") == "resolved_radius" else "Blackbody radius (au)"
    return [
        ("Source", source),
        ("Disk values from", FIT_LABELS.get(fit.get("kind"), DASH)),
        (f"Fractional luminosity ({power_text(FD_EXPONENT)})",
         field(fit, "fractional_luminosity", "", 3, FD_EXPONENT)),
        ("Dust temperature (K)", field(fit, "temperature", "_k", 3)),
        (radius_label, field(fit, "radius", "_au", 3)),
        ("Dust mass (M⊕)", field(fit, "dust_mass", "_mearth", 3)),
        ("Disk mass (M⊕)", field(fit, "disk_mass", "_mearth", 3)),
        ("Inclination (°)", limit_field(oriented, "inclination", "_deg", 4)),
        ("Position angle (°)", field(oriented, "position_angle", "_deg")),
    ]  # fmt: skip


BLACKBODY_KIND = "free"  # the modified blackbody; every other kind is a dust-model fit


def blackbody_rows(detail: dict) -> list[dict[str, str]]:
    """The modified-blackbody fits (temperature, blackbody radius, shape), one row per component."""
    rows = []
    for fit in detail["sed_fits"]:
        if fit["kind"] != BLACKBODY_KIND:
            continue
        row = {"component": COMPONENT_LABELS.get(fit["component"], fit["component"])}
        columns = [
            "T (K)", "R_bb (au)", FD_HEADING, "Dust mass (M⊕)", "Disk mass (M⊕)", "λ0 (µm)", "β", "χ² / dof",
        ]  # fmt: skip
        if fit["status"] != "ok":
            row |= dict.fromkeys(columns, DASH)
            row["note"] = fit.get("message") or fit["status"]
        else:
            chi2 = f"{number(fit['chi2'], 3)} / {fit['dof']}" if fit.get("chi2") is not None else DASH
            row |= {
                "T (K)": field(fit, "temperature", "_k", 3),
                "R_bb (au)": field(fit, "radius", "_au", 3),
                FD_HEADING: field(fit, "fractional_luminosity", "", 3, FD_EXPONENT),
                "Dust mass (M⊕)": field(fit, "dust_mass", "_mearth", 3),
                "Disk mass (M⊕)": field(fit, "disk_mass", "_mearth", 3),  # no size law: always a dash
                "λ0 (µm)": field(fit, "lambda0", "_um", 3) if fit.get("shape_free") else DASH,
                "β": field(fit, "beta", "", 3) if fit.get("shape_free") else DASH,
                "χ² / dof": chi2,
                "note": fit.get("message") or "",
            }
        rows.append(row)
    return rows


def fit_rows(detail: dict) -> list[dict[str, str]]:
    """The stored dust-model SED fits (assumed and resolved radius), one row per fit and component."""
    rows = []
    for fit in detail["sed_fits"]:
        if fit["kind"] == BLACKBODY_KIND:
            continue
        row = {
            "fit": FIT_LABELS.get(fit["kind"], fit["kind"]),
            "component": COMPONENT_LABELS.get(fit["component"], fit["component"]),
        }
        if fit["status"] != "ok":
            row |= dict.fromkeys(
                [
                    "T (K)",
                    "R (au)",
                    FD_HEADING,
                    "Dust mass (M⊕)",
                    "Disk mass (M⊕)",
                    "q",
                    "a_min (µm)",
                    "χ² / dof",
                ],
                DASH,
            )
            row["note"] = fit.get("message") or fit["status"]
        else:
            chi2 = f"{number(fit['chi2'], 3)} / {fit['dof']}" if fit.get("chi2") is not None else DASH
            row |= {
                "T (K)": field(fit, "temperature", "_k", 3),
                "R (au)": field(fit, "radius", "_au", 3),
                FD_HEADING: field(fit, "fractional_luminosity", "", 3, FD_EXPONENT),
                "Dust mass (M⊕)": field(fit, "dust_mass", "_mearth", 3),
                "Disk mass (M⊕)": field(fit, "disk_mass", "_mearth", 3),
                "q": field(fit, "size_exponent", "", 3),
                "a_min (µm)": field(fit, "amin", "_um", 3),
                "χ² / dof": chi2,
                "note": fit.get("message") or "",
            }
        rows.append(row)
    return rows


def observation_rows(detail: dict) -> list[dict[str, str]]:
    """Resolved disk observations (radius, width, inclination, position angle) from every disk row."""
    return [
        {
            "regime": obs["regime"].replace("_", " "),
            "instrument": obs.get("instrument") or DASH,
            "λ (µm)": number(obs.get("wavelength_um"), 4),
            "radius (au)": limit_field(obs, "radius", "_au"),
            "width (au)": limit_field(obs, "width", "_au"),
            "inclination (°)": limit_field(obs, "inclination", "_deg"),
            "PA (°)": field(obs, "position_angle", "_deg", 3),
            "source": obs.get("bibcode") or obs.get("source") or DASH,
        }
        for disk in detail["disks"]
        for obs in disk["observations"]
    ]


LONG_VIZIER_ERROR = "VizieR server reported an error (database unavailable or catalog not hosted)"
SHORT_VIZIER_ERROR = "database unavailable or catalog not hosted"


def clean_error(text: str, vizier_id: str | None = None) -> str:
    """An older fetch's error message, shortened: the catalog id (shown on its own) and the long VizieR
    wording go; the mirror addresses stay ("vizier.nao.ac.jp: VizierError: database unavailable ...")."""
    if vizier_id and text.startswith(f"{vizier_id}: "):
        text = text.removeprefix(f"{vizier_id}: ")
    return text.replace(LONG_VIZIER_ERROR, SHORT_VIZIER_ERROR)


def catalog_note(fetch: dict) -> str:
    """The notes of a catalog query: its VizieR catalog id, then the error if there was one."""
    parts = []
    if fetch.get("vizier_id"):
        parts.append(f"VizieR {fetch['vizier_id']}")
    if fetch.get("error_message"):
        parts.append(clean_error(fetch["error_message"], fetch.get("vizier_id")))
    return " · ".join(parts)


def catalog_rows(detail: dict) -> list[dict[str, str]]:
    """One row per catalog query: what was found and how well it matched."""
    return [
        {
            "catalog": fetch["catalog"],
            "status": fetch["status"].replace("_", " "),
            "match": fetch.get("source_id") or DASH,
            "separation (″)": number(fetch.get("separation_arcsec"), 3),
            "candidates": str(fetch["n_candidates"]) if fetch.get("n_candidates") is not None else DASH,
            "note": catalog_note(fetch),
        }
        for fetch in detail["catalog_fetches"]
    ]


def points_from_photometry(photometry: list[dict]) -> list[dict]:
    """Photometry rows of the star record in the shape of the SED points (when no SED curves exist yet)."""
    return [
        {
            "band": p["band"], "catalog": p["catalog"], "wavelength_um": p["wavelength_um"],
            "flux_jy": p["flux_jy"], "error_jy": p["flux_err_jy"],
            "is_upper_limit": bool(p["is_upper_limit"]),
            "used": False, "corrected_jy": p["flux_jy"], "correction": 1.0,
        }
        for p in photometry
        if p.get("flux_jy")
    ]  # fmt: skip


MAX_FLUX_DECIMALS = 6


def flux_text(value: float, error: float | None = None, upper: bool = False) -> str:
    """A flux written in fixed notation, never as "1.6e+04", so a column of fluxes reads consistently.

    With an error, the value and the error share the same decimals, chosen so the error has two significant
    digits ("6642 ± 2300", "0.52 ± 0.031"). Without one the value gets four significant digits. A limit
    is written "< value" and carries no error.
    """
    if error is not None and error > 0 and not upper:
        places = min(max(1 - math.floor(math.log10(error)), 0), MAX_FLUX_DECIMALS)
        return f"{value:.{places}f} ± {error:.{places}f}"
    decimals = 3 - math.floor(math.log10(abs(value))) if value else 0
    text = f"{value:.{min(max(decimals, 0), MAX_FLUX_DECIMALS)}f}"
    return f"< {text}" if upper else text


def photometry_rows(points: list[dict]) -> list[dict[str, str]]:
    """Every photometry point in mJy with its status in the fit and its colour correction."""
    rows = []
    for p in points:
        error_mjy = None if p["error_jy"] is None else p["error_jy"] * 1e3
        flux = flux_text(p["flux_jy"] * 1e3, error_mjy, p["is_upper_limit"])
        rows.append(
            {
                "band": p["band"],
                "λ (µm)": number(p["wavelength_um"], 4),
                "flux (mJy)": flux,
                "correction": DASH if abs(p["correction"] - 1) < 5e-4 else number(p["correction"], 4),
                "used in fit": "yes" if p["used"] else "no",
                "source": p["catalog"],
            }
        )
    return rows
