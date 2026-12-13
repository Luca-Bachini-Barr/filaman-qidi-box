# QIDI Box driver for FilaMan

A [FilaMan](https://github.com/Fire-Devils/filaman-system) printer driver for the QIDI Box (for example on the QIDI Q2). It charges each spool for the filament its slot actually used, including across colour changes.

**Nothing is installed on the printer.** The driver runs inside FilaMan and uses Moonraker's normal API. It reads the Box and the running job, and the only command it sends sets a slot's filament when you assign a spool. Adding your filaments to the printer's list is optional and needs a one-time change on the printer (see below).

## What it does

- Finds the Box's slots and shows which are occupied, with their colour.
- Lets you assign a FilaMan spool to each slot from the spool's page. Assigning a spool to a new slot releases it from its old one.
- Sets the slot on the printer to match the spool you assign: its exact colour, and the printer's nearest filament (see below). The touchscreen and QIDI Studio then show your real spool.
- During a print, follows `box_extras.loaded_slot` and charges the net filament used to that slot's spool.
- Releases a slot's spool after it has read empty for 30 seconds with no print running, so a swapped spool can't be charged for the old one's filament.
- Restores that spool if the slot refills with the same filament, going by the colour, material and filament code on the printer. So an eject and reload needs no reassigning. If you select a different filament on the printer's screen within 10 minutes, the spool is released again.
- Ignores the Box's filament details for a minute after the printer or Box powers up, because it first reports default filament for every slot.
- Feeds FilaMan's AMS View with the Box's slots, temperature and humidity.
- Optionally adds the filaments you have spools of to the printer's filament list, so the touchscreen and the Box show their real vendor and name.

## How usage is counted

The figures come from `print_stats.filament_used`, converted to grams with the filament's diameter and density from FilaMan (1.75 mm and 1.24 g/cm³ if missing).

- Retractions count. Each unload pulls about 150 mm back onto the spool, so the total is net.
- Purge is charged to the slot that's feeding it, which is the newly loaded one.
- A running slot reports in steps of at least 500 mm and holds back 200 mm, because FilaMan can't take a report back when the unload retracts. The rest is settled when the slot unloads or the print ends.
- If readings are missed across a slot change, that filament isn't charged to either spool. It appears as `unattributed_mm` in the driver's health. An undercount is better than the wrong spool.

## Limitations

- **Two spools of identical filament:** the driver can't tell them apart, so swapping one for the other in a slot keeps charging the first. Assign the right spool on its page when you swap them.
- **Changing a restored slot's filament after 10 minutes:** the driver only watches for a different filament for 10 minutes after restoring a spool. A change on the printer's screen after that keeps the old spool assigned, so assign the right one on its page.
- **FilaMan restarting while a slot is empty:** the spool waiting to be restored is forgotten, so you'd assign it again by hand.
- **FilaMan restarting mid-print:** usage since its last report (up to about 700 mm, or 2 g) is lost, and the driver carries on from the current reading.
- **Filament left below the cutter** at each change isn't counted, as the printer doesn't report it.
- **Moving a spool in FilaMan:** the driver doesn't change a spool's FilaMan location.
- Tested on one Q2 with one Box, with a complete multi-colour print and a cancelled one. The charges matched the printer's job totals, but haven't been checked against a scale. A pause is covered by tests only, and auto refill and FilaMan restarting mid-print haven't been tested.

## Setting the slot on the printer

When you assign a spool, the driver sends the printer the command its touchscreen uses:

```
UPDATE_FILAMENT_INFORMATION SLOT=<n> COLOR='<hex>' VENDOR='<vendor>' FILAMENT='<name>'
```

- **Colour:** the spool's colour, exactly. The Box keeps any colour, not only the touchscreen's 24 presets.
- **Vendor and filament:** the printer only accepts filaments from its own list (QIDI, Generic, Bambu, HATCHBOX, Overture and Polymaker on a stock Q2), so the driver picks the closest one. It uses the spool's brand when the printer knows it ("Bambu Lab" is Bambu), and the filament of the same material, with words in the spool's name such as Matte, Silk or + choosing between them. Other brands get the Generic filament of that material, and a material without a Generic one gets any vendor's, QIDI first. A material the printer doesn't list at all, such as PVA, leaves the slot as it is.
- It isn't sent during a print, and a failed command never undoes the assignment. The driver's health shows the last result as `last_printer_update`.
- Turn it off with **Set slot filament on the printer** in the printer's settings.

### The printer's filament list

The touchscreen and the Box both read `/home/qidi/QIDI_Client/resource/filament_config/filament-0.4.json` on the printer. Moonraker can't serve that file, so the driver has a built-in copy (`qidi_box/catalog.py`) of QIDI's stock list only. That way a printer that hasn't been extended is never sent a filament it doesn't have.

**Adding your own vendors and filaments.** You can add entries to that file on the printer (QIDI doesn't support this, it needs write access to QIDI_Client's files, and a firmware update may put the stock file back). Each entry is keyed `"<vendor> <name>"`. Copy an entry of the same material, then change `filament_vendor` and give it a `filament_id` no other entry uses, e.g.:

```json
"Elegoo PLA Matte": { "type": "PLA", "filament_id": "QFL41", "filament_vendor": "Elegoo", "nozzle_temperature": [190, 240], ... }
```

Restart the printer so the touchscreen and Klipper load it. Then keep a copy of the whole file in Moonraker's config folder at `filament_custom/filament-0.4.json` (setting **Printer filament list**). The driver reads that copy each time you assign a spool, so your filaments are matched without a driver update. The name sent is the part after the vendor (`FILAMENT='PLA Matte'`), and the vendor is matched to the spool's brand (FilaMan's "ELEGOO" is Elegoo). Without the copy, or if it can't be read, the built-in list is used; leave the setting blank to always use it. The driver's health shows which as `filament_list_source`. Entries whose vendor or name contains a quote or line break are skipped, as they can't be sent in G-code.

### Adding your filaments automatically

With **Add my filaments to the printer** turned on, the driver checks the printer's list against the filaments you have spools of (archived spools don't count). It checks when it starts, then every 10 minutes. For each one the list lacks, it adds an entry:

- **Vendor:** the printer's vendor for the spool's brand ("ELEGOO" is Elegoo). For a brand the printer doesn't know, it uses the brand's first word, in title case if it's all capitals ("SUNLU" becomes Sunlu). QIDI Studio sends only a preset's first word as its vendor.
- **Name:** the material plus the words in the spool's name that make it a different filament (Matte, Silk+, Translucent, Wood, Galaxy, CF, 95A…), never its colour. "Matte Dark Green" PLA becomes `PLA Matte`, and FilaMan's "PLA+/Pro" becomes `PLA+`.
- **Settings:** copied from the vendor's own entry of that material, otherwise from Generic's, otherwise from QIDI's (the printer maker's settings for that material), never from another brand's. The type is the printer's spelling (FilaMan's "PC/ABS-FR" is `PC-ABS-FR`). The nozzle temperatures come from FilaMan when they're set, and the id is the next free `QFL` number from QFL72.
- **Not added:** a filament the vendor already has (listed in the health as `present`, with the entry it matches). Also skipped, with a reason: a Generic or unbranded one, and one with no vendor, Generic or QIDI entry of its material to copy (e.g. PA6).

It then writes the list back through Moonraker, keeping the old one as `filament-0.4.previous.json`. It then restarts the touchscreen app, then Klipper, so the touchscreen shows the new filaments and the Box accepts them. To check straight away rather than wait up to 10 minutes, click **Sync filaments now** on the printer's page in FilaMan (next to **Debug Console**; shown while the driver runs with the setting on). The button reads *Running…* for up to 8 seconds. A check that is still going after that (one that adds filaments takes about a minute, as it waits for Klipper) carries on by itself, and the button returns `running`; FilaMan only waits about 10 seconds for a button, so it doesn't time out. A second click while one is running is refused. While a check runs, `last_filament_sync` shows `"running": true`; a check started by the button has `"asked_for": true`, and is recorded even if it found the printer busy. A check cut short (for example by FilaMan restarting) says `stopped before it finished`. Success shows nothing. A reason is shown if it couldn't run, for example while printing. Details are in `last_filament_sync` in the Debug Console. All of this happens only while no print is running. It asks the printer again just before writing the list, before restarting the touchscreen app, and before restarting Klipper (after waiting for Klipper to finish anything it's busy with, which can take a minute or two after it starts). If a print has started by then, the restarts wait for the next check. A Klipper restart that fails, or doesn't come back within 90 seconds, is retried at the next check, which comes a minute later after any failure. Before writing, it reads the list again and plans against that, so an edit made in the meantime is kept. The driver's health shows the last check as `last_filament_sync`.

