"""Setting up (and after a firmware update, repairing) a QIDI Q2 for the filament sync.

The touchscreen's filament list lives outside Moonraker's file roots, so the driver
can't write it. The setup makes it a link to a copy in the config folder, which
Moonraker can write, and lets Moonraker restart the touchscreen app. It needs one
command run on the printer: the driver writes a small script and a temporary Klipper
shell command, runs it once, and deletes both again.

Only used when "Set up and repair the printer automatically" is on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# The touchscreen's own list on a Q2.
TOUCHSCREEN_LIST = "/home/qidi/QIDI_Client/resource/filament_config/filament-0.4.json"
# Where the temporary Klipper command goes: stock Q2 firmware includes this folder's
# .cfg files from printer.cfg, and ships Klipper's gcode_shell_command extra.
MACRO_FOLDER = "klipper-macros-qd"
MACRO_FILE = "zz_filaman_setup.cfg"
MACRO_NAME = "filaman_setup"
# Next to the list copy, deleted again after the run.
SCRIPT_FILE = "filaman-setup.sh"
RESULT_FILE = "filaman-setup.txt"
COMMAND_SECONDS = 60
# Right after a Klipper restart, the command can wait over a minute behind the
# Box's own start-up work: its result is waited for this long before resending.
RESULT_WAIT_SECONDS = 180

_SAFE_PATH = re.compile(r"^/[A-Za-z0-9_./-]+$")

# Arguments: list copy, result file, moonraker.asvc, touchscreen list. Every path is
# absolute. The result file gets one line: "ok linked=… asvc=… touchscreen=… kept=…"
# or "error: …". linked is "added" (linked now), "restored" (the linked copy was
# missing or broken and was rebuilt from the saved stock list) or "present".
SCRIPT = r"""#!/bin/bash
# Written by the FilaMan QIDI Box plugin, and deleted again once it has run.
COPY="$1" OUT="$2" ASVC="$3" LIVE="$4"
STOCK="${COPY%.*}.stock.json"
finish() { echo "$*" > "$OUT.tmp" && mv -f "$OUT.tmp" "$OUT"; exit 0; }
fail() { finish "error: $*"; }
is_list() {
  python3 -c 'import json, sys; d = json.load(open(sys.argv[1], encoding="utf-8")); sys.exit(not (isinstance(d, dict) and d))' "$1" 2>/dev/null
}
mkdir -p "$(dirname "$COPY")" || fail "couldn't create the folder for the list copy"
linked=present kept=0
if [ -L "$LIVE" ] && [ "$(readlink -f "$LIVE")" = "$(readlink -f "$COPY")" ]; then
  if ! is_list "$COPY"; then
    # Linked, but the copy is missing or broken: rebuild it from the saved stock list.
    is_list "$STOCK" || fail "the touchscreen's filament list links to the copy, which is missing or broken, and there's no stock list to rebuild it from"
    [ ! -e "$COPY" ] || cp -p "$COPY" "${COPY%.*}.before-setup.json"
    cp "$STOCK" "$COPY.tmp" && mv -f "$COPY.tmp" "$COPY" || fail "couldn't rebuild the list copy"
    linked=restored
    echo restored > "$OUT.linked"
  fi
elif [ -L "$LIVE" ]; then
  fail "the touchscreen's filament list links to $(readlink "$LIVE"), not to the copy"
elif [ ! -f "$LIVE" ]; then
  fail "no touchscreen filament list at $LIVE (is this a QIDI Q2?)"
