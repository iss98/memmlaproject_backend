"""Public modeling tasks and scoped research reference notes."""

from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Literal
from unicodedata import normalize


PeerRole = Literal["realistic", "mathematical"]
_CATALOG_PATH = Path(__file__).with_name("peer_tasks.json")
_LIST_MARKER = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_HEADING_MARKER = re.compile(r"^#{1,6}\s+")


def _name_key(value: str) -> str:
    return " ".join(normalize("NFKC", value).casefold().split())


def _stem_key(value: str, stage_title: str) -> str:
    lines = [_LIST_MARKER.sub("", line).strip() for line in normalize("NFC", value).splitlines()]
    lines = [line for line in lines if line]
    if lines and _HEADING_MARKER.sub("", lines[0]) == stage_title:
        lines = lines[1:]
    return " ".join(" ".join(lines).split())


@lru_cache(maxsize=1)
def _catalog() -> tuple[dict[str, dict], dict[str, dict]]:
    tasks = json.loads(_CATALOG_PATH.read_text(encoding="utf-8"))
    by_id = {_name_key(task["id"]): task for task in tasks}
    by_name = {
        _name_key(name): task
        for task in tasks
        for name in (task["id"], task["title"], *task["aliases"])
    }
    return by_id, by_name


def public_catalog() -> list[dict]:
    """Return only data that can be shown to an admin importing a problem."""
    by_id, _ = _catalog()
    return [
        {"id": task["id"], "name": task["title"],
         "phases": [{"stem": stage["stem"], "image_url": ""} for stage in task["stages"]]}
        for task in by_id.values()
    ]


def valid_catalog_id(task_id: str) -> bool:
    by_id, _ = _catalog()
    return isinstance(task_id, str) and _name_key(task_id) in by_id


def catalog_context(problem: dict, phase_index: int, role: PeerRole) -> list[dict]:
    """Return one peer's notes for published phases of a linked or unchanged task."""
    if type(phase_index) is not int or not 0 <= phase_index < 5:
        raise ValueError("phase_index must be between 0 and 4")
    if role not in ("realistic", "mathematical"):
        raise ValueError("unknown peer role")

    by_id, by_name = _catalog()
    task_id = problem.get("catalog_task_id")
    if "catalog_task_id" in problem:
        task = by_id.get(_name_key(task_id)) if isinstance(task_id, str) else None
    else:
        name = problem.get("name")
        task = by_name.get(_name_key(name)) if isinstance(name, str) else None

    phases = problem.get("phases")
    if task is None or not isinstance(phases, list) or len(phases) <= phase_index:
        return []

    released = task["stages"][:phase_index + 1]
    for reference, phase in zip(released, phases, strict=False):
        stem = phase.get("stem") if isinstance(phase, dict) else None
        if not isinstance(stem, str) or not stem.strip():
            return []
        if not task_id and _stem_key(stem, reference["title"]) != _stem_key(reference["stem"], reference["title"]):
            return []

    return [
        {"phase_index": index, "stage_id": stage["id"], "stage_title": stage["title"],
         "notes": list(stage[role])}
        for index, stage in enumerate(released)
    ]
