"""The driver's FilaMan wiring, with Moonraker and the database faked."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import sys
from types import SimpleNamespace

import pytest

from qidi_box import driver as module
from qidi_box.driver import Driver, _slot_index, _slot_name

FILAMENT_INFO = [
    {
        "filament_type": "PLA",
        "filament_str": "PLA Basic",
        "filament_id": "QFA00",
        "color_rgb_str": [color],
        "min_temp": 190,
        "max_temp": 240,
    }
    for color in ("#F28636", "#FAFAFA", "#060606", "#060606")
]
# Real firmware pads this list to four boxes, however many are attached.
BOX = {
    "loaded_slot": "slot16",
    "boxes": [
        {"aht20_temp": 21.0, "aht20_humidity": 52, "filament_info": FILAMENT_INFO},
        {"aht20_temp": 0, "aht20_humidity": 0, "filament_info": FILAMENT_INFO},
        {"aht20_temp": 0, "aht20_humidity": 0},
        {"aht20_temp": 0, "aht20_humidity": 0},
    ],
}
FILAMENT = SimpleNamespace(
    diameter_mm=1.75,
    density_g_cm3=1.24,
    manufacturer=SimpleNamespace(name="Bambu Lab"),
    designation="Matte Dark Green",
    material_type="PLA",
)


def status(state="standby", used=0.0, loaded="slot16", empty=(1,), box=True, name="a.gcode"):
    data = {
        "print_stats": {
            "state": state,
            "filename": name,
            "filament_used": used,
            "print_duration": used,
        },
        "box_extras": {**copy.deepcopy(BOX), "loaded_slot": loaded} if box else None,
    }
    for slot in range(4):
        data[f"box_stepper slot{slot}"] = {"runout_button": int(slot in empty)}
    return data


class FakeResult:
    def __init__(self, value):
        self.value = value

    def all(self):
        return self.value

    def scalar_one_or_none(self):
        return self.value


class FakeSession:
    def __init__(self, world):
        self.world = world

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, query):
        if self.world.fail_lookup and len(query.columns) != 2:
            raise RuntimeError("database busy")
        if len(query.columns) == 2:
            return FakeResult(list(self.world.assignments.items()))
        return FakeResult(self.world.next_spool)


class World:
    """Moonraker plus FilaMan's database, as far as the driver can see them."""

    def __init__(self, monkeypatch):
        self.assignments = {}
        self.fail_lookup = False
        self.next_spool = 7
        self.spool = SimpleNamespace(id=7, filament=FILAMENT)
        self.recorded = []
        self.fail_record = False
        self.events = []
        self.status = status()
        self.objects = [f"box_stepper slot{slot}" for slot in range(4)] + ["extruder", "mcu"]
        self.requests = []
        self.scripts = []
        self.fail_post = False
        # The printer's filament list copy: None = not there (404), an exception = unreadable.
        self.filament_list = None
        # Called while the list is being fetched, to change things meanwhile.
        self.during_list_fetch = None
        self.uploads = {}
        self.restarted = []
        self.service_posts = []
        self.fail_touchscreen = False
        self.fail_klipper_restart = False
        # What /printer/info says after a restart, one per call, then "ready".
        self.info_states = []
        self.info_calls = 0
        # The printer's console, and the filaments it refuses ("Vendor Name").
        self.console = []
        self.refuse = set()
        self.mcu_version = "02.01.01.09"
        self.config_files = [{"filename": ".moonraker.conf.bkp", "modified": 1795000000.0}]
        self.fail_directory = False
        self.fail_state_upload = False
        # The printer setup: config root, whether the macro folder is there, what
        # the setup command does ("ok", "error", "unknown", "lost N" = dropped N
        # times, "never"), what Klipper does with the macro, and what's deleted.
        self.config_root = "/home/mks/printer_data/config"
        self.macro_folder = True
        self.shell = "ok"
        self.shell_result = "ok linked=added asvc=added touchscreen=restarted kept=2"
        self.shell_runs = 0
        self.klipper_with_macro = "ready"
        self.deleted = []
        self.texts = {}
        self.history = []
        self.on_shell = None
        self.late_reads = 0
        self.m400 = 0
        self.fail_delete = set()
        self.roots_wrapped = False
        self.read_errors = set()  # config paths whose read fails (HTTP 500)
        self.spools_charged = []
        monkeypatch.setattr(module, "async_session_maker", lambda: FakeSession(self))
        world = self

        class Service:
            def __init__(self, _db):
                pass

            async def get_spool(self, spool_id):
                world.spools_charged.append(spool_id)
                return world.spool

            async def record_consumption(self, **kwargs):
                if world.fail_record:
                    raise RuntimeError("database busy")
                world.recorded.append(kwargs)

        monkeypatch.setattr(module, "SpoolService", Service)

    def run_shell(self, Response):
        self.shell_runs += 1
        if self.on_shell:
            self.on_shell()
        if self.shell == "unknown":
            return Response(None, status_code=400, raw={"error": {
                "code": 400, "message": 'Unknown command:"RUN_SHELL_COMMAND"'}})
        if self.shell.startswith("lost ") and self.shell_runs <= int(self.shell.split()[1]):
            return Response("ok")
        if self.shell == "never":
            return Response("ok")
        if self.shell.startswith("late "):
            self.late_reads = int(self.shell.split()[1])
        if self.shell == "error":
            self.texts["filament_custom/filaman-setup.txt"] = "error: no touchscreen filament list\n"
        else:
            self.texts["filament_custom/filaman-setup.txt"] = self.shell_result + "\n"
            self.refuse.clear()
            if self.filament_list is None:
                self.filament_list = copy.deepcopy(SYNC_LIST)
        return Response("ok")

    def driver(self, **config):
        config = {"moonraker_url": "http://printer:7125/", **config}
        driver = Driver(3, config, self.events.append)
        world = self

        class Response:
            def __init__(self, result, status_code=200, raw=None, text=""):
                self.result = result
                self.status_code = status_code
                self.raw = raw
                self.text = text

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise OSError(f"HTTP {self.status_code}")

            def json(self):
                return self.raw if self.raw is not None else {"result": self.result}

        class Client:
            async def get(self, url):
                world.requests.append(url)
                if world.status is None:
                    raise OSError("printer off")
                if url.endswith("/server/files/roots"):
                    roots = [{"name": "gcodes", "path": "/home/mks/printer_data/gcodes"},
                             {"name": "config", "path": world.config_root}]
                    return Response({"roots": roots} if world.roots_wrapped else roots)
                if url.endswith("/server/files/directory?path=config/klipper-macros-qd"):
                    return Response({"files": []}, status_code=200 if world.macro_folder else 404)
                if url.endswith("/server/info"):
                    return Response({"klippy_state": "ready"})
                if url.endswith("filaman-setup.txt") and world.late_reads:
                    world.late_reads -= 1
                    return Response(None, status_code=404)
                if "/server/files/config/" in url and url.split("/server/files/config/", 1)[1] in world.read_errors:
                    return Response(None, status_code=500)
                if "/server/files/config/" in url and url.split("/server/files/config/", 1)[1] in world.texts:
                    return Response(None, text=world.texts[url.split("/server/files/config/", 1)[1]])
                if "/server/files/config/" in url and isinstance(
                        world.uploads.get(url.split("/server/files/config/", 1)[1]), str):
                    return Response(None, text=world.uploads[url.split("/server/files/config/", 1)[1]])
                if url.endswith(("filaman-setup.txt", "filaman-setup.txt.asvc", "filaman-setup.txt.linked",
                                 "filaman-setup.sh",
                                 "zz_filaman_setup.cfg")):
                    return Response(None, status_code=404)
                if url.endswith("/printer/info"):
                    if "klipper-macros-qd/zz_filaman_setup.cfg" in world.uploads and world.klipper_with_macro != "ready":
                        return Response({"state": world.klipper_with_macro})
                    world.info_calls += 1
                    return Response({"state": world.info_states.pop(0) if world.info_states else "ready"})
                if url.endswith("objects/list"):
                    return Response({"objects": world.objects})
                if url.endswith("/server/gcode_store?count=30"):
                    return Response({"gcode_store": list(world.console)})
                if url.endswith("/server/files/directory?path=config"):
                    if world.fail_directory:
                        raise OSError("timed out")
                    return Response({"dirs": [], "files": world.config_files})
                if "/server/files/config/" in url and module.STATE_FILE in url:
                    path = url.split("/server/files/config/", 1)[1]
                    if path in world.uploads:
                        return Response(None, raw=world.uploads[path])
                    return Response(None, status_code=404)
                if "/server/files/config/" in url:
                    if world.during_list_fetch:
                        world.during_list_fetch()
                    if isinstance(world.filament_list, Exception):
                        raise world.filament_list
                    if world.filament_list is None:
                        return Response(None, status_code=404)
                    return Response(None, raw=world.filament_list)
                return Response({"status": {**copy.deepcopy(world.status),
                                            "mcu": {"mcu_version": world.mcu_version}}})

            async def delete(self, url):
                path = url.split("/server/files/config/", 1)[1]
                if path in world.fail_delete:
                    return Response(None, status_code=500)
                world.deleted.append(path)
                found = world.uploads.pop(path, None) is not None or world.texts.pop(path, None) is not None
                # As Moonraker does: 400, not 404, for a file that isn't there.
                return Response("ok", status_code=200 if found else 400)

            async def post(self, url, json=None, files=None, data=None, timeout=None):
                if world.fail_post:
                    raise OSError("printer off")
                if url.endswith("/server/restart"):
                    world.restarted.append("moonraker")
                    return Response("ok")
                if url.endswith("/server/files/upload"):
                    name, body, kind = files["file"]
                    if world.fail_state_upload and name == module.STATE_FILE:
                        return Response(None, status_code=500)
                    if kind == "text/plain":
                        world.uploads[f"{data['path']}/{name}"] = body.decode()
                        world.history.append((f"{data['path']}/{name}", body.decode()))
                        return Response("ok", status_code=201)
                    world.uploads[f"{data['path']}/{name}"] = module.json.loads(body)
                    if name == "filament-0.4.json":
                        world.filament_list = module.json.loads(body)
                    return Response("ok", status_code=201)
                if url.endswith("/printer/restart"):
                    if world.fail_klipper_restart:
                        return Response(None, status_code=503)
                    world.restarted.append("klipper")
                    return Response("ok")
                if "/machine/services/restart" in url:
                    world.service_posts.append(url.rsplit("=", 1)[1])
                    if world.fail_touchscreen:
                        return Response(None, status_code=401)
                    world.restarted.append(url.rsplit("=", 1)[1])
                    return Response("ok")
                assert url == "http://printer:7125/printer/gcode/script"
                script = json["script"]
                if script == "M400":  # the driver checking Klipper takes commands
                    world.m400 += 1
                    return Response("ok")
                world.scripts.append(script)
                if script.startswith("RUN_SHELL_COMMAND"):
                    return world.run_shell(Response)
                world.console.append({"type": "command", "message": script})
                found = module.re.search(r"VENDOR='([^']*)' FILAMENT='([^']*)'", script)
                if found and f"{found[1]} {found[2]}" in world.refuse:
                    world.console.append({"type": "response",
                                          "message": f"// V2 filament not found: {found[1]} {found[2]}"})
                return Response("ok")

        driver._client = Client()
        return driver


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def run(coro):
    return asyncio.run(coro)


def test_names_and_indexes():
    assert _slot_index(0) == "0-0"
    assert _slot_index(6) == "1-2"
    assert _slot_name(0) == "Box 1 Slot A"
    assert _slot_name(7) == "Box 2 Slot D"


def test_validate_config(world):
    world.driver().validate_config()
    with pytest.raises(ValueError):
        Driver(1, {}, world.events.append).validate_config()


def test_slots_are_discovered_from_the_printer(world):
    driver = world.driver()
    run(driver._poll())

    slots = world.events[-1]["slots"]
    assert [s["slot_index"] for s in slots] == ["0-0", "0-1", "0-2", "0-3"]
    assert [s["present"] for s in slots] == [True, False, True, True]
    assert slots[0]["tray_color"] == "F28636"
    assert slots[0]["tray_type"] == "PLA"
    # An empty slot's entry is left over from what was in it before.
    assert slots[1]["tray_color"] == ""
    assert slots[1]["tray_type"] == ""
    assert all(s["spool_id"] is None for s in slots)
    assert any("box_stepper%20slot3" in url for url in world.requests)


def test_only_changes_are_emitted(world):
    driver = world.driver()
    run(driver._poll())
    run(driver._poll())
    assert len(world.events) == 1

    world.status = status(empty=())
    run(driver._poll())
    assert len(world.events) == 2


def test_box_offline_changes_nothing(world):
    driver = world.driver()
    driver._assigned = {1: 9}
    world.status = status(box=False, empty=(0, 1, 2, 3))
    run(driver._poll())
    assert world.events == []
    assert driver._assigned == {1: 9}


def test_assigning_a_spool(world):
    driver = world.driver()
    run(driver._poll())

    filament = {"material_type": "PLA", "color": "#112233"}
    run(driver.send_filament_to_tray(0, 2, filament, spool_id=7))

    slot = world.events[-1]["slots"][2]
    assert slot["spool_id"] == 7
    assert slot["tray_color"] == "112233"
    assert driver.health()["slots"][2]["tray_color"] == "112233"
    assert driver.health()["tracked_slot_spools"] == {"0-2": 7}

    # Nothing changed on the printer, so nothing more to say, and it stays assigned.
    count = len(world.events)
    run(driver._poll())
    assert len(world.events) == count
    assert driver.health()["slots"][2]["spool_id"] == 7


@pytest.mark.parametrize(
    "args",
    [
        (0, 2, {}, None),
        (0, 2, {"id": True}, None),
        (0, 2, {"id": "7"}, None),
        (3, 0, {"id": 7}, None),
    ],
)
def test_bad_assignments_are_refused(world, args):
    driver = world.driver()
    run(driver._poll())
    with pytest.raises(ValueError):
        run(driver.send_filament_to_tray(*args))


