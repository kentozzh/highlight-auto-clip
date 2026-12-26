"""Build a portable offline review page from a verified package manifest."""
import argparse
import hashlib
import json
from pathlib import Path
from urllib.parse import quote


def build(directory: Path):
    root = directory.resolve(strict=True)
    data = json.loads((root / "manifest.json").read_text(encoding="utf8"))
    rows = data["files"]
    if not rows or len(rows) != data["count"] or data["file_count"] != 2 * len(rows):
        raise ValueError("Incomplete package")
    for i, row in enumerate(rows, 1):
        if row["index"] != i or set(row["files"]) != {"highlight", "prefixed"}:
            raise ValueError("Unexpected clip or missing version")
        for item in row["files"].values():
            name = Path(item["url"])
            path = (root / name).resolve(strict=True)
            if name.is_absolute() or not path.is_relative_to(root) or path.suffix.lower() != ".mp4":
                raise ValueError("Expected a local MP4 in the package")
            with path.open("rb") as stream:
                if item["passed"] is not True or hashlib.file_digest(stream, "sha256").hexdigest() != item["sha256"]:
                    raise ValueError(f"Unverified media in clip {i}")
            item["url"] = quote(path.relative_to(root).as_posix())
    template = Path(__file__).with_name("review.html").read_text(encoding="utf8")
    payload = json.dumps(rows, ensure_ascii=False, allow_nan=False).replace("<", r"\u003c")
    output = root / "review.html"
    with output.open("x", encoding="utf8") as stream:
        stream.write(template.replace("__PAYLOAD__", payload))
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(build(parser.parse_args().directory))
