"""The accounting, including a replay of a real print on a Q2 with one Box."""

from __future__ import annotations

import json

import pytest
from conftest import CAPTURES

from qidi_box.usage import (
    HOLDBACK_MM,
    MIN_REPORT_MM,
    UsageTracker,
    length_to_grams,
    parse_slot,
)


def reading(state, used, slot, name="a.gcode", duration=None, job="1"):
    return {
        "state": state,
        "filename": name,
        "filament_used": used,
        "print_duration": used if duration is None else duration,
        "loaded_slot": slot,
        "job_id": job,
    }


def replay(tracker, readings):
    reports = []
    for item in readings:
        reports += tracker.update(**item)
    return reports


def totals(reports):
    out = {}
    for report in reports:
        out[report.slot] = out.get(report.slot, 0.0) + report.length_mm
    return out


def captured_readings():
    for line in CAPTURES[0].read_text().splitlines():
        record = json.loads(line)
        if "status" in record:
            job = record["status"]["print_stats"]
            yield {
                **reading(
                    job["state"],
                    job["filament_used"],
                    record["status"]["box_extras"]["loaded_slot"],
                    job["filename"],
                    job["print_duration"],
                ),
                "step": record["status"]["multi_color_controller"]["task"]["current_step"],
            }


@pytest.mark.parametrize(
    ("value", "expected"),
    [("slot0", 0), ("slot15", 15), ("slot16", None), (None, None), ("x", None), ("slotx", None)],
)
def test_parse_slot(value, expected):
    assert parse_slot(value) == expected


def test_length_to_grams():
    assert length_to_grams(1000, 1.75, 1.24) == pytest.approx(2.98, abs=0.01)
    assert length_to_grams(1000, None, None) == pytest.approx(2.98, abs=0.01)
    assert length_to_grams(1000, 2.85, 1.0) == pytest.approx(6.38, abs=0.01)


def test_real_print_leaves_out_filament_moved_to_change_slots():
    """The printer's own total is 2669.0 mm: too low, as it takes off each pull-back."""
    tracker = UsageTracker(1)
    reports = replay(tracker, captured_readings())

    charged = totals(reports)
    # Slot 0 was loaded twice, the others once.
    assert charged[0] == pytest.approx(1984.7 + 2 * 150 - 25, abs=0.1)
    assert charged[2] == pytest.approx(593.5 + 150 - 25, abs=0.1)
    assert charged[3] == pytest.approx(90.8 + 150 - 25, abs=0.1)
    assert set(charged) == {0, 2, 3}
    # The slicer planned 2920 mm. The printer purges about 275 mm more before it starts.
    assert sum(charged.values()) == pytest.approx(2920 + 275, abs=5)
    assert tracker.unattributed_mm == 0
    assert not tracker.in_job
    assert len({report.key for report in reports}) == len(reports)


def test_real_print_never_over_reports():
    """No report may exceed what the slot ends up having used: it can't be undone."""
    tracker = UsageTracker(1)
    charged = {}
    for item in captured_readings():
        for report in tracker.update(**item):
            charged[report.slot] = charged.get(report.slot, 0.0) + report.length_mm
    finals = tracker.net_mm
    for slot, total in charged.items():
        assert total <= finals[slot] + 0.01


def test_real_print_every_reading_stays_within_final_use():
    """Replayed up to any point, nothing is charged beyond the slot's final total."""
    finals = {0: 2259.7, 2: 718.5, 3: 215.8}
    tracker = UsageTracker(1)
    charged = {}
    for item in captured_readings():
        for report in tracker.update(**item):
            charged[report.slot] = charged.get(report.slot, 0.0) + report.length_mm
            assert charged[report.slot] <= finals[report.slot] + 0.1


