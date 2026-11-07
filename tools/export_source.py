#!/usr/bin/env python3
"""Create a history-free, audited public source directory and ZIP archive."""

import argparse
import hashlib
import json
import shutil
import zipfile
from pathlib import Path

from release_review import public_inventory, review_files


def export_source(root: Path, output: Path) -> dict:
    root = root.resolve()
    output = output.absolute()
    archive = output.with_suffix(".zip")
    if output.exists() or output.is_symlink() or archive.exists() or archive.is_symlink():
        raise ValueError("export destination must be new")
    files = public_inventory(root)
    report = review_files(root, files)
    if report["findings"]:
        raise ValueError("public inventory failed review; run tools/release_review.py")
    # Freeze reviewed bytes once. Never copy paths wholesale or include .git metadata.
    contents = {}
    for name, digest in report["manifest"].items():
        data = (root / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("source changed after review")
        contents[name] = data
    contents["SOURCE-MANIFEST.json"] = (
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    ).encode()
    output.mkdir(parents=True, exist_ok=False)
    archive_created = False
    try:
        for name, data in contents.items():
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o644)
        with archive.open("xb") as stream:
            archive_created = True
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                for name, data in sorted(contents.items()):
                    info = zipfile.ZipInfo(f"{output.name}/{name}")
                    info.external_attr = 0o100644 << 16
                    info.compress_type = zipfile.ZIP_DEFLATED
                    bundle.writestr(info, data)
    except Exception:
        shutil.rmtree(output)  # Only the new export created by this invocation.
        if archive_created:
            archive.unlink(missing_ok=True)
        raise
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output", type=Path, help="new destination, usually dist/cm205b-airscan-source"
    )
    args = parser.parse_args()
    try:
        report = export_source(Path(__file__).resolve().parents[1], args.output)
    except (ValueError, OSError):
        parser.exit(1, "Export failed; check the inventory report and use a new destination.\n")
    print(
        f"Exported {report['files']} audited files and SOURCE-MANIFEST.json, without Git history."
    )


if __name__ == "__main__":
    main()
