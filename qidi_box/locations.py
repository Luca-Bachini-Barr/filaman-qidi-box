"""FilaMan's locations for the Box slots, and where each spool was before it went in.

Only used with "Move spools to their Box slot's location" on. Each slot gets a
location of its own, made the first time a spool goes in, and marked in its custom
fields as this driver's. A spool's location from before it went into a slot is kept
as a printer parameter of the spool, so it can go back there when it comes out, even
after FilaMan restarts. The driver decides what moves where (see Driver.
_reconcile_locations); this only reads and writes FilaMan's database.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from app.core.database import async_session_maker

MANAGED_BY = "qidi_box"
ORIGINAL_KEY = "qidi_box_original_location_id"
NO_LOCATION = "__none__"


def _location_param(location_id: int | None) -> str:
    return NO_LOCATION if location_id is None else str(location_id)


def _location_value(raw: str | None) -> int | None:
    value = str(raw or "").strip()
    return int(value) if value.isdigit() else None


class DbLocations:
    def __init__(self, printer_id: int) -> None:
        self.printer_id = printer_id
        # FilaMan matches location tags without case or surrounding spaces.
        self.prefix = f"qidibox-p{printer_id}-"
        self.changed = False

    def _owned(self, location, slot: int | None = None) -> bool:
        fields = location.custom_fields
        return (
            isinstance(fields, dict)
            and fields.get("managed_by") == MANAGED_BY
            and fields.get("printer_id") == self.printer_id
            and (slot is None or fields.get("slot") == slot)
        )

    async def _ours(self, db) -> list:
        from app.models.location import Location
        from sqlalchemy import func, select

        rows = await db.scalars(
            select(Location).where(func.lower(func.trim(Location.identifier)).startswith(self.prefix))
        )
        return [location for location in rows if self._owned(location)]

    async def printer_name(self) -> str:
        from app.models.printer import Printer

        async with async_session_maker() as db:
            printer = await db.get(Printer, self.printer_id)
            name = str(getattr(printer, "name", "") or "").strip()
        return name or f"Printer {self.printer_id}"

    async def our_location_ids(self) -> set[int]:
        async with async_session_maker() as db:
            return {location.id for location in await self._ours(db)}

    async def slot_location(self, slot: int, slot_index: str, name: str) -> int:
        """This slot's location, made (or renamed) as needed."""
        from app.models.location import Location

        async with async_session_maker() as db:
            ours = await self._ours(db)
            location = next((item for item in ours if self._owned(item, slot)), None)
            if location is None:
                from sqlalchemy import func, select

                taken = {
                    (identifier or "").strip().lower()
                    for identifier in await db.scalars(
                        select(Location.identifier).where(
                            func.lower(func.trim(Location.identifier)).startswith(self.prefix)
                        )
                    )
                }
                base = f"{self.prefix}{re.sub(r'[^0-9a-z-]', '-', slot_index.lower())}"
                identifier, number = base, 2
                while identifier in taken:
                    identifier, number = f"{base}-{number}", number + 1
                location = Location(
                    name=name,
                    identifier=identifier,
                    custom_fields={"managed_by": MANAGED_BY, "printer_id": self.printer_id, "slot": slot},
                )
                db.add(location)
                await db.flush()
                location_id = location.id
                await db.commit()
                self.changed = True
                return location_id
            location_id = location.id
            if location.name != name:
                location.name = name
                await db.commit()
                self.changed = True
            return location_id

    async def spool_location(self, spool_id: int) -> tuple[bool, int | None]:
        """Whether the spool exists, and its location."""
        from app.models.spool import Spool

        async with async_session_maker() as db:
            spool = await db.get(Spool, spool_id)
            return (spool is not None, spool.location_id if spool is not None else None)

    async def move(self, spool_id: int, location_id: int | None, note: str) -> bool:
        """Move a spool, with an entry in its history; False if there's no such spool."""
        from app.models.spool import Spool
        from app.services.spool_service import SpoolService

        async with async_session_maker() as db:
            spool = await db.get(Spool, spool_id)
            if spool is None:
                return False
            if spool.location_id != location_id:
                await SpoolService(db).move_location(
                    spool, location_id, datetime.now(UTC), source="driver", note=note
                )
                self.changed = True
            return True

    async def placed_spools(self) -> set[int]:
        """The spools this driver moved into a slot and hasn't moved back yet."""
        from app.models.printer_params import SpoolPrinterParam
        from sqlalchemy import select

        async with async_session_maker() as db:
            rows = await db.scalars(
                select(SpoolPrinterParam.spool_id).where(
                    SpoolPrinterParam.printer_id == self.printer_id,
                    SpoolPrinterParam.param_key == ORIGINAL_KEY,
                )
            )
            return set(rows)

    async def original(self, spool_id: int) -> int | None:
        param = await self._param(spool_id)
        return _location_value(param[1]) if param else None

    async def _param(self, spool_id: int):
        from app.models.printer_params import SpoolPrinterParam
        from sqlalchemy import select

        async with async_session_maker() as db:
            row = (
                await db.scalars(
                    select(SpoolPrinterParam).where(
                        SpoolPrinterParam.spool_id == spool_id,
                        SpoolPrinterParam.printer_id == self.printer_id,
                        SpoolPrinterParam.param_key == ORIGINAL_KEY,
                    )
                )
            ).first()
            return (row.id, row.param_value) if row is not None else None

    async def set_original(self, spool_id: int, location_id: int | None) -> None:
        from app.models.printer_params import SpoolPrinterParam
        from sqlalchemy import select

        async with async_session_maker() as db:
            row = (
                await db.scalars(
                    select(SpoolPrinterParam).where(
                        SpoolPrinterParam.spool_id == spool_id,
                        SpoolPrinterParam.printer_id == self.printer_id,
                        SpoolPrinterParam.param_key == ORIGINAL_KEY,
                    )
                )
            ).first()
            if row is None:
                db.add(
                    SpoolPrinterParam(
                        spool_id=spool_id,
                        printer_id=self.printer_id,
                        param_key=ORIGINAL_KEY,
                        param_value=_location_param(location_id),
                    )
                )
            else:
                row.param_value = _location_param(location_id)
            await db.commit()

    async def forget_original(self, spool_id: int) -> None:
        from app.models.printer_params import SpoolPrinterParam
        from sqlalchemy import select

        async with async_session_maker() as db:
            row = (
                await db.scalars(
                    select(SpoolPrinterParam).where(
                        SpoolPrinterParam.spool_id == spool_id,
                        SpoolPrinterParam.printer_id == self.printer_id,
                        SpoolPrinterParam.param_key == ORIGINAL_KEY,
                    )
                )
            ).first()
            if row is not None:
                await db.delete(row)
                await db.commit()
