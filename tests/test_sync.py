"""Working out which of your filaments the printer's list lacks."""

from __future__ import annotations

import pytest

from qidi_box.catalog import base_material, match, parse_printer_list
from qidi_box.sync import Owned, finishes, plan, printer_name, printer_vendor


def entry(vendor, kind, fid, nozzle=(190, 240)):
    return {"type": kind, "filament_id": fid, "filament_vendor": vendor,
            "nozzle_temperature": list(nozzle), "filament_dev_ams_drying_temperature": [vendor]}


LIST = {
    "Generic PLA": entry("Generic", "PLA", "QFA90"),
    "Generic PETG": entry("Generic", "PETG", "QFG90", (220, 270)),
    "QIDI PLA Matte Basic": entry("QIDI", "PLA", "QFA01"),
    "QIDI PLA Basic": entry("QIDI", "PLA", "QFA00"),
    "QIDI ASA": entry("QIDI", "ASA", "QFB01", (240, 280)),
    "Elegoo PLA": entry("Elegoo", "PLA", "QFL40"),
    "Elegoo PLA Matte": entry("Elegoo", "PLA", "QFL41"),
    "Bambu PLA Silk+": entry("Bambu", "PLA", "QFL34"),
    "Polymaker PC-ABS-FR": entry("Polymaker", "PC-ABS-FR", "QFP09", (250, 270)),
}


@pytest.mark.parametrize(
    ("material", "expected"),
    [("PLA", ("PLA", False)), ("PLA+/Pro", ("PLA", True)), ("ABS+", ("ABS", True)),
     ("petg", ("PETG", False)), ("", ("", False)), ("PC/ABS-FR", ("PC/ABS-FR", False)),
     ("PLA / Pro", ("PLA", False))],
)
def test_base_material(material, expected):
    assert base_material(material) == expected


@pytest.mark.parametrize(
    ("designation", "material", "expected"),
    [
        ("Matte Dark Green", "PLA", ("PLA", "PLA Matte")),
        ("Silk+ Purple", "PLA", ("PLA", "PLA Silk+")),
        ("Galaxy - Purple", "PLA", ("PLA", "PLA Galaxy")),
        ("95A - Black", "TPU", ("TPU", "TPU 95A")),
        ("Cf - Black", "PETG", ("PETG", "PETG CF")),
        ("Brown", "PLA+/Pro", ("PLA", "PLA+")),
        ("Pumpkin Orange", "PLA", ("PLA", "PLA")),
        ("Matte matte Black", "PLA", ("PLA", "PLA Matte")),
        ("Tough Black", "PLA", ("PLA", "PLA Tough")),
        ("HS Grey", "PLA", ("PLA", "PLA HS")),
    ],
)
def test_printer_name(designation, material, expected):
    assert printer_name(designation, material) == expected


def test_finishes_ignore_colours():
    assert finishes("Translucent Ice Blue") == ["Translucent"]
    assert finishes("Wood Color") == ["Wood"]
    assert finishes("Grey") == []


@pytest.mark.parametrize(
    ("manufacturer", "expected"),
    [("ELEGOO", "Elegoo"), ("QIDI Tech", "QIDI"), ("SUNLU Filament", "Sunlu"),
     ("eSun", "eSun"), ("3D-Fuel", "3DFuel"), ("Generic", None), ("", None)],
)
def test_printer_vendor(manufacturer, expected):
    assert printer_vendor(manufacturer, LIST) == expected


def test_filaments_the_printer_has_are_left_alone():
    owned = [
        Owned("ELEGOO", "Black", "PLA"),
        Owned("ELEGOO", "Matte Black", "PLA"),
        Owned("QIDI Tech", "Matte Watermelon Red", "PLA"),
        Owned("QIDI Tech", "Red", "PLA"),
        Owned("Bambu Lab", "Silk+ Purple", "PLA"),
        Owned("Generic", "Black", "PETG"),
    ]
    result = plan(LIST, owned)
    assert result.added == []
    assert result.data == LIST
    assert result.present == [
        {"filament": "ELEGOO Black", "as": "Elegoo PLA"},
        {"filament": "ELEGOO Matte Black", "as": "Elegoo PLA Matte"},
        {"filament": "QIDI Tech Matte Watermelon Red", "as": "QIDI PLA Matte Basic"},
        {"filament": "QIDI Tech Red", "as": "QIDI PLA Basic"},
        {"filament": "Bambu Lab Silk+ Purple", "as": "Bambu PLA Silk+"},
    ]
    assert result.skipped == [{"filament": "Generic Black", "reason": "Generic or no brand"}]


