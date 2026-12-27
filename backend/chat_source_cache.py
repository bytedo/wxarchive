"""Persistent decrypted-source cache for desktop chat revisions.

The cache stores only fully decrypted SQLite snapshots.  Account-bound
identities and manifests let a later run reuse the same bytes without
decrypting again; manifests record source metadata and snapshot signatures,
while keys are never written to disk.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import time
import uuid

from sns_snapshot import check_cancel


SCHEMA_VERSION = 1
MAX_NAME_BYTES = 128
HEADER_HASH_BYTES = 65536


class SourceCacheError(Exception):
    """Intentional cache failures; messages never include user content."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _stat_identity(info):
    return {"size": int(info.st_size), "mtime_ns": int(info.st_mtime_ns),
            "ctime_ns": int(info.st_ctime_ns)}


def _header_hash(path, limit=HEADER_HASH_BYTES):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        remaining = limit
        while remaining > 0:
            block = stream.read(min(65536, remaining))
            if not block:
                break
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


def _fsync_file(path):
    descriptor = os.open(path, os.O_RDWR)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory(path):
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class DatabaseIdentity:
    account_id: str
    relative_path: str
    source: dict
    wal: dict | None
    header_hash: str
    identity_hash: str = ""
    snapshot_name: str = ""

    def as_dict(self):
        return asdict(self)


def _artifact_signature(path):
    info = path.lstat()
    return {"size": int(info.st_size), "mtime_ns": int(info.st_mtime_ns),
            "header_hash": _header_hash(path, 100)}


@dataclass(frozen=True)
class CacheMetadata:
    kind: str
    schema_version: int
    account_id: str
    source_relative_path: str
    snapshot_name: str
    created_at: str
    identity: dict

    def as_dict(self):
        return asdict(self)


