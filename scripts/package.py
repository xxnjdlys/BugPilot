#!/usr/bin/env python3.13
"""Create a macOS BugPilot distribution from an already built SPA."""

import argparse
import os
from pathlib import Path
import sys
import tarfile
import tempfile

if __package__:
    from .install import InstallError, SOURCE, payload_files, validate_payload
else:
    from install import InstallError, SOURCE, payload_files, validate_payload


def build(root, output=None):
    version = validate_payload(root)
    release = f"bugpilot-{version}-macos"
    output = Path(output) if output else root / "dist" / f"{release}.tar.gz"
    if not output.name.endswith(".tar.gz"):
        raise InstallError("The package filename must end with .tar.gz.")
    files = tuple(payload_files(root))
    output.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(output):
        raise InstallError(
            f"Package already exists; choose a new --output path: {output}"
        )
    with tempfile.TemporaryDirectory(
        prefix=".bugpilot-package-", dir=output.parent
    ) as directory:
        archive = Path(directory) / "release.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for relative in files:
                source = root / relative
                entry = tar.gettarinfo(str(source), f"{release}/{relative.as_posix()}")
                if not entry.isfile():
                    raise InstallError(f"Not a regular release file: {relative}")
                entry.uid = entry.gid = 0
                entry.uname = entry.gname = ""
                entry.mode = 0o644
                with source.open("rb") as stream:
                    tar.addfile(entry, stream)
        # Publish atomically without overwriting another release, even if it was created during the build.
        os.link(archive, output)
    return output.resolve()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        help="destination .tar.gz file (default: dist/bugpilot-VERSION-macos.tar.gz)",
    )
    args = parser.parse_args()
    print(build(SOURCE, args.output))


if __name__ == "__main__":
    try:
        main()
    except (InstallError, OSError, ValueError) as exc:
        sys.exit(f"BugPilot package: {exc}")