def test_spool_id_can_come_from_filament_data(world):
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 0, {"id": 12}))
    assert driver._assigned[0] == 12


def test_spool_is_released_only_after_staying_empty(world, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    driver = world.driver()
    driver._assigned = {1: 9}

    run(driver._poll())
    clock[0] += module.RELEASE_AFTER_SECONDS - 1
    run(driver._poll())
    assert driver._assigned == {1: 9}

    # Back in: the wait starts again.
    world.status = status(empty=())
    run(driver._poll())
    world.status = status()
    run(driver._poll())
    clock[0] += module.RELEASE_AFTER_SECONDS - 1
    run(driver._poll())
    assert driver._assigned == {1: 9}

    clock[0] += 1
    run(driver._poll())
    assert driver._assigned == {}
    assert world.events[-1]["slots"][1]["spool_id"] is None


def test_a_box_outage_doesnt_count_toward_releasing_a_spool(world, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    driver = world.driver()
    driver._assigned = {1: 9}
    run(driver._poll())  # slot 1 seen empty
    world.status = status(box=False)
    clock[0] += module.RELEASE_AFTER_SECONDS
    run(driver._poll())
    world.status = status()
    run(driver._poll())  # empty again straight after the Box is back
    assert driver._assigned == {1: 9}


def test_spool_is_not_released_during_a_print(world, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    driver = world.driver()
    driver._assigned = {1: 9}
    world.status = status("printing", loaded="slot0")
    run(driver._poll())
    clock[0] += 10 * module.RELEASE_AFTER_SECONDS
    run(driver._poll())
    assert driver._assigned == {1: 9}


def test_finished_print_charges_the_assigned_spool(world):
    driver = world.driver()
    world.status = status("printing", 0, "slot0")
    run(driver._poll())
    world.status = status("printing", 100, "slot0")
    run(driver._poll())
    world.status = status("complete", 100, "slot0")
    run(driver._poll())

    assert len(world.recorded) == 1
    record = world.recorded[0]
    assert record["spool"] is world.spool
    assert record["delta_weight_g"] == pytest.approx(0.298, abs=0.001)
    assert record["source"] == "printer"
    assert record["source_event_key"].startswith("qidi_box:3:")
    assert record["note"] == "a.gcode (Box 1 Slot A)"
    bus = sys.modules["app.core.event_bus"].event_bus
    assert {"event": "spools_changed"} in bus.events


def test_unassigned_slot_is_counted_not_charged(world):
    driver = world.driver()
    driver._assigned = {0: 7}
    world.next_spool = None
    world.status = status("printing", 0, "slot0")
    run(driver._poll())
    world.status = status("complete", 100, "slot0")
    run(driver._poll())
    assert world.recorded == []
    assert driver.health()["unassigned_mm"] == 100
    assert driver._assigned == {}


@pytest.mark.parametrize(("seconds", "charged_mm"), [(2.0, 7000), (12.0, 7000), (60.0, 1000)])
def test_filament_used_while_the_printer_was_out_of_reach_isnt_charged(world, clock, seconds, charged_mm):
    driver = world.driver()
    for used in (0, 1000):
        world.status = status("printing", used, "slot0")
        run(driver._poll())
        clock[0] += 2
    # Another slot could have printed most of this and gone again.
    clock[0] += seconds - 2
    world.status = status("printing", 7000, "slot0")
    run(driver._poll())
    clock[0] += 2
    world.status = status("complete", 7000, "slot0")
    run(driver._poll())
    grams = sum(abs(r["delta_weight_g"]) for r in world.recorded)
    assert grams == pytest.approx(module.length_to_grams(charged_mm, 1.75, 1.24))
    assert driver.health()["unattributed_mm"] == 7000 - charged_mm


def test_filament_is_still_charged_when_the_printer_answers_slowly(world, clock):
    driver = world.driver()
    get = driver._get

    async def slow(path):
        result = await get(path)
        if "objects/query" in path:
            clock[0] += 7
        return result

    driver._get = slow
    for state, used in (("printing", 0), ("printing", 7000), ("complete", 7000)):
        world.status = status(state, used, "slot0")
        run(driver._poll())
        clock[0] += 2
    assert driver.health()["unattributed_mm"] == 0
    grams = sum(abs(r["delta_weight_g"]) for r in world.recorded)
    assert grams == pytest.approx(module.length_to_grams(7000, 1.75, 1.24))


def test_the_printers_change_step_reaches_the_accounting(world):
    driver = world.driver()
    for used, step in ((0, ""), (500, ""), (500, "BOX_UNLOAD"), (480, "BOX_UNLOAD"), (480, "")):
        world.status = {**status("printing", used, "slot0"),
                        "multi_color_controller": {"task": {"current_step": step}}}
        world.status["print_stats"]["print_duration"] = 500
        run(driver._poll())
    assert driver.health()["net_mm"] == {"0-0": 500}


def test_missing_spool_is_skipped(world):
    driver = world.driver()
    world.spool = None
    world.status = status("printing", 0, "slot0")
    run(driver._poll())
    world.status = status("complete", 100, "slot0")
    run(driver._poll())
    assert world.recorded == []
    assert driver.health()["reports_waiting"] == 0


def test_failed_report_is_retried_with_the_same_key(world):
    driver = world.driver()
    world.status = status("printing", 0, "slot0")
    run(driver._poll())
    world.fail_record = True
    world.status = status("complete", 100, "slot0")
    run(driver._poll())
    assert driver.health()["reports_waiting"] == 1
    key = driver._retry[0].key

    world.fail_record = False
    world.status = status(name="")
    run(driver._poll())
    assert [r["source_event_key"] for r in world.recorded] == [key]
    assert driver.health()["reports_waiting"] == 0


def test_a_retried_charge_goes_to_the_spool_that_was_used(world):
    world.assignments = {0: 7}
    driver = world.driver()
    world.status = status("printing", 0, "slot0")
    run(driver._poll())
    world.fail_record = True
    world.status = status("complete", 100, "slot0")
    run(driver._poll())
    # Another spool goes into the slot before the retry.
    world.assignments = {0: 8}
    world.next_spool = 8
    world.fail_record = False
    world.status = status(name="")
    run(driver._poll())
    assert world.spools_charged[-1] == 7 and len(world.recorded) == 1


def test_a_charge_whose_spool_lookup_failed_isnt_put_on_a_later_spool(world):
    world.assignments = {0: 7}
    driver = world.driver()
    world.status = status("printing", 0, "slot0")
    run(driver._poll())
    driver._assigned = {0: 7}
    world.fail_lookup = True
    world.status = status("complete", 100, "slot0")
    run(driver._poll())
    assert driver.health()["reports_waiting"] == 1
    # Another spool goes into the slot before the retry.
    world.fail_lookup = False
    world.assignments = {0: 8}
    world.next_spool = 8
    driver._assigned = {0: 8}
    world.status = status(name="")
    run(driver._poll())
    assert world.spools_charged[-1] == 7 and len(world.recorded) == 1


def test_a_failed_spool_lookup_keeps_the_spool_from_before_it(world):
    driver = world.driver()
    driver._assigned = {0: 7}

    async def reassigned_while_looking(slot):
        driver._assigned[slot] = 8  # changed on the spool page meanwhile
        raise RuntimeError("database busy")

    driver._slot_spool = reassigned_while_looking
    run(driver._send_reports([module.Report(0, 100.0, "k", "a.gcode")]))
    assert driver._retry[0].spool_id == 7


def test_load_assignments(world):
    world.assignments = {2: 7}
    assert run(world.driver()._load_assignments()) == {2: 7}


def test_display_state(world):
    driver = world.driver()
    run(driver._poll())
    world.status = status("printing", 10, "slot0")
    run(driver._poll())

    state = run(driver.get_display_state())
    assert state["connected"] is False  # set by the polling loop, not by _poll
    assert state["state"] == "printing"
    assert state["job"]["name"] == "a.gcode"
    assert state["active_tray"] == 0
    unit = state["ams"][0]
    assert unit["temperature"] == 21.0
    assert unit["humidity"] == 52
    assert [t["active"] for t in unit["slots"]] == [True, False, False, False]
    assert [t["material"] for t in unit["slots"]] == ["PLA", "", "PLA", "PLA"]
    assert unit["slots"][0]["color"] == "F28636"
    assert unit["slots"][0]["color_name"] == "PLA Basic"
    assert unit["slots"][0]["nozzle_min"] == 190
    assert unit["slots"][1]["color_name"] == ""
    assert unit["slots"][1]["nozzle_max"] is None
    # Only the attached box, not the firmware's padding.
    assert len(state["ams"]) == 1


def test_display_state_with_nothing_loaded(world):
    driver = world.driver()
    assert run(driver.get_display_state())["ams"] == []
    run(driver._poll())
    assert run(driver.get_display_state())["active_tray"] == 255


def test_loop_survives_the_printer_going_away(world, monkeypatch, caplog):
    async def scenario():
        monkeypatch.setattr(module, "IDLE_POLL_SECONDS", 0)
        monkeypatch.setattr(module, "PRINT_POLL_SECONDS", 0)
        driver = world.driver()
        driver._running = True
        task = asyncio.create_task(driver._run())
        await asyncio.sleep(0.01)
        assert driver.health()["connected"] is True
        assert driver.health()["last_success_at"]

        world.status = None
        with caplog.at_level("WARNING"):
            await asyncio.sleep(0.01)
        assert [r.message for r in caplog.records].count("QIDI Box printer 3: printer off") == 1
        assert driver.health()["connected"] is False
        assert driver.health()["last_error"] == "printer off"

        world.status = status()
        await asyncio.sleep(0.01)
        assert driver.health()["connected"] is True
        assert driver.health()["last_error"] is None

        driver._running = False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())


def test_start_and_stop(world, monkeypatch):
    class Client:
        closed = False

        def __init__(self, headers, timeout):
            self.headers = headers

        async def get(self, url):
            raise OSError("not reachable")

        async def aclose(self):
            Client.closed = True

    monkeypatch.setattr(module.httpx, "AsyncClient", Client)
    world.assignments = {0: 7}

    async def scenario():
        driver = Driver(3, {"moonraker_url": "http://printer", "api_key": "k"}, world.events.append)
        await driver.start()
        assert driver._client.headers == {"X-Api-Key": "k"}
        assert driver._assigned == {0: 7}
        assert driver.health()["running"] is True
        await asyncio.sleep(0)
        await driver.stop()
        assert driver.health()["running"] is False
        assert Client.closed
        # Stopping twice is harmless
        await driver.stop()

    run(scenario())


def test_refresh_status_returns_health(world):
    assert run(world.driver().refresh_status())["driver_key"] == "qidi_box"


def test_slot_with_missing_box_data_is_still_listed(world):
    """A second box's slots may report before its details do."""
    world.objects = [f"box_stepper slot{slot}" for slot in range(12)]
    world.status = status(empty=())
    for slot in range(4, 12):
        world.status[f"box_stepper slot{slot}"] = {"runout_button": 0}
    world.status["box_extras"]["boxes"][1]["filament_info"] = FILAMENT_INFO[:1]
    driver = world.driver()
    run(driver._poll())
    slots = world.events[-1]["slots"]
    assert len(slots) == 12
    assert slots[4]["tray_type"] == "PLA"
    assert slots[5]["tray_type"] == ""
    assert slots[8]["tray_type"] == ""


def test_slots_beyond_the_listed_boxes_have_no_filament(world):
    world.objects = ["box_stepper slot16"]
    world.status = status(empty=())
    world.status["box_stepper slot16"] = {"runout_button": 0}
    driver = world.driver()
    run(driver._poll())
    assert world.events[-1]["slots"][0]["tray_type"] == ""


def test_assigning_a_spool_moves_it_from_its_old_slot(world):
    driver = world.driver()
    run(driver._poll())
    filament = {"material_type": "PLA", "color": "000000"}
    run(driver.send_filament_to_tray(0, 2, filament, spool_id=64))
    run(driver.send_filament_to_tray(0, 3, filament, spool_id=64))

    assert driver._assigned == {3: 64}
    slots = world.events[-1]["slots"]
    assert slots[2]["spool_id"] is None
    assert slots[3]["spool_id"] == 64

    # The next reading shows the old slot's own filament again.
    run(driver._poll())
    assert world.events[-1]["slots"][2]["tray_color"] == "060606"


def test_another_spool_stays_where_it_is(world):
    driver = world.driver()
    run(driver._poll())
    filament = {"material_type": "PLA", "color": "000000"}
    run(driver.send_filament_to_tray(0, 2, filament, spool_id=64))
    run(driver.send_filament_to_tray(0, 3, filament, spool_id=1))
    assert driver._assigned == {2: 64, 3: 1}


def slot_with(color, filament_id="QFA00", empty=()):
    data = status(empty=empty)
    info = data["box_extras"]["boxes"][0]["filament_info"][0]
    info["color_rgb_str"] = [color]
    info["filament_id"] = filament_id
    return data


@pytest.fixture
def clock(monkeypatch):
    """A clock the test moves, with the Box already settled after power-up."""
    now = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(module, "SETTLE_SECONDS", 0.0)
    return now


def emptied_slot(world, clock):
    """Return a driver whose slot 0 had spool 9, then stayed empty until released."""
    driver = world.driver()
    driver._assigned = {0: 9}
    world.status = slot_with("#F28636")
    run(driver._poll())
    world.status = slot_with("#F28636", empty=(0,))
    run(driver._poll())
    clock[0] += module.RELEASE_AFTER_SECONDS
    run(driver._poll())
    assert driver._assigned == {}
    assert driver.health()["remembered_slot_spools"] == {"0-0": 9}
    return driver


def test_same_filament_back_restores_the_spool(world, clock):
    driver = emptied_slot(world, clock)
    world.status = slot_with("#f28636")
    run(driver._poll())
    assert driver._assigned == {0: 9}
    assert world.events[-1]["slots"][0]["spool_id"] == 9
    assert driver.health()["remembered_slot_spools"] == {}


def test_restored_spool_keeps_its_assigned_colour(world, clock):
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 0, {"material_type": "PLA", "color": "FF9016"}, 49))
    run(driver._poll())
    world.status = status(empty=(0,))
    run(driver._poll())
    clock[0] += module.RELEASE_AFTER_SECONDS
    run(driver._poll())
    assert world.events[-1]["slots"][0]["spool_id"] is None
    world.status = status(empty=())
    run(driver._poll())
    assert world.events[-1]["slots"][0]["spool_id"] == 49
    assert world.events[-1]["slots"][0]["tray_color"] == "FF9016"


