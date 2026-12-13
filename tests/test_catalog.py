"""Matching FilaMan spools to the QIDI Box's own filament list."""

from __future__ import annotations

import pytest

from qidi_box.catalog import PRINTER_FILAMENTS, match, parse_printer_list


@pytest.mark.parametrize(
    ("manufacturer", "designation", "material", "expected"),
    [
        # The printer knows the brand: its filament of that material.
        ("Bambu Lab", "Matte Dark Green", "PLA", ("Bambu", "PLA")),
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
        ("Creality", "CR-PETG Black", "PETG", ("Generic", "PETG")),
        ("ELEGOO", "Black", "PLA", ("Generic", "PLA")),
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


def test_the_built_in_list_is_only_qidis_stock_one():
    assert not {"Elegoo", "Creality", "Eryone"} & PRINTER_FILAMENTS.keys()
    assert [name for name, _ in PRINTER_FILAMENTS["Bambu"]] == ["ABS", "PETG", "PLA"]


# A printer list extended as the README describes.
EXTENDED = {
    **PRINTER_FILAMENTS,
    "Bambu": [*PRINTER_FILAMENTS["Bambu"], ("PLA Matte", "PLA"), ("PLA Silk+", "PLA"),
              ("PLA Translucent", "PLA")],
    "Elegoo": [("PLA", "PLA"), ("PLA Matte", "PLA"), ("PLA Wood", "PLA"),
               ("PLA+", "PLA"), ("PETG", "PETG"), ("TPU 95A", "TPU")],
    "Creality": [("PLA", "PLA"), ("PETG", "PETG")],
    "Eryone": [("PLA", "PLA"), ("PLA Matte", "PLA")],
}


@pytest.mark.parametrize(
    ("manufacturer", "designation", "material", "expected"),
    [
        ("Bambu Lab", "Matte Dark Green", "PLA", ("Bambu", "PLA Matte")),
        ("Bambu Lab", "Silk+ Purple", "PLA", ("Bambu", "PLA Silk+")),
        ("Bambu Lab", "Translucent Ice Blue", "PLA", ("Bambu", "PLA Translucent")),
        ("Creality", "CR-PETG Black", "PETG", ("Creality", "PETG")),
        ("ELEGOO", "Wood Color", "PLA", ("Elegoo", "PLA Wood")),
        ("ELEGOO", "Matte Black", "PLA", ("Elegoo", "PLA Matte")),
        ("ELEGOO", "Black", "PLA", ("Elegoo", "PLA")),
        ("ELEGOO", "Translucent Blue", "PETG", ("Elegoo", "PETG")),
        ("Eryone", "Matte Navy Blue", "PLA", ("Eryone", "PLA Matte")),
        ("Eryone", "Navy", "ASA", ("QIDI", "ASA")),
    ],
)
def test_match_on_an_extended_printer_list(manufacturer, designation, material, expected):
    assert match(manufacturer, designation, material, EXTENDED) == expected


def test_qidi_is_tried_before_other_vendors():
    catalog = {"Aaa": [("ASA", "ASA")], "QIDI": [("ASA", "ASA")]}
    assert match("Nobody", "Navy", "ASA", catalog) == ("QIDI", "ASA")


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
        "Line\rbreak": {"type": "PLA", "filament_vendor": "Line"},
        "O'Brien PLA": {"type": "PLA", "filament_vendor": "O'Brien"},
        "Blank type": {"type": "  ", "filament_vendor": "Blank"},
        "  PLA": {"type": "PLA", "filament_vendor": "  "},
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



def test_basic_doesnt_outweigh_a_finish_the_spool_asks_for():
    assert match("QIDI", "Basic Silk Gold", "PLA") == ("QIDI", "PLA Silk")
    assert match("QIDI", "Basic Gold", "PLA") == ("QIDI", "PLA Basic")
    assert match("QIDI", "Gold", "PLA") == ("QIDI", "PLA Basic")
