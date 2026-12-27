"""Build the pinned BSD SILK SDK and the project's small Windows adapter."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
COMMIT = "507be6bca8ce1fb977a061481f1d79e8c610e309"
SOURCE_URL = f"https://codeload.github.com/kn007/silk-v3-decoder/tar.gz/{COMMIT}"
RESOURCE = ROOT / "resources" / "silk"
SDK_ARCHIVE = RESOURCE / "silk-sdk-1.0.9.tar.gz"


def fetch_sdk():
    # Copy only the regular SDK source/interface members. Do not run or copy
    # upstream shell scripts, executables or the external project's wrapper.
    payload = urllib.request.urlopen(SOURCE_URL, timeout=45).read()
    members = []
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as source:
        for member in source:
            parts = PurePosixPath(member.name).parts
            if (len(parts) != 4 or parts[1] != "silk" or parts[2] not in {"src", "interface"}
                    or not member.isfile() or Path(parts[3]).suffix not in {".c", ".h"}):
                continue
            content = source.extractfile(member).read()
            if b"Skype Limited" not in content[:4096]:
                raise RuntimeError("SDK source is missing the expected redistribution notice")
            members.append(("/".join(parts[2:]), content))
    if not members:
        raise RuntimeError("SDK source archive was empty")
    archive = io.BytesIO()
    with gzip.GzipFile(fileobj=archive, mode="wb", mtime=0, filename="") as zipped:
        with tarfile.open(fileobj=zipped, mode="w") as target:
            for name, content in sorted(members):
                member = tarfile.TarInfo(name)
                member.size, member.mode, member.mtime = len(content), 0o644, 0
                target.addfile(member, io.BytesIO(content))
    RESOURCE.mkdir(parents=True, exist_ok=True)
    SDK_ARCHIVE.write_bytes(archive.getvalue())
    api = next(content for name, content in members if name == "interface/SKP_Silk_SDK_API.h")
    license_text = api.split(b"***********************************************************************/", 1)[0].decode("utf-8")
    license_text = license_text.split("\n", 1)[1].rstrip() + "\n"
    (RESOURCE / "SILK-LICENSE.txt").write_text(license_text, encoding="utf-8", newline="\n")
    (RESOURCE / "source.json").write_text(json.dumps({
        "component": "Skype SILK SDK", "version": "1.0.9", "source_url": SOURCE_URL,
        "commit": COMMIT, "upstream_archive_sha256": hashlib.sha256(payload).hexdigest(),
        "sdk_archive_sha256": hashlib.sha256(archive.getvalue()).hexdigest(),
        "sdk_files": len(members), "license": "BSD redistribution terms, see SILK-LICENSE.txt",
        "adapter": "silk_codec.c (project-authored; upstream wrappers are not included)",
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build(output):
    compiler = shutil.which("gcc")
    if not compiler:
        raise RuntimeError("A Windows x64 MinGW GCC is required to rebuild the SILK adapter")
    provenance = json.loads((RESOURCE / "source.json").read_text("utf-8"))
    if hashlib.sha256(SDK_ARCHIVE.read_bytes()).hexdigest() != provenance["sdk_archive_sha256"]:
        raise RuntimeError("Pinned SDK archive hash mismatch")
    with tempfile.TemporaryDirectory(prefix="wechat-silk-build-") as temporary:
        stage = Path(temporary).resolve()
        with tarfile.open(SDK_ARCHIVE, mode="r:gz") as source:
            for member in source:
                parts = PurePosixPath(member.name).parts
                if (len(parts) != 2 or parts[0] not in {"src", "interface"} or not member.isfile()
                        or Path(parts[1]).suffix not in {".c", ".h"}):
                    raise RuntimeError("SDK archive contains an unexpected file")
                destination = stage.joinpath(*parts)
                if not destination.is_relative_to(stage):
                    raise RuntimeError("SDK source path escaped the build workspace")
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(source.extractfile(member).read())
        binary = stage / "silk_codec.exe"
        command = [compiler, "-std=c99", "-O2", "-fwrapv", "-fno-strict-aliasing", "-static", "-static-libgcc",
                   "-s", "-Wl,--no-insert-timestamp", "-I", str(stage / "src"), "-I", str(stage / "interface"),
                   str(RESOURCE / "silk_codec.c"), *(str(path) for path in sorted((stage / "src").glob("*.c"))),
                   "-lm", "-o", str(binary)]
        subprocess.run(command, check=True, capture_output=True, timeout=240,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(binary, output)
    return {"output": str(output), "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            "compiler": subprocess.check_output([compiler, "--version"], text=True).splitlines()[0],
            "source": provenance}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Fetch the pinned regular SDK sources")
    parser.add_argument("--output", type=Path, default=RESOURCE / "silk_codec.exe")
    parser.add_argument("--report", type=Path)
    options = parser.parse_args()
    if options.fetch:
        fetch_sdk()
    report = build(options.output)
    if options.report:
        options.report.parent.mkdir(parents=True, exist_ok=True)
        options.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": report["output"], "sha256": report["sha256"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
