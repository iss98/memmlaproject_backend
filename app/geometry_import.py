"""Read prepared pilot scaffolds without resolving client paths on the server."""

import io
import hashlib
import json
import re
import uuid
import zipfile
from copy import deepcopy
from pathlib import PurePosixPath


ASSET_RE = re.compile(r"[a-f0-9]{32}\.(png|jpg|webp)")


def catalog_targets(teacher, ids_key, definitions_key):
    ids = teacher.get(ids_key, [])
    definitions = teacher.get(definitions_key, [])
    if not isinstance(ids, list) or not isinstance(definitions, list):
        raise ValueError(f"{ids_key}, {definitions_key}는 배열이어야 합니다.")
    ids = list(ids)
    parsed = {}
    for row in definitions:
        if not isinstance(row, dict):
            raise ValueError(f"{definitions_key}에는 id, name, description 객체를 넣으세요.")
        values = {key: row.get(key, "") for key in ("id", "name", "description")}
        if any(not isinstance(value, str) for value in values.values()):
            raise ValueError("분류 ID·이름·설명은 문자열이어야 합니다.")
        values = {key: value.strip() for key, value in values.items()}
        if not values["id"] or len(values["id"]) > 150 or len(values["name"]) > 150 or len(values["description"]) > 2000:
            raise ValueError("분류 ID·이름은 150자, 설명은 2000자 이하로 입력하세요.")
        if values["id"] in parsed and parsed[values["id"]] != values:
            raise ValueError(f"같은 분류 ID의 내용이 다릅니다: {values['id']}")
        parsed[values["id"]] = values
        if values["id"] not in ids:
            ids.append(values["id"])
    if any(not isinstance(value, str) or not value.strip() or len(value.strip()) > 150 for value in ids):
        raise ValueError("분류 ID는 비어 있지 않은 150자 이하 문자열이어야 합니다.")
    ids = [value.strip() for value in ids]
    if len(ids) != len(set(ids)):
        raise ValueError("목표 인지요소·오개념 ID를 중복 없이 입력하세요.")
    return ids, list(parsed.values())


def plan_catalog_links(problems, catalogs):
    """Stage catalog additions/links without writing; commit with the imported problems."""
    changes = {}
    for kind, target_key, linked_key in (
        ("attributes", "target_cognitive_element_ids", "cognitive_attribute_ids"),
        ("misconceptions", "target_misconception_ids", "misconception_ids"),
    ):
        records = {item["id"]: deepcopy(item) for item in catalogs[kind]}
        lookup = {}

        def index(record):
            for alias in [record["id"], record.get("name", ""), *record.get("source_ids", [])]:
                if alias:
                    lookup.setdefault(alias.casefold(), set()).add(record["id"])

        for record in records.values():
            index(record)
        definitions = {}
        for problem in problems:
            for definition in problem.get("source_metadata", {}).get("catalog_definitions", {}).get(kind, []):
                source_id = definition["id"]
                previous = definitions.get(source_id)
                if previous and previous != definition:
                    raise ValueError(f"같은 분류 ID의 내용이 다릅니다: {source_id}")
                definitions[source_id] = definition
        for problem in problems:
            linked = []
            for source_id in problem[target_key]:
                definition = definitions.get(source_id, {})
                name = definition.get("name") or source_id
                matches = lookup.get(source_id.casefold(), set()) or lookup.get(name.casefold(), set())
                if len(matches) > 1:
                    raise ValueError(f"분류가 여러 항목과 일치합니다. 분류 목록을 확인하세요: {source_id}")
                if matches:
                    record = records[next(iter(matches))]
                    original = deepcopy(record)
                    record["source_ids"] = list(dict.fromkeys([*record.get("source_ids", []), source_id]))
                    # Keep a researcher's existing edits; enrich only an empty/code placeholder.
                    if record.get("name", "") in ("", source_id) and definition.get("name"):
                        record["name"] = name
                    if not record.get("description") and definition.get("description"):
                        record["description"] = definition["description"]
                    if original != record:
                        changes[(kind, record["id"])] = {"fields": record, "new": changes.get((kind, record["id"]), {}).get("new", False)}
                else:
                    record = {"id": "import_" + hashlib.sha256(source_id.casefold().encode()).hexdigest(),
                              "name": name, "description": definition.get("description", ""), "source_ids": [source_id]}
                    records[record["id"]] = record
                    changes[(kind, record["id"])] = {"fields": record, "new": True}
                index(record)
                if record["id"] not in linked:
                    linked.append(record["id"])
            problem[linked_key] = linked
    return changes