class DatabaseSnapshotCache:
    """Versioned, account-scoped decrypted snapshots under a program root."""

    def __init__(self, root, account_id):
        if not isinstance(account_id, str) or not 1 <= len(account_id.encode("utf-8")) <= 512:
            raise SourceCacheError("invalid_account", "聊天缓存账号标识无效。")
        self.root = Path(root).absolute()
        self.account_id = account_id
        self.account_directory = self.root / "accounts" / self._account_component()
        self._validate_existing_directory_path(self.root)
        self._validate_existing_directory_path(self.account_directory)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self.account_directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise SourceCacheError("cache_unavailable", "持久聊天缓存目录不可用。") from error
        self._validate_existing_directory(self.root)
        self._validate_existing_directory(self.account_directory)
        self._validate_directory_path(self.root)
        self._validate_directory_path(self.account_directory)

    def _account_component(self):
        digest = hashlib.sha256(self.account_id.encode("utf-8")).hexdigest()[:24]
        return f"account-{digest}"

    def _manifest_path(self, directory):
        return directory / "cache-manifest.json"

    def _staging_directory(self):
        return self.account_directory / f"staging-{os.getpid()}-{uuid.uuid4().hex}"

    def _cleanup_staging(self, staging):
        try:
            if not staging.exists() or not staging.is_dir():
                return
            if (staging.parent != self.account_directory
                    or staging.resolve() != staging
                    or not re.fullmatch(r"staging-\d+-[0-9a-f]{32}", staging.name)
                    or not (staging / "owner.json").is_file()):
                return
            self._validate_directory_path(self.root)
            self._validate_directory_path(self.account_directory)
            self._check_directory(staging)
            self._check_file(staging / "owner.json")
            owner = json.loads((staging / "owner.json").read_text(encoding="utf-8"))
            if owner.get("kind") != "database-snapshot-staging" or owner.get("pid") != os.getpid():
                return
            allowed_names = {"owner.json", "cache-manifest.json"}
            snapshot_name = owner.get("snapshot")
            if isinstance(snapshot_name, str) and re.fullmatch(r"[0-9a-zA-Z._-]{1,135}", snapshot_name):
                allowed_names.add(snapshot_name)
            for root, directories, files in os.walk(staging, followlinks=False):
                # A snapshot staging area is flat. Unknown directory contents
                # must never be treated as files produced by the decryptor.
                if directories:
                    return
                for name in files:
                    child = Path(root) / name
                    self._check_file(child)
                    if child.parent == staging and name not in allowed_names:
                        return
            shutil.rmtree(staging)
        except (OSError, ValueError, TypeError, SourceCacheError):
            return

    @staticmethod
    def _check_directory(path):
        DatabaseSnapshotCache._validate_directory_path(path)

    @staticmethod
    def _validate_directory_path(path):
        try:
            resolved = path.resolve()
            info = path.lstat()
        except OSError as error:
            raise SourceCacheError("cache_unavailable", "持久聊天缓存目录不可用。") from error
        if not path.is_dir() or resolved != path or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise SourceCacheError("unsafe_cache", "持久聊天缓存路径含外部引用。")

    @staticmethod
    def _validate_existing_directory(path):
        try:
            resolved = path.resolve()
            info = path.lstat()
        except OSError as error:
            raise SourceCacheError("unsafe_cache", "持久聊天缓存路径含外部引用。") from error
        if not path.is_dir() or resolved != path or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise SourceCacheError("unsafe_cache", "持久聊天缓存路径含外部引用。")

    @staticmethod
    def _validate_existing_directory_path(path):
        for candidate in [path, *path.parents]:
            try:
                info = candidate.lstat()
            except OSError as error:
                # A path that does not exist yet is allowed here; mkdir owns
                # creation.  Existing ancestors are still checked below.
                if isinstance(error, FileNotFoundError):
                    continue
                raise SourceCacheError("unsafe_cache", "持久聊天缓存路径含外部引用。") from error
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise SourceCacheError("unsafe_cache", "持久聊天缓存路径含外部引用。")

    def _safe_entry(self, directory):
        if directory.parent != self.account_directory or directory.resolve() != directory:
            raise SourceCacheError("unsafe_cache", "持久聊天缓存路径含外部引用。")
        if not re.fullmatch(r"entry-[0-9a-zA-Z][0-9a-zA-Z._-]{0,160}", directory.name):
            raise SourceCacheError("unsafe_cache", "持久聊天缓存目录名无效。")
        self._check_directory(directory)

    @staticmethod
    def _check_file(path):
        try:
            resolved = path.resolve()
            info = path.lstat()
        except OSError as error:
            raise SourceCacheError("unsafe_cache", "持久聊天快照文件无效。") from error
        if (not stat.S_ISREG(info.st_mode) or resolved != path
                or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or info.st_nlink != 1):
            raise SourceCacheError("unsafe_cache", "持久聊天快照文件含外部引用。")

    def _entry_name(self, snapshot_name, identity_hash):
        return f"entry-{snapshot_name.replace('.sqlite', '')}-{identity_hash}"

    def _entry_directory(self, snapshot_name, identity_hash):
        return self.account_directory / self._entry_name(snapshot_name, identity_hash)

    def _safe_relative(self, relative):
        return Path(relative).as_posix()

    @staticmethod
    def _quick_check(path, cancel):
        check_cancel(cancel)
        try:
            with closing(sqlite3.connect(path)) as connection:
                if cancel is not None:
                    connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
                result = connection.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError as error:
            check_cancel(cancel)
            raise SourceCacheError("source_incomplete", "聊天快照未通过校验。") from error
        check_cancel(cancel)
        if not result or result[0] != "ok":
            raise SourceCacheError("source_incomplete", "聊天快照未通过校验。")

    def get(self, source, cancel=None):
        check_cancel(cancel)
        source = Path(source)
        identity = self.describe(source, cancel=cancel)
        if identity is None:
            return None
        return identity["path"]

    def describe(self, source, cancel=None):
        check_cancel(cancel)
        source = Path(source)
        try:
            identity = self._identity(source)
        except (OSError, SourceCacheError):
            return None
        directories = self._candidate_directories(identity.snapshot_name, identity.identity_hash)
        try:
            for directory in directories:
                try:
                    self._safe_entry(directory)
                except SourceCacheError:
                    continue
                result = self._describe_entry(directory, identity)
                if result is not None:
                    return result
        except SourceCacheError:
            return None
        return None

    def _candidate_directories(self, snapshot_name, identity_hash):
        prefix = self._entry_name(snapshot_name, identity_hash).removeprefix("entry-")
        try:
            matches = list(self.account_directory.glob(f"entry-{prefix}*"))
        except OSError:
            return [self.account_directory / self._entry_name(snapshot_name, identity_hash)]
        exact = self.account_directory / self._entry_name(snapshot_name, identity_hash)
        if exact not in matches:
            matches.append(exact)
        return sorted(matches, key=lambda item: item.name)

    def _describe_entry(self, directory, identity):
        manifest_path = self._manifest_path(directory)
        snapshot_path = directory / identity.snapshot_name
        try:
            self._check_file(manifest_path)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            stored_identity = manifest["identity"]
            metadata = manifest["metadata"]
        except (OSError, ValueError, KeyError, TypeError, SourceCacheError):
            return None
        if not isinstance(manifest, dict) or not isinstance(metadata, dict):
            return None
        if metadata.get("kind") != "database-snapshot" or metadata.get("schema_version") != SCHEMA_VERSION:
            return None
        if metadata.get("account_id") != self.account_id or metadata.get("source_relative_path") != identity.relative_path:
            return None
        if stored_identity != identity.as_dict() or metadata.get("snapshot_name") != identity.snapshot_name:
            return None
        artifact = manifest.get("artifact")
        try:
            self._check_directory(snapshot_path.parent)
            self._check_file(snapshot_path)
            snapshot_info = snapshot_path.lstat()
            if snapshot_info.st_size <= 0:
                return None
            expected_artifact = {"size": int(snapshot_info.st_size), "mtime_ns": int(snapshot_info.st_mtime_ns),
                                 "header_hash": _header_hash(snapshot_path, 100)}
            if artifact != expected_artifact:
                return None
        except (OSError, SourceCacheError):
            return None
        return {"path": snapshot_path.resolve(), "identity": identity.as_dict(),
                "metadata": metadata, "manifest": manifest}

    def get_or_create(self, source, create, cancel=None, progress=None):
        check_cancel(cancel)
        cached = self.get(source, cancel=cancel)
        if cached is not None:
            if progress is not None:
                progress({"phase": "reuse", "completed": 1, "total": 1, "unit": "databases"})
            return cached, True
        source = Path(source)
        identity = self._identity(source)
        snapshot_name = identity.snapshot_name
        identity_hash = identity.identity_hash
        self._validate_directory_path(self.root)
        self._validate_directory_path(self.account_directory)
        staging = self._staging_directory()
        staging.mkdir()
        (staging / "owner.json").write_text(json.dumps(
            {"kind": "database-snapshot-staging", "pid": os.getpid(), "snapshot": snapshot_name},
            ensure_ascii=False), encoding="utf-8")
        try:
            output = staging / snapshot_name
            if progress is not None:
                progress({"phase": "create", "completed": 0, "total": 1, "unit": "databases"})
            create(output)
            check_cancel(cancel)
            self._check_directory(staging)
            self._check_file(output)
            if progress is not None:
                progress({"phase": "verify", "completed": 0, "total": None, "unit": "databases"})
            self._quick_check(output, cancel)
            current_identity = self._identity(source)
            if current_identity.as_dict() != identity.as_dict():
                raise SourceCacheError("source_changed", "聊天来源在读取时发生变化，本次未缓存。")
            _fsync_file(output)
            created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            metadata = CacheMetadata("database-snapshot", SCHEMA_VERSION, self.account_id,
                                     identity.relative_path, snapshot_name, created_at, identity.as_dict())
            manifest = {"metadata": metadata.as_dict(), "identity": identity.as_dict(),
                        "artifact": _artifact_signature(output)}
            with (staging / "cache-manifest.json").open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(manifest, ensure_ascii=False, separators=(",", ":")))
            _fsync_file(staging / "cache-manifest.json")
            destination = self._entry_directory(snapshot_name, identity_hash)
            if destination.exists():
                cached = self.get(source, cancel=cancel)
                if cached is not None:
                    self._cleanup_staging(staging)
                    return cached, True
                suffix = 2
                while (self.account_directory / f"{destination.name}-{suffix}").exists():
                    suffix += 1
                destination = self.account_directory / f"{destination.name}-{suffix}"
            _fsync_directory(staging)
            self._validate_directory_path(self.root)
            self._validate_directory_path(self.account_directory)
            self._check_directory(staging)
            check_cancel(cancel)
            os.rename(staging, destination)
            _fsync_directory(self.account_directory)
        except BaseException:
            self._cleanup_staging(staging)
            raise
        return destination / snapshot_name, False

    def _identity(self, source):
        source = Path(source)
        if not source.is_absolute():
            raise SourceCacheError("invalid_source", "聊天来源路径应为绝对路径。")
        if not source.is_file():
            raise SourceCacheError("source_missing", "聊天来源数据库不存在。")
        if source.resolve() != source or source.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise SourceCacheError("unsafe_cache", "聊天来源路径含外部引用。")
        source_relative = self._safe_relative(source.relative_to(self.root)) if source.is_relative_to(self.root) else self._safe_relative(source)
        source_info = source.stat()
        wal = source.with_name(source.name + "-wal")
        wal_identity = None
        if wal.is_file():
            self._check_file(wal)
            wal_identity = _stat_identity(wal.stat())
            wal_identity["header_hash"] = _header_hash(wal)
        header_hash = _header_hash(source)
        digest = hashlib.sha256(json.dumps({
            "account_id": self.account_id, "relative_path": source_relative,
            "source": _stat_identity(source_info), "wal": wal_identity,
            "header_hash": header_hash}, sort_keys=True).encode("utf-8")).hexdigest()[:32]
        stem = source.stem
        if len(stem.encode("utf-8")) > MAX_NAME_BYTES or not re.fullmatch(r"[0-9a-zA-Z][0-9a-zA-Z._-]*", stem):
            stem = "snapshot"
        snapshot_name = stem + ".sqlite"
        return DatabaseIdentity(self.account_id, source_relative, _stat_identity(source_info),
                                wal_identity, header_hash, digest, snapshot_name)
