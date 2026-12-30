"""FilaMan driver for QIDI Box printers, using only Moonraker's normal API.

Nothing is installed on the printer. The driver reads the Box's slots and the
running job from Moonraker, and charges filament to the spool assigned to the slot
that was feeding it. When a spool is assigned to a slot, it also sets that slot's
colour and filament on the printer, as its touchscreen would.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from app.core.database import async_session_maker
from app.core.event_bus import event_bus
from app.models.printer import PrinterSlot, PrinterSlotAssignment
from app.plugins.base import BaseDriver
from app.services.spool_service import SpoolService
from sqlalchemy import select

from .catalog import Catalog, match, parse_printer_list
from .listcheck import fingerprint, is_stock, probe_slot, refused, sendable
from . import setup as printer_setup
from .locations import DbLocations
from .sync import Owned, plan
from .usage import Report, UsageTracker, length_to_grams, parse_slot

logger = logging.getLogger(__name__)

PRINT_POLL_SECONDS = 2.0
IDLE_POLL_SECONDS = 10.0
# After this long without a reading, filament used since the last one isn't charged,
# as slots may have changed unseen. A single change takes about 18 seconds on a Q2,
# so a shorter gap can't hide one. Measured between requests, so that a printer
# that is only slow to answer still has its filament charged.
GAP_SECONDS = 15.0
# A slot must read empty this long, with no print running, before its spool is
# released. A swapped spool then can't be charged for the old one's filament.
RELEASE_AFTER_SECONDS = 30.0
# You insert filament before selecting it on the printer's screen, so a restored
# spool stays on trial for this long in case the slot's filament then changes.
RESTORE_WATCH_SECONDS = 600.0
# Just after the printer starts, the Box reports default filament for every
# slot, and empty slots as loaded (about 6 seconds on a Q2). Filament details
# are ignored for this long after the printer or Box comes back.
SETTLE_SECONDS = 60.0
SLOTS_PER_BOX = 4
STEPPER_RE = re.compile(r"^box_stepper slot(\d+)$")
# Where a printer with an extended filament list keeps a copy Moonraker can serve
# (the list itself, in QIDI_Client's resources, is outside Moonraker's file roots).
DEFAULT_FILAMENT_LIST = "filament_custom/filament-0.4.json"
# How often the printer's list is checked against your spools, and how long to wait
# for Klipper to come back after it is restarted to load a new list.
SYNC_SECONDS = 600.0
SYNC_RETRY_SECONDS = 60.0
KLIPPER_READY_SECONDS = 90.0
# For about 90 seconds after Klipper starts, the Box reads its slots one by one and
# Klipper runs no commands. A restart asked for then waits its turn while Klipper
# still reports the old start as ready, and a command sent after it is thrown away
# by it. So the driver waits (this long at most) for Klipper to take commands
# before a restart or the setup command, and after a restart takes "ready" only
# once Klipper has been seen going down, or after RESTART_SEEN_POLLS polls.
KLIPPER_QUEUE_SECONDS = 150.0
RESTART_SEEN_POLLS = 8
# The touchscreen app, which reads the list when it starts. Moonraker may restart it
# once it is in moonraker.asvc (see docs/printer-filament-list.md).
TOUCHSCREEN_SERVICE = "qidi-client"
# Next to the list copy: the firmware fingerprint the link was last confirmed on.
STATE_FILE = "filaman-qidi-box.json"
NOT_LINKED = (
    "the printer isn't using the filament list copy (a firmware update may have "
    "replaced the link: turn on 'Set up and repair the printer automatically', or "
    "redo the one-time setup in docs/printer-filament-list.md)"
)
SYNC_ACTION = {
    "action": "sync_filaments_now",
    "label": "Sync filaments now",
    "label_de": "Filamente jetzt abgleichen",
}
SETUP_ACTION = {
    "action": "set_up_printer",
    "label": "Set up printer",
    "label_de": "Drucker einrichten",
}
# After a setup, an automatic one waits this long (the button doesn't).
SETUP_RETRY_SECONDS = 6 * 3600.0
# How long Moonraker may take to come back after a restart.
MOONRAKER_READY_SECONDS = 60.0
REFUSED_REASON = "the printer refused an added filament"
# How long the "Set up printer" button waits before leaving the setup to run on.
BUTTON_WAIT_SECONDS = 8.0
# Resends of the setup command: the first gcode after a Klipper restart can be lost.
SETUP_ATTEMPTS = 3


def _retrieve(task: asyncio.Task) -> None:
    """Mark a button's task's failure as seen: its record already holds it."""
    if not task.cancelled():
        task.exception()


def _error_text(response: Any) -> str:
    """Moonraker's error message from a failed request, or ""."""
    try:
        error = response.json().get("error")
    except Exception:
        return ""
    if isinstance(error, dict):
        return str(error.get("message") or "")
    return str(error or "")


def _slot_name(slot: int) -> str:
    return f"Box {slot // SLOTS_PER_BOX + 1} Slot {'ABCD'[slot % SLOTS_PER_BOX]}"


def _slot_index(slot: int) -> str:
    return f"{slot // SLOTS_PER_BOX}-{slot % SLOTS_PER_BOX}"


def _box_filament(status: dict[str, Any], slot: int) -> dict[str, Any]:
    """Return what the Box says is in a slot. Empty slots keep stale entries here."""
    boxes = (status.get("box_extras") or {}).get("boxes") or []
    number, tray = divmod(slot, SLOTS_PER_BOX)
    if number >= len(boxes):
        return {}
    filaments = boxes[number].get("filament_info") or []
    return filaments[tray] if tray < len(filaments) else {}


def _box_color(filament: dict[str, Any]) -> str:
    colors = filament.get("color_rgb_str")
    if isinstance(colors, list) and colors and isinstance(colors[0], str):
        return colors[0].replace("#", "")[:6]
    return ""


def _box_identity(filament: dict[str, Any]) -> tuple[str, str, str] | None:
    """Return what identifies a slot's filament, or None if the Box doesn't say it all."""
    identity = (
        _box_color(filament).lower(),
        str(filament.get("filament_type") or ""),
        str(filament.get("filament_id") or ""),
    )
    return identity if all(identity) else None


