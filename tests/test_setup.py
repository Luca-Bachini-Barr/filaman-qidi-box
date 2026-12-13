import json
import os
import shutil
import subprocess

import pytest

from qidi_box.setup import SCRIPT, Outcome, macro, parse_result, safe_path


def test_result_lines_are_read():
    assert parse_result("ok linked=added asvc=present touchscreen=restarted kept=3\n") == Outcome(
        ok=True, linked="added", asvc="present", touchscreen="restarted", kept=3)
    assert parse_result("error: couldn't link it") == Outcome(ok=False, error="couldn't link it")
    assert parse_result("error:") == Outcome(ok=False, error="unknown error")
    for text in ("", "\n", "done", "ok linked=maybe asvc=added", "ok asvc=added"):
        assert parse_result(text) is None
    assert parse_result("ok linked=present asvc=present kept=x").kept == 0


def test_the_macro_runs_the_script_with_absolute_paths():
    text = macro("/c/f/s.sh", "/c/f/l.json", "/c/f/r.txt", "/p/moonraker.asvc", live="/q/l.json")
    assert "[gcode_shell_command filaman_setup]" in text
    assert "command: bash /c/f/s.sh /c/f/l.json /c/f/r.txt /p/moonraker.asvc /q/l.json\n" in text


@pytest.mark.parametrize("path", ["relative/x", "/with space/x", "/a/../etc", "/a;b", "/a#b", "/a\nb", "/a\n", ""])
def test_paths_that_could_break_the_config_line_are_refused(path):
    assert not safe_path(path)
    with pytest.raises(ValueError):
        macro("/c/s.sh", path or "", "/c/r.txt", "/p/a")


@pytest.fixture
def printer(tmp_path):
    if not shutil.which("bash") or not shutil.which("python3"):
        pytest.skip("needs bash and python3")
    (tmp_path / "qc").mkdir()
    (tmp_path / "pd" / "config").mkdir(parents=True)
    (tmp_path / "s.sh").write_text(SCRIPT)
    (tmp_path / "pd" / "moonraker.asvc").write_text("klipper\nmoonraker")  # no final newline
    paths = {
        "live": tmp_path / "qc" / "filament-0.4.json",
        "copy": tmp_path / "pd" / "config" / "filament_custom" / "filament-0.4.json",
        "out": tmp_path / "out.txt",
        "asvc": tmp_path / "pd" / "moonraker.asvc",
    }

    # Never the real systemctl: it would restart this machine's touchscreen app.
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "systemctl").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path / "systemctl.log"}\n')
    (stubs / "systemctl").chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}:{os.environ.get('PATH', '')}"}

    def run():
        subprocess.run(["bash", str(tmp_path / "s.sh"), str(paths["copy"]), str(paths["out"]),
                        str(paths["asvc"]), str(paths["live"])], check=True, capture_output=True, env=env)
        return paths["out"].read_text().strip()

    paths["run"] = run
    return paths


def write(path, data):
    path.write_text(json.dumps(data))


def test_script_links_the_list_and_is_idempotent(printer):
    write(printer["live"], {"QIDI PLA": {"filament_id": "QFA00"}})
    first = parse_result(printer["run"]())
    assert first.ok and first.linked == "added" and first.asvc == "added" and first.kept == 0
    assert printer["live"].is_symlink() and printer["live"].resolve() == printer["copy"].resolve()
    assert printer["asvc"].read_text() == "klipper\nmoonraker\nqidi-client\n"
    assert json.loads(printer["copy"].read_text()) == {"QIDI PLA": {"filament_id": "QFA00"}}
    assert printer["copy"].with_name("filament-0.4.stock.json").exists()

    # Run again before the driver cleaned up (Klipper ran it twice): it still says
    # what the first run did, so Moonraker is restarted and the link counts as new.
    rerun = parse_result(printer["run"]())
    assert rerun.asvc == "added" and rerun.linked == "added"
    printer["out"].with_name("out.txt.asvc").unlink()
    printer["out"].with_name("out.txt.linked").unlink()
    again = parse_result(printer["run"]())
    assert again.ok and again.linked == "present" and again.asvc == "present"
    assert again.touchscreen == "unchanged"
    assert printer["asvc"].read_text().count("qidi-client") == 1


def test_script_repairs_after_a_firmware_update_keeping_added_filaments(printer):
    write(printer["live"], {"QIDI PLA": {"filament_id": "QFA00"}})
    printer["run"]()
    write(printer["copy"], {"QIDI PLA": {"filament_id": "QFA00"},
                            "Elegoo PLA": {"filament_id": "QFL40"},
                            "Other X": {"filament_id": "QFX09"}})
    # The update puts back a plain file, with a filament that takes QFX09.
    printer["live"].unlink()
    write(printer["live"], {"QIDI PLA": {"filament_id": "QFA00", "new": 1},
                            "QIDI New": {"filament_id": "QFX09"}})

    outcome = parse_result(printer["run"]())
    assert outcome.ok and outcome.linked == "added" and outcome.kept == 1
    assert json.loads(printer["copy"].read_text()) == {
        "QIDI PLA": {"filament_id": "QFA00", "new": 1},
        "QIDI New": {"filament_id": "QFX09"},
        "Elegoo PLA": {"filament_id": "QFL40"},
    }
    assert "Other X" in json.loads(printer["copy"].with_name("filament-0.4.before-setup.json").read_text())
    assert printer["live"].is_symlink()


def test_script_leaves_a_foreign_link_or_a_missing_list_alone(printer):
    other = printer["live"].with_name("other.json")
    write(other, {})
    printer["live"].symlink_to(other)
    assert parse_result(printer["run"]()).error.endswith("not to the copy")
    assert not printer["copy"].exists()
    assert printer["live"].is_symlink() and printer["live"].resolve() == other.resolve()
    printer["live"].unlink()
    assert "is this a QIDI Q2?" in parse_result(printer["run"]()).error
    assert printer["asvc"].read_text() == "klipper\nmoonraker"


def test_script_refuses_a_list_that_isnt_one(printer):
    printer["live"].write_text("[]")
    assert parse_result(printer["run"]()).error == "couldn't merge the filament lists"
    assert not printer["live"].is_symlink()


@pytest.mark.parametrize("damage", ["missing", "broken"])
def test_script_rebuilds_a_linked_copy_that_is_missing_or_broken(printer, damage):
    write(printer["live"], {"QIDI PLA": {"filament_id": "QFA00"}})
    printer["run"]()
    printer["out"].with_name("out.txt.asvc").unlink()
    printer["out"].with_name("out.txt.linked").unlink()
    if damage == "missing":
        printer["copy"].unlink()
    else:
        printer["copy"].write_text("{not json")
    outcome = parse_result(printer["run"]())
    assert outcome.ok and outcome.linked == "restored"
    assert json.loads(printer["copy"].read_text()) == {"QIDI PLA": {"filament_id": "QFA00"}}
    assert printer["live"].is_symlink()


def test_script_wont_rebuild_without_the_stock_list(printer):
    write(printer["live"], {"QIDI PLA": {"filament_id": "QFA00"}})
    printer["run"]()
    printer["copy"].with_name("filament-0.4.stock.json").unlink()
    printer["copy"].write_text("[]")
    assert "no stock list" in parse_result(printer["run"]()).error