@pytest.mark.parametrize(
    "different",
    [("#111111", "QFA00"), ("#F28636", "QFA90")],
)
def test_different_filament_stays_unassigned(world, clock, different):
    driver = emptied_slot(world, clock)
    world.status = slot_with(*different)
    run(driver._poll())
    assert driver._assigned == {}
    # It's forgotten, even if the first filament returns later.
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {}


def test_filament_selected_after_reload_releases_the_spool(world, clock):
    """Filament goes in first and is selected second, so the restore can be wrong."""
    driver = emptied_slot(world, clock)
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {0: 9}

    clock[0] += module.RESTORE_WATCH_SECONDS - 1
    world.status = slot_with("#111111")
    run(driver._poll())
    assert driver._assigned == {}
    assert driver.health()["remembered_slot_spools"] == {}
    assert world.events[-1]["slots"][0]["spool_id"] is None


def test_filament_edited_after_the_watch_keeps_the_spool(world, clock):
    driver = emptied_slot(world, clock)
    world.status = slot_with("#F28636")
    run(driver._poll())
    clock[0] += module.RESTORE_WATCH_SECONDS
    world.status = slot_with("#111111")
    run(driver._poll())
    assert driver._assigned == {0: 9}


def test_explicit_assignment_ignores_filament_edits(world, clock):
    """Correcting a colour on the printer must not drop a spool you assigned."""
    driver = world.driver()
    driver._assigned = {0: 9}
    world.status = slot_with("#F28636")
    run(driver._poll())
    world.status = slot_with("#111111")
    run(driver._poll())
    assert driver._assigned == {0: 9}


def test_filament_change_during_a_print_keeps_the_spool(world, clock):
    driver = emptied_slot(world, clock)
    world.status = slot_with("#F28636")
    run(driver._poll())
    world.status = slot_with("#111111")
    world.status["print_stats"]["state"] = "printing"
    run(driver._poll())
    assert driver._assigned == {0: 9}


def test_spool_assigned_elsewhere_is_not_restored(world, clock):
    driver = emptied_slot(world, clock)
    run(driver.send_filament_to_tray(0, 2, {"color": "000000"}, spool_id=9))
    assert driver.health()["remembered_slot_spools"] == {}
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {2: 9}


def test_new_assignment_to_the_slot_replaces_the_memory(world, clock):
    driver = emptied_slot(world, clock)
    world.status = slot_with("#F28636", empty=(0,))
    run(driver.send_filament_to_tray(0, 0, {"color": "000000"}, spool_id=5))
    assert driver.health()["remembered_slot_spools"] == {}
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {0: 5}


def test_memory_skips_a_spool_now_used_elsewhere(world, clock):
    driver = emptied_slot(world, clock)
    driver._assigned[2] = 9
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {2: 9}


def test_slot_without_filament_details_has_no_memory(world, clock):
    driver = world.driver()
    driver._assigned = {0: 9}
    world.status = status()
    world.status["box_extras"]["boxes"][0]["filament_info"] = []
    run(driver._poll())
    world.status = status(empty=(0,))
    run(driver._poll())
    clock[0] += module.RELEASE_AFTER_SECONDS
    run(driver._poll())
    assert driver._assigned == {}
    assert driver.health()["remembered_slot_spools"] == {}


def test_filament_change_during_a_print_releases_once_it_ends(world, clock):
    driver = emptied_slot(world, clock)
    world.status = slot_with("#F28636")
    run(driver._poll())
    world.status = slot_with("#111111")
    world.status["print_stats"]["state"] = "printing"
    run(driver._poll())
    assert driver._assigned == {0: 9}
    world.status = slot_with("#111111")
    run(driver._poll())
    assert driver._assigned == {}


def test_spool_held_by_another_printer_is_not_restored(world, clock):
    driver = emptied_slot(world, clock)
    world.assignments = {5: 9}  # FilaMan has spool 9 elsewhere
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {}
    assert driver.health()["remembered_slot_spools"] == {}


def test_spool_still_recorded_in_its_own_slot_is_restored(world, clock, monkeypatch):
    driver = emptied_slot(world, clock)
    monkeypatch.setattr(FakeResult, "all", lambda self: [(3, 0)])
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {0: 9}


@pytest.mark.parametrize("field", ["filament_type", "filament_id"])
def test_partial_filament_details_are_not_an_identity(field):
    filament = {"color_rgb_str": ["#F28636"], "filament_type": "PLA", "filament_id": "QFA00"}
    assert module._box_identity(filament) == ("f28636", "PLA", "QFA00")
    filament[field] = ""
    assert module._box_identity(filament) is None


def test_unreadable_filament_keeps_the_memory(world, clock):
    driver = emptied_slot(world, clock)
    world.status = slot_with("#F28636", filament_id="")
    run(driver._poll())
    assert driver.health()["remembered_slot_spools"] == {"0-0": 9}
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {0: 9}


REAL_MONOTONIC = module.time.monotonic


async def poll_loop_once(driver, monkeypatch):
    """Let the run loop poll a few times, then stop it.

    asyncio needs the real clock, so the test's clock stops while it runs.
    """
    fake = module.time.monotonic
    monkeypatch.setattr(module.time, "monotonic", REAL_MONOTONIC)
    monkeypatch.setattr(module, "IDLE_POLL_SECONDS", 0)
    driver._running = True
    task = asyncio.create_task(driver._run())
    await asyncio.sleep(0.01)
    driver._running = False
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    monkeypatch.setattr(module.time, "monotonic", fake)


def test_box_defaults_after_power_up_are_ignored(world, clock, monkeypatch):
    """After power-up the Box reports default filament before its real settings."""
    driver = emptied_slot(world, clock)
    monkeypatch.setattr(module, "SETTLE_SECONDS", 60.0)
    world.status = None  # printer off
    run(poll_loop_once(driver, monkeypatch))
    world.status = slot_with("#FAFAFA")
    run(driver._poll())
    clock[0] += 59
    run(driver._poll())
    assert driver.health()["remembered_slot_spools"] == {"0-0": 9}
    clock[0] += 1
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {0: 9}


def test_box_missing_restarts_the_settle_time(world, clock, monkeypatch):
    driver = emptied_slot(world, clock)
    monkeypatch.setattr(module, "SETTLE_SECONDS", 60.0)
    clock[0] += 61  # long settled before the Box goes missing
    world.status = status(box=False)
    run(driver._poll())
    world.status = slot_with("#FAFAFA")
    run(driver._poll())
    assert driver.health()["remembered_slot_spools"] == {"0-0": 9}
    clock[0] += 60
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {0: 9}


def test_change_in_a_print_longer_than_the_watch_still_releases(world, clock):
    driver = emptied_slot(world, clock)
    world.status = slot_with("#F28636")
    run(driver._poll())
    world.status = slot_with("#111111")
    world.status["print_stats"]["state"] = "printing"
    run(driver._poll())
    clock[0] += module.RESTORE_WATCH_SECONDS + 60
    run(driver._poll())
    assert driver._assigned == {0: 9}
    world.status = slot_with("#111111")
    run(driver._poll())
    assert driver._assigned == {}


def test_change_reverted_during_the_print_keeps_the_spool(world, clock):
    driver = emptied_slot(world, clock)
    world.status = slot_with("#F28636")
    run(driver._poll())
    world.status = slot_with("#111111")
    world.status["print_stats"]["state"] = "printing"
    run(driver._poll())
    world.status = slot_with("#F28636")
    world.status["print_stats"]["state"] = "printing"
    run(driver._poll())
    clock[0] += module.RESTORE_WATCH_SECONDS
    world.status = slot_with("#111111")
    run(driver._poll())
    assert driver._assigned == {0: 9}


def test_failed_lookup_keeps_the_memory(world, clock):
    driver = emptied_slot(world, clock)

    async def broken(*_args):
        raise RuntimeError("database busy")

    driver._assigned_elsewhere = broken
    world.status = slot_with("#F28636")
    with pytest.raises(RuntimeError):
        run(driver._poll())
    assert driver.health()["remembered_slot_spools"] == {"0-0": 9}
    del driver._assigned_elsewhere  # back to the real lookup
    run(driver._poll())
    assert driver._assigned == {0: 9}


def test_assignment_during_the_lookup_wins(world, clock, monkeypatch):
    driver = emptied_slot(world, clock)

    async def assign_meanwhile(*_args):
        await driver.send_filament_to_tray(0, 0, {"color": "000000"}, spool_id=5)
        return False

    monkeypatch.setattr(driver, "_assigned_elsewhere", assign_meanwhile)
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {0: 5}
    assert driver.health()["remembered_slot_spools"] == {}


def test_klipper_shutdown_freezes_the_slots_and_restarts_the_settle_time(
    world, clock, monkeypatch
):
    """With the Box unpowered, Klipper shuts down and Moonraker serves stale data."""
    driver = emptied_slot(world, clock)
    events = len(world.events)
    monkeypatch.setattr(module, "SETTLE_SECONDS", 60.0)
    clock[0] += 61
    world.status = slot_with("#FAFAFA")
    world.status["webhooks"] = {"state": "shutdown"}
    clock[0] += module.RELEASE_AFTER_SECONDS
    run(driver._poll())
    assert len(world.events) == events
    world.status = slot_with("#FAFAFA")
    run(driver._poll())
    assert driver.health()["remembered_slot_spools"] == {"0-0": 9}
    clock[0] += 60
    world.status = slot_with("#F28636")
    run(driver._poll())
    assert driver._assigned == {0: 9}


def test_assigning_a_spool_sets_the_slot_on_the_printer(world):
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"material_type": "PLA", "color": "68724d"}, spool_id=7))
    assert world.scripts == [
        "UPDATE_FILAMENT_INFORMATION SLOT=1 COLOR='68724D' VENDOR='Bambu' FILAMENT='PLA'"
    ]
    assert driver.health()["last_printer_update"] == {
        "slot": "0-1", "spool_id": 7, "catalog": "built-in", "vendor": "Bambu",
        "filament": "PLA", "color": "68724D", "ok": True,
    }


def test_an_assignment_that_waited_for_a_setup_checks_for_a_print_again(world):
    driver = world.driver()
    run(driver._poll())

    async def go():
        await driver._slot_lock.acquire()  # a setup is running
        task = asyncio.create_task(
            driver.send_filament_to_tray(0, 1, {"material_type": "PLA", "color": "68724d"}, spool_id=7))
        for _ in range(50):
            await asyncio.sleep(0)
        world.status = status(state="printing", used=1.0, loaded="slot0")  # started meanwhile
        driver._slot_lock.release()
        await task

    run(go())
    assert not any(s.startswith("UPDATE_FILAMENT_INFORMATION") for s in world.scripts)
    assert driver.health()["last_printer_update"]["skipped"] == "printing"


def _printer_entry(vendor, kind):
    return {"type": kind, "filament_vendor": vendor, "filament_id": "QFX00"}


def test_the_printers_own_filament_list_is_used_when_it_has_one(world):
    world.filament_list = {
        "Generic PLA": _printer_entry("Generic", "PLA"),
        "Bambu Lab PLA Matte Dark": _printer_entry("Bambu Lab", "PLA"),
    }
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert "http://printer:7125/server/files/config/filament_custom/filament-0.4.json" in world.requests
    assert world.scripts == [
        "UPDATE_FILAMENT_INFORMATION SLOT=1 COLOR='68724D' VENDOR='Bambu Lab' FILAMENT='PLA Matte Dark'"
    ]
    health = driver.health()
    assert health["last_printer_update"]["catalog"] == "printer"
    assert health["filament_list_source"] == "printer"


def test_an_unreadable_printer_list_falls_back_to_the_built_in_one(world):
    world.filament_list = OSError("timed out")
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert world.scripts[-1].endswith("VENDOR='Bambu' FILAMENT='PLA'")
    assert driver.health()["last_printer_update"]["catalog"] == "built-in"


def test_the_filament_list_path_can_be_set_or_turned_off(world):
    driver = world.driver(printer_filament_list="/my/list.json")
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert "http://printer:7125/server/files/config/my/list.json" in world.requests
    world.requests.clear()
    for blank in ("", " "):
        driver = world.driver(printer_filament_list=blank)
        run(driver._poll())
        world.requests.clear()
        run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
        assert not any("/server/files/" in url for url in world.requests)
        assert driver.health()["filament_list_source"] == "built-in"


def test_no_printer_update_if_a_print_starts_while_matching(world):
    driver = world.driver()
    run(driver._poll())

    def start_print():
        driver._tracker._in_job = True

    world.during_list_fetch = start_print
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert world.scripts == []
    assert driver.health()["last_printer_update"]["skipped"] == "printing"


def test_no_printer_update_if_the_slot_is_reassigned_while_matching(world):
    driver = world.driver()
    run(driver._poll())
    world.during_list_fetch = lambda: driver._assigned.__setitem__(1, 8)
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert world.scripts == []
    assert driver.health()["last_printer_update"]["skipped"] == "slot reassigned"


def test_slot_on_a_second_box_uses_its_global_number(world):
    world.objects = [f"box_stepper slot{slot}" for slot in range(8)]
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(1, 2, {"color": "FFFFFF"}, spool_id=7))
    assert world.scripts[0].startswith("UPDATE_FILAMENT_INFORMATION SLOT=6 ")


