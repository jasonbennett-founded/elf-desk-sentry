"""Unit tests for the northpole-workshop sleigh router and workshop toy queue."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_repo_dir = str(Path(__file__).resolve().parent)
if _repo_dir not in sys.path:
    sys.path.insert(0, _repo_dir)

from toy_queue import (
    AssemblyShift,
    ToyItem,
    ToyQueue,
    schedule_assembly_shift,
)
from sleigh_router import (
    BASE_BEACON_LUMENS,
    MAX_BEACON_LUMENS,
    Waypoint,
    compute_beacon_lumens,
    estimate_eta_minutes,
    plan_sleigh_route,
)


def test_beacon_lumens_increases_with_fog_density() -> None:
    clear = compute_beacon_lumens(fog_density=0.0, altitude_ft=1000.0)
    moderate = compute_beacon_lumens(fog_density=0.5, altitude_ft=1000.0)
    blizzard = compute_beacon_lumens(fog_density=0.95, altitude_ft=1000.0)

    assert clear >= BASE_BEACON_LUMENS
    assert moderate > clear
    assert blizzard > moderate
    assert blizzard <= MAX_BEACON_LUMENS


def test_beacon_lumens_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="fog_density"):
        compute_beacon_lumens(fog_density=1.2, altitude_ft=500.0)
    with pytest.raises(ValueError, match="altitude_ft"):
        compute_beacon_lumens(fog_density=0.3, altitude_ft=-10.0)
    with pytest.raises(ValueError, match="ambient_lux"):
        compute_beacon_lumens(fog_density=0.3, altitude_ft=500.0, ambient_lux=-5.0)


def test_plan_sleigh_route_sorts_by_priority_and_distance() -> None:
    stops = [
        Waypoint(name="Glacier Village", distance_nm=240.0, priority=2),
        Waypoint(name="Frostpine Outpost", distance_nm=180.0, priority=1),
        Waypoint(name="Aurora Ridge", distance_nm=90.0, priority=1),
    ]
    ordered = plan_sleigh_route(stops, max_range_nm=800.0)
    assert [stop.name for stop in ordered] == [
        "Aurora Ridge",
        "Frostpine Outpost",
        "Glacier Village",
    ]


def test_plan_sleigh_route_enforces_max_range() -> None:
    stops = [
        Waypoint(name="Far Harbor", distance_nm=700.0, priority=1),
        Waypoint(name="Pine Crossing", distance_nm=650.0, priority=2),
    ]
    with pytest.raises(ValueError, match="exceeds max range"):
        plan_sleigh_route(stops, max_range_nm=1200.0)


def test_estimate_eta_minutes_handles_headwind() -> None:
    assert estimate_eta_minutes(120.0, airspeed_knots=120.0, headwind_knots=0.0) == 60.0
    assert estimate_eta_minutes(100.0, airspeed_knots=120.0, headwind_knots=20.0) == 60.0

    with pytest.raises(ValueError, match="headwind"):
        estimate_eta_minutes(50.0, airspeed_knots=100.0, headwind_knots=100.0)


def test_toy_queue_lifecycle_and_validation() -> None:
    queue = ToyQueue()
    train = ToyItem(toy_id="WT-01", name="Clockwork Express Caboose", category="trains")
    music_box = ToyItem(toy_id="WT-02", name="Starlight Music Box", category="musical")

    queue.enqueue(train)
    queue.enqueue(music_box)
    assert queue.pending_count() == 2
    assert queue.dequeue_ready() is None

    queue.mark_repaired("WT-02")
    assert queue.pending_count() == 1
    dispatched = queue.dequeue_ready()
    assert dispatched is not None
    assert dispatched.toy_id == "WT-02"

    with pytest.raises(ValueError, match="duplicate"):
        queue.enqueue(ToyItem(toy_id="WT-01", name="Duplicate", category="trains"))

    with pytest.raises(ValueError, match="toy_id"):
        queue.enqueue(ToyItem(toy_id=" ", name="Blank ID", category="plush"))


def test_schedule_assembly_shift_rejects_overlap_and_bad_hours() -> None:
    initial = [AssemblyShift(elf_name="Tinker", start_hour=8, end_hour=12, bench_number=1)]

    # Non-overlapping shift on same bench succeeds
    scheduled = schedule_assembly_shift(
        initial,
        AssemblyShift(elf_name="Barnaby", start_hour=12, end_hour=16, bench_number=1),
    )
    assert len(scheduled) == 2

    # Different bench at overlapping time succeeds
    scheduled = schedule_assembly_shift(
        scheduled,
        AssemblyShift(elf_name="Pippin", start_hour=9, end_hour=11, bench_number=2),
    )
    assert len(scheduled) == 3

    # Overlapping shift on bench 1 fails
    with pytest.raises(ValueError, match="conflict"):
        schedule_assembly_shift(
            scheduled,
            AssemblyShift(elf_name="Bramble", start_hour=11, end_hour=13, bench_number=1),
        )

    # Invalid bench or hours fail
    with pytest.raises(ValueError, match="bench_number"):
        schedule_assembly_shift(
            scheduled,
            AssemblyShift(elf_name="Tinker", start_hour=16, end_hour=18, bench_number=0),
        )
    with pytest.raises(ValueError, match="shift hours"):
        schedule_assembly_shift(
            scheduled,
            AssemblyShift(elf_name="Tinker", start_hour=18, end_hour=16, bench_number=1),
        )
