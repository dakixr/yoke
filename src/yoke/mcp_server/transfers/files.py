"""Atomic file imports, bounded binary transfer, and byte-preserving export."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import secrets
import socket
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

import httpx
from pydantic import Field

from yoke._tls import tls_verification_enabled
from yoke.mcp_server.execution.models import Request

MAX_FILE = 64 * 1024 * 1024
MAX_CHUNK = 2 * 1024 * 1024


class FileObject(Request):
    download_url: str
    file_id: str
    mime_type: str | None = None
    file_name: str | None = None


class Destination(Request):
    path: str = Field(min_length=1)
    sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")


class ImportFiles(Request):
    files: list[FileObject] = Field(min_length=1, max_length=8)
    destinations: list[Destination] = Field(min_length=1, max_length=8)


class WriteBinary(Destination):
    data_base64: str = Field(max_length=MAX_CHUNK * 4 // 3 + 4)
    transfer_id: str | None = None
    offset: int = Field(default=0, ge=0, le=MAX_FILE)
    final: bool = True


class ExportFile(Request):
    path: str
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=256 * 1024, ge=1, le=MAX_CHUNK)
    expected_sha256: str | None = None


@dataclass(slots=True)
class _ActiveUpload:
    temporary: Path
    target: Path
    expires: float
    expected_sha256: str | None


@dataclass(slots=True)
class _FinishedUpload:
    result: dict[str, object]
    expires: float
    fingerprint: str


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class FileTransfers:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self._uploads: dict[str, _ActiveUpload] = {}
        self._finished: dict[str, _FinishedUpload] = {}

    def path(self, value: str) -> Path:
        path = Path(value).expanduser()
        return (self.root / path).absolute() if not path.is_absolute() else path

    def _commit(self, temporary: Path, destination: Path, expected: str | None) -> None:
        if expected is None:
            os.link(temporary, destination)
            temporary.unlink()
            return
        if destination.is_symlink() or digest(destination) != expected.lower():
            raise ValueError("Destination changed; expected hash does not match")
        os.replace(temporary, destination)

    def write(self, request: WriteBinary) -> dict[str, object]:
        data = base64.b64decode(request.data_base64, validate=True)
        if len(data) > MAX_CHUNK or request.offset + len(data) > MAX_FILE:
            raise ValueError("Transfer exceeds chunk or file size limit")
        destination = self.path(request.path)
        fingerprint = hashlib.sha256(
            request.model_dump_json(exclude={"transfer_id"}).encode()
        ).hexdigest()
        with self._lock:
            self._prune()
            replayed = self._check_finished(request.transfer_id, fingerprint)
            if replayed is not None:
                return replayed
            transfer, upload = self._acquire_upload(request, destination)
            size = _write_chunk(upload.temporary, request.offset, data)
            result: dict[str, object] = {
                "ok": True,
                "transfer_id": transfer,
                "path": str(upload.target),
                "next_offset": size,
                "bytes": size,
                "complete": False,
            }
            if request.final:
                self._finalize_upload(transfer, upload, request, result, fingerprint)
            return result

    def _check_finished(
        self, transfer: str | None, fingerprint: str
    ) -> dict[str, object] | None:
        if transfer is None or transfer not in self._finished:
            return None
        finished = self._finished[transfer]
        if fingerprint != finished.fingerprint:
            raise ValueError("Completed transfer retry must match its final request")
        return finished.result

    def _acquire_upload(
        self, request: WriteBinary, destination: Path
    ) -> tuple[str, _ActiveUpload]:
        transfer = request.transfer_id
        if transfer is None:
            if request.offset != 0:
                raise ValueError("New transfer must start at offset zero")
            if len(self._uploads) >= 8:
                raise ValueError("Too many active transfers")
            fd, name = tempfile.mkstemp(prefix=".yoke-upload-", dir=destination.parent)
            os.close(fd)
            transfer = secrets.token_urlsafe(24)
            upload = _ActiveUpload(
                Path(name), destination, time.monotonic() + 900, request.expected_sha256
            )
            self._uploads[transfer] = upload
            return transfer, upload
        upload = self._uploads.get(transfer)
        if upload is None:
            raise ValueError("Unknown or expired transfer")
        if (
            upload.target != destination
            or upload.expected_sha256 != request.expected_sha256
        ):
            raise ValueError("Transfer destination or overwrite precondition changed")
        return transfer, upload

    def _finalize_upload(
        self,
        transfer: str,
        upload: _ActiveUpload,
        request: WriteBinary,
        result: dict[str, object],
        fingerprint: str,
    ) -> None:
        try:
            sha = digest(upload.temporary)
            if request.sha256 and sha != request.sha256.lower():
                raise ValueError("SHA-256 mismatch; destination was not changed")
            self._commit(upload.temporary, upload.target, upload.expected_sha256)
            result.update(complete=True, sha256=sha)
            self._finished[transfer] = _FinishedUpload(
                result, time.monotonic() + 900, fingerprint
            )
            if len(self._finished) > 512:
                del self._finished[next(iter(self._finished))]
        finally:
            self._uploads.pop(transfer, None)
            upload.temporary.unlink(missing_ok=True)

    def imports(self, request: ImportFiles) -> dict[str, object]:
        if len(request.files) != len(request.destinations):
            raise ValueError("Each file needs one destination")
        if len({str(self.path(d.path)) for d in request.destinations}) != len(
            request.destinations
        ):
            raise ValueError("Import destinations must be distinct")
        results = [
            self._import_one(source, target)
            for source, target in zip(request.files, request.destinations, strict=True)
        ]
        return {"ok": all(bool(item["ok"]) for item in results), "items": results}

    def _import_one(self, source: FileObject, target: Destination) -> dict[str, object]:
        temporary: Path | None = None
        try:
            destination = self.path(target.path)
            fd, name = tempfile.mkstemp(prefix=".yoke-import-", dir=destination.parent)
            temporary = Path(name)
            with os.fdopen(fd, "wb") as handle:
                download(source.download_url, handle)
                handle.flush()
                os.fsync(handle.fileno())
            sha = digest(temporary)
            size = temporary.stat().st_size
            if target.sha256 and sha != target.sha256.lower():
                raise ValueError("SHA-256 mismatch")
            with self._lock:
                self._commit(temporary, destination, target.expected_sha256)
            return {
                "ok": True,
                "file_id": source.file_id,
                "path": str(destination),
                "sha256": sha,
                "bytes": size,
            }
        except Exception:  # noqa: BLE001 - HTTP errors may carry signed URLs; failures return a sanitized result
            # HTTP exceptions may contain signed credentials. Never return URLs.
            return {
                "ok": False,
                "file_id": source.file_id,
                "error": "Import failed: check URL expiry, destination, size and digest",
            }
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def export(self, request: ExportFile) -> dict[str, object]:
        path = self.path(request.path)
        if not path.is_file() or path.stat().st_size > MAX_FILE:
            raise ValueError("Export requires a regular file at most 64 MiB")
        with path.open("rb") as handle:
            raw = handle.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE:
            raise ValueError("File exceeds export size limit")
        sha = hashlib.sha256(raw).hexdigest()
        if request.expected_sha256 and sha != request.expected_sha256:
            raise ValueError("File changed; restart export")
        if request.offset > len(raw):
            raise ValueError("Offset exceeds file size")
        data = raw[request.offset : request.offset + request.limit]
        end = request.offset + len(data)
        return {
            "ok": True,
            "path": str(path),
            "sha256": sha,
            "bytes": len(raw),
            "offset": request.offset,
            "next_offset": end if end < len(raw) else None,
            "data_base64": base64.b64encode(data).decode("ascii"),
        }

    def _prune(self) -> None:
        now = time.monotonic()
        for key, upload in list(self._uploads.items()):
            if upload.expires < now:
                upload.temporary.unlink(missing_ok=True)
                del self._uploads[key]
        self._finished = {
            key: value for key, value in self._finished.items() if value.expires > now
        }

    def close(self) -> None:
        with self._lock:
            for upload in self._uploads.values():
                upload.temporary.unlink(missing_ok=True)
            self._uploads.clear()
            self._finished.clear()


def _write_chunk(temporary: Path, offset: int, data: bytes) -> int:
    size = temporary.stat().st_size
    if offset > size:
        raise ValueError("Transfer has a gap; use next_offset")
    with temporary.open("r+b") as handle:
        handle.seek(offset)
        existing = handle.read(len(data))
        if existing and (
            existing != data[: len(existing)] or offset + len(data) > size
        ):
            raise ValueError("Retry does not match previously accepted bytes")
        handle.seek(offset)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return temporary.stat().st_size


def download(url: str, handle: BinaryIO) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("File download requires an HTTPS URL")
    addresses = socket.getaddrinfo(
        parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM
    )
    if not addresses or any(
        not ipaddress.ip_address(address[4][0]).is_global for address in addresses
    ):
        raise ValueError("Download host must resolve to public addresses")
    with (
        httpx.Client(
            timeout=30,
            follow_redirects=False,
            trust_env=False,
            verify=tls_verification_enabled(),
        ) as client,
        client.stream(
            "GET",
            httpx.URL(url).copy_with(host=str(addresses[0][4][0])),
            headers={"Host": parsed.netloc},
            extensions={"sni_hostname": parsed.hostname},
        ) as response,
    ):
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Expected a direct file download")
        size = 0
        deadline = time.monotonic() + 60
        for data in response.iter_bytes(65536):
            size += len(data)
            if size > MAX_FILE or time.monotonic() > deadline:
                raise ValueError("Download exceeds size or time limit")
            handle.write(data)
