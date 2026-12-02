"""Create a clean Windows portable release without copying local user data.

The payload is an explicit allowlist. Browser profiles, downloads and settings
are never read. Dependency license documents are collected from the current
Python environment; dependencies themselves are taken only from the build.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import zipfile


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TOP_DIRECTORY = "Shiying"
CHUNK_SIZE = 1024 * 1024
CONFIGURED_DISTRIBUTIONS = (
    "altgraph", "brotli", "certifi", "charset-normalizer", "customtkinter",
    "darkdetect", "greenlet", "idna", "imageio-ffmpeg", "mutagen", "packaging",
    "pefile", "Pillow", "playwright", "pycryptodomex", "pyee", "pyinstaller",
    "pyinstaller-hooks-contrib", "pywin32-ctypes", "requests", "setuptools",
    "typing_extensions", "urllib3", "websockets", "yt-dlp", "yt-dlp-ejs",
)
ALLOWED_ROOT_FILES = frozenset({
    "拾影.exe", "使用说明.txt", "third_party_notices.md", "license",
})
ALLOWED_ROOT_DIRECTORIES = frozenset({"_internal", "tools", "licenses"})
PROFILE_FILE_NAMES = frozenset({
    "cookies", "cookies-journal", "login data", "login data-journal",
    "history", "history-journal", "web data", "web data-journal",
    "preferences", "secure preferences", "local state", "visited links",
    "favicons", "favicons-journal", "top sites", "top sites-journal",
    "network persistent state", "settings.json", "cookies.txt", "cookies.json",
})


@dataclass(frozen=True)
class PayloadEntry:
    source: Path
    archive_name: str


def _project_path(value: str | Path) -> Path:
    path = Path(value)
    return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def blocked_member_reason(name: str) -> str | None:
    """Validate portable member paths without rejecting real browser code."""
    if not name or "\\" in name or name.startswith("/"):
        return "invalid archive path"
    raw_parts = name.rstrip("/").split("/")
    parts = PurePosixPath(name.rstrip("/")).parts
    if len(parts) < 2 or any(part in {"", ".", ".."} for part in raw_parts):
        return "invalid archive path"
    if parts[0] != TOP_DIRECTORY:
        return "unexpected top-level directory"
    lowered = tuple(part.casefold() for part in parts)
    if len(parts) == 2:
        allowed = lowered[1] in ALLOWED_ROOT_FILES or (
            name.endswith("/") and lowered[1] in ALLOWED_ROOT_DIRECTORIES)
        if not allowed:
            return "outside the portable allowlist"
    elif lowered[1] not in ALLOWED_ROOT_DIRECTORIES:
        return "outside the portable allowlist"
    basename = lowered[-1]
    if basename in PROFILE_FILE_NAMES:
        return "browser profile or local settings file"
    if basename == ".env" or basename.startswith(".env."):
        return "environment credential file"
    if basename.endswith((".log", ".cookies", ".sqlite", ".sqlite3", ".db")):
        return "local log, cookie or database file"
    return None


def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _walk_files(folder: Path):
    """Do not follow symbolic links or Windows junctions into private folders."""
    if _is_link(folder):
        raise ValueError(f"Refusing a linked payload directory: {folder.name}")
    base = folder.resolve()
    for directory, directories, files in os.walk(folder, followlinks=False):
        parent = Path(directory)
        directories[:] = sorted(name for name in directories if not _is_link(parent / name))
        for name in sorted(files):
            path = parent / name
            if _is_link(path) or not path.is_file():
                continue
            try:
                path.resolve().relative_to(base)
            except ValueError:
                continue
            yield path, path.relative_to(folder).as_posix()


def _is_license_document(path: str) -> bool:
    name = PurePosixPath(path.replace("\\", "/")).name.casefold()
    if name.endswith((".py", ".pyc", ".js", ".dll", ".pyd", ".exe")):
        return False
    for label in ("license", "licence", "copying", "notice"):
        if (name == label or name.startswith(label + ".") or name.startswith(label + "-")
                or name.endswith("." + label)):
            return True
    return False


def _license_relative_path(file: str) -> str:
    parts = PurePosixPath(file.replace("\\", "/")).parts
    if parts and parts[0].endswith(".dist-info"):
        parts = parts[1:]
        if parts and parts[0] == "licenses":
            parts = parts[1:]
    if not parts or any(part in {"..", "."} for part in parts):
        raise ValueError("Invalid license document path in installed distribution")
    return PurePosixPath(*parts).as_posix()


def collect_payload(source: Path, *, project_root: Path = PROJECT_ROOT,
                    dependency_names=CONFIGURED_DISTRIBUTIONS, python_prefix: Path | None = None):
    """Return whitelisted source paths, license metadata and skip counts."""
    source, project_root = source.resolve(), project_root.resolve()
    payload: dict[str, PayloadEntry] = {}
    skipped = 0

    def add(path: Path, relative: str):
        nonlocal skipped
        archive_name = f"{TOP_DIRECTORY}/{relative}"
        if blocked_member_reason(archive_name):
            skipped += 1
            return
        if _is_link(path):
            skipped += 1
            return
        key = archive_name.casefold()
        previous = payload.get(key)
        if previous is not None:
            if _file_sha256(previous.source) != _file_sha256(path):
                raise ValueError(f"Conflicting portable member: {archive_name}")
            return
        payload[key] = PayloadEntry(path, archive_name)

    executable = next((source / name for name in ("拾影.exe", "Shiying.exe")
                       if (source / name).is_file()), None)
    if executable is None:
        raise FileNotFoundError("The selected build does not contain 拾影.exe or Shiying.exe")
    add(executable, "拾影.exe")
    internal = source / "_internal"
    if not internal.is_dir():
        raise FileNotFoundError("The selected build does not contain _internal")
    internal_count = 0
    for path, relative in _walk_files(internal):
        add(path, f"_internal/{relative}")
        internal_count += 1
    if not internal_count:
        raise ValueError("The selected runtime is empty")
    tools = source / "tools" if (source / "tools").is_dir() else project_root / "tools"
    for required in ("ffmpeg.exe", "ffprobe.exe", "FFmpeg-LICENSE.txt", "FFmpeg-README.txt"):
        if not (tools / required).is_file():
            raise FileNotFoundError(f"Required media component or notice is missing: {required}")
    for path, relative in _walk_files(tools):
        add(path, f"tools/{relative}")
    for name in ("使用说明.txt", "THIRD_PARTY_NOTICES.md", "LICENSE"):
        path = source / name if (source / name).is_file() else project_root / name
        if path.is_file():
            add(path, name)
        elif name == "使用说明.txt":
            raise FileNotFoundError("使用说明.txt is missing")
    license_roots = [source / "licenses", project_root / "licenses"]
    visited_license_roots = set()
    for folder in license_roots:
        if folder.is_dir() and folder.resolve() not in visited_license_roots:
            visited_license_roots.add(folder.resolve())
            for path, relative in _walk_files(folder):
                add(path, f"licenses/{relative}")

    distributions = []
    missing_distributions = []
    for name in dependency_names:
        try:
            distribution = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            missing_distributions.append(name)
            continue
        slug = re.sub(r"[-_.]+", "-", name).lower()
        collected = 0
        for file in distribution.files or ():
            if not _is_license_document(str(file)):
                continue
            path = Path(distribution.locate_file(file))
            if not path.is_file():
                continue
            relative = _license_relative_path(str(file))
            add(path, f"licenses/{slug}/{relative}")
            collected += 1
        distributions.append({"name": distribution.metadata.get("Name", name),
                              "version": distribution.version, "license_files": collected})
    prefix = Path(python_prefix) if python_prefix is not None else Path(sys.base_prefix)
    python_license = prefix / "LICENSE.txt"
    if python_license.is_file():
        add(python_license, "licenses/python/LICENSE.txt")
    else:
        raise FileNotFoundError("The Python runtime's LICENSE.txt could not be found")
    license_summary = {"distributions": distributions, "missing_distributions": missing_distributions}
    return sorted(payload.values(), key=lambda item: item.archive_name.casefold()), license_summary, skipped


def check_archive(path: Path):
    """Validate a previously created release without extracting any member."""
    seen = set()
    total = 0
    files = 0
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            reason = blocked_member_reason(info.filename)
            if reason:
                raise ValueError(f"Forbidden release member ({reason}): {info.filename}")
            key = info.filename.casefold()
            if key in seen:
                raise ValueError(f"Duplicate Windows archive member: {info.filename}")
            seen.add(key)
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError("Release archive contains a symbolic link")
            if not info.is_dir():
                files += 1
                total += info.file_size
        required = {f"{TOP_DIRECTORY}/拾影.exe".casefold(), f"{TOP_DIRECTORY}/使用说明.txt".casefold(),
                    *(f"{TOP_DIRECTORY}/tools/{name}".casefold() for name in
                      ("ffmpeg.exe", "ffprobe.exe", "FFmpeg-LICENSE.txt", "FFmpeg-README.txt"))}
        if not required <= seen:
            raise ValueError("The archive is missing required portable files")
        if not any(name.startswith(f"{TOP_DIRECTORY}/_internal/".casefold()) for name in seen):
            raise ValueError("The archive is missing its runtime")
        if archive.testzip() is not None:
            raise ValueError("Release archive failed its CRC integrity check")
    return {"passed": True, "files": files, "uncompressed_bytes": total,
            "profile_files": 0, "user_data_directories": 0}


def build_release(version: str, source: Path, output: Path, *, project_root: Path = PROJECT_ROOT,
                  dependency_names=CONFIGURED_DISTRIBUTIONS, python_prefix: Path | None = None):
    if not re.fullmatch(r"[0-9][A-Za-z0-9._-]{0,63}", version):
        raise ValueError("Version may contain only numbers, letters, dots, hyphens and underscores")
    source, output = source.resolve(), output.resolve()
    for directory in (source / "_internal", source / "tools", source / "licenses", project_root / "tools"):
        if output == directory.resolve() or directory.resolve() in output.parents:
            raise ValueError("Release output must not be inside a payload directory")
    payload, licenses, skipped = collect_payload(source, project_root=project_root,
                                                dependency_names=dependency_names, python_prefix=python_prefix)
    output.mkdir(parents=True, exist_ok=True)
    filename = f"Shiying-{version}-windows-x64.zip"
    target = output / filename
    temporary = output / (filename + ".partial")
    if _is_link(temporary) or _is_link(target):
        raise ValueError("Release output may not be a symbolic link or junction")
    records = []
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6,
                             allowZip64=True) as archive:
            for entry in payload:
                info = zipfile.ZipInfo.from_file(entry.source, entry.archive_name)
                info.compress_type = zipfile.ZIP_DEFLATED
                info._compresslevel = 6
                digest = hashlib.sha256()
                size = 0
                with entry.source.open("rb") as incoming, archive.open(info, "w", force_zip64=True) as outgoing:
                    for chunk in iter(lambda: incoming.read(CHUNK_SIZE), b""):
                        outgoing.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                records.append({"path": entry.archive_name, "size": size, "sha256": digest.hexdigest()})
        check = check_archive(temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    manifest = {"format_version": 1, "application": "Shiying", "version": version,
                "platform": "windows-x64", "archive": filename, "sha256": _file_sha256(target),
                "archive_bytes": target.stat().st_size, "files_count": len(records),
                "uncompressed_bytes": sum(record["size"] for record in records),
                "blocked_member_check": {**check, "skipped_source_files": skipped},
                "license_collection": licenses, "files": records}
    manifest_path = output / (target.stem + ".manifest.json")
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sums = output / "SHA256SUMS.txt"
    sums.write_text(f"{manifest['sha256']}  {filename}\n"
                    f"{_file_sha256(manifest_path)}  {manifest_path.name}\n", encoding="utf-8")
    return {"archive": filename, "sha256": manifest["sha256"], "archive_bytes": manifest["archive_bytes"],
            "files_count": len(records), "uncompressed_bytes": manifest["uncompressed_bytes"],
            "manifest": manifest_path.name, "checksums": sums.name, "blocked_member_check": check,
            "missing_license_distributions": licenses["missing_distributions"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Release version, for example 2026.12.02.2")
    parser.add_argument("--source", default="拾影便携版", help="Build folder, relative to the project root")
    parser.add_argument("--output", default="dist", help="Output folder, relative to the project root")
    parser.add_argument("--check-only", metavar="ZIP", help="Only check an existing release archive")
    args = parser.parse_args(argv)
    try:
        if args.check_only:
            path = _project_path(args.check_only)
            result = {"archive": path.name, "sha256": _file_sha256(path), **check_archive(path)}
        else:
            if not args.version:
                parser.error("--version is required when building a release")
            result = build_release(args.version, _project_path(args.source), _project_path(args.output))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        print(f"Release packaging failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
