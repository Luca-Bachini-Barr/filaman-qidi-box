"""Telling whether the printer uses the filament list copy."""

from __future__ import annotations

from qidi_box.listcheck import fingerprint, is_stock, probe_slot, refused

SCRIPT = "UPDATE_FILAMENT_INFORMATION SLOT=1 COLOR='047FD5' VENDOR='Elegoo' FILAMENT='PETG'"


def test_is_stock():
    assert is_stock("QIDI", "PLA Basic") and is_stock("Generic", "PLA") and is_stock("Bambu", "petg")
    assert not is_stock("Elegoo", "PETG") and not is_stock("Bambu", "PLA Silk+")
    # "+" makes it another filament: an added "PLA+" isn't the stock "PLA".
    assert not is_stock("Bambu", "PLA+")


def test_refused_reads_the_answer_after_the_command():
    store = [
        {"type": "response", "message": "// V2 filament not found: Old one"},
        {"type": "command", "message": SCRIPT},
        {"type": "response", "message": "// SMART_STATUS ..."},
    ]
    assert refused(store, SCRIPT) is False
    store.append({"type": "response", "message": "// V2 filament not found: Elegoo PETG"})
    assert refused(store, SCRIPT) is True
    assert refused(store[:1], SCRIPT) is None  # not in the history: unknown


def test_refused_uses_the_latest_copy_of_the_command():
    store = [
        {"type": "command", "message": SCRIPT},
        {"type": "response", "message": "// V2 filament not found: Elegoo PETG"},
        {"type": "command", "message": SCRIPT},
    ]
    assert refused(store, SCRIPT) is False


def info(vendor, name, color="#047FD5"):
    return {"vendor_str": vendor, "filament_str": name, "color_rgb_str": [color]}


def test_probe_slot_picks_an_added_filament():
    box = {"boxes": [{"filament_info": [info("QIDI", "PLA Basic"), info("Elegoo", "PETG", "#abcdef")]}]}
    assert probe_slot(box, [0, 1]) == {"slot": 1, "color": "ABCDEF", "vendor": "Elegoo", "name": "PETG"}
    assert probe_slot(box, [0]) is None  # only stock filaments: they prove nothing


def test_probe_slot_ignores_bad_data():
    box = {"boxes": [{"filament_info": [info("", "PETG"), info("Elegoo", "PETG", "")]}, {}]}
    assert probe_slot(box, [0, 1, 4, 9]) is None
    assert probe_slot({}, [0]) is None


def test_fingerprint():
    files = [{"filename": ".moonraker.conf.bkp", "modified": 1795000000.4},
             {"filename": "printer.cfg", "modified": 1797000000.0}]
    mcus = {"mcu THR": {"mcu_version": "02.02.01.08"}, "mcu": {"mcu_version": "02.01.01.09"}}
    assert fingerprint(mcus, files) == {
        "mcu": "02.01.01.09", "mcu THR": "02.02.01.08", ".moonraker.conf.bkp": 1795000000}


def test_probe_slot_leaves_rfid_slots_alone():
    tagged = {**info("Elegoo", "PETG"), "info_from_rfid": 1}
    box = {"boxes": [{"filament_info": [tagged, info("Elegoo", "PLA Matte")]}]}
    assert probe_slot(box, [0, 1])["slot"] == 1


def test_refused_stops_at_the_next_command():
    store = [
        {"type": "command", "message": SCRIPT},
        {"type": "command", "message": "UPDATE_FILAMENT_INFORMATION SLOT=2 ..."},
        {"type": "response", "message": "// V2 filament not found: Other one"},
    ]
    assert refused(store, SCRIPT) is False


def test_probe_slot_skips_unsafe_details():
    box = {"boxes": [{"filament_info": [info("Ev'il", "PETG"), info("Elegoo", "PE\nTG"),
                                        info("Elegoo", "PETG", "#04'FD5"), info("Elegoo", "PETG")]}]}
    assert probe_slot(box, [0, 1, 2, 3])["slot"] == 3