else
  # The printer's own list (new after a firmware update) plus the filaments the old
  # copy added, unless the new list has them or uses their id.
  kept=$(python3 - "$LIVE" "$COPY" <<'PY'
import json, os, shutil, sys
live, copy = sys.argv[1], sys.argv[2]
with open(live, encoding="utf-8") as f:
    stock = json.load(f)
if not isinstance(stock, dict) or not stock:
    sys.exit("the touchscreen's filament list isn't a filament list")
merged, kept = dict(stock), 0
if os.path.exists(copy):
    try:
        with open(copy, encoding="utf-8") as f:
            old = json.load(f)
    except ValueError:
        old = {}
    used = {e.get("filament_id") for e in stock.values() if isinstance(e, dict)}
    for key, entry in (old.items() if isinstance(old, dict) else ()):
        if key in merged or not isinstance(entry, dict) or entry.get("filament_id") in used:
            continue
        merged[key] = entry
        used.add(entry.get("filament_id"))
        kept += 1
    shutil.copy2(copy, copy.rsplit(".", 1)[0] + ".before-setup.json")
shutil.copy2(live, copy.rsplit(".", 1)[0] + ".stock.json")
with open(copy + ".tmp", "w", encoding="utf-8") as f:
    json.dump(merged, f, indent=4, ensure_ascii=False)
os.replace(copy + ".tmp", copy)
print(kept)
PY
  ) || fail "couldn't merge the filament lists"
  # Checked again just before linking: never replace a link made meanwhile.
  [ ! -L "$LIVE" ] || fail "the touchscreen's filament list became a link while the setup ran"
  ln -sfn "$(readlink -f "$COPY")" "$LIVE" || fail "couldn't link the touchscreen's filament list"
  linked=added
  echo added > "$OUT.linked"
fi
asvc=present
if ! grep -qx "qidi-client" "$ASVC" 2>/dev/null; then
  { if [ -s "$ASVC" ] && [ -n "$(tail -c1 "$ASVC")" ]; then echo; fi; echo qidi-client; } >> "$ASVC" \
    || fail "couldn't add qidi-client to $ASVC"
  # Kept until the driver deletes it, so a rerun still says Moonraker must restart
  # (and $OUT.linked what the link step did).
  touch "$OUT.asvc"
fi
[ ! -e "$OUT.asvc" ] || asvc=added
# What an earlier run made, if Klipper ran the command twice.
if [ "$linked" = present ] && [ -s "$OUT.linked" ]; then linked=$(cat "$OUT.linked"); fi
touchscreen=unchanged
if [ "$linked" != present ]; then
  if systemctl restart qidi-client.service 2>/dev/null; then touchscreen=restarted; else touchscreen=failed; fi
fi
finish "ok linked=$linked asvc=$asvc touchscreen=$touchscreen kept=$kept"
"""


MARKER = "Written by the FilaMan QIDI Box plugin"


def written_by_setup(text: str) -> bool:
    """Whether a script or command file is one the setup wrote."""
    return MARKER in "\n".join(text.splitlines()[:3])


def safe_path(path: str) -> bool:
    """Whether a path can go into a Klipper config line and a command unquoted."""
    return bool(_SAFE_PATH.fullmatch(path)) and "/../" not in f"{path}/"


def macro(script: str, copy: str, result: str, asvc: str, live: str = TOUCHSCREEN_LIST) -> str:
    paths = (script, copy, result, asvc, live)
    if not all(safe_path(path) for path in paths):
        raise ValueError("the printer's folders have names the setup can't use")
    return (
        f"# {MARKER} for a one-off setup, and deleted again.\n"
        f"[gcode_shell_command {MACRO_NAME}]\n"
        f"command: bash {script} {copy} {result} {asvc} {live}\n"
        f"timeout: {COMMAND_SECONDS}\n"
        "verbose: False\n"
    )


@dataclass
class Outcome:
    ok: bool
    linked: str = ""  # "added" (linked now), "restored" (copy rebuilt) or "present"
    asvc: str = ""  # "added" or "present"
    touchscreen: str = ""  # "restarted", "failed" or "unchanged"
    kept: int = 0  # filaments the old copy added that the new list keeps
    error: str = ""


def parse_result(text: str) -> Outcome | None:
    """Read the script's result line; None if it isn't one."""
    line = (text or "").strip().splitlines()[0].strip() if (text or "").strip() else ""
    if line.startswith("error:"):
        return Outcome(ok=False, error=line[len("error:"):].strip() or "unknown error")
    if not line.startswith("ok "):
        return None
    fields = dict(part.split("=", 1) for part in line[3:].split() if "=" in part)
    if fields.get("linked") not in ("added", "restored", "present") or fields.get("asvc") not in ("added", "present"):
        return None
    try:
        kept = int(fields.get("kept") or 0)
    except ValueError:
        kept = 0
    return Outcome(
        ok=True,
        linked=fields["linked"],
        asvc=fields["asvc"],
        touchscreen=fields.get("touchscreen", ""),
        kept=kept,
    )
