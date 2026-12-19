"""Workshop Toy Queue and Elf Assembly Shift Scheduler."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ToyItem:
    """Single workshop toy awaiting inspection and sleigh loading."""

    toy_id: str
    name: str
    category: str
    defect_notes: str = ""
    ready_for_sleigh: bool = False


class ToyQueue:
    """Validated FIFO queue for North Pole workshop toy intake and dispatch."""

    def __init__(self) -> None:
        self._items: list[ToyItem] = []
        self._index: dict[str, ToyItem] = {}

    def enqueue(self, item: ToyItem) -> ToyItem:
        """Add a validated toy item to the queue."""
        if not item.toy_id or not item.toy_id.strip():
            raise ValueError("toy_id must not be empty")
        if not item.name or not item.name.strip():
            raise ValueError("toy name must not be empty")
        if not item.category or not item.category.strip():
            raise ValueError("toy category must not be empty")
        if item.toy_id in self._index:
            raise ValueError(f"duplicate toy_id: {item.toy_id}")

        self._items.append(item)
        self._index[item.toy_id] = item
        return item

    def mark_repaired(self, toy_id: str) -> ToyItem:
        """Mark a queued toy as repaired and ready for sleigh dispatch."""
        if toy_id not in self._index:
            raise KeyError(f"unknown toy_id: {toy_id}")
        item = self._index[toy_id]
        item.ready_for_sleigh = True
        return item

    def dequeue_ready(self) -> ToyItem | None:
        """Pop the oldest toy that is marked ready_for_sleigh."""
        for idx, item in enumerate(self._items):
            if item.ready_for_sleigh:
                self._items.pop(idx)
                del self._index[item.toy_id]
                return item
        return None

    def pending_count(self) -> int:
        """Return count of toys still waiting for repair."""
        return sum(1 for item in self._items if not item.ready_for_sleigh)

    def list_items(self) -> list[ToyItem]:
        """Return a shallow snapshot of queued toys."""
        return list(self._items)


@dataclass(frozen=True)
class AssemblyShift:
    """Single shift block on the North Pole workshop toy assembly line."""

    elf_name: str
    start_hour: int
    end_hour: int
    bench_number: int = 1


def schedule_assembly_shift(
    existing: list[AssemblyShift],
    candidate: AssemblyShift,
) -> list[AssemblyShift]:
    """Validate and add an assembly shift without overlapping an occupied bench."""
    if not candidate.elf_name or not candidate.elf_name.strip():
        raise ValueError("elf_name must not be empty")
    if candidate.bench_number < 1:
        raise ValueError("bench_number must be >= 1")
    if not (0 <= candidate.start_hour < candidate.end_hour <= 24):
        raise ValueError("shift hours must satisfy 0 <= start_hour < end_hour <= 24")

    for shift in existing:
        if shift.bench_number != candidate.bench_number:
            continue
        overlaps = (
            candidate.start_hour < shift.end_hour
            and shift.start_hour < candidate.end_hour
        )
        if overlaps:
            raise ValueError(
                f"bench {candidate.bench_number} conflict between {shift.elf_name} "
                f"({shift.start_hour}-{shift.end_hour}) and {candidate.elf_name} "
                f"({candidate.start_hour}-{candidate.end_hour})"
            )

    updated = list(existing)
    updated.append(candidate)
    updated.sort(key=lambda s: (s.bench_number, s.start_hour, s.end_hour))
    return updated
