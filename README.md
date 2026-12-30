# QIDI Box driver for FilaMan

A [FilaMan](https://github.com/Fire-Devils/filaman-system) printer driver for the QIDI Box (for example on the QIDI Q2). It charges each spool for the filament its slot actually used, including across colour changes.

The driver runs inside FilaMan and talks to the printer through Moonraker's normal API. **By default it installs nothing and changes no files on the printer.** The only command it then sends sets a slot's colour and filament when you assign a spool. Two optional settings, both off by default, do change files on the printer and restart its software: see [Optional settings](#optional-settings).

## What it does

- Shows the Box's slots, which are occupied, and their colour, and feeds FilaMan's AMS View with the Box's temperature and humidity.
- Lets you assign a FilaMan spool to each slot from the spool's page. Assigning a spool to a new slot releases it from its old one.
- Charges each slot's spool for the filament it used during a print.
- Sets the slot on the printer to match the spool you assign, so the touchscreen and QIDI Studio show your real spool.
- Releases a slot's spool once the slot has read empty for 30 seconds with no print running, and restores it if the slot refills with the same filament. An eject and reload needs no reassigning.

## Requirements

- FilaMan 3.17.0 or later. Older versions haven't been tested with this release.
- A QIDI printer with a Box, and Moonraker reachable from FilaMan (usually port 7125).
- Only one plugin charging usage for the printer. Don't also add it with FilaMan's Moonraker driver.

## Install

1. Download `qidi_box-<version>.zip` from the [latest release](https://github.com/Luca-Bachini-Barr/filaman-qidi-box/releases/latest), or run `./build.sh` to build it into `dist/`.
2. In FilaMan's plugin admin page, choose **Upload ZIP**.
3. Add a printer with the **QIDI Box** driver and your Moonraker URL, for example `http://192.168.1.20:7125`.
4. Assign your spools to slots from each spool's page.

**Upgrading:** install the new version, then restart FilaMan. It keeps a loaded driver in memory, so the new version doesn't run until the restart. Do it between prints.

## Optional settings

| Setting | Default | What it does |
|---|---|---|
| Set slot filament on the printer | On | Sets a slot's colour and filament when you assign a spool. |
| Printer filament list | `filament_custom/filament-0.4.json` | Where to read a copy of the printer's own filament list, if you keep one. |
| Add my filaments to the printer | Off | **Changes a file on the printer.** Adds filaments you have spools of to the printer's list, then restarts the touchscreen app and Klipper. |
| Set up and repair the printer automatically | Off | **Changes files on the printer.** Does the one-time setup the setting above needs, and redoes it after a firmware update. QIDI Q2 on stock firmware only. |
| Move spools to their Box slot's location | Off | Moves a spool to a FilaMan location for its slot, and back when it comes out. |

The two that change files on the printer only do so while no print is running. Read [The printer's filament list](docs/printer-filament-list.md) before turning them on: it lists every file they touch and how to do the setup by hand.

## How usage is counted

The figures come from `print_stats.filament_used`, converted to grams with the filament's diameter and density from FilaMan (1.75 mm and 1.24 g/cm³ if missing). `box_extras.loaded_slot` says which slot is feeding.

- Retractions come off the total, but filament moved to change slots isn't counted either way. At each change the printer pulls the old filament back about 150 mm and feeds the new one 25 mm to the cutter. Its own total takes that pull-back off as if it were unused, so **for a multi-colour print the printer's total is too low**, by about 125 mm per change.
- Purge is charged to the slot that's feeding it, which is the newly loaded one.
- A running slot reports in steps of at least 500 mm and holds back 50 mm, because FilaMan can't take a report back when filament is retracted. The rest is settled when the slot unloads or the print ends.
- **An undercount is better than the wrong spool.** Filament isn't charged to any spool, and is counted in the driver's health, when:
  - the driver couldn't read the printer for more than 15 seconds, as slots may have changed unseen (`unattributed_mm`)
  - the loaded slot jumped straight from one to another, so a reading was missed (`unattributed_mm`)
  - no slot was loaded, for example when printing from an external spool (`unattributed_mm`)
  - the slot has no spool assigned (`unassigned_mm`)
- A charge FilaMan couldn't save is kept and retried on the same spool, and is never counted twice.

## Limitations

- **Tested on one Q2 with one Box**, with complete multi-colour prints and a cancelled one. Worked out for a print with 904 changes, this way of counting comes within 1% of the print file for each colour, but it hasn't been properly checked against a scale. A pause is covered by automated tests only. Auto refill, FilaMan restarting mid-print and more than one Box haven't been tried on a printer.
- **Two spools of identical filament:** the driver can't tell them apart, so swapping one for the other in a slot keeps charging the first. Assign the right spool on its page when you swap them.
- **Changing a restored slot's filament:** after restoring a spool, the driver watches for a different filament for 10 minutes. A change on the printer's screen after that keeps the old spool assigned, so assign the right one on its page.
- **FilaMan restarting while a slot is empty:** the spool waiting to be restored is forgotten, so you'd assign it again by hand.
- **FilaMan restarting mid-print:** usage since its last report (up to about 550 mm, or 1.6 g) and anything printed while it was down isn't charged. The driver carries on from the current reading.

## Setting the slot on the printer

When you assign a spool, the driver sends the printer the command its touchscreen uses:

```
UPDATE_FILAMENT_INFORMATION SLOT=<n> COLOR='<hex>' VENDOR='<vendor>' FILAMENT='<name>'
```

- **Colour:** the spool's colour, exactly. The Box keeps any colour, not only the touchscreen's 24 presets.
- **Vendor and filament:** the printer only accepts filaments from [its own list](docs/printer-filament-list.md) (QIDI, Generic, Bambu, HATCHBOX, Overture and Polymaker on a stock Q2), so the driver picks the closest one. It uses the spool's brand when the printer knows it ("Bambu Lab" is Bambu), and the filament of the same material, with words in the spool's name such as Matte, Silk or + choosing between them. Other brands get the Generic filament of that material, and a material without a Generic one gets any vendor's, QIDI first. A material the printer doesn't list at all, such as PVA, leaves the slot as it is.
- It isn't sent during a print, and a failed command never undoes the assignment. The driver's health shows the last result as `last_printer_update`.
- Turn it off with **Set slot filament on the printer** in the printer's settings.

## Spool locations

With **Move spools to their Box slot's location** turned on (off by default), a spool assigned to a slot moves to a FilaMan location for that slot, named after the printer and slot (e.g. `Q2 - Box 1 Slot B`, tag `qidibox-p2-0-1`). The location is made the first time a spool goes into that slot. When the spool comes out (its slot is emptied and the spool released, or another spool takes the slot), it goes back to where it was before, and both moves appear in the spool's history. It moves with its spool if you assign it to another slot.

- **Turning the setting on** moves the spools already in the Box to their slots' locations straight away, remembering where each was.
- **After that, only changes move spools.** A spool you move yourself while it's in the Box (for example by scanning it onto a dryer) stays where you put it, and isn't moved back when it comes out. That holds after FilaMan restarts too. A spool still in one of the slots' locations is moved to the location of the slot it's assigned to.
- **Where it was** is kept with the spool (a printer parameter), so it survives restarts. A spool that came out while FilaMan was stopped goes back when the driver starts. It's never a Box slot's location: a spool moved straight from another QIDI Box printer's slot keeps where it was before that.
- **Turning the setting off** moves the spools it had put in slots back, once, the next time the driver starts.

Problems show as `last_location_error` in the Debug Console, one entry per spool, and are retried at the next poll. A spool that fails doesn't hold up the others, and a move into a slot that failed is tried again without forgetting where the spool came from.

## Development

The accounting is in `qidi_box/usage.py`, with no FilaMan code, and the tests replay a real multi-colour print from `captures/`. `tools/box_print_logger.py` records a print from your own printer in the same format. It's read-only.

```
uv venv --python 3.11 && uv pip install pytest pytest-cov httpx
pytest --cov=qidi_box --cov-branch tests
```

The tests replace FilaMan's modules with stand-ins, so they don't need a FilaMan install.
