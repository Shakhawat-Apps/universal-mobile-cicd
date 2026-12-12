#!/usr/bin/env python3
"""Phase E - artifact store.

Keeps build outputs (APK/AAB/IPA, logs, reports) addressable by the job that
produced them, with a checksum recorded at ingest so later corruption is
detectable rather than silent.

Two backends behind one interface:

* ``LocalArtifactBackend``  - filesystem, for development and single-host use.
* ``S3ArtifactBackend``     - the production seam. Deliberately NOT a stub that
  returns success: it requires an injected client object and raises if none is
  supplied, because a storage backend that silently discards uploads is worse
  than one that refuses to start. boto3 is not a dependency of this platform,
  so the client is passed in by the caller that has one.

Layout is ``<app_id>/<sha>/<job_id>/<filename>``: artifacts for one commit of
one app stay together, which is what makes retention decisions expressible
without a database join.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import pathlib
import shutil
import time
from typing import Any, Iterable, Protocol

LOG = logging.getLogger("orchestrator.artifacts")

CHUNK = 1024 * 1024

# Extensions we recognise as release artifacts, for retention purposes. Logs
# and reports are expendable; a signed bundle is not.
RELEASE_SUFFIXES = frozenset({".aab", ".apk", ".ipa"})


class ArtifactError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class ArtifactRef:
    """What was stored, and enough to find and verify it again."""
    key: str
    app_id: str
    sha: str
    job_id: str
    filename: str
    size_bytes: int
    sha256: str
    content_type: str
    stored_at: float
    is_release: bool

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def sha256_file(path: str | os.PathLike) -> tuple[str, int]:
    """Digest and size in one pass, streamed so a 150MB AAB is not buffered."""
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def guess_content_type(filename: str) -> str:
    suffix = pathlib.Path(filename).suffix.lower()
    return {
        ".aab": "application/octet-stream",
        ".apk": "application/vnd.android.package-archive",
        ".ipa": "application/octet-stream",
        ".json": "application/json",
        ".txt": "text/plain",
        ".log": "text/plain",
        ".xml": "application/xml",
    }.get(suffix, "application/octet-stream")


class ArtifactBackend(Protocol):
    def put(self, key: str, source: str | os.PathLike) -> None: ...
    def open(self, key: str): ...
    def delete(self, key: str) -> None: ...
    def exists(self, key: str) -> bool: ...


class LocalArtifactBackend:
    """Filesystem backend. Writes to a temp name then renames, so a crashed
    upload never leaves a half-written file that looks complete."""

    def __init__(self, root: str | os.PathLike):
        self.root = pathlib.Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> pathlib.Path:
        # Keys are composed internally, but a traversal guard is cheap and a
        # key will eventually come from an API parameter.
        resolved = (self.root / key).resolve()
        if not str(resolved).startswith(str(self.root.resolve())):
            raise ArtifactError(f"key escapes storage root: {key!r}")
        return resolved

    def put(self, key: str, source: str | os.PathLike) -> None:
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".partial")
        shutil.copyfile(source, tmp)
        os.replace(tmp, dest)

    def open(self, key: str):
        return open(self._path(key), "rb")

    def delete(self, key: str) -> None:
        path = self._path(key)
        if path.exists():
            path.unlink()
            # Prune now-empty job/sha directories so listings stay meaningful.
            for parent in (path.parent, path.parent.parent):
                try:
                    parent.rmdir()
                except OSError:
                    break

    def exists(self, key: str) -> bool:
        return self._path(key).exists()


class S3ArtifactBackend:
    """S3-compatible backend.

    Requires an injected client exposing upload_file/get_object/delete_object/
    head_object (boto3's shape). Raises when absent rather than pretending to
    store: an artifact store that accepts writes and keeps nothing would make
    every downstream "artifact stored" claim a lie.
    """

    def __init__(self, bucket: str, client: Any = None, prefix: str = ""):
        if client is None:
            raise ArtifactError(
                "S3ArtifactBackend requires an S3 client; boto3 is not a dependency "
                "of this platform, so pass one in. Use LocalArtifactBackend for "
                "development."
            )
        if not bucket:
            raise ArtifactError("bucket is required")
        self.bucket = bucket
        self.client = client
        self.prefix = prefix.strip("/")

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def put(self, key: str, source: str | os.PathLike) -> None:
        self.client.upload_file(str(source), self.bucket, self._key(key))

    def open(self, key: str):
        return self.client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"]

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(key))

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(key))
            return True
        except Exception:
            return False


class ArtifactStore:
    """Backend plus an on-disk metadata index.

    The index is a JSON file per artifact rather than a database table, so the
    store stays usable standalone (a worker can register artifacts without the
    job database being reachable) and so metadata survives independently of
    the queue.
    """

    def __init__(self, backend: ArtifactBackend, index_root: str | os.PathLike,
                 clock=time.time):
        self.backend = backend
        self.index_root = pathlib.Path(index_root)
        self.index_root.mkdir(parents=True, exist_ok=True)
        self._clock = clock

    @staticmethod
    def make_key(app_id: str, sha: str, job_id: str, filename: str) -> str:
        name = pathlib.Path(filename).name
        if not name or name in (".", ".."):
            raise ArtifactError(f"unusable filename {filename!r}")
        for part, label in ((app_id, "app_id"), (sha, "sha"), (job_id, "job_id")):
            if not part or "/" in part or "\\" in part or part in (".", ".."):
                raise ArtifactError(f"unusable {label} {part!r}")
        return f"{app_id}/{sha}/{job_id}/{name}"

    def _index_path(self, key: str) -> pathlib.Path:
        digest = hashlib.sha256(key.encode()).hexdigest()
        return self.index_root / f"{digest}.json"

    def store(self, *, app_id: str, sha: str, job_id: str,
              source: str | os.PathLike) -> ArtifactRef:
        source = pathlib.Path(source)
        if not source.is_file():
            raise ArtifactError(f"not a file: {source}")
        digest, size = sha256_file(source)
        key = self.make_key(app_id, sha, job_id, source.name)
        self.backend.put(key, source)
        ref = ArtifactRef(
            key=key, app_id=app_id, sha=sha, job_id=job_id, filename=source.name,
            size_bytes=size, sha256=digest, content_type=guess_content_type(source.name),
            stored_at=self._clock(),
            is_release=source.suffix.lower() in RELEASE_SUFFIXES,
        )
        self._index_path(key).write_text(json.dumps(ref.to_dict(), indent=2),
                                         encoding="utf-8")
        LOG.info("stored artifact key=%s size=%d sha256=%s", key, size, digest[:12])
        return ref

    def get(self, key: str) -> ArtifactRef | None:
        path = self._index_path(key)
        if not path.exists():
            return None
        return ArtifactRef(**json.loads(path.read_text(encoding="utf-8")))

    def verify(self, key: str) -> bool:
        """Re-digest stored bytes and compare with what was recorded at ingest.

        This is the point of keeping the checksum: it turns silent corruption
        or a truncated upload into a detectable condition.
        """
        ref = self.get(key)
        if ref is None or not self.backend.exists(key):
            return False
        h = hashlib.sha256()
        with self.backend.open(key) as fh:
            while True:
                chunk = fh.read(CHUNK)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest() == ref.sha256

    def list_all(self) -> list[ArtifactRef]:
        out = []
        for path in sorted(self.index_root.glob("*.json")):
            try:
                out.append(ArtifactRef(**json.loads(path.read_text(encoding="utf-8"))))
            except (json.JSONDecodeError, TypeError):
                LOG.warning("skipping unreadable artifact index %s", path.name)
        out.sort(key=lambda r: r.stored_at, reverse=True)
        return out

    def list_for_job(self, job_id: str) -> list[ArtifactRef]:
        return [r for r in self.list_all() if r.job_id == job_id]

    def list_for_app(self, app_id: str) -> list[ArtifactRef]:
        return [r for r in self.list_all() if r.app_id == app_id]

    def delete(self, key: str) -> bool:
        ref = self.get(key)
        if ref is None:
            return False
        self.backend.delete(key)
        self._index_path(key).unlink(missing_ok=True)
        return True

    def prune(self, *, max_age_seconds: float, keep_latest_release_per_app: bool = True,
              dry_run: bool = False) -> list[str]:
        """Delete artifacts older than max_age_seconds.

        The newest release artifact for each app is retained regardless of age
        when keep_latest_release_per_app is set, so a retention sweep can never
        destroy the only copy of the current shipped build. Logs and reports
        have no such protection.
        """
        now = self._clock()
        all_refs = self.list_all()
        protected: set[str] = set()
        if keep_latest_release_per_app:
            newest: dict[str, ArtifactRef] = {}
            for ref in all_refs:
                if not ref.is_release:
                    continue
                current = newest.get(ref.app_id)
                if current is None or ref.stored_at > current.stored_at:
                    newest[ref.app_id] = ref
            protected = {r.key for r in newest.values()}

        removed = []
        for ref in all_refs:
            if ref.key in protected:
                continue
            if now - ref.stored_at <= max_age_seconds:
                continue
            if not dry_run:
                self.delete(ref.key)
            removed.append(ref.key)
        return removed

    def stats(self) -> dict[str, Any]:
        refs = self.list_all()
        return {
            "count": len(refs),
            "release_count": sum(1 for r in refs if r.is_release),
            "total_bytes": sum(r.size_bytes for r in refs),
            "apps": len({r.app_id for r in refs}),
        }
