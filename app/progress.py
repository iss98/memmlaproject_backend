"""Pure transition rules for the 4-question, 5-phase modeling sequence."""


def advance_progress(item: dict, uid: str, stage: int):
    positions = dict(item["positions"])
    ready = dict(item["ready"])
    if positions.get(uid) != stage:
        raise ValueError("stale stage")
    ready[uid] = True
    shared = stage < 5 or stage >= 15
    last_individual_phase = stage == 14
    if shared or last_individual_phase:
        if all(ready.get(member) and positions.get(member) == stage for member in item["student_ids"]):
            for member in item["student_ids"]:
                positions[member] = stage + 1
                ready[member] = False
    else:
        positions[uid] = stage + 1
        ready[uid] = False
    return positions, ready, positions[uid] != stage
