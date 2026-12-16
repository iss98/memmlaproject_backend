"""Package the local pilot JSON and its referenced PNGs for the teacher upload."""

import argparse
import json
import sys
import zipfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.geometry_import import read_bundle


def build(source, destination):
    payload = json.loads(source.read_text(encoding="utf-8-sig"))
    images = {}
    for item in payload["items"]:
        student = item["student"]
        references = [student.get("initial_image"), *(hint.get("image") for hint in student["hints"])]
        for reference in filter(None, references):
            parts = PurePosixPath(reference).parts
            if ".." in parts or PurePosixPath(reference).is_absolute():
                raise ValueError(f"Invalid path: {reference}")
            candidates = [source.parent / Path(*parts)]
            if "scaffolds" in parts:
                candidates.append(source.parent / "scaffolding" / parts[-2] / parts[-1])
            if len(parts) == 2:
                candidates.append(source.parent / "image" / f"{parts[0]}_{parts[1]}")
            found = next((candidate for candidate in candidates if candidate.is_file()), None)
            if found is None:
                raise FileNotFoundError(reference)
            images[reference] = found
    # Resolve everything before creating the archive; do not include unrelated files.
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(source, "pilot_scaffolds_4_v2.json")
        for reference, path in images.items():
            archive.write(path, reference)
    problems, assets = read_bundle(destination.read_bytes(), destination.name, "medium")
    print(f"Validated {len(problems)} problems and {len(assets)} images: {destination}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    build(args.source.resolve(), args.destination.resolve())