**Restarts still owed** survive a FilaMan restart. Before writing the list, the driver notes on the printer that the touchscreen app and Klipper need restarting. It crosses each off once done. The setup does the same for its Klipper and Moonraker restarts, before it deletes the files that say what it changed. They're kept in `restarts_owed` in the driver's state file (`filament_custom/filaman-qidi-box.json`) and shown as `restarts_owed` in the Debug Console. A new driver picks them up at its first check and does them while the printer is idle. A touchscreen restart that failed is tried again at each check until it gets through.

**Printer setup (Q2).** Moonraker can only write inside its own folders, and it may only restart services listed in `moonraker.asvc`. So the touchscreen's list has to become a link to the copy, and `qidi-client` has to be added to `moonraker.asvc`. The driver can do this for you, or you can do it by hand.

**Letting the driver do it.** Turn on **Set up and repair the printer automatically** (off by default, as it changes files outside Moonraker's folders). The driver then sets the printer up when the list copy is missing, and repairs it when the printer refuses an added filament, when new firmware can't be shown to keep the link, or when the last setup didn't finish. It only does this while no print is running, after the link check. It looks every 10 minutes, and runs at most once every 6 hours, so a printer that refuses filaments for some other reason isn't restarted over and over. To do it straight away, click **Set up printer** on the printer's page (shown while the driver runs with the setting on). A setup takes a couple of minutes, as Klipper restarts twice. The button reports at once anything that stops it early (setting off, printer busy or unsupported); otherwise the setup carries on after the button returns, and its result appears in `last_printer_setup`. Each time it:

1. Writes a small script next to the list copy (`filaman-setup.sh`) and a Klipper shell command in `klipper-macros-qd/zz_filaman_setup.cfg`. Stock Q2 firmware includes that folder from `printer.cfg` and ships `gcode_shell_command`. On a printer without that folder it stops, and writes nothing. It also stops if a file of yours is at one of these paths; it only replaces files a setup wrote.
2. Asks the printer again whether it's idle, restarts Klipper to load the command, and runs it once. Slot changes wait until the setup is done. Klipper runs it as the `qidi` user. It's resent up to three times, as the first command after a restart can be lost.
3. The script:
   - Leaves a link that's already in place alone. If the copy it links to is missing or isn't a filament list, it rebuilds it from `filament-0.4.stock.json`.
   - Otherwise it builds the copy from the touchscreen's list as it is now (QIDI's new stock list after an update). It keeps the filaments the old copy added, unless the new list has them or uses their id; the driver adds any it dropped back at the next sync.
   - Keeps `filament-0.4.stock.json` and the old copy as `filament-0.4.before-setup.json`, then links the list to the copy.
   - Adds `qidi-client` to `moonraker.asvc`, and restarts the touchscreen app if it made the link.
   - It never touches a list that links somewhere else, and checks again just before linking.
