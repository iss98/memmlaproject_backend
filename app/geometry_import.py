"""Read prepared pilot scaffolds without resolving client paths on the server."""

import io
import json
import re
import uuid
import zipfile
from pathlib import PurePosixPath


ASSET_RE = re.compile(r"[a-f0-9]{32}\.(png|jpg|webp)")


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
        result.append({
            "title": student.get("title", ""), "course": item.get("course", ""),
            "stem": student["stem"], "solution": teacher["solution"], "answer": teacher["answer"],
            "difficulty": item.get("difficulty") or difficulty,
            "image_url": image(student.get("initial_image")), "steps": teacher["steps"],
            "hints": [{**hint, "image": image(hint.get("image"))} for hint in student["hints"]],
            "target_cognitive_element_ids": teacher.get("target_cognitive_element_ids", []),
            "target_misconception_ids": teacher.get("target_misconception_ids", []),
            "source_metadata": {"source_id": item.get("id"), "experiment_version": payload.get("experiment_version"),
                                "figure_role": student.get("figure_role"), "warning": payload.get("warning"),
                                "source_validation": teacher.get("source_validation"),
                                "scaffold_validation": teacher.get("scaffold_validation"),
                                "scaffolding_file": teacher.get("scaffolding_file")},
        })
    if archive:
        archive.close()
    return result, assets