def test_running_report_holds_back_for_retractions():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", HOLDBACK_MM + MIN_REPORT_MM - 1, "slot0"),
            reading("printing", HOLDBACK_MM + MIN_REPORT_MM, "slot0"),
        ],
    )
    assert [r.length_mm for r in reports] == [MIN_REPORT_MM]

    # A retraction before the cut comes off; the pull-back after it doesn't.
    reports = replay(
        tracker,
        [
            reading("printing", 540, "slot0", duration=800),
            reading("printing", 510, "slot0", duration=801),
            reading("printing", 390, "slot0", duration=802),
            reading("printing", 390, "slot16", duration=803),
        ],
    )
    assert [r.length_mm for r in reports] == [40]


def test_a_slot_change_moves_filament_without_charging_it():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 400, "slot0"),
            # Printing's last 20 mm shows only once the change has begun, and counts.
            {**reading("printing", 420, "slot0"), "step": "BOX_CUT"},
            # In small moves too, which would pass for ordinary retractions.
            {**reading("printing", 410, "slot0", duration=421), "step": "BOX_UNLOAD"},
            {**reading("printing", 270, "slot0", duration=422), "step": "BOX_UNLOAD"},
            {**reading("printing", 270, "slot16", duration=423), "step": "BOX_LOAD"},
            {**reading("printing", 270, "slot1", duration=424), "step": "BOX_LOAD"},
            {**reading("printing", 295, "slot1", duration=425), "step": "BOX_LOAD"},
            # The purge after the load counts.
            {**reading("printing", 400, "slot1", duration=426), "step": ""},
            reading("complete", 400, "slot1", duration=427),
        ],
    )
    assert totals(reports) == {0: 420, 1: 105}
    assert tracker.unattributed_mm == 0


def test_the_undercount_doesnt_come_back_over_many_changes():
    """100 changes, each slot printing 200 mm a time: 150 mm of each used to be lost."""
    tracker = UsageTracker(1)
    used, clock, readings = 0.0, 0, []

    def add(moved, slot, step=""):
        nonlocal used, clock
        used += moved
        clock += 2
        readings.append({**reading("printing", used, slot, duration=clock), "step": step})

    add(0, "slot0")
    for change in range(100):
        slot = f"slot{change % 2}"
        add(200, slot)
        add(0, slot, "BOX_CUT")
        add(-30, slot, "BOX_UNLOAD")
        add(-120, slot, "BOX_UNLOAD")
        add(0, "slot16", "BOX_LOAD")
        new = f"slot{(change + 1) % 2}"
        add(0, new, "BOX_LOAD")
        add(25, new, "BOX_LOAD")
        add(0, new)
    assert totals(replay(tracker, readings)) == {0: 10000, 1: 10000}


def test_the_final_unload_reports_no_step_and_is_not_credited():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 700, "slot0"),
            reading("printing", 670, "slot0", duration=800),
            reading("printing", 550, "slot0", duration=801),
            reading("printing", 550, "slot16", duration=802),
            reading("complete", 550, "slot16", duration=803),
        ],
    )
    assert totals(reports) == {0: 700}


def test_returning_to_a_slot_charges_only_the_new_use():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 100, "slot0"),
            reading("printing", 100, "slot16"),
            reading("printing", 100, "slot1"),
            reading("printing", 150, "slot1"),
            reading("printing", 150, "slot16", duration=151),
            reading("printing", 150, "slot0", duration=152),
            reading("printing", 180, "slot0"),
            reading("complete", 180, "slot0"),
        ],
    )
    assert [(r.slot, r.length_mm) for r in reports] == [(0, 100), (1, 50), (0, 30)]


def test_missed_slot_change_is_not_charged_to_either_spool():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 100, "slot0"),
            reading("printing", 300, "slot1"),
            reading("complete", 340, "slot1"),
        ],
    )
    assert [(r.slot, r.length_mm) for r in reports] == [(0, 100), (1, 40)]
    assert tracker.unattributed_mm == 200


@pytest.mark.parametrize(
    ("before", "after"),
    [("slot0", "slot0"), ("slot0", "slot2"), ("slot0", "slot16"), ("slot16", "slot2")],
)
def test_filament_used_during_a_gap_is_not_charged(before, after):
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 1000, "slot0"),
            reading("printing", 1000, before),
            {**reading("printing", 7000, after), "gap": True},
            reading("printing", 7040, "slot2"),
            reading("complete", 7040, "slot2"),
        ],
    )
    charged = totals(reports)
    assert charged[0] == 1000
    # Only what moved after the gap, and only where the slot was known.
    assert charged.get(2, 0) == (40 if after != "slot0" else 0)
    assert tracker.unattributed_mm == (6000 if after != "slot0" else 6040)