4. Deletes the script, the command and its result file, then restarts Klipper (and Moonraker if `moonraker.asvc` changed), whether the setup worked or not. If a print has started in the meantime, the restarts wait until it's done.

The last setup shows as `last_printer_setup` in the Debug Console: `done`, `failed` or `unsupported`, with the reason. A setup that couldn't clean up after itself or restart the touchscreen counts as failed. After a setup, the link counts as confirmed, and a sync runs straight away. The exception is when the printer had refused a filament though the link was already in place: then the link is tested again instead.

**By hand.** As the `qidi` user (e.g. with a temporary `gcode_shell_command`):

```sh
set -e
LIVE=/home/qidi/QIDI_Client/resource/filament_config/filament-0.4.json
COPY=/home/qidi/printer_data/config/filament_custom/filament-0.4.json
mkdir -p "$(dirname "$COPY")"
[ -L "$LIVE" ] || cp -p "$LIVE" "$COPY"
python3 -c 'import json, sys; json.load(open(sys.argv[1]))' "$COPY"
ln -sfn "$COPY" "$LIVE"
grep -qx qidi-client /home/qidi/printer_data/moonraker.asvc ||
  echo qidi-client >> /home/qidi/printer_data/moonraker.asvc
```

`set -e` stops at the first failure, so the link is only made once the copy is there and reads as JSON.

Then restart Moonraker.