def test_missing_filaments_are_added_from_a_similar_entry():
    owned = [
        Owned("ELEGOO", "Translucent Blue", "PETG", 230, 250),
        Owned("SUNLU", "Silk Gold", "PLA"),
        Owned("SUNLU", "Silk Red", "PLA"),
        Owned("Eryone", "Black", "ASA", 10, 999),
    ]
    result = plan(LIST, owned)
    assert [a["filament"] for a in result.added] == [
        "Elegoo PETG Translucent", "Sunlu PLA Silk", "Eryone ASA"]
    assert [a["id"] for a in result.added] == ["QFL72", "QFL73", "QFL74"]
    elegoo = result.data["Elegoo PETG Translucent"]
    assert elegoo["filament_vendor"] == "Elegoo" and elegoo["type"] == "PETG"
    assert elegoo["nozzle_temperature"] == [230, 250]
    # Copied from Generic PETG, the vendor having none.
    assert elegoo["filament_dev_ams_drying_temperature"] == ["Generic"]
    # Temperatures outside what a nozzle runs at are left as copied.
    assert result.data["Eryone ASA"]["nozzle_temperature"] == [240, 280]
    assert "Elegoo PETG Translucent" not in LIST  # the input is unchanged
    # And the spools then match the new entries.
    catalog = parse_printer_list(result.data)
    assert match("ELEGOO", "Translucent Blue", "PETG", catalog) == ("Elegoo", "PETG Translucent")
    assert match("SUNLU", "Silk Red", "PLA", catalog) == ("Sunlu", "PLA Silk")


def test_vendor_entries_copy_the_vendors_own_settings():
    result = plan(LIST, [Owned("ELEGOO", "Galaxy Purple", "PLA")])
    assert result.data["Elegoo PLA Galaxy"]["filament_dev_ams_drying_temperature"] == ["Elegoo"]


def test_materials_the_printer_lacks_are_skipped():
    result = plan(LIST, [Owned("Eryone", "Black", "PA6")])
    assert result.added == []
    assert result.skipped == [
        {"filament": "Eryone Black", "reason": "no Eryone, Generic or QIDI PA6 entry to copy"}]


def test_settings_are_never_copied_from_another_brand():
    # Only Polymaker has PC-ABS-FR: an Eryone one isn't given Polymaker's settings.
    result = plan(LIST, [Owned("Eryone", "Grey", "PC/ABS-FR")])
    assert result.added == []
    assert result.skipped[0]["reason"] == "no Eryone, Generic or QIDI PC/ABS-FR entry to copy"


def test_compound_materials_keep_the_printers_type():
    catalog = parse_printer_list(LIST)
    assert match("Polymaker", "Grey", "PC/ABS-FR", catalog) == ("Polymaker", "PC-ABS-FR")
    result = plan(LIST, [Owned("Polymaker", "Matte Grey", "PC/ABS-FR")])
    assert [a["filament"] for a in result.added] == ["Polymaker PC-ABS-FR Matte"]
    assert result.data["Polymaker PC-ABS-FR Matte"]["type"] == "PC-ABS-FR"


def test_qidi_settings_are_used_when_there_is_no_generic_entry():
    result = plan(LIST, [Owned("Eryone", "Black", "ASA")])
    assert result.data["Eryone ASA"]["filament_dev_ams_drying_temperature"] == ["QIDI"]


def test_ids_run_out():
    full = {f"V{n}": entry("V", "PLA", f"QFL{n:02d}") for n in range(100)}
    full["Generic PLA"] = entry("Generic", "PLA", "QFA90")
    result = plan(full, [Owned("ELEGOO", "Black", "PLA")])
    assert result.skipped == [{"filament": "ELEGOO Black", "reason": "no free filament id"}]


def test_plus_grades_match_the_printers_plus_filament():
    catalog = parse_printer_list({**LIST, "Elegoo PLA+": entry("Elegoo", "PLA", "QFL43")})
    assert match("ELEGOO", "Brown", "PLA+/Pro", catalog) == ("Elegoo", "PLA+")
    assert match("ELEGOO", "Brown", "PLA", catalog) == ("Elegoo", "PLA")
