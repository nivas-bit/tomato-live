"""Packs the project into dist/<name>.zip, leaving out secrets and local files.

Run with: python scripts/make_zip.py tomato-live-phase-a
"""
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = {
    ".env", ".git", ".venv", ".local", ".claude", ".pytest_cache", "__pycache__", "dist",
}

name = sys.argv[1]
target = ROOT / "dist" / f"{name}.zip"
target.parent.mkdir(exist_ok=True)

with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
    # Only walk into folders we keep; .venv alone has thousands of files.
    for top in sorted(ROOT.iterdir()):
        if top.name in SKIP:
            continue
        files = sorted(top.rglob("*")) if top.is_dir() else [top]
        for file in files:
            path = file.relative_to(ROOT)
            if file.is_file() and not SKIP & set(path.parts):
                archive.write(file, Path("tomato-live") / path)
                print(path.as_posix())
print("Created", target)
