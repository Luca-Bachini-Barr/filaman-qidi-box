"""Matching FilaMan spools to the QIDI Box's own filament list."""

from __future__ import annotations

import pytest

from qidi_box.catalog import PRINTER_FILAMENTS, match, parse_printer_list


@pytest.mark.parametrize(
    ("manufacturer", "designation", "material", "expected"),
    [
        # The printer knows the brand: its filament of that material.
        ("Bambu Lab", "Matte Dark Green", "PLA", ("Bambu", "PLA Matte")),
        ("Bambu Lab", "Silk+ Purple", "PLA", ("Bambu", "PLA Silk+")),
        ("Bambu Lab", "Translucent Ice Blue", "PLA", ("Bambu", "PLA Translucent")),
        ("Bambu Lab", "Silver", "PLA", ("Bambu", "PLA")),
        ("Polymaker", "PolyLite", "PLA", ("Polymaker", "PLA")),
        ("HATCHBOX", "Black", "petg", ("HATCHBOX", "PETG")),
        # Words in the spool's name choose between a brand's filaments.
        ("QIDI Tech", "Matte Watermelon Red", "PLA", ("QIDI", "PLA Matte Basic")),
        ("QIDI Tech", "Red", "PLA", ("QIDI", "PLA Basic")),
        ("QIDI", "Rapido Matte Grey", "PLA", ("QIDI", "PLA Rapido Matte")),
        ("QIDI", "Silk Gold", "PLA", ("QIDI", "PLA Silk")),
        ("QIDI", "Black", "PETG", ("QIDI", "PETG Basic")),
        # Unknown brands, or a material the brand lacks: Generic.
        ("Creality", "CR-PETG Black", "PETG", ("Creality", "PETG")),
        ("ELEGOO", "Wood Color", "PLA", ("Elegoo", "PLA Wood")),
        ("ELEGOO", "Matte Black", "PLA", ("Elegoo", "PLA Matte")),
        ("ELEGOO", "Black", "PLA", ("Elegoo", "PLA")),
        ("ELEGOO", "Translucent Blue", "PETG", ("Elegoo", "PETG")),
        ("Eryone", "Matte Navy Blue", "PLA", ("Eryone", "PLA Matte")),
        ("Creality", "Black", "ABS", ("Generic", "ABS")),
        ("eSun", "PLA+ Black", "PLA", ("Generic", "PLA+")),
        ("Bambu Lab", "Basic", "TPU", ("Generic", "TPU 95A")),
        ("", "", "ABS", ("Generic", "ABS")),
        # No Generic one either: the closest any vendor has.
        ("Eryone", "Navy", "ASA", ("QIDI", "ASA")),
    ],
)
def test_match(manufacturer, designation, material, expected):
    assert match(manufacturer, designation, material) == expected


@pytest.mark.parametrize("material", ["PVA", "", "Unobtainium"])
def test_material_the_printer_lacks(material):
    assert match("Bambu Lab", "Natural", material) is None


def test_names_are_safe_to_quote_in_gcode():
    for entries in PRINTER_FILAMENTS.values():
        for name, _kind in entries:
            assert "'" not in name and "\n" not in name


def test_parse_printer_list():
    data = {
        "QIDI PLA Basic": {"type": "PLA", "filament_vendor": "QIDI", "filament_id": "QFA00"},
        "Elegoo PLA Matte": {"type": "PLA", "filament_vendor": "Elegoo", "filament_id": "QFL41"},
        "Odd": {"type": "PLA", "filament_vendor": "Elegoo"},
        "Bad 'quote": {"type": "PLA", "filament_vendor": "Bad"},
        "No vendor": {"type": "PLA"},
        "Not a dict": [1, 2],
    }
    assert parse_printer_list(data) == {
        "QIDI": [("PLA Basic", "PLA")],
        "Elegoo": [("PLA Matte", "PLA"), ("Odd", "PLA")],
    }


@pytest.mark.parametrize("data", [None, [], {}, {"x": {"type": "PLA"}}, "text"])
def test_parse_printer_list_with_nothing_usable(data):
    assert parse_printer_list(data) is None


def test_match_uses_the_given_catalog():
    catalog = {"Generic": [("PLA", "PLA")], "Elegoo": [("PLA Galaxy", "PLA")]}
    assert match("ELEGOO", "Galaxy Black", "PLA", catalog) == ("Elegoo", "PLA Galaxy")
    assert match("Bambu Lab", "Matte", "PLA", catalog) == ("Generic", "PLA")
    assert match("Bambu Lab", "Matte", "PETG", catalog) is None
