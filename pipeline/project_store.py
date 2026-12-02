"""Isolated project storage, bounded local telemetry and portable checkpoints."""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from pipeline import media_analysis as media, semantic_analysis as p2, voice_production as voice
from pipeline.media_analysis import AnalysisError

MAX_CHECKPOINT = 40 * 1024**3
MAX_ENTRIES = 250_000
MAX_INDEX = 64 * 1024**2
MAX_INPUT = 16 * 1024**3
PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
ROOTS = {"inputs", "evidence", "p2", "p3", "p4", "p5", "p6", "final", "history"}
TOP_FILES = {"project.json", "orchestration.json"}


def regular(path):
    if path.is_symlink() or not path.is_file():
        raise AnalysisError(f"Expected a regular file: {path.name}")
    return path


def project(base, name):
    if not PROJECT_ID.fullmatch(name):
        raise AnalysisError("Invalid project identifier")
    root = base.resolve() / name
    if root.is_symlink():
        raise AnalysisError("Project directories cannot be symlinks")
    return root


def safe_path(root, name):
    relative = PurePosixPath(name)
    if (not name or relative.is_absolute() or relative.as_posix() != name or "\\" in name
            or any(part in ("..", ".", "") for part in relative.parts)):
        raise AnalysisError("Noncanonical or escaping project path")
    target = root
    for part in relative.parts:
        target = target / part
        if target.is_symlink():
            raise AnalysisError("Symbolic links are not supported in project artifacts")
    return target


@contextlib.contextmanager
def locked(root):
    if root.is_symlink() or not root.is_dir():
        raise AnalysisError("Project does not exist")
    fd = os.open(root / ".orchestration.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AnalysisError("The project is locked by another active operation") from exc
        yield


def atomic(path, obj):
    voice.atomic_json(path, obj)


def sha(path, maximum=MAX_INPUT):
    return media.file_hash(regular(path), maximum)[0]


def source_fingerprint(path):
    checksum, size = media.file_hash(regular(path), media.MAX_SOURCE_BYTES)
    if size == 0:
        raise AnalysisError("Source recording is empty")
    return {"sha256": checksum, "bytes": size}


def transfer(source, dest, ceiling=MAX_INPUT):
    regular(source)
    checksum = hashlib.sha256()
    size = 0
    with source.open("rb") as reader, dest.open("xb") as writer:
        for block in iter(lambda: reader.read(1024 * 1024), b""):
            size += len(block)
            if size > ceiling:
                raise AnalysisError("Asset exceeds its size limit")
            checksum.update(block)
            writer.write(block)
        writer.flush()
        os.fsync(writer.fileno())
    return {"sha256": checksum.hexdigest(), "bytes": size}


def install(source, destination):
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".input-", dir=destination.parent) as directory:
        candidate = Path(directory) / "value"
        result = transfer(source, candidate)
        candidate.replace(destination)
        media.sync_directory(destination.parent)
    return result


def record(root, kind, **fields):
    history = root / "history"
    history.mkdir(mode=0o700, exist_ok=True)
    event = {"version": 1, "kind": kind, "time_ns": time.time_ns(), **fields}
    atomic(history / f"{event['time_ns']}-{uuid.uuid4().hex}.json", event)


def events(root):
    return [media.read_json(path) for path in sorted((root / "history").glob("*.json"))]


class Meter:
    """Observe Python-launched children; internal renderer descendants are opaque."""

    def __init__(self, limit, seconds):
        self.limit = limit
        self.seconds = seconds
        self.started = time.monotonic()
        self.count = 0
        self.subprocess_seconds = 0.0
        self.captured_output_bytes = 0

    def __enter__(self):
        original = self.original = subprocess.Popen
        meter = self

        class Child(original):
            def __init__(self, *args, **kwargs):
                if meter.count >= meter.limit or time.monotonic() - meter.started >= meter.seconds:
                    raise AnalysisError("Project subprocess or stage time budget exhausted")
                self.launched = time.monotonic()
                self.measured = False
                self.counted_output = False
                super().__init__(*args, **kwargs)
                meter.count += 1

            def communicate(self, input=None, timeout=None):
                result = super().communicate(input=input, timeout=timeout)
                if not self.counted_output:
                    meter.captured_output_bytes += sum(len(value.encode() if isinstance(value, str) else value)
                                                       for value in result if value is not None)
                    self.counted_output = True
                return result

            def wait(self, timeout=None):
                result = super().wait(timeout)
                if not self.measured:
                    meter.subprocess_seconds += time.monotonic() - self.launched
                    self.measured = True
                return result

        subprocess.Popen = Child
        return self

    def __exit__(self, *_):
        subprocess.Popen = self.original

    def metrics(self):
        return {"wall_seconds": round(time.monotonic() - self.started, 3), "subprocess_count": self.count,
                "subprocess_seconds": round(self.subprocess_seconds, 3),
                "captured_subprocess_output_bytes": self.captured_output_bytes, "full_subprocess_output_bytes": None}


def permitted(name):
    parts = PurePosixPath(name).parts
    if not parts or any(part.startswith(".") or part.endswith((".log", ".key", ".pem")) for part in parts):
        return False
    return (len(parts) == 1 and name in TOP_FILES) or (len(parts) > 1 and parts[0] in ROOTS)