def test_printer_update_can_be_turned_off(world):
    driver = world.driver(update_printer_slots=False)
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert world.scripts == []
    assert driver._assigned == {1: 7}


def test_no_printer_update_during_a_print(world):
    driver = world.driver()
    world.status = status(state="printing", used=10.0, loaded="slot0")
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert world.scripts == []
    assert driver.health()["last_printer_update"]["skipped"] == "printing"


@pytest.mark.parametrize("color", ["", "FFF", "zzzzzz"])
def test_no_printer_update_without_a_colour(world, color):
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": color}, spool_id=7))
    assert world.scripts == []


def test_material_the_printer_lacks_is_left_alone(world):
    world.spool = SimpleNamespace(id=7, filament=SimpleNamespace(
        manufacturer=None, designation="Natural", material_type="PVA"))
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "FFFFFF"}, spool_id=7))
    assert world.scripts == []
    assert driver.health()["last_printer_update"]["skipped"] == "material not on the printer"


def test_failed_printer_update_keeps_the_assignment(world):
    driver = world.driver()
    run(driver._poll())
    world.fail_post = True
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert driver._assigned == {1: 7}
    assert driver.health()["last_printer_update"]["error"] == "printer off"


# ---------------------------------------------------------------------- #
# Adding your filaments to the printer's list                             #
# ---------------------------------------------------------------------- #

SYNC_LIST = {
    "Generic PLA": {"type": "PLA", "filament_id": "QFA90", "filament_vendor": "Generic",
                    "nozzle_temperature": [190, 240]},
    "Generic PETG": {"type": "PETG", "filament_id": "QFG90", "filament_vendor": "Generic",
                     "nozzle_temperature": [220, 270]},
    "Elegoo PETG": {"type": "PETG", "filament_id": "QFL44", "filament_vendor": "Elegoo",
                    "nozzle_temperature": [220, 270]},
}


def syncing(world, monkeypatch, owned, **config):
    from qidi_box.sync import Owned

    monkeypatch.setattr(module.asyncio, "sleep", _no_sleep)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    driver = world.driver(sync_filaments=True, **config)

    async def owned_filaments():
        return [Owned(*item) for item in owned]

    driver._owned_filaments = owned_filaments
    return driver


async def _no_sleep(_seconds):
    return None


def test_sync_is_off_unless_turned_on(world, monkeypatch):
    syncing(world, monkeypatch, [])
    driver = world.driver()
    assert driver.health()["sync_filaments"] is False
    run(driver._poll())
    run(driver._maybe_sync())
    assert world.uploads == {} and world.restarted == []
    assert driver.health()["last_filament_sync"] is None


def test_sync_adds_missing_filaments_and_reloads_the_printer(world, monkeypatch):
    driver = syncing(world, monkeypatch, [
        ("ELEGOO", "Translucent Blue", "PETG", 230, 250),
        ("ELEGOO", "Grey", "PETG", None, None),
    ])
    run(driver._poll())
    run(driver._maybe_sync())
    assert world.uploads["filament_custom/filament-0.4.previous.json"] == SYNC_LIST
    written = world.uploads["filament_custom/filament-0.4.json"]
    assert written["Elegoo PETG Translucent"]["filament_id"] == "QFL72"
    assert written["Elegoo PETG Translucent"]["nozzle_temperature"] == [230, 250]
    assert world.restarted == ["qidi-client", "klipper"]
    assert sync_present(driver) == [{"filament": "ELEGOO Grey", "as": "Elegoo PETG"}]
    sync = driver.health()["last_filament_sync"]
    assert sync["result"] == "added"
    assert sync["added"] == [{"filament": "Elegoo PETG Translucent", "id": "QFL72",
                              "from": "ELEGOO Translucent Blue"}]
    assert sync["klipper_restarted"] and sync["touchscreen_restarted"]
    # Then nothing more to do until the next check.
    world.restarted.clear()
    run(driver._maybe_sync())
    assert world.restarted == []
    driver._next_sync = 0.0
    run(driver._maybe_sync())
    assert world.restarted == []
    assert driver.health()["last_filament_sync"]["result"] == "up to date"