def read_bundle(data, filename, difficulty):
    assets = {}
    archive = None
    base = PurePosixPath(".")
    if filename.lower().endswith(".zip"):
        archive = zipfile.ZipFile(io.BytesIO(data))
        entries = archive.infolist()
        if len(entries) > 2500 or sum(entry.file_size for entry in entries) > 100 * 1024 * 1024:
            raise ValueError("ZIP은 압축 해제 기준 100MB, 2500개 파일 이하만 등록할 수 있습니다.")
        names = [entry.filename for entry in entries if not entry.is_dir()]
        if len(names) != len(set(names)):
            raise ValueError("ZIP에 중복된 파일 경로가 있습니다.")
        if any("\\" in name or PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts or ":" in name for name in names):
            raise ValueError("ZIP에는 폴더 내부의 상대 경로만 사용할 수 있습니다.")
        candidates = [name for name in names if name.lower().endswith(".json") and not name.startswith("__MACOSX/")]
        preferred = [name for name in candidates if PurePosixPath(name).name == "pilot_scaffolds_4_v2.json"]
        candidates = preferred or candidates
        if len(candidates) != 1:
            raise ValueError("ZIP에 등록할 pilot_scaffolds_4_v2.json 하나를 포함하세요.")
        source = candidates[0]
        base = PurePosixPath(source).parent
        if archive.getinfo(source).file_size > 5 * 1024 * 1024:
            raise ValueError("JSON은 5MB 이하만 등록할 수 있습니다.")
        payload = json.loads(archive.read(source).decode("utf-8-sig"))
    elif filename.lower().endswith(".json"):
        if len(data) > 5 * 1024 * 1024:
            raise ValueError("JSON은 5MB 이하만 등록할 수 있습니다.")
        payload = json.loads(data.decode("utf-8-sig"))
    else:
        raise ValueError("JSON 또는 JSON과 이미지가 들어 있는 ZIP을 선택하세요.")

    resolved = {}

    def image(value):
        if not value:
            return ""
        if ASSET_RE.fullmatch(value):
            return value
        path = PurePosixPath(value)
        if "\\" in value or path.is_absolute() or ".." in path.parts or ":" in value:
            raise ValueError(f"허용되지 않는 이미지 경로: {value}")
        if not archive:
            raise ValueError(f"이미지 파일이 필요합니다: {value}. JSON과 참조 이미지를 같은 ZIP에 넣으세요.")
        name = str(base / path)
        if name in resolved:
            return resolved[name]
        try:
            info = archive.getinfo(name)
        except KeyError:
            parts = path.parts
            aliases = []
            if "scaffolds" in parts and len(parts) >= 3:
                aliases.append(str(base / "scaffolding" / parts[-2] / parts[-1]))
            if len(parts) == 2:
                aliases.append(str(base / "image" / f"{parts[0]}_{parts[1]}"))
            for alias in aliases:
                try:
                    info = archive.getinfo(alias)
                    name = alias
                    break
                except KeyError:
                    continue
            else:
                raise ValueError(f"ZIP에서 이미지를 찾을 수 없습니다: {name}") from None
        if info.file_size > 8 * 1024 * 1024:
            raise ValueError(f"이미지는 8MB 이하만 등록할 수 있습니다: {name}")
        content = archive.read(name)
        ext = path.suffix.lower().lstrip(".")
        if ext == "jpeg":
            ext = "jpg"
        valid = (ext == "png" and content.startswith(b"\x89PNG\r\n\x1a\n") or
                 ext == "jpg" and content.startswith(b"\xff\xd8\xff") or
                 ext == "webp" and content.startswith(b"RIFF") and content[8:12] == b"WEBP")
        if not valid:
            raise ValueError(f"지원하지 않거나 손상된 이미지입니다: {name}")
        asset_id = f"{uuid.uuid4().hex}.{ext}"
        assets[asset_id] = content
        resolved[name] = asset_id
        return asset_id

    items = payload.get("items", [])
    if payload.get("schema_version") != 2 or not isinstance(items, list) or not 1 <= len(items) <= 200:
        raise ValueError("schema_version=2, 1~200개의 items가 필요합니다.")
    result = []
    for item in items:
        student, teacher = item["student"], item["teacher"]
        cognitive_ids, cognitive_definitions = catalog_targets(teacher, "target_cognitive_element_ids", "target_cognitive_elements")
        misconception_ids, misconception_definitions = catalog_targets(teacher, "target_misconception_ids", "target_misconceptions")
        result.append({
            "title": student.get("title", ""), "course": item.get("course", ""),
            "stem": student["stem"], "solution": teacher["solution"], "answer": teacher["answer"],
            "difficulty": item.get("difficulty") or difficulty,
            "image_url": image(student.get("initial_image")), "steps": teacher["steps"],
            "hints": [{**hint, "image": image(hint.get("image"))} for hint in student["hints"]],
            "target_cognitive_element_ids": cognitive_ids,
            "target_misconception_ids": misconception_ids,
            "source_metadata": {"source_id": item.get("id"), "experiment_version": payload.get("experiment_version"),
                                "figure_role": student.get("figure_role"), "warning": payload.get("warning"),
                                "source_validation": teacher.get("source_validation"),
                                "scaffold_validation": teacher.get("scaffold_validation"),
                                "scaffolding_file": teacher.get("scaffolding_file"),
                                "catalog_definitions": {"attributes": cognitive_definitions, "misconceptions": misconception_definitions}},
        })
    if archive:
        archive.close()
    return result, assets
