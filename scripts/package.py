#!/usr/bin/env python3.13
"""Package the prebuilt SPA and sources for the current host platform."""

import argparse
import gzip
import hashlib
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
    system = {"darwin": "macos", "linux": "linux"}.get(sys.platform)
    if not system:
        raise InstallError("Unsupported release platform")
    release = f"bugpilot-{version}-{system}"
    output = Path(output) if output else root / "dist" / f"{release}.tar.gz"
    if not output.name.endswith(".tar.gz") or any(c in output.name for c in "\n\r\\"):
        raise InstallError("The package filename must end with .tar.gz.")
    files = tuple(payload_files(root))
    output.parent.mkdir(parents=True, exist_ok=True)
    sidecar = output.with_name(output.name + ".sha256")
    for path in (output, sidecar):
        if os.path.lexists(path):
            raise InstallError(
                f"Package already exists; choose a new --output path: {path}"
            )
    with tempfile.TemporaryDirectory(
        prefix=".bugpilot-package-", dir=output.parent
    ) as directory:
        archive = Path(directory) / "release.tar.gz"
        with (
            archive.open("wb") as stream,
            gzip.GzipFile(
                filename="", fileobj=stream, mode="wb", mtime=0
            ) as compressed,
            tarfile.open(fileobj=compressed, mode="w") as tar,
        ):
            for relative in files:
                source = root / relative
                entry = tar.gettarinfo(str(source), f"{release}/{relative.as_posix()}")
                if not entry.isfile():
                    raise InstallError(f"Not a regular release file: {relative}")
                entry.uid = entry.gid = 0
                entry.uname = entry.gname = ""
                entry.mode = 0o644
                entry.mtime = 0
                with source.open("rb") as stream:
                    tar.addfile(entry, stream)
        with archive.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        checksum = Path(directory) / "release.sha256"
        checksum.write_text(f"{digest}  {output.name}\n", encoding="utf-8")
        # Do not overwrite another publisher's file even during the final two links.
        os.link(archive, output)
        try:
            os.link(checksum, sidecar)
        except (OSError, KeyboardInterrupt):
            if output.exists() and output.samefile(archive):
                output.unlink()
            raise
    return output.resolve()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        help="destination .tar.gz file (default: dist/bugpilot-VERSION-PLATFORM.tar.gz)",
    )
    args = parser.parse_args()
    print(build(SOURCE, args.output))


if __name__ == "__main__":
    try:
        main()
    except (InstallError, OSError, ValueError) as exc:
        sys.exit(f"BugPilot package: {exc}")