def test_a_gap_between_two_slot_changes_is_still_unattributed():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            {**reading("printing", 1000, "slot0"), "step": "BOX_LOAD"},
            {**reading("printing", 7000, "slot0"), "step": "BOX_LOAD", "gap": True},
            reading("complete", 7000, "slot0"),
        ],
    )
    assert totals(reports) == {0: 1000}
    assert tracker.unattributed_mm == 6000


def test_a_job_that_ends_during_a_gap_is_charged_up_to_the_gap():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 1000, "slot0"),
            {**reading("complete", 7000, "slot0"), "gap": True},
        ],
    )
    assert totals(reports) == {0: 1000}
    assert tracker.unattributed_mm == 6000


def test_filament_moving_with_nothing_loaded_goes_to_the_loading_slot():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot16"),
            reading("printing", 25, "slot0"),
            reading("complete", 25, "slot0"),
        ],
    )
    assert [(r.slot, r.length_mm) for r in reports] == [(0, 25)]


def test_cancelled_print_settles():
    tracker = UsageTracker(1)
    reports = replay(tracker, [reading("printing", 0, "slot0"), reading("cancelled", 80, "slot16")])
    assert totals(reports) == {0: 80}
    assert not tracker.in_job


def test_pause_keeps_counting():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("paused", 50, "slot0"),
            reading("printing", 60, "slot0"),
            reading("complete", 60, "slot0"),
        ],
    )
    assert totals(reports) == {0: 60}


def test_reset_totals_in_standby_are_ignored():
    """Reaching standby without seeing the end must not count the reset to zero."""
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 100, "slot0"),
            reading("standby", 0, "slot16", name="", duration=0),
        ],
    )
    assert totals(reports) == {0: 100}


def test_final_reading_after_reset_is_ignored():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 2000, "slot0", duration=10),
            reading("error", 0, "slot0", duration=0),
        ],
    )
    assert sum(r.length_mm for r in reports) == 2000


@pytest.mark.parametrize(
    "new_job",
    [
        reading("printing", 5, "slot1", name="b.gcode", duration=50, job="2"),
        reading("printing", 5, "slot1", duration=5, job="2"),
    ],
)
def test_new_job_while_away_settles_the_old_one(new_job):
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 100, "slot0"),
            new_job,
            {**new_job, "filament_used": 25, "print_duration": 60},
            {**new_job, "state": "complete", "filament_used": 25, "print_duration": 60},
        ],
    )
    assert [(r.slot, r.length_mm) for r in reports] == [(0, 100), (1, 20)]
    assert reports[0].key != reports[1].key
    assert tracker.resumed_mid_job


def test_idle_readings_do_nothing():
    tracker = UsageTracker(1)
    assert tracker.update(**reading("standby", 0, "slot16", name="")) == []
    assert tracker.update(**reading("complete", 500, "slot0")) == []
    assert not tracker.in_job



def test_another_jobs_final_total_isnt_charged_to_the_tracked_job():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0"),
            reading("printing", 100, "slot0"),
            # Readings missed: another job ran and finished meanwhile.
            reading("complete", 1000, "slot0", name="b.gcode", duration=2000, job="2"),
        ],
    )
    assert totals(reports) == {0: 100}



def test_a_reprint_of_the_same_file_isnt_charged_to_the_tracked_job():
    tracker = UsageTracker(1)
    reports = replay(
        tracker,
        [
            reading("printing", 0, "slot0", duration=0),
            reading("printing", 100, "slot0", duration=1000),
            # Readings missed: the same file printed again and finished.
            reading("complete", 1000, "slot0", duration=200, job="2"),
        ],
    )
    assert totals(reports) == {0: 100}