def inventory(root):
    for directory, folders, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        for name in list(folders):
            item = parent / name
            rel = item.relative_to(root).as_posix()
            if item.is_symlink():
                raise AnalysisError("Cannot export a project containing symbolic links")
            if name.startswith(".") or (parent == root and rel not in ROOTS):
                folders.remove(name)
        for name in sorted(files):
            item = parent / name
            relative = item.relative_to(root).as_posix()
            if item.is_symlink():
                raise AnalysisError("Cannot export symbolic links from a project")
            if permitted(relative):
                yield relative, item


def export(root, destination, metadata_only):
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink() or destination.resolve().is_relative_to(root):
        raise AnalysisError("Use a new checkpoint path outside the project")
    manifest = {"version": 1, "project": root.name, "kind": "metadata-only" if metadata_only else "portable",
                "required_external": ["independently managed public signer trust where approvals apply",
                                      "matching local toolchain and repository version"], "files": {}}
    if metadata_only:
        manifest["required_external"].append("full original portable checkpoint with managed source, audio and generated assets")
    with tempfile.TemporaryDirectory(prefix=".checkpoint-", dir=destination.parent) as folder:
        staged = Path(folder) / "checkpoint.zip"
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            total = 0
            for name, path in inventory(root):
                if metadata_only and not (name in TOP_FILES or name.startswith("history/")):
                    continue
                if len(manifest["files"]) >= MAX_ENTRIES:
                    raise AnalysisError("Checkpoint file count exceeds its limit")
                with archive.open(name, "w", force_zip64=True) as writer, regular(path).open("rb") as reader:
                    checksum = hashlib.sha256()
                    size = 0
                    for block in iter(lambda: reader.read(1024 * 1024), b""):
                        total += len(block)
                        size += len(block)
                        if total > MAX_CHECKPOINT or size > MAX_INPUT:
                            raise AnalysisError("Checkpoint data exceeds its size limit")
                        checksum.update(block)
                        writer.write(block)
                manifest["files"][name] = {"sha256": checksum.hexdigest(), "bytes": size}
            data = p2.json_bytes(manifest)
            if len(data) > MAX_INDEX:
                raise AnalysisError("Checkpoint index exceeds its size limit")
            archive.writestr("checkpoint.json", data)
        with staged.open("rb") as stream:
            os.fsync(stream.fileno())
        # Exclusive publication without replacing an existing user file.
        os.link(staged, destination)
        media.sync_directory(destination.parent)
    return {"kind": manifest["kind"], "files": len(manifest["files"]), "sha256": sha(destination, MAX_CHECKPOINT + MAX_INDEX + 64 * 1024**2),
            "path": str(destination)}


def restore(base, archive_path, validator):
    regular(archive_path)
    base = base.resolve()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        names = {row.filename for row in entries}
        if len(names) != len(entries) or len(entries) > MAX_ENTRIES + 1:
            raise AnalysisError("Checkpoint has duplicate paths or too many files")
        if any((row.external_attr >> 16 & 0o170000) not in (0, stat.S_IFREG)
               or row.is_dir() or row.flag_bits & 1 or row.compress_type != zipfile.ZIP_STORED
               for row in entries):
            raise AnalysisError("Checkpoint contains a link, special file, encryption or unsupported compression")
        if "checkpoint.json" not in names or archive.getinfo("checkpoint.json").file_size > MAX_INDEX:
            raise AnalysisError("Checkpoint manifest is missing or oversized")
        manifest = json.loads(archive.read("checkpoint.json"))
        if manifest.get("version") != 1 or manifest.get("kind") != "portable":
            raise AnalysisError("Only complete version-1 portable checkpoints can resume production")
        target = project(base, manifest["project"])
        files = manifest["files"]
        if target.exists() or set(files) != names - {"checkpoint.json"} or not TOP_FILES <= files.keys():
            raise AnalysisError("Checkpoint is incomplete or its project already exists")
        if sum(row.file_size for row in entries) > MAX_CHECKPOINT + MAX_INDEX:
            raise AnalysisError("Checkpoint exceeds maximum extracted size")
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=base) as temporary:
            staged = Path(temporary) / target.name
            staged.mkdir(mode=0o700)
            for name, expected in files.items():
                item = safe_path(staged, name)
                size = archive.getinfo(name).file_size
                if not permitted(name) or size != expected["bytes"] or size > MAX_INPUT:
                    raise AnalysisError("Unsafe checkpoint path or size")
                item.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                checksum = hashlib.sha256()
                with archive.open(name) as reader, item.open("xb") as writer:
                    for block in iter(lambda: reader.read(1024 * 1024), b""):
                        checksum.update(block)
                        writer.write(block)
                    writer.flush()
                    os.fsync(writer.fileno())
                if checksum.hexdigest() != expected["sha256"]:
                    raise AnalysisError("Checkpoint artifact checksum mismatch")
            result = validator(staged)
            for directory, _, _ in os.walk(staged, topdown=False):
                media.sync_directory(Path(directory))
            staged.rename(target)
            media.sync_directory(base)
        return target, result
