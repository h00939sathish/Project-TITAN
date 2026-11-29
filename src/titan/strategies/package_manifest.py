"""Verified content manifests for executable strategy packages.

The manifest proves that the files used by a strategy match a reviewed
content-addressed package. It is provenance only: execution still requires a
signed promotion certificate whose content digest matches this package.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MANIFEST_FIELDS = {
    "schema_version",
    "strategy_id",
    "package_version",
    "files",
    "package_digest",
}


@dataclass(frozen=True)
class StrategyPackageManifest:
    strategy_id: str
    package_version: str
    files: tuple[tuple[str, str], ...]
    package_digest: str

    @classmethod
    def load_verified(
        cls,
        manifest_path: str | Path,
        *,
        repository_root: str | Path,
        expected_strategy_id: str,
        required_paths: Iterable[str] = (),
    ) -> "StrategyPackageManifest":
        """Load a strict manifest and verify every listed file against disk."""
        root = Path(repository_root).resolve(strict=True)
        source = Path(manifest_path)
        try:
            resolved_manifest = source.resolve(strict=True)
        except OSError as exc:
            raise ValueError("strategy package manifest is missing or unreadable") from exc
        if source.is_symlink() or not resolved_manifest.is_relative_to(root):
            raise ValueError("unsafe strategy package manifest path")

        try:
            payload: Any = json.loads(resolved_manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("strategy package manifest is malformed or unreadable") from exc
        if not isinstance(payload, dict) or set(payload) != _MANIFEST_FIELDS:
            raise ValueError("strategy package manifest has an invalid schema")
        if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
            raise ValueError("unsupported strategy package manifest schema_version")

        strategy_id = payload["strategy_id"]
        expected_digest = payload["package_digest"]
        version = payload["package_version"]
        if not isinstance(strategy_id, str) or strategy_id != expected_strategy_id:
            raise ValueError("strategy id does not match the requested package")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("strategy package version is missing")
        if not isinstance(expected_digest, str) or not _SHA256_RE.fullmatch(expected_digest):
            raise ValueError("strategy package digest must be lowercase SHA-256")

        raw_files = payload["files"]
        if not isinstance(raw_files, list) or not raw_files:
            raise ValueError("strategy package manifest must list files")
        verified_files: list[tuple[str, str]] = []
        for item in raw_files:
            if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
                raise ValueError("strategy package file entry has an invalid schema")
            relative_path = item["path"]
            expected_file_digest = item["sha256"]
            if not isinstance(relative_path, str) or not relative_path:
                raise ValueError("strategy package file path is missing")
            relative = PurePosixPath(relative_path)
            if (
                "\\" in relative_path
                or relative.is_absolute()
                or any(part in ("", ".", "..") for part in relative.parts)
                or relative.as_posix() != relative_path
            ):
                raise ValueError(f"unsafe package path: {relative_path!r}")
            if not isinstance(expected_file_digest, str) or not _SHA256_RE.fullmatch(
                expected_file_digest
            ):
                raise ValueError(f"invalid SHA-256 for package file {relative_path!r}")

            candidate = root.joinpath(*relative.parts)
            current = root
            for part in relative.parts:
                current = current / part
                if current.is_symlink():
                    raise ValueError(f"unsafe package path uses a symlink: {relative_path!r}")
            try:
                resolved_file = candidate.resolve(strict=True)
            except OSError as exc:
                raise ValueError(f"package file is missing: {relative_path!r}") from exc
            if not resolved_file.is_relative_to(root) or not resolved_file.is_file():
                raise ValueError(f"unsafe package path: {relative_path!r}")
            actual_digest = hashlib.sha256(resolved_file.read_bytes()).hexdigest()
            if not hmac.compare_digest(actual_digest, expected_file_digest):
                raise ValueError(f"package file digest mismatch: {relative_path!r}")
            verified_files.append((relative_path, expected_file_digest))

        paths = [path for path, _ in verified_files]
        if paths != sorted(paths) or len(paths) != len(set(paths)):
            raise ValueError("strategy package file paths must be unique and sorted")
        if isinstance(required_paths, str):
            raise ValueError("required strategy package paths must be an iterable of paths")
        try:
            required_items = tuple(required_paths)
        except TypeError as exc:
            raise ValueError("required strategy package paths must be iterable") from exc
        if any(
            not isinstance(path, str)
            or not path
            or "\\" in path
            or PurePosixPath(path).is_absolute()
            or any(part in ("", ".", "..") for part in PurePosixPath(path).parts)
            or PurePosixPath(path).as_posix() != path
            for path in required_items
        ):
            raise ValueError("required strategy package paths must be non-empty strings")
        required = set(required_items)
        missing = sorted(required - set(paths))
        if missing:
            raise ValueError(
                "strategy package manifest is incomplete; missing required files: "
                + ", ".join(missing)
            )

        canonical_body = {
            "schema_version": 1,
            "strategy_id": strategy_id,
            "package_version": version,
            "files": [
                {"path": path, "sha256": digest}
                for path, digest in verified_files
            ],
        }
        actual_package_digest = hashlib.sha256(
            json.dumps(
                canonical_body, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        if not hmac.compare_digest(actual_package_digest, expected_digest):
            raise ValueError("strategy package manifest digest mismatch")

        return cls(
            strategy_id=strategy_id,
            package_version=version,
            files=tuple(verified_files),
            package_digest=actual_package_digest,
        )
