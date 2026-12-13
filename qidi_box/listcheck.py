"""Checking that the printer really uses the filament list copy the driver writes.

The printer reads its list from QIDI_Client's resources, which the one-time setup
makes a link to the copy in Moonraker's config folder. A firmware update is likely
to put a plain file back, and the printer then refuses the filaments the driver
added: `UPDATE_FILAMENT_INFORMATION` answers "V2 filament not found: <vendor> <name>"
and leaves the slot as it was.

So the driver reads that answer after setting a slot, and it can test the link by
sending a slot the filament it already has: accepted, nothing changes; refused,
nothing changes either, and the link is broken. It also keeps a fingerprint of the
firmware, so an update shows up even before a refusal does.
"""

from __future__ import annotations

from typing import Any

from .catalog import PRINTER_FILAMENTS, _key

REFUSED = "filament not found"
# Rewritten by QIDI's updates: its modification time is part of the fingerprint.
FIRMWARE_FILES = (".moonraker.conf.bkp",)


def is_stock(vendor: str, name: str) -> bool:
    """Whether a stock Q2 has this filament (then it proves nothing about the link)."""
    return any(_key(n) == _key(name) for n, _ in PRINTER_FILAMENTS.get(vendor, []))


def refused(store: list[dict[str, Any]], script: str) -> bool | None:
    """Whether the printer refused `script`, by the console answer after it.

    None when the command isn't in the console's history, so the answer is unknown.
    """
    for index in range(len(store) - 1, -1, -1):
        entry = store[index]
        if entry.get("type") == "command" and entry.get("message") == script:
            return any(
                later.get("type") == "response" and REFUSED in str(later.get("message", "")).lower()
                for later in store[index + 1 :]
            )
    return None


def probe_slot(box_extras: dict[str, Any], slots: list[int]) -> dict[str, Any] | None:
    """A slot holding an added (not stock) filament, as {slot, color, vendor, name}.

    Slots whose filament was read from an RFID tag are left alone.
    """
    boxes = (box_extras or {}).get("boxes") or []
    for slot in slots:
        box, tray = divmod(slot, 4)
        try:
            info = boxes[box]["filament_info"][tray]
        except (IndexError, KeyError, TypeError):
            continue
        if info.get("info_from_rfid"):
            continue  # read from a tag: leave it to the Box
        vendor = str(info.get("vendor_str") or "")
        name = str(info.get("filament_str") or "")
        colors = info.get("color_rgb_str") or []
        color = str(colors[0] if colors else "").lstrip("#").upper()
        if vendor and name and len(color) == 6 and not is_stock(vendor, name):
            return {"slot": slot, "color": color, "vendor": vendor, "name": name}
    return None


def fingerprint(mcus: dict[str, Any], files: list[dict[str, Any]]) -> dict[str, Any]:
    """The firmware as the printer reports it: each board's version, plus files
    QIDI's updates rewrite, by modification time."""
    result: dict[str, Any] = {name: (status or {}).get("mcu_version") for name, status in sorted(mcus.items())}
    for entry in files:
        if entry.get("filename") in FIRMWARE_FILES:
            result[entry["filename"]] = round(float(entry.get("modified") or 0))
    return result
