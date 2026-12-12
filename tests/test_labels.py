import pytest

from avalanchedb.dashboard import group
from avalanchedb.dashboard.group_page import is_error_column, options
from avalanchedb.dashboard.labels import axis_title, label_with_unit, power_text, scale_exponent, split_column


def test_readable_names_and_units() -> None:
    assert split_column("disk_fractional_luminosity") == ("Disk fractional luminosity", "")
    assert split_column("distance_pc") == ("Distance", "pc")
    assert split_column("disk_dust_mass_mearth") == ("Dust mass", "M⊕")
    # generated from the name: the unit suffix is split off and the words are spelled out
    assert split_column("disk_mm_radius_au") == ("Disk mm radius", "au")
    assert split_column("pm_ra_masyr")[1] == "mas/yr" and split_column("parallax_mas") == ("Parallax", "mas")
    assert split_column("teff_gspphot") == ("Teff gspphot", "")
    assert (
        label_with_unit("tstar") == "Stellar temperature (K)"
        and label_with_unit("moving_group") == "Moving group"
    )


def test_power_of_ten_scales() -> None:
    assert power_text(-6) == "×10⁻⁶" and power_text(3) == "×10³" and power_text(0) == ""
    assert scale_exponent([1e-5, 3e-6, 4e-4, None, 0]) == -6  # typical 1e-5 -> units of 1e-6, values 1..1000
    assert scale_exponent([12.0, 40.0, None]) == 0 and scale_exponent([5e-3, 2e-3]) == -3
    assert scale_exponent([2e7, 4e7]) == 6 and scale_exponent([None, 0]) == 0 and scale_exponent([]) == 0


def test_axis_titles_say_the_name_the_scale_and_the_unit() -> None:
    assert axis_title("disk_fractional_luminosity", -6) == "Disk fractional luminosity (×10⁻⁶)"
    assert axis_title("disk_dust_mass_mearth", -3) == "Dust mass (×10⁻³ M⊕)"
    assert axis_title("distance_pc") == "Distance (pc)" and axis_title("moving_group") == "Moving group"


def test_menus_use_readable_labels_and_leave_out_error_columns() -> None:
    assert options(["distance_pc"]) == [{"label": "Distance (pc)", "value": "distance_pc"}]
    assert is_error_column("lstar_err_lo") and is_error_column("distance_err_hi_pc")
    assert is_error_column("mass_flame_lower") and is_error_column("age_flame_upper")  # Gaia FLAME intervals
    assert not is_error_column("lstar") and not is_error_column("disk_mm_width_is_upper_limit")


def test_scatter_axes_are_scaled_and_titled() -> None:
    points = {
        "main_id": ["HD 1", "HD 2"],
        "disk_fractional_luminosity": [2e-5, 4e-5],
        "disk_fractional_luminosity_err_lo": [1e-5, 1e-5],
        "disk_fractional_luminosity_err_hi": [3e-5, 3e-5],
        "distance_pc": [10.0, 20.0],
    }
    figure, plotted = group.scatter_figure(
        points, "distance_pc", "disk_fractional_luminosity", None, {"distance_pc": "number"}
    )
    trace = figure.data[0]
    assert plotted == 2 and figure.layout.yaxis.title.text == "Disk fractional luminosity (×10⁻⁶)"
    assert figure.layout.xaxis.title.text == "Distance (pc)"
    assert list(trace.y) == pytest.approx([20.0, 40.0])  # shown in units of 1e-6
    # the error bars follow the same scale
    assert list(trace.error_y.array) == pytest.approx([30.0, 30.0])
    assert list(trace.error_y.arrayminus) == pytest.approx([10.0, 10.0])


def test_histogram_axis_is_scaled_and_titled() -> None:
    figure = group.histogram_figure(
        {"main_id": ["a", "b"], "disk_dust_mass_mearth": [2e-3, 4e-3]}, "disk_dust_mass_mearth", 2
    )
    assert (
        figure.layout.xaxis.title.text == "Dust mass (×10⁻³ M⊕)"
        and figure.layout.yaxis.title.text == "Number of stars"
    )
    assert min(figure.data[0].x) > 1.0  # 2e-3 and 4e-3 are shown as about 2 and 4


def test_table_headers_are_readable() -> None:
    table = group.star_table([{"main_id": "HD 1", "distance_pc": 10.0}], ["distance_pc"])
    headers = [th.children for th in table.children.children[0].children.children]
    assert headers == ["Name", "Distance (pc)"]
    assert "rows10" in table.className


def test_menus_leave_out_flags_parallax_and_other_distances() -> None:
    columns = {
        "star_id": "number", "main_id": "text", "distance_pc": "number", "distance_gspphot": "number",
        "distance_reasons": "number", "distance_err_lo_pc": "number", "parallax_mas": "number",
        "parallax": "number", "parallax_source": "text", "lstar": "number", "mass_flame_lower": "number",
        "moving_group": "text", "disk_mm_radius_is_upper_limit": "flag", "disk_dust_mass_mearth": "number",
    }  # fmt: skip
    schema = [{"name": name, "kind": kind} for name, kind in columns.items()]
    anything, numbers = group.menu_columns(schema)
    assert anything == [
        "distance_pc",
        "lstar",
        "moving_group",
        "disk_dust_mass_mearth",
    ]  # text stays for colour / sort
    assert numbers == ["distance_pc", "lstar", "disk_dust_mass_mearth"]  # menus of numbers get no text
    assert group.is_hidden_column("distance_reasons") and not group.is_hidden_column("distance_pc")
    assert group.is_hidden_column("parallax_mas") and group.is_hidden_column("parallax")


def test_menus_offer_one_value_per_quantity_and_no_photometry() -> None:
    kept = ["pm_ra_masyr", "pm_dec_masyr", "age_myr", "mstar", "tstar", "logg", "feh", "lstar"]
    dropped = ["pm_ra", "pm_dec", "age", "age_flame", "mass_flame", "teff_gspphot", "logg_gspphot",
               "strom_v", "strom_b_y", "strom_m1", "strom_c1", "strom_beta"]  # fmt: skip
    schema = [{"name": name, "kind": "number"} for name in [*kept, *dropped]]
    anything, numbers = group.menu_columns(schema)
    assert anything == kept and numbers == kept
