"""Adding the filaments you have spools of to the printer's filament list.

The printer only takes filaments that are in its list (filament-0.4.json), so a spool
from a brand it doesn't know is set on the Box as a Generic filament. `plan` works out
which of your filaments the list lacks and builds entries for them, copied from a
similar entry already there. The driver then writes the list back through Moonraker.

A filament's name on the printer is its material, plus the words in its FilaMan name
that set it apart (Matte, Silk+, Translucent, Wood, CF...), never its colour: a "Matte
Dark Green" PLA is "PLA Matte". That is also how `catalog.match` picks one.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any

from .catalog import (
    _DEFAULT_WORDS,
    _key,
    _sendable,
    _vendor_for,
    _words,
    base_material,
    parse_printer_list,
)

# Words in a FilaMan name that make a different filament, not a different colour.
FINISH_WORDS = (
    "matte", "silk", "translucent", "transparent", "wood", "galaxy", "marble", "glow",
    "metal", "sparkle", "rainbow", "cf", "gf", "aero", "hf", "85a", "90a", "95a",
)
_UPPER = {"cf", "gf", "hf"}
# New entries get ids from here up, then any free QFL number.
FIRST_NEW_ID = 72
NOZZLE_RANGE = (150, 350)


@dataclass(frozen=True)
class Owned:
    """A FilaMan filament you have at least one spool of."""

    manufacturer: str
    designation: str
    material: str
    nozzle_min: float | None = None
    nozzle_max: float | None = None


@dataclass
class Plan:
    data: dict[str, Any]
    added: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


def finishes(designation: str) -> list[str]:
    """The finish words in a FilaMan name, as the printer would show them."""
    text = (designation or "").lower()
    words = re.findall(r"[a-z0-9]+\+?", text)
    found: list[str] = []
    for word in words:
        plain = word.rstrip("+")
        if plain not in FINISH_WORDS:
            continue
        label = plain.upper() if plain in _UPPER or plain[0].isdigit() else plain.capitalize()
        label += "+" if word.endswith("+") else ""
        if label not in found:
            found.append(label)
    return found


def printer_name(designation: str, material: str) -> tuple[str, str]:
    """(type, name) for a filament on the printer, e.g. ("PLA", "PLA Silk+")."""
    base, plus = base_material(material)
    name = " ".join([base + ("+" if plus else ""), *finishes(designation)])
    return base, name


def printer_vendor(manufacturer: str, data: dict[str, Any]) -> str | None:
    """The printer's vendor for a FilaMan manufacturer, or a new one-word vendor.

    A known vendor is matched as `catalog.match` does ("ELEGOO" is Elegoo). A new
    one is the manufacturer's first word, in title case if it is all capitals
    ("SUNLU Filament" is Sunlu): QIDI Studio sends a preset's first word as its vendor.
    """
    catalog = parse_printer_list(data) or {}
    known = _vendor_for(manufacturer, catalog)
    if known != "Generic":
        return known
    words = (manufacturer or "").split()
    first = re.sub(r"[^A-Za-z0-9]", "", words[0]) if words else ""
    if not first or _key(first) == "generic":
        return None
    return first.capitalize() if first.isupper() and len(first) > 3 else first


def _covered(entries: list[tuple[str, str]], kind: str, name: str) -> bool:
    """Whether the vendor already has this filament, by its distinguishing words.

    QIDI's "PLA Matte Basic" covers a matte QIDI PLA: "basic" is each vendor's
    everyday filament, not a finish.
    """
    wanted = _words(name) - _words(kind)
    for entry_name, entry_kind in entries:
        if _key(entry_kind) != _key(kind):
            continue
        if (_words(entry_name) - _words(entry_kind)) - _DEFAULT_WORDS == wanted - _DEFAULT_WORDS:
            return True
    return False


def _template(data: dict[str, Any], vendor: str, kind: str) -> dict[str, Any] | None:
    """An entry to copy settings from: the vendor's own of that type, else Generic's, else any."""
    entries = [e for e in data.values() if isinstance(e, dict) and e.get("type") == kind]
    for wanted in (vendor, "Generic"):
        for entry in entries:
            if entry.get("filament_vendor") == wanted:
                return entry
    return entries[0] if entries else None


def _free_ids(data: dict[str, Any]):
    used = {e.get("filament_id") for e in data.values() if isinstance(e, dict)}
    for number in [*range(FIRST_NEW_ID, 100), *range(FIRST_NEW_ID)]:
        candidate = f"QFL{number:02d}"
        if candidate not in used:
            yield candidate


def _nozzle(owned: Owned) -> list[int] | None:
    low, high = owned.nozzle_min, owned.nozzle_max
    if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
        return None
    if not NOZZLE_RANGE[0] <= low <= high <= NOZZLE_RANGE[1]:
        return None
    return [int(low), int(high)]


def plan(data: dict[str, Any], owned: list[Owned]) -> Plan:
    """The printer's list with an entry for each owned filament it lacks.

    `data` is left unchanged. Each addition and each filament that can't be added
    (no type the printer knows, no free id, a name that can't be sent) is listed.
    """
    result = Plan(data=copy.deepcopy(data))
    ids = _free_ids(result.data)
    for item in owned:
        label = f"{item.manufacturer} {item.designation}".strip()
        vendor = printer_vendor(item.manufacturer, result.data)
        if vendor is None:
            continue  # Generic or no brand: the Generic entries already cover it
        kind, name = printer_name(item.designation, item.material)
        catalog = parse_printer_list(result.data) or {}
        if _covered(catalog.get(vendor, []), kind, name):
            continue
        key = f"{vendor} {name}"
        if not (_sendable(vendor) and _sendable(name)) or key in result.data:
            result.skipped.append({"filament": label, "reason": "name can't be used"})
            continue
        template = _template(result.data, vendor, kind)
        if template is None:
            result.skipped.append({"filament": label, "reason": f"printer has no {kind} filament"})
            continue
        new_id = next(ids, None)
        if new_id is None:
            result.skipped.append({"filament": label, "reason": "no free filament id"})
            continue
        entry = copy.deepcopy(template)
        entry.update(type=kind, filament_id=new_id, filament_vendor=vendor)
        nozzle = _nozzle(item)
        if nozzle:
            entry["nozzle_temperature"] = nozzle
        result.data[key] = entry
        result.added.append({"filament": key, "id": new_id, "from": label})
    return result