def test_sync_waits_while_printing(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    world.status = status(state="printing", used=10.0, loaded="slot0")
    run(driver._poll())
    run(driver._maybe_sync())
    assert world.uploads == {} and world.restarted == []
    assert driver._next_sync > 0


def test_sync_doesnt_restart_klipper_if_a_print_starts_meanwhile(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    run(driver._poll())
    owned = driver._owned_filaments

    async def starts_printing():
        driver._tracker._in_job = True
        return await owned()

    driver._owned_filaments = starts_printing
    run(driver._maybe_sync())
    assert world.uploads == {} and world.restarted == []
    assert driver.health()["last_filament_sync"]["result"] == "printer busy, will retry"


def test_sync_without_a_list_copy(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    world.filament_list = None
    run(driver._poll())
    run(driver._maybe_sync())
    assert world.uploads == {}
    assert driver.health()["last_filament_sync"]["result"] == "no filament list copy on the printer"


def test_sync_goes_on_if_the_touchscreen_cant_be_restarted(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    world.fail_touchscreen = True
    run(driver._poll())
    run(driver._maybe_sync())
    assert world.service_posts == ["qidi-client"]  # asked, and refused
    sync = driver.health()["last_filament_sync"]
    assert sync["result"] == "added" and sync["klipper_restarted"]
    assert sync["touchscreen_restarted"] is False and sync["touchscreen_restart_owed"] is True
    # Klipper is done; the touchscreen stays owed, and is restarted at the next check.
    assert driver.health()["restarts_owed"] == {"reload": ["touchscreen"]}
    world.fail_touchscreen = False
    world.restarted.clear()
    driver._next_sync = 0.0
    run(driver._maybe_sync())
    assert world.restarted == ["qidi-client"]
    assert driver.health()["filament_reload_pending"] is False
    assert driver.health()["restarts_owed"] is None


def sync_present(driver):
    return driver.health()["last_filament_sync"]["present"]


def test_sync_waits_for_klipper_to_be_ready(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    world.info_states = ["startup", "startup", "startup"]
    run(driver._poll())
    run(driver._maybe_sync())
    assert world.info_calls == 4
    assert driver.health()["last_filament_sync"]["klipper_restarted"] is True


def test_a_failed_reload_is_retried_with_nothing_new_to_add(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    world.fail_klipper_restart = True
    run(driver._poll())
    run(driver._maybe_sync())
    sync = driver.health()["last_filament_sync"]
    assert sync["result"] == "written, Klipper restart failed, will retry"
    assert driver.health()["filament_reload_pending"] is True
    assert driver._next_sync - module.time.monotonic() <= module.SYNC_RETRY_SECONDS
    # Next check: the list is up to date, but Klipper still has to load it.
    world.fail_klipper_restart = False
    world.restarted.clear()
    driver._next_sync = 0.0
    run(driver._maybe_sync())
    sync = driver.health()["last_filament_sync"]
    assert sync["added"] == [] and sync["result"] == "reloading"
    assert world.restarted == ["klipper"]  # the touchscreen was done the first time
    assert driver.health()["filament_reload_pending"] is False


def test_a_klipper_that_never_comes_back_is_retried(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])

    async def slow_sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(module.asyncio, "sleep", slow_sleep)
    world.info_states = ["startup"] * 1000
    run(driver._poll())
    run(driver._maybe_sync())
    assert driver.health()["last_filament_sync"]["klipper_restarted"] is False
    assert driver.health()["filament_reload_pending"] is True


def test_no_klipper_restart_if_a_print_started_since_the_last_poll(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    run(driver._poll())
    # Started after the poll: only a fresh query of the printer shows it.
    world.status = status(state="printing", used=1.0, loaded="slot0")
    run(driver._maybe_sync())
    assert world.uploads == {} and world.restarted == []
    assert driver.health()["last_filament_sync"]["result"] == "printer busy, will retry"


def test_klipper_restart_waits_if_a_print_starts_after_the_write(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    run(driver._poll())
    upload = driver._upload

    async def print_starts(folder, name, data):
        await upload(folder, name, data)
        if name == "filament-0.4.json":
            world.status = status(state="printing", used=1.0, loaded="slot0")

    driver._upload = print_starts
    run(driver._maybe_sync())
    assert world.restarted == []  # neither Klipper nor the touchscreen
    sync = driver.health()["last_filament_sync"]
    assert sync["result"] == "written, restarts wait for the print"
    assert driver.health()["filament_reload_pending"] is True


def test_no_klipper_restart_if_a_print_starts_while_waiting_for_klipper(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    run(driver._poll())
    wait = driver._klipper_takes_commands

    async def print_starts():
        await wait()
        # Started from the touchscreen while Klipper was still busy.
        world.status = status(state="printing", used=1.0, loaded="slot0")

    driver._klipper_takes_commands = print_starts
    run(driver._maybe_sync())
    assert "klipper" not in world.restarted
    sync = driver.health()["last_filament_sync"]
    assert sync["result"] == "written, Klipper restart waits for the print"
    assert driver.health()["filament_reload_pending"] is True


def test_an_edit_made_during_the_sync_is_kept(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    run(driver._poll())
    owned = driver._owned_filaments

    async def someone_edits():
        world.filament_list = {**world.filament_list, "Elegoo PLA": {
            "type": "PLA", "filament_id": "QFL72", "filament_vendor": "Elegoo"}}
        return await owned()

    driver._owned_filaments = someone_edits
    run(driver._maybe_sync())
    written = world.uploads["filament_custom/filament-0.4.json"]
    assert written["Elegoo PLA"]["filament_id"] == "QFL72"
    assert written["Elegoo PETG Translucent"]["filament_id"] == "QFL73"
    assert "Elegoo PLA" in world.uploads["filament_custom/filament-0.4.previous.json"]


def test_a_failed_sync_is_retried_soon(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])

    async def broken():
        raise OSError("database busy")

    async def stop(_seconds):
        raise asyncio.CancelledError

    driver._owned_filaments = broken
    driver._running = True
    monkeypatch.setattr(module.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        run(driver._run())
    sync = driver.health()["last_filament_sync"]
    assert sync["result"] == "failed" and sync["error"] == "database busy"
    assert driver._next_sync - module.time.monotonic() <= module.SYNC_RETRY_SECONDS


def test_sync_with_no_list_path_does_nothing(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")],
                     printer_filament_list="")
    run(driver._poll())
    run(driver._maybe_sync())
    assert world.uploads == {} and driver.health()["last_filament_sync"] is None


def test_the_button_shows_only_with_sync_on(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])
    [button] = driver.health()["sync_actions"]
    assert button["action"] == "sync_filaments_now" and button["label"] == "Sync filaments now"
    assert callable(getattr(driver, button["action"]))
    assert world.driver().health()["sync_actions"] == []
    assert world.driver(sync_filaments=True, printer_filament_list="").health()["sync_actions"] == []


def test_the_button_syncs_straight_away(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    driver._connected = True
    run(driver._poll())
    driver._next_sync = module.time.monotonic() + 1000  # the timed check isn't due
    record = run(driver.sync_filaments_now())
    assert record["result"] == "added"
    assert world.restarted == ["qidi-client", "klipper"]
    # Again, with nothing new: silent success.
    assert run(driver.sync_filaments_now())["result"] == "up to date"


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (lambda d, w: setattr(d, "_sync", False), "Turn on"),
        (lambda d, w: setattr(d, "_connected", False), "isn't connected"),
        (lambda d, w: setattr(d._tracker, "_in_job", True), "busy"),
        (lambda d, w: setattr(w, "filament_list", None), "no filament list copy"),
        (lambda d, w: setattr(w, "fail_klipper_restart", True), "Klipper restart failed"),
        (lambda d, w: setattr(w, "fail_touchscreen", True), "touchscreen couldn't be restarted"),
        # Started after the last poll: only the fresh check sees it.
        (lambda d, w: setattr(w, "status", status(state="printing", used=1.0, loaded="slot0")),
         "busy"),
    ],
)
def test_the_button_reports_what_stopped_it(world, monkeypatch, setup, message):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    driver._connected = True
    run(driver._poll())
    setup(driver, world)
    with pytest.raises(RuntimeError, match=message):
        run(driver.sync_filaments_now())


def test_the_button_reports_a_failed_request(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    run(driver._poll())

    async def broken():
        raise OSError("database busy")

    driver._owned_filaments = broken
    with pytest.raises(OSError, match="database busy"):
        run(driver.sync_filaments_now())
    assert driver.health()["last_filament_sync"]["result"] == "failed"
    assert driver._next_sync - module.time.monotonic() <= module.SYNC_RETRY_SECONDS


def test_the_button_waits_for_a_running_check(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    run(driver._poll())
    order = []
    owned = driver._owned_filaments

    async def slow_owned():
        order.append("start")
        loop = asyncio.get_running_loop()
        tick = loop.create_future()
        loop.call_soon(tick.set_result, None)
        await tick  # let the other caller run, if the lock allowed it
        order.append("end")
        return await owned()

    driver._owned_filaments = slow_owned

    async def both():
        driver._next_sync = 0.0
        await asyncio.gather(driver._sync_safely(), driver.sync_filaments_now())

    run(both())
    assert order == ["start", "end", "start", "end"]


def test_a_long_sync_carries_on_after_the_button_returns(world, monkeypatch):
    monkeypatch.setattr(module, "BUTTON_WAIT_SECONDS", 0)
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    driver._connected = True
    run(driver._poll())
    driver._next_sync = module.time.monotonic() + 1000
    owned = driver._owned_filaments

    async def press():
        release = asyncio.Event()

        async def slow_owned():
            await release.wait()
            return await owned()

        driver._owned_filaments = slow_owned
        answer = await driver.sync_filaments_now()
        # A second click while it runs is refused.
        with pytest.raises(RuntimeError, match="already running"):
            await driver.sync_filaments_now()
        release.set()
        return answer, await driver._sync_task

    answer, record = run(press())
    assert answer == {"result": "running", "detail": "see last_filament_sync"}
    assert record["result"] == "added" and record["asked_for"] is True
    assert "running" not in record  # finished
    assert driver.health()["last_filament_sync"]["result"] == "added"
    assert world.restarted == ["qidi-client", "klipper"]


def test_a_sync_that_fails_after_the_button_returns_is_recorded(world, monkeypatch):
    monkeypatch.setattr(module, "BUTTON_WAIT_SECONDS", 0)
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    run(driver._poll())

    async def press():
        release = asyncio.Event()

        async def broken():
            await release.wait()
            raise OSError("database busy")

        driver._owned_filaments = broken
        answer = await driver.sync_filaments_now()
        release.set()
        with contextlib.suppress(OSError):
            await driver._sync_task
        return answer

    assert run(press())["result"] == "running"
    assert driver.health()["last_filament_sync"]["result"] == "failed"


def test_stopping_the_driver_ends_a_running_sync(world, monkeypatch):
    monkeypatch.setattr(module, "BUTTON_WAIT_SECONDS", 0)
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    run(driver._poll())

    async def press():
        async def stuck():
            await asyncio.Event().wait()

        driver._owned_filaments = stuck
        await driver.sync_filaments_now()
        driver._client = None  # the fake client has nothing to close
        await driver.stop()
        return driver._sync_task

    assert run(press()).cancelled()


def test_a_sync_that_finds_the_printer_busy_after_the_button_returns_is_recorded(world, monkeypatch):
    monkeypatch.setattr(module, "BUTTON_WAIT_SECONDS", 0)
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    run(driver._poll())
    before = driver.health()["last_filament_sync"]

    async def press():
        release = asyncio.Event()
        real = driver._sync_safely

        async def late(force=False):
            await release.wait()
            # A print started between the click and the check.
            driver._tracker._in_job = True
            return await real(force)

        driver._sync_safely = late
        answer = await driver.sync_filaments_now()
        release.set()
        await driver._sync_task
        return answer

    assert run(press())["result"] == "running"
    record = driver.health()["last_filament_sync"]
    assert record is not before
    assert record["result"] == "printer busy, will retry" and record["asked_for"] is True


def test_a_stopped_sync_says_so(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    driver._connected = True
    run(driver._poll())

    async def go():
        started = asyncio.Event()

        async def stuck():
            started.set()
            await asyncio.Event().wait()

        driver._owned_filaments = stuck
        task = asyncio.create_task(driver._sync_safely(force=True))
        await started.wait()
        assert driver._last_sync["running"] is True
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    run(go())
    record = driver.health()["last_filament_sync"]
    assert record["result"] == "stopped before it finished" and "running" not in record


def test_the_button_is_busy_with_nothing_to_add_when_a_print_just_started(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    run(driver._poll())
    world.status = status(state="printing", used=1.0, loaded="slot0")
    with pytest.raises(RuntimeError, match="busy"):
        run(driver.sync_filaments_now())


def test_a_pending_reload_waits_for_a_print_that_just_started(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    driver._reload_pending = True
    run(driver._poll())
    world.status = status(state="printing", used=1.0, loaded="slot0")
    driver._next_sync = 0.0
    run(driver._sync_safely())
    assert world.restarted == [] and world.service_posts == []
    assert driver.health()["filament_reload_pending"] is True


def test_the_button_never_reports_an_earlier_result(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    run(driver._poll())
    assert run(driver.sync_filaments_now())["result"] == "up to date"
    # Idle when clicked, busy by the time the button's own check runs (as after
    # waiting for a timed check): the earlier "up to date" must not be reported.
    answers = iter([True, False])
    driver._idle = lambda: next(answers)
    with pytest.raises(RuntimeError, match="busy"):
        run(driver.sync_filaments_now())


# ---------------------------------------------------------------------- #
# Is the printer using the list copy?                                     #
# ---------------------------------------------------------------------- #

def with_added_filament(world):
    """Slot 0 holds an added filament (Elegoo PETG), as the Box reports it."""
    data = status(empty=())
    data["box_extras"]["boxes"][0]["filament_info"][0].update(
        vendor_str="Elegoo", filament_str="PETG", color_rgb_str=["#047FD5"])
    world.status = data


def linked_world(world, monkeypatch, clock, owned=()):
    driver = syncing(world, monkeypatch, list(owned))
    driver._connected = True
    with_added_filament(world)
    run(driver._poll())
    return driver


PROBE = "UPDATE_FILAMENT_INFORMATION SLOT=0 COLOR='047FD5' VENDOR='Elegoo' FILAMENT='PETG'"


def test_the_link_is_confirmed_by_resending_a_slots_added_filament(world, monkeypatch, clock):
    driver = linked_world(world, monkeypatch, clock)
    run(driver._sync_safely())
    assert world.scripts == [PROBE]
    link = driver.health()["filament_list_link"]
    assert link["state"] == "linked" and "Elegoo PETG in Box 1 Slot A" in link["detail"]
    # The firmware fingerprint is stored next to the list as the baseline.
    assert world.uploads["filament_custom/filaman-qidi-box.json"] == {"firmware": {
        "mcu": "02.01.01.09", ".moonraker.conf.bkp": 1795000000}}
    # Not tested again until something calls for it.
    world.scripts.clear()
    driver._next_sync = 0.0
    run(driver._sync_safely())
    assert PROBE not in world.scripts


def test_a_refused_probe_pauses_the_sync(world, monkeypatch, clock):
    driver = linked_world(world, monkeypatch, clock, [("ELEGOO", "Translucent Blue", "PETG")])
    world.refuse = {"Elegoo PETG"}
    run(driver._sync_safely())
    assert driver.health()["filament_list_link"]["state"] == "not linked"
    sync = driver.health()["last_filament_sync"]
    assert sync["result"].startswith("paused: the printer isn't using the filament list copy")
    assert world.uploads.get("filament_custom/filament-0.4.json") is None and world.restarted == []
    with pytest.raises(RuntimeError, match="isn't using the filament list copy"):
        run(driver.sync_filaments_now())


def test_a_broken_link_is_noticed_once_it_is_redone(world, monkeypatch, clock):
    driver = linked_world(world, monkeypatch, clock)
    world.refuse = {"Elegoo PETG"}
    run(driver._sync_safely())
    assert driver._list_linked is False
    world.refuse = set()  # the setup was redone
    world.scripts.clear()
    clock[0] += module.SYNC_SECONDS
    run(driver._sync_safely())
    assert world.scripts[0] == PROBE
    assert driver.health()["filament_list_link"]["state"] == "linked"


def test_the_button_rechecks_a_broken_link_first(world, monkeypatch, clock):
    driver = linked_world(world, monkeypatch, clock)
    world.refuse = {"Elegoo PETG"}
    run(driver._sync_safely())
    world.refuse = set()
    assert run(driver.sync_filaments_now())["result"] == "up to date"
    assert driver._list_linked is True


def test_no_probe_without_an_added_filament_in_a_slot(world, monkeypatch, clock):
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    world.status = status(empty=())
    run(driver._poll())
    run(driver._sync_safely())
    assert world.scripts == []
    assert driver.health()["filament_list_link"]["state"] == "unverified"


def test_no_probe_until_the_box_has_settled(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    with_added_filament(world)
    run(driver._poll())
    run(driver._sync_safely())
    assert world.scripts == [] and driver.health()["filament_list_link"] is None


def test_a_firmware_change_shows_until_the_link_is_confirmed(world, monkeypatch, clock):
    world.uploads["filament_custom/filaman-qidi-box.json"] = {"firmware": {
        "mcu": "02.01.01.08", ".moonraker.conf.bkp": 1790000000}}
    driver = linked_world(world, monkeypatch, clock)
    world.refuse = {"Elegoo PETG"}
    run(driver._sync_safely())
    firmware = driver.health()["firmware"]
    assert firmware["changed_from"] == {"mcu": "02.01.01.08", ".moonraker.conf.bkp": 1790000000}
    assert firmware["fingerprint"]["mcu"] == "02.01.01.09"
    # Relinked: confirmed, and the new firmware becomes the baseline.
    world.refuse = set()
    clock[0] += module.SYNC_SECONDS
    run(driver._sync_safely())
    assert driver.health()["firmware"]["changed_from"] is None
    assert world.uploads["filament_custom/filaman-qidi-box.json"]["firmware"]["mcu"] == "02.01.01.09"


def test_an_unchanged_firmware_still_gets_a_link_check(world, monkeypatch, clock):
    world.uploads["filament_custom/filaman-qidi-box.json"] = {"firmware": {
        "mcu": "02.01.01.09", ".moonraker.conf.bkp": 1795000000}}
    driver = linked_world(world, monkeypatch, clock)
    run(driver._sync_safely())
    assert driver.health()["firmware"]["changed_from"] is None
    assert world.scripts == [PROBE]


def test_a_refused_assignment_falls_back_to_the_stock_list(world, monkeypatch):
    world.filament_list = {
        "Generic PLA": {"type": "PLA", "filament_vendor": "Generic", "filament_id": "QFA90"},
        "Bambu PLA Matte": {"type": "PLA", "filament_vendor": "Bambu", "filament_id": "QFL33"},
    }
    world.refuse = {"Bambu PLA Matte"}
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert world.scripts == [
        "UPDATE_FILAMENT_INFORMATION SLOT=1 COLOR='68724D' VENDOR='Bambu' FILAMENT='PLA Matte'",
        "UPDATE_FILAMENT_INFORMATION SLOT=1 COLOR='68724D' VENDOR='Bambu' FILAMENT='PLA'",
    ]
    update = driver.health()["last_printer_update"]
    assert update["refused"] == "Bambu PLA Matte" and update["filament"] == "PLA" and update["ok"]
    assert driver.health()["filament_list_link"]["state"] == "not linked"
    # Later assignments go straight to the stock list.
    world.scripts.clear()
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert world.scripts == [
        "UPDATE_FILAMENT_INFORMATION SLOT=1 COLOR='68724D' VENDOR='Bambu' FILAMENT='PLA'"]
    assert driver.health()["last_printer_update"]["catalog"] == "built-in (printer isn't using the copy)"


def test_an_accepted_added_filament_confirms_the_link(world):
    world.filament_list = {
        "Bambu PLA Matte": {"type": "PLA", "filament_vendor": "Bambu", "filament_id": "QFL33"}}
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert driver.health()["filament_list_link"]["state"] == "linked"


def test_a_refused_stock_filament_doesnt_blame_the_link(world):
    world.refuse = {"Bambu PLA"}
    driver = world.driver()
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    update = driver.health()["last_printer_update"]
    assert update["error"] == "the printer refused the filament"
    assert driver.health()["filament_list_link"] is None


def test_the_probe_never_sends_unsafe_details(world, monkeypatch, clock):
    driver = linked_world(world, monkeypatch, clock)
    world.status["box_extras"]["boxes"][0]["filament_info"][0]["vendor_str"] = "Ev'il"
    run(driver._sync_safely())
    assert world.scripts == []
    with pytest.raises(ValueError):
        run(driver._set_slot(0, "047FD5", "Elegoo", "PETG\nM112"))
    with pytest.raises(ValueError):
        run(driver._set_slot(0, "04'FD5", "Elegoo", "PETG"))


def test_the_state_file_is_never_the_list(world):
    driver = world.driver(printer_filament_list="lists/filaman-qidi-box.json")
    assert driver._state_path() == ("lists", "filaman-qidi-box.state.json")
    assert world.driver()._state_path() == ("filament_custom", "filaman-qidi-box.json")


def test_sync_stops_if_an_assignment_breaks_the_link_meanwhile(world, monkeypatch, clock):
    driver = linked_world(world, monkeypatch, clock, [("ELEGOO", "Translucent Blue", "PETG")])
    run(driver._sync_safely())  # link confirmed; the sync then adds the filament
    world.uploads.pop("filament_custom/filament-0.4.json", None)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    owned = driver._owned_filaments

    async def link_breaks():
        driver._link_broken("the printer refused Elegoo PETG")
        return await owned()

    driver._owned_filaments = link_breaks
    world.restarted.clear()
    driver._next_sync = 0.0
    run(driver._sync_safely())
    assert "filament_custom/filament-0.4.json" not in world.uploads and world.restarted == []
    assert driver.health()["last_filament_sync"]["result"].startswith("paused")


def test_slot_commands_hold_the_slot_lock(world):
    world.filament_list = {
        "Bambu PLA Matte": {"type": "PLA", "filament_vendor": "Bambu", "filament_id": "QFL33"}}
    driver = world.driver()
    run(driver._poll())
    held = []
    send = driver._set_slot

    async def watching(*args):
        held.append(driver._slot_lock.locked())
        return await send(*args)

    driver._set_slot = watching
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert held == [True]


def test_the_probe_reads_the_slot_fresh(world, monkeypatch, clock):
    driver = linked_world(world, monkeypatch, clock)
    # Since the last poll the slot was set to a stock filament.
    world.status = status(empty=())
    run(driver._sync_safely())
    assert world.scripts == []


def test_empty_slots_are_never_probed(world, monkeypatch, clock):
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    with_added_filament(world)
    world.status["box_stepper slot0"]["runout_button"] = 1  # empty, details left over
    run(driver._poll())
    run(driver._sync_safely())
    assert world.scripts == []
    assert driver.health()["filament_list_link"]["state"] == "unverified"


def test_the_firmware_is_checked_again_later(world, monkeypatch, clock):
    driver = linked_world(world, monkeypatch, clock)
    run(driver._sync_safely())
    assert driver.health()["firmware"]["changed_from"] is None
    world.mcu_version = "02.01.02.00"  # updated while FilaMan kept running
    world.refuse = {"Elegoo PETG"}
    clock[0] += module.SYNC_SECONDS
    run(driver._sync_safely())
    assert driver.health()["firmware"]["changed_from"]["mcu"] == "02.01.01.09"
    assert driver.health()["filament_list_link"]["state"] == "not linked"


def test_nothing_is_written_to_the_printer_with_the_default_settings(world, clock):
    driver = world.driver()
    for _ in range(3):
        run(driver._poll())
        run(driver._sync_safely())
        clock[0] += module.SYNC_SECONDS + 1
    assert world.uploads == {} and world.scripts == [] and world.restarted == []
    # A list copy added by hand is picked up at the next check.
    world.filament_list = {"Elegoo PLA": {"type": "PLA", "filament_id": "QFL40", "filament_vendor": "Elegoo"}}
    run(driver._sync_safely())
    assert any(path.endswith(module.STATE_FILE) for path in world.uploads)


def test_a_failed_firmware_check_is_retried(world, monkeypatch, clock):
    driver = linked_world(world, monkeypatch, clock)
    world.fail_directory = True
    run(driver._sync_safely())
    assert driver.health()["firmware"] is None
    world.fail_directory = False
    clock[0] += 1
    run(driver._sync_safely())
    assert driver.health()["firmware"]["fingerprint"]["mcu"] == "02.01.01.09"


def test_new_firmware_pauses_the_sync_until_the_link_is_confirmed(world, monkeypatch, clock):
    world.uploads["filament_custom/filaman-qidi-box.json"] = {"firmware": {"mcu": "old"}}
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    driver._connected = True
    world.status = status(empty=())  # nothing to probe with
    run(driver._poll())
    run(driver._sync_safely())
    assert driver.health()["filament_list_link"]["state"] == "unverified"
    sync = driver.health()["last_filament_sync"]
    assert sync["result"] == ("paused: the printer's firmware changed and the filament "
                              "list link isn't confirmed yet")
    assert "filament_custom/filament-0.4.json" not in world.uploads


def test_an_unverified_link_is_tested_again(world, monkeypatch, clock):
    driver = syncing(world, monkeypatch, [])
    driver._connected = True
    world.status = status(empty=())
    run(driver._poll())
    run(driver._sync_safely())
    assert driver.health()["filament_list_link"]["state"] == "unverified"
    with_added_filament(world)  # an added filament is loaded later
    run(driver._poll())
    clock[0] += module.SYNC_SECONDS
    run(driver._sync_safely())
    assert world.scripts == [PROBE]
    assert driver.health()["filament_list_link"]["state"] == "linked"


def test_the_new_baseline_is_saved_before_the_change_is_cleared(world, monkeypatch, clock):
    world.uploads["filament_custom/filaman-qidi-box.json"] = {"firmware": {"mcu": "old"}}
    world.fail_state_upload = True
    driver = linked_world(world, monkeypatch, clock)
    run(driver._sync_safely())
    link = driver.health()["filament_list_link"]
    assert link["state"] != "linked" and link["error"] == "HTTP 500"
    assert driver._list_linked is None
    assert driver.health()["firmware"]["changed_from"] == {"mcu": "old"}
    assert driver.health()["last_filament_sync"]["result"].startswith("paused: the printer's firmware")
    world.fail_state_upload = False
    clock[0] += module.SYNC_SECONDS
    run(driver._sync_safely())
    assert driver.health()["firmware"]["changed_from"] is None
    assert world.uploads["filament_custom/filaman-qidi-box.json"]["firmware"]["mcu"] == "02.01.01.09"


# ---------------------------------------------------------------------- #
# Setting up and repairing the printer                                    #
# ---------------------------------------------------------------------- #

SETUP_FILES = ["klipper-macros-qd/zz_filaman_setup.cfg", "filament_custom/filaman-setup.sh",
               "filament_custom/filaman-setup.txt", "filament_custom/filaman-setup.txt.asvc",
               "filament_custom/filaman-setup.txt.linked"]


def setting_up(world, monkeypatch, clock, auto_setup=True, added=False):
    """A connected, idle printer with no list copy yet (unless the world says otherwise)."""
    config = {} if auto_setup is None else {"auto_setup": auto_setup}
    driver = syncing(world, monkeypatch, [], **config)
    world.filament_list = None
    driver._connected = True
    if added:
        with_added_filament(world)
    run(driver._poll())
    return driver


def shell_runs(world):
    return [s for s in world.scripts if s.startswith("RUN_SHELL_COMMAND")]


def test_auto_setup_is_off_by_default_and_its_button_shows_only_when_on(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock, auto_setup=None)
    run(driver._sync_safely())
    assert shell_runs(world) == [] and world.restarted == []
    health = driver.health()
    assert health["auto_setup"] is False and health["last_printer_setup"] is None
    assert [a["action"] for a in health["sync_actions"]] == ["sync_filaments_now"]
    with pytest.raises(RuntimeError, match="Set up and repair the printer automatically"):
        run(driver.set_up_printer())
    on = world.driver(auto_setup=True)
    assert [a["action"] for a in on.health()["sync_actions"]] == ["set_up_printer"]
    assert world.driver(auto_setup=True, printer_filament_list="").health()["sync_actions"] == []


def test_a_printer_without_the_list_copy_is_set_up(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())

    assert shell_runs(world) == ["RUN_SHELL_COMMAND CMD=filaman_setup"]
    # The script and the command it runs, with absolute paths from Moonraker's roots.
    root = "/home/mks/printer_data/config"
    assert ("filament_custom/filaman-setup.sh", module.printer_setup.SCRIPT) in world.history
    macro = next(t for t in world.history if t[0] == "klipper-macros-qd/zz_filaman_setup.cfg")[1]
    assert f"command: bash {root}/filament_custom/filaman-setup.sh {root}/filament_custom/filament-0.4.json " \
           f"{root}/filament_custom/filaman-setup.txt /home/mks/printer_data/moonraker.asvc " \
           "/home/qidi/QIDI_Client/resource/filament_config/filament-0.4.json" in macro
    # Everything it wrote is deleted again; Klipper loads the command, then unloads
    # it; Moonraker restarts to read moonraker.asvc.
    assert all(path in world.deleted for path in SETUP_FILES)
    assert not any(path in world.uploads for path in SETUP_FILES)
    assert world.restarted == ["klipper", "klipper", "moonraker"]
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "done" and setup["linked"] == "added" and setup["kept"] == 2
    assert setup["reason"] == "no filament list copy on the printer" and setup["cleaned_up"] is True
    assert driver.health()["filament_list_link"]["state"] == "linked"
    # The sync then ran on the new copy in the same check.
    assert driver.health()["last_filament_sync"]["result"] == "up to date"


def test_a_broken_link_is_repaired(world, monkeypatch, clock):
    world.shell_result = "ok linked=added asvc=present touchscreen=restarted kept=5"
    driver = setting_up(world, monkeypatch, clock, added=True)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    world.refuse = {"Elegoo PETG"}
    run(driver._sync_safely())

    assert world.scripts[:2] == [PROBE, "RUN_SHELL_COMMAND CMD=filaman_setup"]
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "done" and setup["reason"] == "the printer refused an added filament"
    # moonraker.asvc already listed the touchscreen: no Moonraker restart.
    assert world.restarted == ["klipper", "klipper"]
    assert driver.health()["filament_list_link"]["detail"] == "the setup linked the printer's list"


def test_nothing_is_done_while_the_link_works(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock, added=True)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    run(driver._sync_safely())
    assert driver.health()["filament_list_link"]["state"] == "linked"
    assert shell_runs(world) == [] and driver.health()["last_printer_setup"] is None


def test_new_firmware_that_cant_be_probed_is_checked_by_the_setup(world, monkeypatch, clock):
    world.shell_result = "ok linked=present asvc=present touchscreen=unchanged kept=0"
    driver = setting_up(world, monkeypatch, clock)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    world.uploads["filament_custom/filaman-qidi-box.json"] = {"firmware": {"mcu": "02.01.01.01"}}
    run(driver._sync_safely())

    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "done" and setup["reason"] == "the printer's firmware changed"
    assert driver.health()["filament_list_link"]["detail"] == "the setup found the printer's list linked"
    # The new firmware is the baseline now, and the sync isn't paused.
    assert world.uploads["filament_custom/filaman-qidi-box.json"]["firmware"]["mcu"] == "02.01.01.09"
    assert driver.health()["firmware"]["changed_from"] is None


def test_a_late_setup_command_is_waited_for_not_resent(world, monkeypatch, clock):
    world.shell = "late 30"  # its answer shows up a minute after the request returned
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    assert len(shell_runs(world)) == 1
    assert driver.health()["last_printer_setup"]["result"] == "done"


def test_a_lost_setup_command_is_resent(world, monkeypatch, clock):
    world.shell = "lost 2"
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    assert len(shell_runs(world)) == 3
    assert driver.health()["last_printer_setup"]["result"] == "done"


@pytest.mark.parametrize(("shell", "error"), [
    ("never", "the printer didn't run the setup command"),
    ("unknown", "Klipper doesn't know RUN_SHELL_COMMAND"),
    ("error", "no touchscreen filament list"),
])
def test_a_failed_setup_is_cleaned_up_and_waits_before_the_next(world, monkeypatch, clock, shell, error):
    world.shell = shell
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())

    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "failed" and setup["error"] == error
    assert all(path in world.deleted for path in SETUP_FILES)
    assert world.restarted == ["klipper", "klipper"]
    # No automatic retry for hours...
    runs = world.shell_runs
    clock[0] += module.SYNC_SECONDS + 1
    run(driver._poll())
    run(driver._sync_safely())
    assert world.shell_runs == runs
    # ...then it's tried again.
    clock[0] += module.SETUP_RETRY_SECONDS
    world.shell = "ok"
    run(driver._poll())
    run(driver._sync_safely())
    assert driver.health()["last_printer_setup"]["result"] == "done"


def test_the_button_runs_the_setup_straight_away_and_raises_failures(world, monkeypatch, clock):
    world.macro_folder = False
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "unsupported" and "klipper-macros-qd" in setup["error"]
    # Nothing was written or restarted on a printer it can't set up.
    assert world.restarted == [] and world.deleted == []
    with pytest.raises(RuntimeError, match="Printer setup: .*klipper-macros-qd"):
        run(driver.set_up_printer())
    world.macro_folder = True
    record = run(driver.set_up_printer())
    assert record["result"] == "done" and record["reason"] == "asked for"


def test_a_long_setup_carries_on_after_the_button_returns(world, monkeypatch, clock):
    # The clock fixture stops asyncio's timers too: the button doesn't wait at all.
    monkeypatch.setattr(module, "BUTTON_WAIT_SECONDS", 0)
    driver = setting_up(world, monkeypatch, clock)
    real_upload = driver._upload

    async def press():
        release = asyncio.Event()

        async def slow_upload(folder, name, data):
            await release.wait()
            await real_upload(folder, name, data)

        driver._upload = slow_upload
        answer = await driver.set_up_printer()
        # A second click while it runs is refused.
        with pytest.raises(RuntimeError, match="already being set up"):
            await driver.set_up_printer()
        release.set()
        return answer, await driver._setup_task

    answer, record = run(press())
    assert answer == {"result": "running", "detail": "see last_printer_setup"}
    assert record["result"] == "done" and driver.health()["last_printer_setup"] is record


def test_klipper_that_cant_load_the_command_is_restored(world, monkeypatch, clock):
    world.klipper_with_macro = "error"
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "unsupported" and "gcode_shell_command" in setup["error"]
    assert shell_runs(world) == []
    assert "klipper-macros-qd/zz_filaman_setup.cfg" in world.deleted
    assert world.restarted == ["klipper", "klipper"] and setup["cleaned_up"] is True


def test_no_setup_during_a_print(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    world.status = status("printing", 10.0, "slot0")
    run(driver._poll())
    run(driver._sync_safely())
    assert shell_runs(world) == [] and driver.health()["last_printer_setup"] is None
    with pytest.raises(RuntimeError, match="busy"):
        run(driver.set_up_printer())


def test_a_repeated_refusal_doesnt_rerun_the_setup_for_hours(world, monkeypatch, clock):
    world.shell_result = "ok linked=present asvc=present touchscreen=unchanged kept=0"
    driver = setting_up(world, monkeypatch, clock, added=True)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    world.refuse = {"Elegoo PETG"}
    run(driver._sync_safely())
    assert world.shell_runs == 1
    # Refused again, though the setup found the link in place.
    world.refuse = {"Elegoo PETG"}
    driver._link_broken("the printer refused Elegoo PETG")
    clock[0] += module.SYNC_SECONDS + 1
    run(driver._poll())
    run(driver._sync_safely())
    assert world.shell_runs == 1
    assert driver.health()["filament_list_link"]["state"] == "not linked"


def test_files_of_yours_at_the_setup_paths_are_left_alone(world, monkeypatch, clock):
    world.uploads["filament_custom/filaman-setup.sh"] = "#!/bin/sh\necho my own script\n"
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "unsupported" and "filament_custom/filaman-setup.sh" in setup["error"]
    assert world.uploads["filament_custom/filaman-setup.sh"] == "#!/bin/sh\necho my own script\n"
    assert world.deleted == [] and world.restarted == [] and shell_runs(world) == []


def test_files_left_by_a_cut_off_setup_are_reused(world, monkeypatch, clock):
    world.uploads["klipper-macros-qd/zz_filaman_setup.cfg"] = (
        "# Written by the FilaMan QIDI Box plugin for a one-off setup, and deleted again.\n")
    world.texts["filament_custom/filaman-setup.txt"] = "error: old\n"
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    assert driver.health()["last_printer_setup"]["result"] == "done"


def test_moonraker_roots_wrapped_in_an_object_are_read(world, monkeypatch, clock):
    world.roots_wrapped = True
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    assert driver.health()["last_printer_setup"]["result"] == "done"


def test_slot_commands_wait_for_the_setup(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    held = []
    world.on_shell = lambda: held.append(driver._slot_lock.locked())
    run(driver._sync_safely())
    assert held == [True]


def test_a_print_started_before_klipper_restarts_stops_the_setup(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    real_upload = driver._upload

    async def upload(folder, name, data):
        await real_upload(folder, name, data)
        if name == "zz_filaman_setup.cfg":
            world.status["print_stats"]["state"] = "printing"

    driver._upload = upload
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "printer busy" and setup["cleaned_up"] is True
    # Nothing was loaded, so nothing is restarted; the files are gone again.
    assert world.restarted == [] and shell_runs(world) == []
    assert all(path in world.deleted for path in SETUP_FILES)


def test_restarts_wait_for_a_print_that_started_during_the_setup(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)

    def start_print():
        world.status["print_stats"]["state"] = "printing"

    world.on_shell = start_print
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "done" and setup["restarts_waiting_for_print"] == ["klipper", "moonraker"]
    assert world.restarted == ["klipper"]  # only the one that loaded the command
    # Not counted as linked until Klipper has loaded the list.
    assert driver.health()["filament_list_link"]["state"] != "linked"
    world.status["print_stats"]["state"] = "complete"
    run(driver._poll())
    run(driver._sync_safely())
    # Moonraker now allows the touchscreen app's restart, so it follows.
    assert world.restarted == ["klipper", "klipper", "moonraker", "qidi-client"]
    assert driver._restarts_due == set()


def test_a_cleanup_that_fails_fails_the_setup(world, monkeypatch, clock):
    world.fail_delete = {"klipper-macros-qd/zz_filaman_setup.cfg"}
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "failed" and "zz_filaman_setup.cfg" in setup["error"]
    assert setup["cleaned_up"] is False
    assert (driver.health()["filament_list_link"] or {}).get("state") != "linked"
    assert driver._setup_incomplete is True


def test_the_touchscreen_is_restarted_through_moonraker_if_the_script_couldnt(world, monkeypatch, clock):
    world.shell_result = "ok linked=added asvc=added touchscreen=failed kept=0"
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "done" and setup["touchscreen"] == "restarted"
    assert world.restarted == ["klipper", "klipper", "moonraker", "qidi-client"]


def test_a_touchscreen_that_cant_be_restarted_fails_the_setup(world, monkeypatch, clock):
    world.shell_result = "ok linked=added asvc=present touchscreen=failed kept=0"
    world.fail_touchscreen = True
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "failed" and "touchscreen" in setup["error"]


def test_a_refused_filament_with_the_link_in_place_is_checked_again(world, monkeypatch, clock):
    world.shell_result = "ok linked=present asvc=present touchscreen=unchanged kept=0"
    driver = setting_up(world, monkeypatch, clock, added=True)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    world.refuse = {"Elegoo PETG"}
    run(driver._sync_safely())
    assert driver.health()["last_printer_setup"]["result"] == "done"
    link = driver.health()["filament_list_link"]
    assert link["state"] == "unverified" and "checking it again" in link["detail"]
    assert driver._link_due is True


def test_a_missing_copy_is_set_up_again_even_when_linked(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock, added=True)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    run(driver._sync_safely())
    assert driver.health()["filament_list_link"]["state"] == "linked"
    world.filament_list = None
    clock[0] += module.SYNC_SECONDS + 1
    run(driver._poll())
    run(driver._sync_safely())
    assert driver.health()["last_printer_setup"]["reason"] == "no filament list copy on the printer"


def test_a_poll_taken_while_klipper_restarted_doesnt_hold_up_the_cleanup(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)

    def stale_poll():
        # The driver last polled while the setup's Klipper restart was under way.
        driver._status = {**driver._status, "webhooks": {"state": "startup"}}

    world.on_shell = stale_poll
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "done" and "restarts_waiting_for_print" not in setup
    assert world.restarted == ["klipper", "klipper", "moonraker"]


def test_a_restart_counts_only_once_klipper_has_gone_down(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])
    # Klipper still reports its old start as ready, then goes down, then is back.
    world.info_states = ["ready", "ready", "startup", "ready"]
    assert run(driver._restart_klipper()) is True
    assert world.info_calls == 4
    # It waited for Klipper to take commands before asking for the restart.
    assert world.m400 == 1


def test_a_restart_too_quick_to_see_is_accepted_after_a_while(world, monkeypatch):
    driver = syncing(world, monkeypatch, [])
    assert run(driver._restart_klipper()) is True
    assert world.info_calls == module.RESTART_SEEN_POLLS


def test_the_setup_command_waits_for_klipper_to_take_commands(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    # Before each restart (2) and before the command (1).
    assert world.m400 == 3


# ---------------------------------------------------------------------- #
# Spool locations                                                         #
# ---------------------------------------------------------------------- #


class FakeLocations:
    """FilaMan's locations and spools, as far as the location tracking sees them."""

    def __init__(self, spools):
        self.spool_at = dict(spools)  # spool id -> location id (None: no location)
        self.slot_ids = {}  # slot -> location id
        self.names = {}
        self.originals = {}
        self.unfinished = set()
        self.elsewhere = {}  # spool id -> original saved by another printer
        self.other_slots = set()  # other printers' slot locations
        self.moves = []
        self.fail = None
        self.fail_move = set()  # spool ids whose move fails
        self.changed = False

    async def printer_name(self):
        return "Q2"

    async def our_location_ids(self):
        return set(self.slot_ids.values())

    async def any_slot_location_ids(self):
        return set(self.slot_ids.values()) | self.other_slots

    async def unfinished_spools(self):
        return set(self.unfinished)

    async def original_elsewhere(self, spool_id):
        return self.elsewhere.get(spool_id)

    async def finish_placing(self, spool_id):
        self.unfinished.discard(spool_id)

    async def slot_location(self, slot, slot_index, name):
        if self.fail:
            raise OSError(self.fail)
        if slot not in self.slot_ids:
            self.slot_ids[slot] = 900 + slot
        self.names[self.slot_ids[slot]] = name
        return self.slot_ids[slot]

    async def spool_location(self, spool_id):
        return (spool_id in self.spool_at, self.spool_at.get(spool_id))

    async def move(self, spool_id, location_id, note, expected):
        if spool_id in self.fail_move:
            raise OSError(f"can't move {spool_id}")
        if spool_id not in self.spool_at or self.spool_at[spool_id] != expected:
            return False
        if self.spool_at.get(spool_id) != location_id:
            self.spool_at[spool_id] = location_id
            self.moves.append((spool_id, location_id, note))
            self.changed = True
        return True

    async def placed_spools(self):
        return set(self.originals)

    async def original(self, spool_id):
        return self.originals.get(spool_id)

    async def set_original(self, spool_id, location_id, finished=True):
        self.originals[spool_id] = location_id
        if finished:
            self.unfinished.discard(spool_id)
        else:
            self.unfinished.add(spool_id)

    async def forget_original(self, spool_id):
        self.originals.pop(spool_id, None)
        self.unfinished.discard(spool_id)


SHELF = 5


def tracking(world, spools=None, **config):
    driver = world.driver(track_locations=True, **config)
    driver._locations = FakeLocations({7: SHELF, 8: None, 9: 6} if spools is None else spools)
    return driver, driver._locations


def test_locations_are_left_alone_by_default(world):
    driver = world.driver()
    driver._locations = store = FakeLocations({7: SHELF})
    driver._assigned = {1: 7}
    run(driver._reconcile_locations())
    assert store.moves == [] and driver.health()["track_locations"] is False


def test_turning_it_off_puts_the_spools_back_once(world):
    driver, store = tracking(world)
    driver._assigned = {0: 7, 1: 9}
    run(driver._reconcile_locations())
    store.spool_at[9] = 42  # moved by hand meanwhile: stays
    off = world.driver(track_locations=False)
    off._locations = store
    off._assigned = {0: 7, 1: 9}
    run(off._reconcile_locations())
    assert store.spool_at == {7: SHELF, 8: None, 9: 42} and store.originals == {}
    moves = len(store.moves)
    run(off._reconcile_locations())
    assert len(store.moves) == moves


def test_a_spool_put_in_a_slot_moves_to_its_location_and_back(world):
    driver, store = tracking(world)
    run(driver._poll())
    run(driver.send_filament_to_tray(0, 1, {"color": "68724D"}, spool_id=7))
    assert store.moves == [(7, 901, "Put in Q2 - Box 1 Slot B")]
    assert store.names[901] == "Q2 - Box 1 Slot B" and store.originals == {7: SHELF}
    assert {"event": "spools_changed"} in module.event_bus.events
    # The slot is emptied and the spool released: back on its shelf.
    driver._release(1)
    run(driver._reconcile_locations())
    assert store.moves[-1] == (7, SHELF, "Taken out of Q2") and store.originals == {}


def test_a_spool_with_no_location_goes_back_to_none(world):
    driver, store = tracking(world)
    driver._assigned = {2: 8}
    run(driver._reconcile_locations())
    assert store.spool_at[8] == 902
    driver._assigned = {}
    run(driver._reconcile_locations())
    assert store.spool_at[8] is None


def test_a_spool_you_moved_while_in_the_box_stays_where_you_put_it(world):
    driver, store = tracking(world)
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    store.spool_at[7] = 42  # you scanned it onto the dryer
    driver._assigned = {}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 42 and store.originals == {}


def test_a_spool_moved_to_another_slot_follows_it(world):
    driver, store = tracking(world)
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    driver._assigned = {3: 7}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 903 and store.moves[-1][2] == "Moved to Q2 - Box 1 Slot D"
    # Where it was before the Box is still remembered, not the other slot.
    assert store.originals == {7: SHELF}
    driver._assigned = {}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == SHELF


def test_after_a_restart_nothing_already_in_the_box_is_moved(world):
    driver, store = tracking(world)
    driver._assigned = {0: 7, 1: 9}
    run(driver._reconcile_locations())
    store.spool_at[9] = 42  # moved by hand while FilaMan was down
    moves = len(store.moves)
    restarted, _ = tracking(world)
    restarted._locations = store
    restarted._assigned = {0: 7, 1: 9}
    run(restarted._reconcile_locations())
    assert len(store.moves) == moves and store.spool_at[9] == 42


def test_a_spool_released_while_filaman_was_down_goes_back(world):
    driver, store = tracking(world)
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    restarted, _ = tracking(world)
    restarted._locations = store
    restarted._assigned = {}
    run(restarted._reconcile_locations())
    assert store.spool_at[7] == SHELF and store.originals == {}


def test_a_spool_already_in_another_slots_location_isnt_remembered_as_its_home(world):
    driver, store = tracking(world)
    store.slot_ids[2] = 902
    store.spool_at[7] = 902  # left there from before, not placed by the driver
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    assert store.originals == {7: None}


def test_a_failed_move_is_retried_at_the_next_poll(world):
    driver, store = tracking(world)
    store.fail = "database is locked"
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    assert driver.health()["last_location_error"] == "spool 7: database is locked"
    store.fail = None
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 900 and driver.health()["last_location_error"] is None


def test_a_move_that_fails_after_saving_where_it_was_is_retried(world):
    driver, store = tracking(world)
    store.fail_move = {7}
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    assert store.originals == {7: SHELF} and store.unfinished == {7}
    assert store.spool_at[7] == SHELF and "spool 7" in driver.health()["last_location_error"]
    store.fail_move = set()
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 900 and store.unfinished == set()
    assert store.originals == {7: SHELF}  # still where it goes back to
    assert driver.health()["last_location_error"] is None


def test_one_spool_that_cant_go_back_doesnt_hold_up_the_others(world):
    driver, store = tracking(world)
    driver._assigned = {0: 7, 1: 9}
    run(driver._reconcile_locations())
    store.fail_move = {7}
    driver._assigned = {}
    run(driver._reconcile_locations())
    assert store.spool_at[9] == 6 and store.spool_at[7] == 900
    assert "spool 7" in driver.health()["last_location_error"]
    store.fail_move = set()
    run(driver._reconcile_locations())
    assert store.spool_at[7] == SHELF and store.originals == {}


def test_a_spool_put_back_after_a_failed_pass_is_still_placed(world):
    driver, store = tracking(world, spools={7: SHELF, 8: None})
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    # 8 takes slot 0: 7 goes back to its shelf, but 8 can't be moved.
    store.fail_move = {8}
    driver._assigned = {0: 8}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == SHELF
    # 7 is put back in slot 0 before the next poll: the same assignment as before
    # the failed pass, which must not be taken as nothing to do.
    store.fail_move = set()
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 900 and driver.health()["last_location_error"] is None


def test_a_spool_from_another_printers_slot_keeps_its_real_home(world):
    driver, store = tracking(world)
    store.other_slots = {700}
    store.spool_at[7] = 700  # still in the other printer's slot location
    store.elsewhere[7] = SHELF
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    assert store.originals == {7: SHELF}
    driver._assigned = {}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == SHELF


def test_changes_made_before_a_failure_are_announced(world):
    driver, store = tracking(world)
    store.fail_move = {9}
    driver._assigned = {0: 7, 1: 9}
    module.event_bus.events.clear()
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 900
    assert {"event": "spools_changed"} in module.event_bus.events


def test_unknown_spools_are_skipped(world):
    driver, store = tracking(world, spools={})
    driver._assigned = {0: 77}
    run(driver._reconcile_locations())
    assert store.moves == [] and store.originals == {}


def test_saved_locations_read_back():
    from qidi_box import locations

    for location_id in (None, 12):
        for finished in (True, False):
            raw = locations._location_param(location_id, finished)
            assert locations._location_value(raw) == location_id
            assert locations._finished(raw) is finished


def test_a_spool_moved_by_hand_while_it_was_being_taken_out_stays_there(world):
    driver, store = tracking(world)
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    real = store.spool_location

    async def read_then_dryer(spool_id):
        answer = await real(spool_id)
        store.spool_at[spool_id] = 42  # scanned onto a dryer meanwhile
        return answer

    store.spool_location = read_then_dryer
    driver._assigned = {}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 42 and store.originals == {}


def test_a_spool_back_in_its_old_slot_after_a_failed_pass_follows_it(world):
    driver, store = tracking(world, spools={7: SHELF, 9: 6})
    driver._assigned = {0: 7, 1: 9}
    run(driver._reconcile_locations())
    # 7 moves to slot 2 while 9 can't be taken out of slot 1.
    store.fail_move = {9}
    driver._assigned = {2: 7}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 902
    # 7 goes back to slot 0 before the retry.
    store.fail_move = set()
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 900 and store.spool_at[9] == 6
    assert driver.health()["last_location_error"] is None


def test_an_unfinished_placement_moved_by_hand_since_stays_there(world):
    driver, store = tracking(world)
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    # The move was done but couldn't be marked finished; then you moved it.
    store.unfinished.add(7)
    store.spool_at[7] = 42
    run(driver._reconcile_locations())
    driver._locations_unfinished = True
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 42 and store.unfinished == set() and store.originals == {7: SHELF}


def test_a_spool_moved_while_being_put_in_is_retried_from_where_it_is(world):
    driver, store = tracking(world)
    store.other_slots = {700}
    store.spool_at[7] = 700  # in another printer's slot
    store.elsewhere[7] = SHELF
    real = store.spool_location

    async def read_then_restored(spool_id):
        answer = await real(spool_id)
        store.spool_at[spool_id] = SHELF  # the other printer puts it back meanwhile
        store.elsewhere.pop(spool_id, None)
        return answer

    store.spool_location = read_then_restored
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    assert store.spool_at[7] == SHELF and store.originals == {}
    assert "will retry" in driver.health()["last_location_error"]
    store.spool_location = real
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 900 and store.originals == {7: SHELF}
    assert driver.health()["last_location_error"] is None


def test_a_spool_moved_while_changing_slot_is_retried(world):
    driver, store = tracking(world)
    driver._assigned = {0: 7}
    run(driver._reconcile_locations())
    store.slot_ids[2] = 902
    real = store.spool_location

    async def read_then_moved(spool_id):
        answer = await real(spool_id)
        store.spool_at[spool_id] = 902  # another slot's location, meanwhile
        return answer

    store.spool_location = read_then_moved
    driver._assigned = {1: 7}
    run(driver._reconcile_locations())
    assert "will retry" in driver.health()["last_location_error"]
    store.spool_location = real
    run(driver._reconcile_locations())
    assert store.spool_at[7] == 901 and driver.health()["last_location_error"] is None



def test_a_setup_file_that_cant_be_read_isnt_taken_for_missing(world, monkeypatch, clock):
    world.read_errors.add("klipper-macros-qd/zz_filaman_setup.cfg")
    driver = setting_up(world, monkeypatch, clock)
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] != "done"
    assert "klipper-macros-qd/zz_filaman_setup.cfg" not in world.uploads
    assert world.deleted == [] and world.restarted == [] and shell_runs(world) == []


def test_setup_doesnt_restart_klipper_for_a_print_started_while_waiting(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    wait = driver._klipper_takes_commands

    async def print_starts():
        await wait()
        world.status["print_stats"]["state"] = "printing"

    driver._klipper_takes_commands = print_starts
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "printer busy"
    assert world.restarted == [] and shell_runs(world) == []
    assert all(path in world.deleted for path in SETUP_FILES)



def test_moonraker_waits_for_a_print_started_during_the_cleanups_klipper_restart(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    restart = driver._restart_klipper
    calls = []

    async def print_starts_after_second(*args, **kwargs):
        ok = await restart(*args, **kwargs)
        calls.append(ok)
        if len(calls) == 2:  # the cleanup's restart
            world.status["print_stats"]["state"] = "printing"
        return ok

    driver._restart_klipper = print_starts_after_second
    run(driver._sync_safely())
    setup = driver.health()["last_printer_setup"]
    assert "moonraker" not in world.restarted
    assert setup["restarts_waiting_for_print"] == ["moonraker"]



def test_restarts_are_kept_when_the_printer_doesnt_answer_during_the_cleanup(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    idle_now = driver._idle_now
    shell_ran = []
    world.on_shell = lambda: shell_ran.append(True)

    async def flaky():
        if shell_ran:
            raise OSError("printer didn't answer")
        return await idle_now()

    driver._idle_now = flaky
    with contextlib.suppress(OSError):  # the sync after the setup can't ask either
        run(driver._sync_safely())
    assert "moonraker" not in world.restarted
    assert {"klipper", "moonraker"} <= driver._restarts_due


STATE = "filament_custom/filaman-qidi-box.json"


def test_a_reload_owed_when_filaman_restarts_is_done_by_the_next_driver(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    world.fail_klipper_restart = True
    run(driver._poll())
    run(driver._maybe_sync())
    assert world.uploads[STATE]["restarts_owed"] == {"reload": ["klipper"]}
    # FilaMan restarts: a new driver, with nothing left to add.
    world.fail_klipper_restart = False
    world.restarted.clear()
    written = world.filament_list
    again = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    world.filament_list = written  # the list on the printer is the one written
    run(again._poll())
    record = run(again._sync_safely())
    assert record["added"] == [] and record["result"] == "reloading"
    assert world.restarted == ["klipper"]
    assert "restarts_owed" not in world.uploads[STATE]
    assert again.health()["restarts_owed"] is None


def test_the_reload_is_owed_before_the_list_is_written(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    run(driver._poll())
    upload = driver._upload
    seen = []

    async def watch(folder, name, data):
        if name == "filament-0.4.json":
            seen.append((world.uploads.get(STATE) or {}).get("restarts_owed"))
        await upload(folder, name, data)

    driver._upload = watch
    run(driver._maybe_sync())
    assert seen == [{"reload": ["klipper", "touchscreen"]}]


def test_the_list_isnt_written_if_the_owed_reload_cant_be_saved(world, monkeypatch):
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    world.fail_state_upload = True
    run(driver._poll())
    with pytest.raises(Exception):
        run(driver._sync_safely())
    assert "filament_custom/filament-0.4.json" not in world.uploads
    assert driver.health()["last_filament_sync"]["result"] == "failed"


def test_saving_whats_owed_keeps_the_firmware_record(world, monkeypatch):
    world.uploads[STATE] = {"firmware": {"mcu": "02.01.01.09"}}
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    world.fail_klipper_restart = True
    run(driver._poll())
    run(driver._sync_safely())
    assert world.uploads[STATE]["firmware"] == {"mcu": "02.01.01.09"}
    assert world.uploads[STATE]["restarts_owed"] == {"reload": ["klipper"]}


def test_setup_restarts_owed_when_filaman_restarts_are_done_by_the_next_driver(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)

    def start_print():
        world.status["print_stats"]["state"] = "printing"

    world.on_shell = start_print
    run(driver._sync_safely())
    assert world.uploads[STATE]["restarts_owed"] == {"setup": ["klipper", "moonraker"]}
    # The print ends, and FilaMan restarts before the driver got to them.
    world.status["print_stats"]["state"] = "complete"
    world.on_shell = None
    world.restarted.clear()
    again = syncing(world, monkeypatch, [], auto_setup=True)
    again._connected = True
    run(again._poll())
    run(again._sync_safely())
    assert world.restarted[:3] == ["klipper", "moonraker", "qidi-client"]
    assert again.health()["restarts_owed"] is None
    assert "restarts_owed" not in world.uploads[STATE]


def test_the_setups_restarts_are_owed_before_its_result_files_go(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    delete = driver._delete
    seen = []

    async def watch(path):
        if path.endswith("filaman-setup.txt.asvc"):
            seen.append((world.uploads.get(STATE) or {}).get("restarts_owed"))
        await delete(path)

    driver._delete = watch
    run(driver._sync_safely())
    assert seen == [{"setup": ["klipper", "moonraker"]}]
    assert driver.health()["last_printer_setup"]["result"] == "done"
    assert driver.health()["restarts_owed"] is None


def test_restarts_owed_meanwhile_are_saved_even_if_the_printer_had_some(world, monkeypatch):
    world.uploads[STATE] = {"restarts_owed": {"reload": ["touchscreen"]}}
    driver = syncing(world, monkeypatch, [])
    driver._reload_owed.add("klipper")  # owed before the state could be read
    run(driver._save_owed(strict=True))
    assert world.uploads[STATE]["restarts_owed"] == {"reload": ["klipper", "touchscreen"]}


def test_a_failed_save_is_tried_again_at_the_next_check(world, monkeypatch):
    world.uploads[STATE] = {"restarts_owed": {"reload": ["touchscreen"]}}
    driver = syncing(world, monkeypatch, [])
    run(driver._poll())
    world.fail_state_upload = True
    run(driver._sync_safely())  # the touchscreen restart works; saving that doesn't
    assert driver.health()["restarts_owed"] is None
    assert world.uploads[STATE]["restarts_owed"] == {"reload": ["touchscreen"]}
    world.fail_state_upload = False
    run(driver._sync_safely())
    assert "restarts_owed" not in world.uploads[STATE]


def test_an_owed_touchscreen_restart_is_done_with_the_sync_off(world, monkeypatch, clock):
    world.uploads[STATE] = {"restarts_owed": {"reload": ["touchscreen"]}}
    driver = world.driver(auto_setup=True)  # sync_filaments off
    monkeypatch.setattr(module.asyncio, "sleep", _no_sleep)
    run(driver._poll())
    run(driver._sync_safely())
    assert "qidi-client" in world.restarted
    assert driver.health()["restarts_owed"] is None


def test_setup_results_are_kept_if_the_restarts_owed_cant_be_saved(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    before = []

    def from_the_cleanup_on():
        world.fail_state_upload = True
        before.append(len(world.deleted))  # the old result file went before the run

    world.on_shell = from_the_cleanup_on
    with contextlib.suppress(Exception):  # the sync after it can't save either
        run(driver._sync_safely())
    cleaned = world.deleted[before[0]:]
    assert "klipper-macros-qd/zz_filaman_setup.cfg" in cleaned
    assert "filament_custom/filaman-setup.sh" in cleaned
    assert not any("filaman-setup.txt" in path for path in cleaned)
    setup = driver.health()["last_printer_setup"]
    assert setup["result"] == "failed" and setup["cleaned_up"] is False


def test_an_owed_klipper_restart_removes_a_cut_off_setups_command_first(world, monkeypatch, clock):
    macro = "klipper-macros-qd/zz_filaman_setup.cfg"
    world.uploads[macro] = "# Written by the FilaMan QIDI Box plugin for a one-off setup, and deleted again.\n"
    world.uploads[STATE] = {"restarts_owed": {"setup": ["klipper"]}}
    driver = setting_up(world, monkeypatch, clock)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    order = []
    delete, restart = driver._delete, driver._restart_klipper

    async def watch_delete(path):
        order.append(("delete", path))
        await delete(path)

    async def watch_restart(*args, **kwargs):
        order.append(("restart", "klipper"))
        return await restart(*args, **kwargs)

    driver._delete, driver._restart_klipper = watch_delete, watch_restart
    run(driver._sync_safely())
    assert order.index(("delete", macro)) < order.index(("restart", "klipper"))
    assert driver.health()["restarts_owed"] is None


def test_an_owed_restart_that_keeps_failing_isnt_tried_every_poll(world, monkeypatch, clock):
    world.uploads[STATE] = {"restarts_owed": {"setup": ["klipper"]}}
    driver = setting_up(world, monkeypatch, clock)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    world.fail_klipper_restart = True
    run(driver._sync_safely())
    run(driver._sync_safely())
    assert driver.health()["restarts_owed"] == {"setup": ["klipper"]}
    assert driver._next_restart_due > module.time.monotonic()


def test_a_failed_touchscreen_restart_is_owed_before_the_setups_results_go(world, monkeypatch, clock):
    world.shell_result = "ok linked=present asvc=present touchscreen=failed kept=2"
    driver = setting_up(world, monkeypatch, clock)
    delete = driver._delete
    seen = []

    async def watch(path):
        if path.endswith("filaman-setup.txt.asvc"):
            seen.append((world.uploads.get(STATE) or {}).get("restarts_owed"))
        await delete(path)

    driver._delete = watch
    run(driver._sync_safely())
    assert seen and "touchscreen" in seen[0].get("reload", [])


def test_a_touchscreen_restart_after_an_owed_moonraker_restart_is_crossed_off(world, monkeypatch, clock):
    world.uploads[STATE] = {"restarts_owed": {"reload": ["touchscreen"], "setup": ["moonraker"]}}
    driver = setting_up(world, monkeypatch, clock)
    world.filament_list = copy.deepcopy(SYNC_LIST)
    run(driver._sync_safely())
    assert world.restarted.count("qidi-client") == 1
    assert driver.health()["restarts_owed"] is None


def test_each_setup_restart_is_crossed_off_before_the_next(world, monkeypatch, clock):
    driver = setting_up(world, monkeypatch, clock)
    restart = driver._restart_moonraker
    seen = []

    async def watch():
        seen.append((world.uploads.get(STATE) or {}).get("restarts_owed"))
        return await restart()

    driver._restart_moonraker = watch
    run(driver._sync_safely())
    assert seen == [{"setup": ["moonraker"]}]


def test_no_touchscreen_retry_with_sync_and_setup_off(world, monkeypatch):
    world.uploads[STATE] = {"restarts_owed": {"reload": ["touchscreen"]}}
    driver = world.driver()
    monkeypatch.setattr(module.asyncio, "sleep", _no_sleep)
    run(driver._poll())
    run(driver._sync_safely())
    assert "qidi-client" not in world.restarted


def test_a_sync_reload_removes_a_cut_off_setups_command_first(world, monkeypatch):
    macro = "klipper-macros-qd/zz_filaman_setup.cfg"
    world.uploads[macro] = "# Written by the FilaMan QIDI Box plugin for a one-off setup, and deleted again.\n"
    driver = syncing(world, monkeypatch, [("ELEGOO", "Translucent Blue", "PETG")])
    run(driver._poll())
    run(driver._maybe_sync())
    assert macro in world.deleted and "klipper" in world.restarted