class Driver(BaseDriver):
    driver_key = "qidi_box"

    def __init__(self, printer_id: int, config: dict[str, Any], emitter) -> None:
        super().__init__(printer_id, config, emitter)
        self._url = str(config.get("moonraker_url") or "").strip().rstrip("/")
        self._api_key = str(config.get("api_key") or "").strip()
        self._client: httpx.AsyncClient | None = None
        self._task: asyncio.Task | None = None
        self._tracker = UsageTracker(printer_id)
        # When the last reading given to the tracker was asked for.
        self._read_at: float | None = None
        self._connected = False
        self._last_error: str | None = None
        self._last_success_at: str | None = None
        self._state = ""
        self._filename = ""
        self._active_slot: int | None = None
        self._steppers: list[int] = []
        self._status: dict[str, Any] = {}
        self._slots: dict[int, dict[str, Any]] = {}
        self._assigned: dict[int, int] = {}
        self._assigned_filament: dict[int, dict[str, str]] = {}
        self._empty_since: dict[int, float] = {}
        # What the Box says is in each assigned slot, what to restore if that comes
        # back, and when a slot's spool was last restored.
        self._identity: dict[int, tuple[str, str, str]] = {}
        self._remembered: dict[int, tuple[int, tuple[str, str, str], dict[str, str]]] = {}
        self._restored_at: dict[int, float] = {}
        self._changed_in_job: set[int] = set()
        self._box_up_since: float | None = None
        self._retry: list[Report] = []
        self._emitted: dict[int, dict[str, Any]] | None = None
        self._unassigned_mm = 0.0
        self._update_printer = config.get("update_printer_slots", True) is not False
        # Left out: the default copy. Set but blank: don't read the printer's list.
        filament_list = config.get("printer_filament_list")
        if filament_list is None:
            filament_list = DEFAULT_FILAMENT_LIST
        self._filament_list = str(filament_list).strip().lstrip("/")
        self._filament_list_source = "built-in"
        self._last_printer_update: dict[str, Any] | None = None
        self._sync = config.get("sync_filaments", False) is True
        self._next_sync = 0.0
        self._last_sync: dict[str, Any] | None = None
        # Restarts owed for a written list ("touchscreen", "klipper") that haven't
        # been done yet. Kept on the printer with the setup's put-off restarts
        # (_restarts_due), so a FilaMan restart doesn't lose them.
        self._reload_owed: set[str] = set()
        # The state file's contents as last read or written, and the restarts owed
        # as last saved there; whether they have been read back since the start.
        self._state_doc: dict[str, Any] | None = None
        self._owed_saved: dict[str, Any] | None = None
        self._owed_loaded = False
        # One state-file read or write at a time, so an older copy never lands last.
        self._state_lock = asyncio.Lock()
        self._next_touchscreen_retry = 0.0
        self._next_restart_due = 0.0
        # The timed check and the printer page's button never run at once.
        self._sync_lock = asyncio.Lock()
        # Whether the printer uses the list copy: None until a check could tell.
        self._list_linked: bool | None = None
        self._link: dict[str, Any] | None = None
        self._link_due = True
        self._next_link_check = 0.0
        self._mcus: list[str] = []
        self._firmware: dict[str, Any] | None = None
        self._next_firmware_check = 0.0
        # Slot commands and the link state they show are handled one at a time.
        self._slot_lock = asyncio.Lock()
        # Your standing OK to change the printer's files: link the list, add the
        # touchscreen app to moonraker.asvc (see qidi_box/setup.py).
        self._auto_setup = config.get("auto_setup", False) is True
        self._last_setup: dict[str, Any] | None = None
        self._next_setup = 0.0
        self._klipper_state = ""
        # A setup that failed part-way, and restarts it left for after a print.
        self._setup_incomplete = False
        self._restarts_due: set[str] = set()
        self._setup_task: asyncio.Task | None = None
        # Spools follow their slot into a location of its own, and back out.
        self._track_locations = config.get("track_locations", False) is True
        self._locations = DbLocations(printer_id)
        # The assignments the locations were last brought in line with; None until
        # the first time after the driver starts.
        self._located: dict[int, int] | None = None
        self._location_lock = asyncio.Lock()
        # A pass that didn't finish: run the next one even if nothing changed.
        self._locations_unfinished = False
        self._last_location_error: str | None = None
        self._sync_task: asyncio.Task | None = None

    def validate_config(self) -> None:
        if not self._url.startswith(("http://", "https://")):
            raise ValueError("moonraker_url must start with http:// or https://")

    async def start(self) -> None:
        headers = {"X-Api-Key": self._api_key} if self._api_key else {}
        self._client = httpx.AsyncClient(headers=headers, timeout=10.0)
        self._assigned = await self._load_assignments()
        self._running = True
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._running = False
        for task in (self._setup_task, self._sync_task):
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _run(self) -> None:
        while self._running:
            try:
                await self._poll()
                self._connected = True
                self._last_error = None
                self._last_success_at = datetime.now(UTC).isoformat()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # keep polling through any printer or data fault
                message = str(err) or type(err).__name__
                # Log each new fault once, including one on the very first poll.
                if message != self._last_error:
                    logger.warning("QIDI Box printer %s: %s", self.printer_id, message)
                self._connected = False
                self._last_error = message
                self._steppers = []
                self._box_up_since = None
                self._empty_since.clear()
            if self._connected:
                with contextlib.suppress(Exception):  # reported in _sync_safely
                    await self._sync_safely()
            await self._reconcile_locations()
            printing = self._tracker.in_job
            await asyncio.sleep(PRINT_POLL_SECONDS if printing else IDLE_POLL_SECONDS)

    # ------------------------------------------------------------------ #
    # Reading the printer                                                 #
    # ------------------------------------------------------------------ #

    async def _get(self, path: str) -> dict[str, Any]:
        response = await self._client.get(self._url + path)
        response.raise_for_status()
        result = response.json()["result"]
        self.log_debug("in", path, result)
        return result

    async def _poll(self) -> None:
        if not self._steppers:
            objects = (await self._get("/printer/objects/list")).get("objects", [])
            found = (STEPPER_RE.match(name) for name in objects)
            self._steppers = sorted(int(match[1]) for match in found if match)
            self._mcus = [name for name in objects if name == "mcu" or name.startswith("mcu ")]

        query = [
            "print_stats=state,filename,filament_used,print_duration",
            "box_extras",
            "webhooks=state",
            "multi_color_controller=task",
        ]
        query += [quote(f"box_stepper slot{slot}") for slot in self._steppers]
        asked_at = time.monotonic()
        result = await self._get("/printer/objects/query?" + "&".join(query))
        status = result["status"]
        self._status = status

        job = status["print_stats"]
        self._state = str(job.get("state") or "")
        self._filename = str(job.get("filename") or "")
        box = status.get("box_extras") or {}
        self._active_slot = parse_slot(box.get("loaded_slot"))

        gap = self._read_at is not None and asked_at - self._read_at > GAP_SECONDS
        reports = self._tracker.update(
            state=self._state,
            filename=self._filename,
            filament_used=float(job.get("filament_used") or 0.0),
            print_duration=float(job.get("print_duration") or 0.0),
            loaded_slot=box.get("loaded_slot"),
            job_id=str(int(time.time())),
            gap=gap,
            step=((status.get("multi_color_controller") or {}).get("task") or {}).get("current_step"),
        )
        self._read_at = asked_at
        await self._send_reports(self._retry + reports)

        # Without its Box the printer still holds the last filaments, which must
        # not look like loaded spools or release anything. When the Box loses
        # power, Klipper shuts down and Moonraker keeps serving its last readings.
        klipper_ready = (status.get("webhooks") or {}).get("state", "ready") == "ready"
        if box and klipper_ready:
            await self._update_slots(status)
        else:
            self._box_up_since = None
            self._empty_since.clear()

    async def _update_slots(self, status: dict[str, Any]) -> None:
        now = time.monotonic()
        if self._box_up_since is None:
            self._box_up_since = now
        settled = now - self._box_up_since >= SETTLE_SECONDS
        slots: dict[int, dict[str, Any]] = {}

        for slot in self._steppers:
            stepper = status.get(f"box_stepper slot{slot}") or {}
            present = stepper.get("runout_button") != 1

            if present and settled:
                await self._track_identity(slot, _box_identity(_box_filament(status, slot)), now)

            if present or self._tracker.in_job or slot not in self._assigned:
                self._empty_since.pop(slot, None)
            elif now - self._empty_since.setdefault(slot, now) >= RELEASE_AFTER_SECONDS:
                logger.info("Releasing spool from empty slot %s", _slot_name(slot))
                self._empty_since.pop(slot, None)
                identity = self._identity.get(slot)
                if identity:
                    self._remembered[slot] = (
                        self._assigned[slot],
                        identity,
                        self._assigned_filament.get(slot, {}),
                    )
                self._release(slot)

            assigned = self._assigned_filament.get(slot, {})
            box_filament = _box_filament(status, slot) if present else {}
            slots[slot] = {
                "slot_index": _slot_index(slot),
                "slot_name": _slot_name(slot),
                "slot_kind": "tray",
                "tray_info_idx": "",
                "tray_type": assigned.get("material_type")
                or str(box_filament.get("filament_type") or ""),
                "tray_color": assigned.get("color") or _box_color(box_filament),
                "present": present,
                # FilaMan replaces the stored slot details with each event, and
                # refills them from this spool.
                "spool_id": self._assigned.get(slot),
            }

        self._slots = slots
        # Emit only changes: an event means database writes in FilaMan.
        if slots != self._emitted:
            self._emit_slots(slots)

    async def _track_identity(
        self, slot: int, identity: tuple[str, str, str] | None, now: float
    ) -> None:
        """Follow a loaded slot's filament, restoring or releasing its spool."""
        if identity is None:
            return
        if slot in self._assigned:
            restored_at = self._restored_at.get(slot)
            # A change seen during a print within the watch keeps the watch open,
            # so the spool is still released once the print ends.
            if (
                restored_at is not None
                and now - restored_at >= RESTORE_WATCH_SECONDS
                and slot not in self._changed_in_job
            ):
                del self._restored_at[slot]
                restored_at = None
            if restored_at is not None and identity != self._identity.get(slot):
                if self._tracker.in_job:
                    self._changed_in_job.add(slot)
                else:
                    logger.info("Filament changed in %s, releasing its spool", _slot_name(slot))
                    self._release(slot)
            else:
                self._identity[slot] = identity
                self._changed_in_job.discard(slot)
        elif slot in self._remembered:
            entry = self._remembered[slot]
            spool_id, remembered, filament = entry
            # If the lookup fails, the memory stays for the next poll.
            restore = (
                identity == remembered
                and spool_id not in self._assigned.values()
                and not await self._assigned_elsewhere(spool_id, slot)
            )
            # A spool assigned by hand during the lookup has replaced the memory.
            if self._remembered.get(slot) is not entry:
                return
            del self._remembered[slot]
            if restore and slot not in self._assigned and spool_id not in self._assigned.values():
                logger.info("Same filament back in %s, restoring its spool", _slot_name(slot))
                self._assigned[slot] = spool_id
                self._assigned_filament[slot] = filament
                self._identity[slot] = remembered
                self._restored_at[slot] = now

    def _release(self, slot: int) -> None:
        del self._assigned[slot]
        self._assigned_filament.pop(slot, None)
        self._identity.pop(slot, None)
        self._restored_at.pop(slot, None)
        self._changed_in_job.discard(slot)

    def _emit_slots(self, slots: dict[int, dict[str, Any]]) -> None:
        self._emitted = {slot: dict(data) for slot, data in slots.items()}
        self.emit(
            {
                "event_type": "slots_update",
                "slots": list(slots.values()),
                "ams_info": {"box_count": len(self._steppers) // SLOTS_PER_BOX},
            }
        )

    # ------------------------------------------------------------------ #
    # Spool assignment                                                    #
    # ------------------------------------------------------------------ #

    async def _load_assignments(self) -> dict[int, int]:
        async with async_session_maker() as db:
            rows = await db.execute(
                select(PrinterSlot.slot_no, PrinterSlotAssignment.spool_id)
                .join(PrinterSlotAssignment, PrinterSlotAssignment.slot_id == PrinterSlot.id)
                .where(
                    PrinterSlot.printer_id == self.printer_id,
                    PrinterSlotAssignment.spool_id.is_not(None),
                )
            )
            return dict(rows.all())

    async def _assigned_elsewhere(self, spool_id: int, slot: int) -> bool:
        """Whether FilaMan has the spool in another slot, on any printer."""
        async with async_session_maker() as db:
            rows = await db.execute(
                select(PrinterSlot.printer_id, PrinterSlot.slot_no)
                .join(PrinterSlotAssignment, PrinterSlotAssignment.slot_id == PrinterSlot.id)
                .where(PrinterSlotAssignment.spool_id == spool_id)
            )
            return any(tuple(row) != (self.printer_id, slot) for row in rows.all())

    async def send_filament_to_tray(
        self,
        ams_id: int,
        tray_id: int,
        filament_data: dict,
        spool_id: int | None = None,
    ) -> None:
        """Assign a spool to a slot. Called by FilaMan's spool page."""
        if spool_id is None:
            spool_id = filament_data.get("id")
        if isinstance(spool_id, bool) or not isinstance(spool_id, int):
            raise ValueError("spool_id must be an integer")
        slot = ams_id * SLOTS_PER_BOX + tray_id
        if slot not in self._slots:
            raise ValueError(f"Unknown slot {ams_id}-{tray_id}")

        filament = {
            "material_type": str(filament_data.get("material_type") or ""),
            "color": str(filament_data.get("color") or "").replace("#", "")[:6],
        }
        # A spool can only be in one place, so it leaves any slot it was in before.
        for other in [s for s, spool in self._assigned.items() if spool == spool_id and s != slot]:
            self._release(other)
            if other in self._slots:
                self._slots[other].update(spool_id=None, tray_type="", tray_color="")
        # A deliberate choice replaces anything waiting to be restored.
        self._remembered = {
            s: entry for s, entry in self._remembered.items() if s != slot and entry[0] != spool_id
        }
        self._identity.pop(slot, None)
        self._restored_at.pop(slot, None)
        self._changed_in_job.discard(slot)
        self._assigned[slot] = spool_id
        self._assigned_filament[slot] = filament
        self._empty_since.pop(slot, None)
        # FilaMan's page confirms an assignment by this slot's colour in health().
        self._slots[slot].update(
            spool_id=spool_id,
            tray_type=filament["material_type"],
            tray_color=filament["color"],
        )
        self._emit_slots(self._slots)
        await self._reconcile_locations()
        await self._update_printer_slot(slot, spool_id, filament["color"])

    async def _update_printer_slot(self, slot: int, spool_id: int, color: str) -> None:
        """Set the slot's colour and filament on the printer to match the spool.

        Never fails the assignment: anything that goes wrong is logged and shown in
        the driver's health.
        """
        if not self._update_printer or self._client is None:
            return
        result: dict[str, Any] = {"slot": _slot_index(slot), "spool_id": spool_id}
        self._last_printer_update = result
        if self._tracker.in_job:
            result["skipped"] = "printing"
            return
        if not re.fullmatch(r"[0-9A-Fa-f]{6}", color):
            result["skipped"] = "no colour"
            return
        async with async_session_maker() as db:
            spool = await SpoolService(db).get_spool(spool_id)
        filament = getattr(spool, "filament", None)
        manufacturer = getattr(getattr(filament, "manufacturer", None), "name", "") or ""
        if self._list_linked is False:
            # The printer refuses the copy's filaments: match against its stock list.
            catalog = None
            self._filament_list_source = "built-in"
            result["catalog"] = "built-in (printer isn't using the copy)"
        else:
            catalog = await self._printer_catalog()
            result["catalog"] = self._filament_list_source
        found = match(
            manufacturer,
            str(getattr(filament, "designation", "") or ""),
            str(getattr(filament, "material_type", "") or ""),
            catalog,
        )
        if found is None:
            result["skipped"] = "material not on the printer"
            logger.info("No printer filament for spool %s, %s left as it is", spool_id, _slot_name(slot))
            return
        vendor, name = found
        result.update(vendor=vendor, filament=name, color=color.upper())
        # The lookups above wait on the database and Moonraker: a print may have
        # started, or the slot been given another spool, in the meantime.
        if self._tracker.in_job:
            result["skipped"] = "printing"
            return
        if self._assigned.get(slot) != spool_id:
            result["skipped"] = "slot reassigned"
            return
        if any(c in vendor + name for c in "'\"\r\n"):
            result["skipped"] = "name can't be sent"
            return
        try:
            # One slot command and its link-state update at a time, so results are
            # applied in the order the printer answered them.
            async with self._slot_lock:
                # A setup may have held the lock for minutes: ask again.
                if self._tracker.in_job or not await self._idle_now():
                    result["skipped"] = "printing"
                    return
                if self._assigned.get(slot) != spool_id:
                    result["skipped"] = "slot reassigned"
                    return
                await self._send_assignment(result, slot, color, vendor, name, manufacturer, filament, catalog)
        except Exception as err:  # the assignment itself already succeeded
            result["error"] = str(err) or type(err).__name__
            logger.warning("Couldn't set %s on the printer: %s", _slot_name(slot), result["error"])

    async def _send_assignment(
        self, result: dict[str, Any], slot: int, color: str, vendor: str, name: str,
        manufacturer: str, filament: Any, catalog: Catalog | None,
    ) -> None:
        accepted = await self._set_slot(slot, color, vendor, name)
        if accepted is False:
            # Left as it was by the printer. An added filament refused means the
            # printer isn't reading the copy: fall back to its stock list.
            result["refused"] = f"{vendor} {name}"
            if not is_stock(vendor, name):
                self._link_broken(f"the printer refused {vendor} {name}")
            fallback = match(
                manufacturer,
                str(getattr(filament, "designation", "") or ""),
                str(getattr(filament, "material_type", "") or ""),
            )
            if fallback is None or fallback == (vendor, name):
                result["error"] = "the printer refused the filament"
                logger.warning("The printer refused %s %s for %s", vendor, name, _slot_name(slot))
                return
            vendor, name = fallback
            result.update(vendor=vendor, filament=name, catalog="built-in (printer refused the copy's)")
            accepted = await self._set_slot(slot, color, vendor, name)
            if accepted is False:
                result["error"] = "the printer refused the filament"
                return
        elif accepted and catalog is not None and not is_stock(vendor, name):
            await self._link_confirmed(f"the printer accepted {vendor} {name}")
        result["ok"] = True
        if accepted is None:
            # Sent, but the printer's answer couldn't be read.
            result["unverified"] = True
            logger.info("Sent %s %s #%s for %s; the printer's answer couldn't be read",
                        vendor, name, color.upper(), _slot_name(slot))
            return
        logger.info("Set %s on the printer to %s %s #%s", _slot_name(slot), vendor, name, color.upper())

    async def _set_slot(self, slot: int, color: str, vendor: str, name: str) -> bool | None:
        """Send a slot's filament: True accepted, False refused, None unknown.

        Everything sent is checked here too: only a six-digit hex colour, and a
        vendor and name that can't end the quoted value or the G-code line.
        """
        if not re.fullmatch(r"[0-9A-Fa-f]{6}", color) or not (sendable(vendor) and sendable(name)):
            raise ValueError("filament details can't be sent safely")
        script = (
            f"UPDATE_FILAMENT_INFORMATION SLOT={slot} COLOR='{color.upper()}' "
            f"VENDOR='{vendor}' FILAMENT='{name}'"
        )
        response = await self._client.post(self._url + "/printer/gcode/script", json={"script": script})
        response.raise_for_status()
        try:
            store = (await self._get("/server/gcode_store?count=30")).get("gcode_store") or []
        except Exception:
            return None
        answer = refused(store, script)
        return None if answer is None else not answer

    # ------------------------------------------------------------------ #
    # Is the printer using the list copy?                                 #
    # ------------------------------------------------------------------ #

    def _link_broken(self, detail: str) -> None:
        if self._list_linked is not False:
            logger.warning("QIDI Box printer %s: %s; %s", self.printer_id, detail, NOT_LINKED)
        self._list_linked = False
        self._next_link_check = time.monotonic() + SYNC_SECONDS
        self._link = {"at": datetime.now(UTC).isoformat(), "state": "not linked", "detail": detail}

    async def _link_confirmed(self, detail: str) -> None:
        # On changed firmware, the new baseline is saved first: if that fails, the
        # link stays unconfirmed (and adding filaments paused) and is tested again.
        if self._firmware and self._firmware.get("changed_from") is not None:
            await self._write_state({"firmware": self._firmware["fingerprint"]})
            self._firmware["changed_from"] = None
        self._list_linked = True
        self._link = {"at": datetime.now(UTC).isoformat(), "state": "linked", "detail": detail}

    def _state_path(self) -> tuple[str, str]:
        folder, _, list_name = self._filament_list.rpartition("/")
        # Never the list itself, whatever it is called.
        name = STATE_FILE if list_name != STATE_FILE else "filaman-qidi-box.state.json"
        return folder, name

    async def _read_state(self) -> dict[str, Any] | None:
        async with self._state_lock:
            return await self._read_state_unlocked()

    async def _read_state_unlocked(self) -> dict[str, Any] | None:
        folder, name = self._state_path()
        path = f"{folder}/{name}" if folder else name
        response = await self._client.get(f"{self._url}/server/files/config/{quote(path)}")
        if response.status_code == 404:
            self._state_doc = {}
            return None
        response.raise_for_status()
        data = response.json()
        data = data if isinstance(data, dict) else None
        self._state_doc = dict(data or {})
        return data

    async def _write_state(self, data: dict[str, Any]) -> None:
        """Update keys of the state file, keeping the rest; a None value removes one."""
        async with self._state_lock:
            doc = dict(self._state_doc or {})
            doc.update(data)
            doc = {key: value for key, value in doc.items() if value is not None}
            folder, name = self._state_path()
            await self._upload(folder, name, doc)
            self._state_doc = doc

    @property
    def _reload_pending(self) -> bool:
        """A written list the printer hasn't loaded yet."""
        return bool(self._reload_owed)

    @_reload_pending.setter
    def _reload_pending(self, value: bool) -> None:
        self._reload_owed = {"touchscreen", "klipper"} if value else set()

    def _owed(self) -> dict[str, Any] | None:
        owed = {"reload": sorted(self._reload_owed), "setup": sorted(self._restarts_due)}
        owed = {key: value for key, value in owed.items() if value}
        return owed or None

    async def _load_owed(self) -> None:
        """Take back the restarts owed when FilaMan (or the driver) last stopped."""
        if self._owed_loaded or not self._filament_list:
            return
        stored = (await self._read_state() or {}).get("restarts_owed")
        stored = stored if isinstance(stored, dict) else {}

        def names(key: str, allowed: set[str]) -> set[str]:
            value = stored.get(key)
            return {item for item in value if item in allowed} if isinstance(value, list) else set()

        reload, setup = names("reload", {"touchscreen", "klipper"}), names("setup", {"klipper", "moonraker"})
        if reload or setup:
            logger.info("QIDI Box printer %s: restarts still owed from before: %s",
                        self.printer_id, ", ".join(sorted(reload | setup)))
        # What's on the printer, not merged with what this driver owes meanwhile:
        # anything new is still to be saved.
        on_disk = {"reload": sorted(reload), "setup": sorted(setup)}
        self._owed_saved = {key: value for key, value in on_disk.items() if value} or None
        self._reload_owed |= reload
        self._restarts_due |= setup
        self._owed_loaded = True

    async def _save_owed(self, strict: bool = False) -> None:
        """Keep the restarts owed on the printer, if they changed.

        Strict (before writing what they're owed for) raises a failure; otherwise
        it's logged and tried again with the next change.
        """
        if not self._filament_list:
            return
        try:
            await self._load_owed()
            owed = self._owed()
            if owed == self._owed_saved:
                return
            await self._write_state({"restarts_owed": owed})
            self._owed_saved = owed
        except Exception as err:
            if strict:
                raise
            logger.warning("QIDI Box printer %s: couldn't save the restarts owed: %s",
                           self.printer_id, str(err) or type(err).__name__)

    async def _check_firmware(self) -> None:
        """Compare the firmware with the one the link was last confirmed on.

        Runs when the driver starts and every SYNC_SECONDS; only a check that gets
        through schedules the next. A change makes the link unconfirmed until it is
        tested on the new firmware.
        """
        query = "&".join(quote(name) for name in self._mcus)
        status = (await self._get(f"/printer/objects/query?{query}"))["status"] if query else {}
        mcus = {name: status.get(name) for name in self._mcus}
        files = (await self._get("/server/files/directory?path=config")).get("files") or []
        current = fingerprint(mcus, files)
        stored = await self._read_state()
        previous = (self._firmware or {}).get("changed_from")
        if not stored or "firmware" not in stored:
            await self._write_state({"firmware": current})
        elif stored["firmware"] != current:
            previous = stored["firmware"]
            if not self._firmware or self._firmware.get("fingerprint") != current:
                logger.warning(
                    "QIDI Box printer %s: the printer's firmware changed; checking the filament list link",
                    self.printer_id,
                )
                # Whatever was known about the link was on the old firmware.
                self._list_linked = None
                self._link_due = True
        else:
            previous = None
        self._firmware = {"fingerprint": current, "changed_from": previous}
        self._next_firmware_check = time.monotonic() + SYNC_SECONDS

    def _box_settled(self) -> bool:
        return self._box_up_since is not None and time.monotonic() - self._box_up_since >= SETTLE_SECONDS

    def _present_slots(self, status: dict[str, Any]) -> list[int]:
        return [
            slot for slot in self._steppers
            if (status.get(f"box_stepper slot{slot}") or {}).get("runout_button") != 1
        ]

    def _unverified(self, detail: str) -> None:
        if self._list_linked is not True:
            self._link = {"at": datetime.now(UTC).isoformat(), "state": "unverified", "detail": detail}

    async def _maybe_check_link(self, force: bool = False) -> None:
        """Test the link by sending a slot the added filament it already has.

        Due when the driver starts, after the driver reloads the printer's list, after
        a firmware change, and every SYNC_SECONDS until the link is confirmed (so a
        broken one is noticed once the setup is redone). Accepted or refused, the slot
        is unchanged.
        """
        if not self._filament_list or not self._box_settled() or not self._idle():
            return
        now = time.monotonic()
        if now >= self._next_firmware_check:
            if not (self._sync or self._auto_setup) and await self._read_list() is None:
                # No list copy, and not asked to make one: there is no link to check,
                # and nothing to write on the printer.
                self._next_firmware_check = self._next_link_check = now + SYNC_SECONDS
                self._link_due = False
                return
            await self._check_firmware()
        retry = self._list_linked is not True and now >= self._next_link_check
        if not (force or self._link_due or retry):
            return
        self._next_link_check = now + SYNC_SECONDS
        if not await self._idle_now():
            return
        # Assignments use the same lock, and the slot is read fresh under it: the
        # probe resends exactly what the slot holds now.
        async with self._slot_lock:
            fresh = (await self._get(
                "/printer/objects/query?box_extras&"
                + "&".join(quote(f"box_stepper slot{slot}") for slot in self._steppers)
            ))["status"]
            probe = probe_slot(fresh.get("box_extras") or {}, self._present_slots(fresh))
            if probe is None:
                self._link_due = False
                self._unverified("no loaded slot has an added filament to test with")
                return
            accepted = await self._set_slot(probe["slot"], probe["color"], probe["vendor"], probe["name"])
            self._link_due = False
            label = f"{probe['vendor']} {probe['name']} in {_slot_name(probe['slot'])}"
            if accepted is True:
                await self._link_confirmed(f"the printer accepted {label}")
            elif accepted is False:
                self._link_broken(f"the printer refused {label}")
            else:
                self._unverified("couldn't read the printer's answer")

    # ------------------------------------------------------------------ #
    # Adding your filaments to the printer's list (cont.)                 #
    # ------------------------------------------------------------------ #

    async def _printer_catalog(self) -> Catalog | None:
        """The printer's own filament list, if it keeps a copy in its config folder.

        Read on each assignment, so filaments added on the printer are used without
        a driver update. None (use the built-in copy) when there is no copy or it
        can't be read.
        """
        if not self._filament_list:
            self._filament_list_source = "built-in"
            return None
        try:
            response = await self._client.get(
                f"{self._url}/server/files/config/{quote(self._filament_list)}"
            )
            if response.status_code == 404:
                self._filament_list_source = "built-in"
                return None
            response.raise_for_status()
            catalog = parse_printer_list(response.json())
        except Exception as err:
            self._filament_list_source = "built-in"
            logger.warning("Couldn't read the printer's filament list: %s", str(err) or type(err).__name__)
            return None
        self._filament_list_source = "printer" if catalog else "built-in"
        return catalog

    # ------------------------------------------------------------------ #
    # Adding your filaments to the printer's list                         #
    # ------------------------------------------------------------------ #

    def _idle(self) -> bool:
        """No print running and Klipper ready, by the last poll."""
        klipper = (self._status.get("webhooks") or {}).get("state", "ready")
        return (
            not self._tracker.in_job
            and self._state not in ("printing", "paused")
            and klipper == "ready"
        )

    async def _idle_now(self) -> bool:
        """No print running and Klipper ready, asked of the printer now.

        Checked just before anything is written or restarted: the last poll may be
        seconds old, and the database lookup takes a moment too. Only a job being
        charged counts from what the driver remembers; the rest is the printer's
        answer now (a poll taken while Klipper restarted must not count).
        """
        if self._tracker.in_job:
            return False
        status = (await self._get("/printer/objects/query?print_stats=state&webhooks=state"))["status"]
        state = str((status.get("print_stats") or {}).get("state") or "")
        klipper = (status.get("webhooks") or {}).get("state", "ready")
        return state not in ("printing", "paused") and klipper == "ready" and not self._tracker.in_job

    async def _idle_or_busy(self) -> bool:
        """_idle_now, with a printer that doesn't answer taken as busy.

        For restarts that can wait: one put off is kept and tried again, while a
        failed check would otherwise lose it.
        """
        try:
            return await self._idle_now()
        except Exception:
            return False

    async def _owned_filaments(self) -> list[Owned]:
        """The filaments you have a spool of that isn't archived."""
        from app.models.filament import Filament
        from app.models.spool import Spool
        from sqlalchemy.orm import selectinload

        owned_ids = select(Spool.filament_id).where(Spool.archived_at.is_(None))
        query = (
            select(Filament)
            .options(selectinload(Filament.manufacturer))
            .where(Filament.id.in_(owned_ids))
        )
        async with async_session_maker() as db:
            filaments = (await db.execute(query)).scalars().all()
        owned = []
        for filament in filaments:
            temps = filament.extruder_temp_range_c or {}
            owned.append(
                Owned(
                    manufacturer=filament.manufacturer.name if filament.manufacturer else "",
                    designation=filament.designation or "",
                    material=filament.material_type or "",
                    nozzle_min=temps.get("min"),
                    nozzle_max=temps.get("max"),
                )
            )
        return owned

    async def _read_list(self) -> dict[str, Any] | None:
        response = await self._client.get(f"{self._url}/server/files/config/{quote(self._filament_list)}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) and data else {}

    async def _sync_safely(self, force: bool = False) -> dict[str, Any] | None:
        """Run a due (or forced) sync, one at a time; a failure is recorded, retried soon, raised.

        Returns this check's record, or None if it didn't run (not due, or not idle).
        """
        async with self._sync_lock:
            try:
                await self._load_owed()
            except Exception as err:  # tried again at the next check
                logger.warning("QIDI Box printer %s: couldn't read the restarts owed: %s",
                               self.printer_id, str(err) or type(err).__name__)
            else:
                # A save that failed earlier is tried again (only if it differs).
                await self._save_owed()
            try:
                await self._retry_touchscreen()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning("QIDI Box printer %s: touchscreen restart: %s",
                               self.printer_id, str(err) or type(err).__name__)
            try:
                await self._maybe_check_link(force=force and self._list_linked is False)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # reported; the sync below decides for itself
                message = str(err) or type(err).__name__
                logger.warning("QIDI Box printer %s: filament list check: %s", self.printer_id, message)
                state = "linked" if self._list_linked else "not linked" if self._list_linked is False else "unverified"
                self._link = {**(self._link or {"state": state}), "error": message,
                              "error_at": datetime.now(UTC).isoformat()}
            try:
                await self._maybe_set_up()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # recorded in _set_up; anything else is logged here
                logger.warning("QIDI Box printer %s: printer setup: %s",
                               self.printer_id, str(err) or type(err).__name__)
            try:
                return await self._maybe_sync(force)
            except asyncio.CancelledError:
                if self._last_sync and self._last_sync.get("running"):
                    self._last_sync["result"] = "stopped before it finished"
                raise
            except Exception as err:
                message = str(err) or type(err).__name__
                logger.warning("QIDI Box printer %s: filament sync: %s", self.printer_id, message)
                self._last_sync = {"at": datetime.now(UTC).isoformat(), "result": "failed", "error": message}
                if force:
                    self._last_sync["asked_for"] = True
                self._next_sync = time.monotonic() + SYNC_RETRY_SECONDS
                raise
            finally:
                # Only a finished check's record lacks "running".
                if self._last_sync:
                    self._last_sync.pop("running", None)

    async def _button_sync(self) -> dict[str, Any] | None:
        """The button's check, recorded even if it found the printer busy."""
        record = await self._sync_safely(force=True)
        if record is None:
            self._last_sync = {"at": datetime.now(UTC).isoformat(),
                               "result": "printer busy, will retry", "asked_for": True}
        return record

    async def sync_filaments_now(self) -> dict[str, Any]:
        """The printer page's "Sync filaments now" button: check straight away.

        FilaMan shows nothing on success. Anything that stops the check (sync off,
        printer offline or busy, a failed request or restart) is raised, and FilaMan
        shows the message. A check that adds filaments restarts Klipper, which takes
        longer than FilaMan waits for a button when another of its workers took the
        click: so it runs as a task of its own, and if it isn't done within
        BUTTON_WAIT_SECONDS it carries on and its result is in last_filament_sync.
        """
        if not self._sync or not self._filament_list:
            raise RuntimeError("Turn on 'Add my filaments to the printer' in the printer's settings first")
        if not self._connected:
            raise RuntimeError("The printer isn't connected")
        if not self._idle():
            raise RuntimeError("The printer is busy; try again when it's idle")
        if self._sync_task and not self._sync_task.done():
            raise RuntimeError("A filament sync is already running")
        task = self._sync_task = asyncio.create_task(self._button_sync())
        # A failure after the button has returned is in last_filament_sync; this
        # only keeps asyncio from reporting it as never retrieved.
        task.add_done_callback(_retrieve)
        done, _ = await asyncio.wait({task}, timeout=BUTTON_WAIT_SECONDS)
        if not done:
            return {"result": "running", "detail": "see last_filament_sync"}
        record = task.result()
        if record is None:
            raise RuntimeError("The printer is busy; try again when it's idle")
        result = str(record.get("result") or "")
        if result not in ("added", "up to date", "reloading"):
            raise RuntimeError(f"Filament sync: {result}")
        if record.get("touchscreen_restarted") is False:
            raise RuntimeError(
                "The printer has the new filaments, but the touchscreen couldn't be restarted: "
                "it shows them after the printer is next switched on"
            )
        return record

    def _sync_paused(self, record: dict[str, Any]) -> bool:
        """Whether adding filaments must wait: the printer isn't reading the copy, or
        new firmware hasn't been shown to keep the link yet."""
        if self._list_linked is False:
            reason = NOT_LINKED
        elif self._firmware and self._firmware.get("changed_from") is not None:
            reason = "the printer's firmware changed and the filament list link isn't confirmed yet"
        else:
            return False
        record["result"] = f"paused: {reason}"
        self._next_sync = time.monotonic() + SYNC_SECONDS
        return True

    async def _maybe_sync(self, force: bool = False) -> dict[str, Any] | None:
        """Add your filaments the printer's list lacks, then have the printer load it.

        Runs when the driver starts and every SYNC_SECONDS after, only with no print
        running, and sooner after a failure. The list is written through Moonraker,
        so the printer's own list must be a link to the copy (see
        docs/printer-filament-list.md). The touchscreen app and then Klipper are restarted to load it. A reload that
        couldn't be done is retried at the next check, even with nothing new to add.
        """
        if not self._sync or not self._filament_list:
            return None
        if not force and time.monotonic() < self._next_sync:
            return None
        # Retry soon unless the check gets through.
        self._next_sync = time.monotonic() + SYNC_RETRY_SECONDS
        if not self._idle():
            return None
        record: dict[str, Any] = {"at": datetime.now(UTC).isoformat(), "running": True}
        if force:
            record["asked_for"] = True
        self._last_sync = record
        if self._sync_paused(record):
            return record
        current = await self._read_list()
        if current is None:
            record["result"] = "no filament list copy on the printer"
            self._next_sync = time.monotonic() + SYNC_SECONDS
            return record
        if not current:
            record["result"] = "filament list copy is not a filament list"
            self._next_sync = time.monotonic() + SYNC_SECONDS
            return record
        owned = await self._owned_filaments()
        result = plan(current, owned)
        # Asked of the printer now, before writing or restarting anything, and before
        # a check (or the button) reports the list as up to date.
        if not await self._idle_now():
            record["result"] = "printer busy, will retry"
            return record
        if result.added:
            # Plan again on the list as it is now, so an edit made meanwhile is kept.
            latest = await self._read_list()
            if latest and latest != current:
                current, result = latest, plan(latest, owned)
        record.update(
            checked=len(owned), added=result.added, present=result.present, skipped=result.skipped
        )
        # An assignment may have found the link broken while this check ran.
        if self._sync_paused(record):
            return record
        if result.added:
            folder, _, name = self._filament_list.rpartition("/")
            stem = name.rsplit(".", 1)[0]
            # Owed before the list is written, so a FilaMan restart in between
            # still reloads it.
            self._reload_owed |= {"touchscreen", "klipper"}
            await self._save_owed(strict=True)
            await self._upload(folder, f"{stem}.previous.json", current)
            await self._upload(folder, name, result.data)
            logger.info(
                "QIDI Box printer %s: added %s to the printer's filament list",
                self.printer_id,
                ", ".join(item["filament"] for item in result.added),
            )
        if not self._reload_pending:
            record["result"] = "up to date"
            self._next_sync = time.monotonic() + SYNC_SECONDS
            return record
        record["result"] = "added" if result.added else "reloading"
        if not await self._idle_now():
            record["result"] = "written, restarts wait for the print"
            record["touchscreen_restarted"] = False
            record["klipper_restarted"] = False
            return record
        # The touchscreen first: if FilaMan stops while Klipper restarts, the
        # touchscreen has still loaded the new list. It copes with Klipper restarting.
        if "touchscreen" in self._reload_owed:
            record["touchscreen_restarted"] = await self._restart_touchscreen()
            if record["touchscreen_restarted"]:
                self._reload_owed.discard("touchscreen")
                await self._save_owed()
        if "klipper" in self._reload_owed:
            if not await self._idle_now():
                record["result"] = "written, Klipper restart waits for the print"
                record["klipper_restarted"] = False
                return record
            if self._sync_paused(record):
                return record
            # A cut-off setup's command would be loaded again by the restart.
            if not await self._remove_setup_leftovers():
                record["result"] = "written, Klipper restart failed, will retry"
                record["klipper_restarted"] = False
                return record
            record["klipper_restarted"] = await self._restart_klipper()
            if not record["klipper_restarted"]:
                record["result"] = (
                    "written, Klipper restart waits for the print" if self._klipper_state == "busy"
                    else "written, Klipper restart failed, will retry"
                )
                return record
            self._reload_owed.discard("klipper")
            await self._save_owed()
            # Check the printer loaded it, once the Box has settled after the restart.
            self._link_due = True
        # A touchscreen restart that failed stays owed: tried again at the next check.
        record["touchscreen_restart_owed"] = "touchscreen" in self._reload_owed
        self._next_sync = time.monotonic() + SYNC_SECONDS
        return record

    async def _upload(self, folder: str, name: str, data: dict[str, Any] | str) -> None:
        if isinstance(data, str):
            body, kind = data.encode(), "text/plain"
        else:
            body, kind = json.dumps(data, indent=4, ensure_ascii=False).encode(), "application/json"
        response = await self._client.post(
            f"{self._url}/server/files/upload",
            files={"file": (name, body, kind)},
            data={"root": "config", "path": folder},
        )
        response.raise_for_status()

    async def _restart_klipper(self, stop_on_error: bool = False) -> bool:
        """Restart Klipper and wait for it to be ready; False if it isn't in time.

        With stop_on_error, a Klipper that comes back in its error state (a config
        it can't load) is given up on at once; _klipper_state says which it was.
        """
        self._klipper_state = ""
        await self._klipper_takes_commands()
        # The wait above can be minutes long: a print may have started meanwhile,
        # and a restart would end it.
        try:
            idle = await self._idle_now()
        except Exception:
            idle = False
        if not idle:
            self._klipper_state = "busy"
            logger.info("QIDI Box printer %s: Klipper restart put off, the printer is busy", self.printer_id)
            return False
        try:
            response = await self._client.post(f"{self._url}/printer/restart")
            response.raise_for_status()
        except Exception as err:
            logger.warning("QIDI Box printer %s: Klipper restart failed: %s",
                           self.printer_id, str(err) or type(err).__name__)
            return False
        # Klipper's restart makes the Box report defaults for a moment.
        self._steppers = []
        self._box_up_since = None
        self._empty_since.clear()
        went_down = False
        polls = 0
        deadline = time.monotonic() + KLIPPER_READY_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(2.0)
            polls += 1
            try:
                self._klipper_state = str((await self._get("/printer/info")).get("state") or "")
            except Exception:
                self._klipper_state = ""  # Moonraker can't reach Klipper: it is restarting
            if self._klipper_state != "ready":
                went_down = True
            if self._klipper_state == "ready" and (went_down or polls >= RESTART_SEEN_POLLS):
                return True
            if stop_on_error and self._klipper_state == "error":
                return False
        return False

    async def _klipper_takes_commands(self) -> None:
        """Wait, up to KLIPPER_QUEUE_SECONDS, until Klipper runs commands again.

        M400 (wait for moves to finish) does nothing on an idle printer; its answer
        comes once the commands queued before it have run.
        """
        with contextlib.suppress(Exception):
            await self._client.post(
                self._url + "/printer/gcode/script",
                json={"script": "M400"},
                timeout=KLIPPER_QUEUE_SECONDS,
            )

    async def _restart_touchscreen(self) -> bool:
        try:
            response = await self._client.post(
                f"{self._url}/machine/services/restart?service={TOUCHSCREEN_SERVICE}"
            )
            response.raise_for_status()
        except Exception as err:
            logger.warning(
                "QIDI Box printer %s: couldn't restart the touchscreen (%s); it shows "
                "new filaments after the printer is next switched on",
                self.printer_id,
                str(err) or type(err).__name__,
            )
            return False
        return True

    # ------------------------------------------------------------------ #
    # Setting up and repairing the printer (only if you turned it on)     #
    # ------------------------------------------------------------------ #

    async def _maybe_set_up(self) -> None:
        """Set the printer up, or repair it, when it needs it.

        Needed when the list copy is missing, when the printer refused an added
        filament, when new firmware hasn't been shown to keep the link, and when the
        last setup didn't finish. Only with "Set up and repair the printer
        automatically" on, with the Box settled and no print running, after the link
        check has had its say. Looked at every SYNC_SECONDS, and run at most every
        SETUP_RETRY_SECONDS: a printer that refuses filaments for another reason
        isn't restarted over and over. Restarts a setup put off for a print come first.
        """
        if not self._auto_setup or not self._filament_list:
            return
        if self._link_due or not self._box_settled() or not self._idle():
            return
        if self._restarts_due:
            # A restart that keeps failing is tried every SYNC_SECONDS, not every poll.
            if time.monotonic() >= self._next_restart_due and await self._idle_now():
                await self._restart_due()
                if self._restarts_due:
                    self._next_restart_due = time.monotonic() + SYNC_SECONDS
            return
        if time.monotonic() < self._next_setup:
            return
        self._next_setup = time.monotonic() + SYNC_SECONDS
        if self._list_linked is False:
            reason = REFUSED_REASON
        elif self._setup_incomplete:
            reason = "the last setup didn't finish"
        elif self._list_linked is not True and self._firmware and self._firmware.get("changed_from") is not None:
            reason = "the printer's firmware changed"
        elif await self._read_list() is None:
            reason = "no filament list copy on the printer"
        else:
            return
        await self._set_up(reason)

    async def _retry_touchscreen(self) -> None:
        """Restart the touchscreen app if that's all that's owed (sync on or off).

        A reload that still owes Klipper is the sync's; while Moonraker's restart is
        owed, Moonraker would refuse. Tried every SYNC_SECONDS, while idle.
        """
        if "touchscreen" not in self._reload_owed or "klipper" in self._reload_owed:
            return
        if not (self._sync or self._auto_setup):
            return  # both turned off: the driver leaves the printer's services alone
        if "moonraker" in self._restarts_due or time.monotonic() < self._next_touchscreen_retry:
            return
        self._next_touchscreen_retry = time.monotonic() + SYNC_SECONDS
        if await self._idle_or_busy() and await self._restart_touchscreen():
            self._reload_owed.discard("touchscreen")
            await self._save_owed()

    async def _remove_setup_leftovers(self) -> bool:
        """Delete a cut-off setup's command and script before an owed Klipper restart.

        Only the setup's own files, so the restart unloads the shell command rather
        than reloading it. False if one couldn't be checked or deleted.
        """
        folder = self._filament_list.rpartition("/")[0]
        script = f"{folder}/{printer_setup.SCRIPT_FILE}" if folder else printer_setup.SCRIPT_FILE
        for path in (f"{printer_setup.MACRO_FOLDER}/{printer_setup.MACRO_FILE}", script):
            try:
                text = await self._read_text(path, strict=True)
                if text is not None and printer_setup.written_by_setup(text):
                    await self._delete(path)
            except Exception as err:
                logger.warning("QIDI Box printer %s: couldn't remove %s: %s",
                               self.printer_id, path, str(err) or type(err).__name__)
                return False
        return True

    async def _restart_due(self) -> None:
        """Restart what a setup had to leave running because a print had started."""
        for service in ("klipper", "moonraker"):
            if service in self._restarts_due:
                # Asked each time: a print may have started during the one before.
                if service == "moonraker" and not await self._idle_or_busy():
                    return
                if service == "klipper" and not await self._remove_setup_leftovers():
                    return
                restarted = await (self._restart_klipper() if service == "klipper" else self._restart_moonraker())
                if restarted:
                    self._restarts_due.discard(service)
                    # The setup's restarts are done: check the link it made.
                    self._link_due = True
                    if service == "moonraker":
                        # Moonraker now lets the touchscreen app be restarted, in
                        # case a restart of it was refused meanwhile: owed until done.
                        if await self._idle_or_busy() and await self._restart_touchscreen():
                            self._reload_owed.discard("touchscreen")
                        else:
                            self._reload_owed.add("touchscreen")
                    await self._save_owed()

    async def set_up_printer(self) -> dict[str, Any]:
        """The printer page's "Set up printer" button: set up or repair it now.

        FilaMan shows nothing on success, and the message of anything raised. A
        setup takes a couple of minutes, but FilaMan gives up on a button after 10
        seconds when another of its workers took the click. So the setup runs as a
        task of its own: what stops it within BUTTON_WAIT_SECONDS (setting off,
        printer busy or unsupported) is raised as before; a longer one carries on,
        and its result is in last_printer_setup.
        """
        if not self._auto_setup or not self._filament_list:
            raise RuntimeError("Turn on 'Set up and repair the printer automatically' in the printer's settings first")
        if not self._connected:
            raise RuntimeError("The printer isn't connected")
        if not self._idle():
            raise RuntimeError("The printer is busy; try again when it's idle")
        if self._setup_task and not self._setup_task.done():
            raise RuntimeError("The printer is already being set up")
        task = self._setup_task = asyncio.create_task(self._button_setup())
        task.add_done_callback(_retrieve)
        done, _ = await asyncio.wait({task}, timeout=BUTTON_WAIT_SECONDS)
        if not done:
            return {"result": "running", "detail": "see last_printer_setup"}
        record = task.result()
        if record.get("result") != "done":
            raise RuntimeError(f"Printer setup: {record.get('error') or record.get('result')}")
        return record

    async def _button_setup(self) -> dict[str, Any]:
        async with self._sync_lock:
            return await self._set_up("asked for")

    async def _set_up(self, reason: str) -> dict[str, Any]:
        """Run the setup once; the record says how it went, and is kept for health.

        Slot commands wait meanwhile: Klipper restarts during the setup.
        """
        record: dict[str, Any] = {"at": datetime.now(UTC).isoformat(), "reason": reason}
        self._last_setup = record
        logger.info("QIDI Box printer %s: setting up the printer (%s)", self.printer_id, reason)
        try:
            async with self._slot_lock:
                await self._run_setup(record, reason)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            record.update(result="failed", error=str(err) or type(err).__name__)
        result = record.get("result")
        if result in ("failed", "unsupported"):
            logger.warning("QIDI Box printer %s: printer setup %s: %s",
                           self.printer_id, result, record.get("error"))
        if result == "failed":
            self._setup_incomplete = True
        elif result == "done":
            self._setup_incomplete = False
        if result != "printer busy":
            self._next_setup = time.monotonic() + SETUP_RETRY_SECONDS
        return record

    async def _config_root(self) -> str:
        roots = await self._get("/server/files/roots")
        if isinstance(roots, dict):  # some Moonraker versions wrap the list
            roots = roots.get("roots") or []
        return next(
            (str(root.get("path") or "") for root in roots
             if isinstance(root, dict) and root.get("name") == "config"),
            "",
        ).rstrip("/")

    async def _in_the_way(self, files: dict[str, Any]) -> str | None:
        """The first of the setup's paths that holds a file the setup didn't write."""
        for path, ours in files.items():
            text = await self._read_text(path, strict=True)
            if text is not None and not ours(text):
                return path
        return None

    async def _run_setup(self, record: dict[str, Any], reason: str) -> None:
        if not await self._idle_now():
            record["result"] = "printer busy"
            return
        config_root = await self._config_root()
        if not config_root.startswith("/"):
            record.update(result="unsupported", error="Moonraker doesn't say where the config folder is")
            return
        response = await self._client.get(
            f"{self._url}/server/files/directory?path=config/{printer_setup.MACRO_FOLDER}"
        )
        if response.status_code == 404:
            record.update(result="unsupported", error=(
                f"the printer's config has no {printer_setup.MACRO_FOLDER} folder "
                "(is it a QIDI Q2 on stock firmware?)"
            ))
            return
        response.raise_for_status()
        folder = self._filament_list.rpartition("/")[0]
        script = f"{folder}/{printer_setup.SCRIPT_FILE}" if folder else printer_setup.SCRIPT_FILE
        result_file = f"{folder}/{printer_setup.RESULT_FILE}" if folder else printer_setup.RESULT_FILE
        macro_file = f"{printer_setup.MACRO_FOLDER}/{printer_setup.MACRO_FILE}"
        try:
            macro = printer_setup.macro(
                script=f"{config_root}/{script}",
                copy=f"{config_root}/{self._filament_list}",
                result=f"{config_root}/{result_file}",
                asvc=f"{config_root.rpartition('/')[0]}/moonraker.asvc",
            )
        except ValueError as err:
            record.update(result="unsupported", error=str(err))
            return
        # Files of yours at these paths are never written over or deleted; the
        # setup's own, left by one that was cut off, are.
        files = {
            macro_file: printer_setup.written_by_setup,
            script: printer_setup.written_by_setup,
            result_file: lambda text: printer_setup.parse_result(text) is not None,
            f"{result_file}.asvc": lambda text: not text.strip(),
            f"{result_file}.linked": lambda text: text.strip() in ("", "added", "restored"),
        }
        blocking = await self._in_the_way(files)
        if blocking:
            record.update(result="unsupported", error=f"a file the setup needs to use is in the way: {blocking}")
            return
        outcome = None
        loaded = False
        try:
            await self._delete(result_file)
            await self._upload(folder, printer_setup.SCRIPT_FILE, printer_setup.SCRIPT)
            await self._upload(printer_setup.MACRO_FOLDER, printer_setup.MACRO_FILE, macro)
            # Asked again just before restarting Klipper.
            if not await self._idle_now():
                record["result"] = "printer busy"
                return
            loaded = True
            if not await self._restart_klipper(stop_on_error=True):
                if self._klipper_state == "busy":
                    loaded = False  # nothing was loaded: nothing to unload
                    record["result"] = "printer busy"
                    return
                if self._klipper_state == "error":
                    record.update(result="unsupported", error=(
                        "Klipper couldn't load the setup command (no gcode_shell_command on this printer?)"
                    ))
                else:
                    record.update(result="failed", error="Klipper didn't come back after loading the setup command")
                return
            outcome = await self._run_setup_command(result_file)
        finally:
            if outcome is not None and outcome.ok and outcome.touchscreen == "failed":
                # Saved with the cleanup's other restarts, before the results go.
                self._reload_owed.add("touchscreen")
            problems = await self._clean_up_setup(
                list(files),
                restart_klipper=loaded,
                restart_moonraker=outcome is not None and outcome.ok and outcome.asvc == "added",
            )
            record["cleaned_up"] = not problems
            if self._restarts_due:
                record["restarts_waiting_for_print"] = sorted(self._restarts_due)
        if outcome is None:
            if "result" not in record:
                record.update(result="failed", error="the printer didn't run the setup command")
            return
        if not outcome.ok:
            record.update(result="failed", error=outcome.error)
            return
        record.update(linked=outcome.linked, moonraker_asvc=outcome.asvc,
                      touchscreen=outcome.touchscreen, kept=outcome.kept)
        if outcome.touchscreen == "failed":
            # Owed whatever happens next; crossed off below if it gets through.
            self._reload_owed.add("touchscreen")
            await self._save_owed()
        if problems:
            record.update(result="failed", error="couldn't clean up after the setup: " + "; ".join(problems))
            return
        if outcome.touchscreen == "failed":
            # Moonraker may restart it now, if it has been restarted itself.
            if (
                "moonraker" in self._restarts_due
                or not await self._idle_now()
                or not await self._restart_touchscreen()
            ):
                record.update(result="failed", error=(
                    "the touchscreen couldn't be restarted; it's tried again at the next checks"
                ))
                return
            self._reload_owed.discard("touchscreen")
            await self._save_owed()
            record["touchscreen"] = "restarted"
        record["result"] = "done"
        if outcome.linked == "present" and reason == REFUSED_REASON:
            # The link was in place, yet the printer refused: ask the printer again
            # (Klipper has just reloaded the list) rather than take the link as working.
            self._list_linked = None
            self._link_due = True
            self._link = {"at": datetime.now(UTC).isoformat(), "state": "unverified",
                          "detail": "the setup found the printer's list linked; checking it again"}
        elif not self._restarts_due:
            # The link is in place, and Klipper has loaded the list since the cleanup.
            await self._link_confirmed(
                "the setup found the printer's list linked" if outcome.linked == "present"
                else "the setup linked the printer's list"
            )
        # Add your filaments the (maybe new) list lacks at the next check.
        self._next_sync = 0.0

    async def _run_setup_command(self, result_file: str) -> printer_setup.Outcome | None:
        """Run the setup command, resending it if Klipper dropped it; None if it never ran."""
        for _attempt in range(SETUP_ATTEMPTS):
            # Not sent while the Box reads its slots after the restart: it would
            # only wait, and a request that times out says nothing.
            await self._klipper_takes_commands()
            try:
                response = await self._client.post(
                    self._url + "/printer/gcode/script",
                    json={"script": f"RUN_SHELL_COMMAND CMD={printer_setup.MACRO_NAME}"},
                    timeout=printer_setup.COMMAND_SECONDS + 30.0,
                )
                if response.status_code >= 400 and "unknown command" in _error_text(response).lower():
                    return printer_setup.Outcome(ok=False, error="Klipper doesn't know RUN_SHELL_COMMAND")
            except httpx.HTTPError:
                pass  # e.g. timed out waiting: the result file says whether it ran
            # The command may still be queued behind Klipper's start-up work, or
            # running: wait for its answer before sending it again.
            for _check in range(int(printer_setup.RESULT_WAIT_SECONDS // 2)):
                text = await self._read_text(result_file)
                if text is not None:
                    return printer_setup.parse_result(text) or printer_setup.Outcome(
                        ok=False, error="the setup command's answer couldn't be read"
                    )
                await asyncio.sleep(2.0)
        return None

    async def _clean_up_setup(self, files: list[str], restart_klipper: bool, restart_moonraker: bool) -> list[str]:
        """Delete the setup's files and have Klipper (and Moonraker) load the result.

        Always runs, even after a failure. A restart a print has started meanwhile
        is put off until the printer is idle again. Returns what didn't get through.
        """
        problems = []
        # Owed before the setup's result files (which say what it changed) go, so a
        # FilaMan restart before they're done doesn't lose them.
        wanted = [name for name, due in (("klipper", restart_klipper), ("moonraker", restart_moonraker)) if due]
        self._restarts_due.update(wanted)
        try:
            await self._save_owed(strict=True)
        except Exception as err:
            # The result files say what the setup changed: kept, so the next setup
            # reports it again. The command and script still go.
            problems.append("couldn't save the restarts owed")
            logger.warning("QIDI Box printer %s: couldn't save the restarts owed: %s",
                           self.printer_id, str(err) or type(err).__name__)
            files = [path for path in files if printer_setup.RESULT_FILE not in path]
        for path in files:
            try:
                await self._delete(path)
            except Exception as err:
                problems.append(f"couldn't delete {path}")
                logger.warning("QIDI Box printer %s: couldn't delete %s: %s",
                               self.printer_id, path, str(err) or type(err).__name__)
        # Klipper unloads the setup command and loads the list the setup may have
        # changed; Moonraker reads moonraker.asvc only when it starts.
        if wanted and not await self._idle_or_busy():
            return problems
        for service in wanted:
            if service == "moonraker" and not await self._idle_or_busy():
                # A print started during Klipper's restart (or its wait): stays owed.
                continue
            restarted = await (self._restart_klipper() if service == "klipper" else self._restart_moonraker())
            if restarted:
                self._restarts_due.discard(service)
                await self._save_owed()  # before the next restart's wait
            elif not (service == "klipper" and self._klipper_state == "busy"):
                # Stays owed, and is tried again before the next setup.
                problems.append(f"{service.capitalize()} didn't restart")
        await self._save_owed()
        return problems

    async def _restart_moonraker(self) -> bool:
        try:
            response = await self._client.post(f"{self._url}/server/restart")
            response.raise_for_status()
        except Exception as err:
            logger.warning("QIDI Box printer %s: Moonraker restart failed: %s",
                           self.printer_id, str(err) or type(err).__name__)
            return False
        self._steppers = []
        self._box_up_since = None
        self._empty_since.clear()
        deadline = time.monotonic() + MOONRAKER_READY_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(2.0)
            with contextlib.suppress(Exception):
                if (await self._get("/server/info")).get("klippy_state") == "ready":
                    return True
        return False

    async def _delete(self, path: str) -> None:
        """Delete a config file; one that isn't there counts as deleted."""
        url = f"{self._url}/server/files/config/{quote(path)}"
        response = await self._client.delete(url)
        if response.status_code == 404:
            return
        if response.status_code == 400:
            # Moonraker answers 400 for a file that doesn't exist: make sure that's why.
            if (await self._client.get(url)).status_code == 404:
                return
        response.raise_for_status()

    async def _read_text(self, path: str, strict: bool = False) -> str | None:
        """A config file's text; None if it doesn't exist or can't be read.

        With strict, None means only "doesn't exist": a failed read is raised, so
        a file that couldn't be read isn't taken for a missing one.
        """
        try:
            response = await self._client.get(f"{self._url}/server/files/config/{quote(path)}")
        except httpx.HTTPError:
            if strict:
                raise
            return None
        if response.status_code == 200:
            return response.text
        if strict and response.status_code != 404:
            response.raise_for_status()
            raise RuntimeError(f"couldn't read {path} (HTTP {response.status_code})")
        return None

    # ------------------------------------------------------------------ #
    # Spool locations (only if you turned it on)                          #
    # ------------------------------------------------------------------ #

    async def _reconcile_locations(self) -> None:
        """Move spools that went into a slot to its location, and back when they leave.

        Only a change of assignment moves anything, so a spool you move yourself
        while it's in the Box stays where you put it. A spool goes back to where it
        was before only if it's still in a slot's location. Run after each poll and
        each assignment. Each spool is handled on its own: one that fails is logged
        and tried again at the next poll, and doesn't hold up the others. With the
        setting off, spools left in slots' locations are moved back once.
        """
        if not self._locations_unfinished:
            # Turned off: once after the driver starts, the spools it put in slots
            # go back to where they were (nothing, if there are none).
            if not self._track_locations and self._located is not None:
                return
            if self._track_locations and dict(self._assigned) == self._located:
                return
        async with self._location_lock:
            desired = dict(self._assigned) if self._track_locations else {}
            if desired == self._located and not self._locations_unfinished:
                return
            try:
                errors = await self._move_locations(desired)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                errors = [str(err) or type(err).__name__]
            # Whatever did change is announced, even if something else failed.
            if self._locations.changed:
                self._locations.changed = False
                try:
                    await event_bus.publish({"event": "spools_changed"})
                    await event_bus.publish({"event": "locations_changed"})
                except Exception as err:
                    self._locations.changed = True
                    errors.append(f"announcing the change: {str(err) or type(err).__name__}")
            if errors:
                message = "; ".join(errors)
                if message != self._last_location_error:
                    logger.warning("QIDI Box printer %s: spool locations: %s", self.printer_id, message)
                self._last_location_error = message
                self._locations_unfinished = True
                return
            self._located = desired
            self._locations_unfinished = False
            self._last_location_error = None

    async def _move_locations(self, desired: dict[int, int]) -> list[str]:
        """Do one pass; returns what failed, one entry per spool."""
        store = self._locations
        placed = await store.placed_spools()
        if not desired and not placed:
            return []
        unfinished = await store.unfinished_spools()
        ours = await store.our_location_ids()
        any_slot = await store.any_slot_location_ids()
        printer = await store.printer_name()
        errors: list[str] = []

        async def step(spool_id: int, action) -> None:
            try:
                await action()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                errors.append(f"spool {spool_id}: {str(err) or type(err).__name__}")

        async def take_out(spool_id: int) -> None:
            # Back to where it was, unless you've moved it since.
            exists, current = await store.spool_location(spool_id)
            if exists and current in ours:
                # Only if it's still there when moved: a move made meanwhile wins.
                await store.move(spool_id, await store.original(spool_id), f"Taken out of {printer}",
                                 expected=current)
            await store.forget_original(spool_id)

        async def put_in(slot: int, spool_id: int) -> None:
            name = f"{printer} - {_slot_name(slot)}"
            exists, current = await store.spool_location(spool_id)
            if not exists:
                return
            if spool_id in placed and spool_id not in unfinished:
                # Already in the Box. A spool you moved out of the slots'
                # locations stays where you put it; one in another slot's location
                # follows it to this slot.
                if current in ours:
                    location = await store.slot_location(slot, _slot_index(slot), name)
                    if current != location and not await store.move(
                        spool_id, location, f"Moved to {name}", expected=current
                    ):
                        raise RuntimeError("moved while changing slot, will retry")
                return
            if spool_id in unfinished and current not in ours and current != await store.original(spool_id):
                # Its move was done (only the marking failed), and you've moved it
                # since: it stays where you put it.
                await store.finish_placing(spool_id)
                return
            location = await store.slot_location(slot, _slot_index(slot), name)
            if spool_id not in placed:
                # A Box slot's location is never "where it was before": a spool
                # coming from another printer's slot takes over where it was before
                # that.
                if current in ours:
                    original = None
                elif current in any_slot:
                    original = await store.original_elsewhere(spool_id)
                else:
                    original = current
                # Saved as unfinished first, so a move that fails is retried.
                await store.set_original(spool_id, original, finished=False)
            if not await store.move(spool_id, location, f"Put in {name}", expected=current):
                # Moved meanwhile: start again from where it is now, at the next poll.
                if spool_id not in placed:
                    await store.forget_original(spool_id)
                raise RuntimeError("moved while being put in its slot, will retry")
            await store.finish_placing(spool_id)

        for spool_id in sorted(placed - set(desired.values())):
            await step(spool_id, lambda spool_id=spool_id: take_out(spool_id))
        for slot, spool_id in sorted(desired.items()):
            await step(spool_id, lambda slot=slot, spool_id=spool_id: put_in(slot, spool_id))
        return errors

    # ------------------------------------------------------------------ #
    # Charging spools                                                     #
    # ------------------------------------------------------------------ #

    async def _send_reports(self, reports: list[Report]) -> None:
        failed: list[Report] = []
        for report in reports:
            try:
                if report.spool_id is None:
                    # The spool the driver knows is in the slot, taken before the
                    # lookup: kept if the lookup fails, so a retry can't charge a
                    # spool put in later.
                    known = self._assigned.get(report.slot)
                    try:
                        spool_id = await self._slot_spool(report.slot)
                    except Exception:
                        if known is not None:
                            report = dataclasses.replace(report, spool_id=known)
                        raise
                    if spool_id is None:
                        self._assigned.pop(report.slot, None)
                        self._unassigned_mm += report.length_mm
                        logger.info(
                            "No spool assigned to %s: %.0f mm not charged",
                            _slot_name(report.slot),
                            report.length_mm,
                        )
                        continue
                    report = dataclasses.replace(report, spool_id=spool_id)
                await self._record(report)
            except Exception as err:  # e.g. database busy: keep it and try again
                logger.warning("Couldn't record %s: %s", report.key, err)
                self._last_error = str(err) or type(err).__name__
                failed.append(report)
        self._retry = failed

    async def _slot_spool(self, slot: int) -> int | None:
        """The spool FilaMan has assigned to a slot now, or None."""
        async with async_session_maker() as db:
            return (
                await db.execute(
                    select(PrinterSlotAssignment.spool_id)
                    .join(PrinterSlot, PrinterSlotAssignment.slot_id == PrinterSlot.id)
                    .where(
                        PrinterSlot.printer_id == self.printer_id,
                        PrinterSlot.slot_no == slot,
                    )
                )
            ).scalar_one_or_none()

    async def _record(self, report: Report) -> None:
        async with async_session_maker() as db:
            service = SpoolService(db)
            spool = await service.get_spool(report.spool_id)
            if spool is None:
                return
            filament = spool.filament
            grams = length_to_grams(
                report.length_mm,
                filament.diameter_mm if filament else None,
                filament.density_g_cm3 if filament else None,
            )
            await service.record_consumption(
                spool=spool,
                delta_weight_g=grams,
                event_at=datetime.now(UTC),
                source="printer",
                note=f"{report.filename} ({_slot_name(report.slot)})",
                source_event_key=report.key,
            )
        await event_bus.publish({"event": "spools_changed"})

    # ------------------------------------------------------------------ #
    # What FilaMan's pages read                                           #
    # ------------------------------------------------------------------ #

    async def refresh_status(self) -> dict[str, Any]:
        return self.health()

    def health(self) -> dict[str, Any]:
        return {
            "driver_key": self.driver_key,
            "printer_id": self.printer_id,
            "running": self._running,
            "connected": self._connected,
            "moonraker_url": self._url,
            "state": self._state,
            "filename": self._filename,
            "active_slot": _slot_index(self._active_slot)
            if self._active_slot is not None
            else None,
            "slots": list(self._slots.values()),
            "slot_count": len(self._slots),
            "tracked_slot_spools": {
                _slot_index(slot): spool for slot, spool in self._assigned.items()
            },
            "remembered_slot_spools": {
                _slot_index(slot): entry[0] for slot, entry in self._remembered.items()
            },
            "net_mm": {_slot_index(s): round(v, 1) for s, v in self._tracker.net_mm.items()},
            "unassigned_mm": round(self._unassigned_mm, 1),
            "unattributed_mm": round(self._tracker.unattributed_mm, 1),
            "resumed_mid_job": self._tracker.resumed_mid_job,
            "reports_waiting": len(self._retry),
            "last_error": self._last_error,
            "last_success_at": self._last_success_at,
            "last_printer_update": self._last_printer_update,
            "printer_filament_list": self._filament_list or None,
            "filament_list_source": self._filament_list_source,
            "sync_filaments": self._sync,
            "last_filament_sync": self._last_sync,
            "filament_reload_pending": self._reload_pending,
            "restarts_owed": self._owed(),
            # Buttons FilaMan shows on the printer page while the driver runs.
            "sync_actions": [
                action for action, on in ((SYNC_ACTION, self._sync), (SETUP_ACTION, self._auto_setup))
                if on and self._filament_list
            ],
            "auto_setup": self._auto_setup,
            "track_locations": self._track_locations,
            "last_location_error": self._last_location_error,
            "last_printer_setup": self._last_setup,
            "filament_list_link": self._link,
            "firmware": self._firmware,
        }

    async def get_display_state(self) -> dict[str, Any] | None:
        job = self._status.get("print_stats") or {}
        boxes = (self._status.get("box_extras") or {}).get("boxes") or []
        units = []
        for number, box in enumerate(boxes):
            trays = []
            for tray in range(SLOTS_PER_BOX):
                slot = self._slots.get(number * SLOTS_PER_BOX + tray)
                if slot:
                    filament = _box_filament(self._status, number * SLOTS_PER_BOX + tray)
                    known = slot["present"]
                    trays.append(
                        {
                            "slot": tray,
                            "material": slot["tray_type"],
                            "color": slot["tray_color"],
                            "color_name": filament.get("filament_str", "") if known else "",
                            "nozzle_min": filament.get("min_temp") if known else None,
                            "nozzle_max": filament.get("max_temp") if known else None,
                            "active": self._active_slot == number * SLOTS_PER_BOX + tray,
                        }
                    )
            # The firmware always lists four boxes, attached or not.
            if not trays:
                continue
            units.append(
                {
                    "ams_id": number,
                    "temperature": box.get("aht20_temp"),
                    "humidity": box.get("aht20_humidity"),
                    "slots": trays,
                }
            )
        return {
            "connected": self._connected,
            "state": self._state,
            "job": {"name": job.get("filename") or None},
            "active_tray": self._active_slot if self._active_slot is not None else 255,
            "ams": units,
        }