**After a firmware update.** An update is likely to put QIDI's stock file back in place of the link. The printer then refuses the filaments the driver added: it answers `V2 filament not found` and leaves the slot as it was. The driver watches for this:

- **Each slot it sets:** it reads the printer's answer. If the printer refuses an added filament, the driver sets the stock match instead (e.g. Generic PETG), so the slot isn't left with the old filament. It records the refusal in `last_printer_update` and uses the stock list until the link is back.
- **Link check:** when it starts, after it reloads the list, and after a firmware change, it sends a slot the added filament it already holds (slots read from an RFID tag are skipped). Accepted or refused, the slot is unchanged, and the answer tells whether the printer reads the copy. `filament_list_link` in the health shows `linked`, `not linked` or `unverified` (no slot holds an added filament to test with).
- **Firmware fingerprint:** each board's version and the time `.moonraker.conf.bkp` was written, which QIDI's updates rewrite. It is kept in `filament_custom/filaman-qidi-box.json` (or `filaman-qidi-box.state.json` if your list copy has that name), and replaced only once the link is confirmed on the new firmware. A change shows as `firmware.changed_from` until the link is confirmed on the new firmware.

While the link is broken, or after a firmware change until the link is confirmed on the new firmware, adding filaments pauses (the **Sync filaments now** button says why). The firmware and an unconfirmed link are checked again every 10 minutes. The check only uses a loaded slot, reads it fresh just before sending, and never sends anything that couldn't be quoted safely in G-code. With **Set up and repair the printer automatically** on, the driver repairs it as above. To restore it by hand, copy the new stock file over the copy, so you keep anything QIDI added, then redo the link and run a sync. Your filaments are added back:

```sh
cp -p /home/qidi/QIDI_Client/resource/filament_config/filament-0.4.json \
      /home/qidi/printer_data/config/filament_custom/filament-0.4.json
```

Then run the setup above. Filaments you added by hand and have no spool of aren't added back. Without the `moonraker.asvc` line, the new filaments still work at once, but the touchscreen shows them only after the printer is next switched on.

### Spool locations

With **Move spools to their Box slot's location** turned on (off by default), a spool assigned to a slot moves to a FilaMan location for that slot, named after the printer and slot (e.g. `Q2 - Box 1 Slot B`, tag `qidibox-p2-0-1`). The location is made the first time a spool goes into that slot. When the spool comes out (its slot is emptied and the spool released, or another spool takes the slot), it goes back to where it was before, and both moves appear in the spool's history. It moves with its spool if you assign it to another slot.

- **Turning the setting on** moves the spools already in the Box to their slots' locations straight away, remembering where each was.
- **After that, only changes move spools.** A spool you move yourself while it's in the Box (for example by scanning it onto a dryer) stays where you put it, and isn't moved back when it comes out. That holds after FilaMan restarts too. A spool still in one of the slots' locations is moved to the location of the slot it's assigned to.
- **Where it was** is kept with the spool (a printer parameter), so it survives restarts. A spool that came out while FilaMan was stopped goes back when the driver starts. It's never a Box slot's location: a spool moved straight from another QIDI Box printer's slot keeps where it was before that.
- **Turning the setting off** moves the spools it had put in slots back, once, the next time the driver starts.

Problems show as `last_location_error` in the Debug Console, one entry per spool, and are retried at the next poll. A spool that fails doesn't hold up the others, and a move into a slot that failed is tried again without forgetting where the spool came from.

## Install

1. Run `./build.sh`, or download a release zip.
2. In FilaMan, go to **Admin → System → Plugins** and upload `qidi_box-<version>.zip`.
3. Add a printer with the **QIDI Box** driver and your Moonraker URL, for example `http://192.168.1.20:7125`.
4. Assign your spools to slots from each spool's page.

**Upgrading:** upload the new zip, then restart FilaMan. It keeps a loaded driver in memory, so the new version doesn't run until the restart. FilaMan's upload window can keep showing its progress bar after a successful install, so close it and check the plugin's version in the list.

## Development

The accounting is in `qidi_box/usage.py`, with no FilaMan code, and the tests replay a real multi-colour print from `captures/`. `tools/box_print_logger.py` records a print from your own printer in the same format. It's read-only.

```
uv venv --python 3.11 && uv pip install pytest pytest-cov httpx
pytest --cov=qidi_box --cov-branch tests
```

The tests replace FilaMan's modules with stand-ins, so they don't need a FilaMan install.
