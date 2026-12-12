"""Local task routing for agents. The catalogue remains the sole source of recipes."""

import re
from typing import Literal

AllocationBasis = Literal["none", "user-requested", "measured-hotspot"]

# These are lexical hints, never observations about the caller's repository.
# Order puts the more specific coordination and flow-control questions first.
_SIGNALS = {
    "change-boundaries": r"конфликт\w*|слияни\w*|merge|conflicts?|mrs?|prs?|pull requests?|co-change",
    "feature-module": r"декомпоз\w*|разби(?:ть|ва\w*)|папк\w*|модул\w*|decompos\w*|folders?|split|modules?|modular\w*",
    "bounded-buffering": r"буфер\w*|очеред\w*|обратн\w+ давлен\w*|backpressure|buffers?\w*|bounded queue|batching",
    "async-io": r"асинхрон\w*|ожидани\w+ (?:ответ\w*|сети|ввод\w*)|async\w*|await|non.blocking|i/o",
    "bounded-parallelism": r"параллел\w*|распараллел\w*|parallel\w*|concurren\w*|worker pool|cpu.bound",
    "zero-allocation": r"аллокаци\w*|выделени\w+ памяти|без выделени\w*|allocations?|zero.alloc\w*|arraypool",
}
_RULES = {key: re.compile(r"\b(?:" + pattern + r")\b") for key, pattern in _SIGNALS.items()}
_PARALLEL_CHANGES = re.compile(
    r"\b(?:параллел\w*|parallel|concurrent) (?:mrs?|prs?|ветк\w*|branches|(?:pull|merge) requests?)\b")


def task_patterns(task: str, allocation_basis: AllocationBasis) -> tuple[list[str], bool]:
    """Return matching topics and whether a memory optimization still needs measurements."""
    words = " ".join(task.casefold().replace("ё", "е").split())
    # A branch is not a worker. Keep independent CPU signals elsewhere in the task.
    words = _PARALLEL_CHANGES.sub("mr", words)
    words = re.sub(r"\b(?:в первую очередь|sql merge|merge into)\b", " ", words)
    matches = [key for key, pattern in _RULES.items() if pattern.search(words)]
    measure_first = "zero-allocation" in matches and allocation_basis == "none"
    if measure_first:
        matches.remove("zero-allocation")
    return matches, measure_first
