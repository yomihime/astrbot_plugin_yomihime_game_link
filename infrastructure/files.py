"""Safe, scope-derived file storage for registered resources."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
from functools import partial
from pathlib import Path
from weakref import WeakKeyDictionary, WeakValueDictionary

from ..core.contracts.storage import OwnerScope_validate
from ..core.contracts.validation_boundary import validate_contract
from ..core.ports import FileStage
from ..services.managed_resources import drain_on_cancel
from ..services.runtime_effect_gate import check_current_effect
from ..utils.paths import utf16_units
from ..yomihime_game_link_sdk.storage import OwnerScope, ResourceMetadata
from .resource_layout import checked_relative, relative_name


def _bounded(value: str, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(char in value for char in ("/", "\\", "\n", "\r"))
        or ".." in value
    ):
        raise ValueError(f"{field} is invalid")
    return value


def _scope_token(scope: OwnerScope) -> str:
    validate_contract(scope)
    scope = OwnerScope_validate(scope)
    grant = (
        "" if scope.grant is None else f":{scope.grant.grant_id}:{scope.grant.revision}"
    )
    raw = f"{scope.kind.value}:{scope.user_id or ''}{grant}".encode()
    return hashlib.sha256(raw).hexdigest()


# Store handles reopened over the same data root share only in-flight mutations.
# A lock has no owner once its last waiter exits and vanishes from the weak map.
_ADDRESS_LOCKS = WeakKeyDictionary()


class _OccupiedReservation(FileExistsError):
    pass


class LocalSafeFileStore:
    """Store bytes below one caller-provided root with no caller path input."""

    def __init__(self, root: str | Path, *, legacy_root=None):
        if not isinstance(root, (str, Path)) or not str(root).strip():
            raise ValueError("file root must be non-empty")
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._staging = self.root / "tmp"
        self._legacy_root = (
            self.root if legacy_root is None else Path(legacy_root).absolute()
        )
        self._legacy_root.relative_to(self.root)
        self._index = None

    def _address_lock(self, asset_id, scope):
        loop = asyncio.get_running_loop()
        locks = _ADDRESS_LOCKS.setdefault(loop, WeakValueDictionary())
        key = (self.root, asset_id, scope)
        lock = locks.get(key)
        if lock is None:
            locks[key] = lock = asyncio.Lock()
        return lock

    def bind_path_index(self, index):
        self._index = index

    @staticmethod
    def _asset(asset_id: str) -> str:
        _bounded(asset_id, "asset_id")
        if not asset_id.startswith("asset_"):
            raise ValueError("asset id is invalid")
        return asset_id

    @staticmethod
    def content_id(content: bytes, scope: OwnerScope) -> str:
        """Host-only allocation; modules never need the scope hash algorithm."""
        validate_contract(scope)
        digest = hashlib.sha256(f"{_scope_token(scope)}\0".encode())
        digest.update(content)
        return "asset_" + digest.hexdigest()

    @staticmethod
    def _name(first: str, second: str) -> str:
        return hashlib.blake2b(
            first.encode() + b"\x00" + second.encode(), digest_size=16
        ).hexdigest()

    @staticmethod
    def _shared_legacy_scope(scope):
        return scope.grant is not None and (
            ":" in scope.user_id or ":" in scope.grant.grant_id
        )

    def _legacy_token(self, asset_id, scope):
        return self._name(_scope_token(scope), self._asset(asset_id))

    def _token(self, asset_id, scope):
        validate_contract(scope)
        grant = scope.grant
        parts = (
            scope.kind.value,
            scope.user_id,
            None if grant is None else grant.grant_id,
            None if grant is None else grant.revision,
        )
        return self._name(
            json.dumps(parts, separators=(",", ":")), self._asset(asset_id)
        )

    def _standalone(self, asset_id, scope):
        return self.root / "resources" / (self._token(asset_id, scope) + ".bin")

    def _short_legacy(self, asset_id, scope):
        return self._legacy_root / "f" / self._legacy_token(asset_id, scope)

    def _old_final(self, asset_id: str, scope: OwnerScope) -> Path | None:
        digest = self._asset(asset_id).removeprefix("asset_")
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            return None
        return self._legacy_root / scope.kind.value / _scope_token(scope) / asset_id

    def _plain(self, path, *, directory=False):
        """Reject symlinks, junctions and special files throughout the owned path."""
        relative = path.relative_to(self.root)
        current = self.root
        for part in ("", *relative.parts):
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                return False
            expected = stat.S_ISDIR if current != path or directory else stat.S_ISREG
            if (
                not expected(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
            ):
                raise OSError("resource path is not a regular owned path")
        return True

    def _prepare(self, path):
        self._check_write_path(path)
        self._plain(path.parent, directory=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._plain(path.parent, directory=True)

    async def _mapped(self, asset_id, scope):
        self._asset(asset_id)
        validate_contract(scope)
        if self._index is None:
            return None
        row = await self._index.status(asset_id, scope)
        return None if row is None else (self.root / checked_relative(row[0]), row[1])

    @staticmethod
    def _matches_id(path, asset_id, scope):
        digest = hashlib.sha256((_scope_token(scope) + "\0").encode())
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        return "asset_" + digest.hexdigest() == asset_id

    def _existing(self, mapping, asset_id, scope):
        if mapping is not None:
            path, published = mapping
            if self._plain(path) and (
                published or self._matches_id(path, asset_id, scope)
            ):
                return path
        standalone = self._standalone(asset_id, scope)
        if self._plain(standalone):
            return standalone
        if not self._shared_legacy_scope(scope):
            return self._existing_legacy(asset_id, scope) or standalone
        return standalone

    def _existing_legacy(self, asset_id, scope):
        for path in (
            self._short_legacy(asset_id, scope),
            self._old_final(asset_id, scope),
        ):
            if (
                path is not None
                and self._plain(path)
                and self._matches_id(path, asset_id, scope)
            ):
                return path
        return None

    async def _mark_published(self, asset_id, scope, target):
        if self._index is not None:
            await self._index.mark_published(
                asset_id, scope, target.relative_to(self.root).as_posix()
            )

    async def path_for(self, asset_id, scope):
        mapping = await self._mapped(asset_id, scope)
        path = await asyncio.to_thread(self._existing, mapping, asset_id, scope)
        if mapping is not None and not mapping[1] and path == mapping[0]:
            # Interrupted after atomic publication but before recording success.
            await self._mark_published(asset_id, scope, path)
        if (
            self._shared_legacy_scope(scope)
            and path == self._standalone(asset_id, scope)
            and self._index is not None
            and not await asyncio.to_thread(self._plain, path)
            and await self._index.has_registration(asset_id, scope)
        ):
            return (
                await asyncio.to_thread(self._existing_legacy, asset_id, scope) or path
            )
        return path

    async def _destination(self, asset_id, scope, placement, media_type, cache_class):
        if self._index is None:
            return self._standalone(asset_id, scope), True
        mapping = await self._mapped(asset_id, scope)
        if mapping is not None:
            return mapping
        name = relative_name(asset_id, scope, placement, media_type, cache_class)
        self._check_write_path(self.root / checked_relative(name))
        check_current_effect(getattr(self, "_effect_guard", None))
        assigned = await self._index.reserve(asset_id, scope, name)
        return self.root / checked_relative(assigned), False

    @staticmethod
    def _check_write_path(path: Path) -> None:
        if os.name == "nt" and utf16_units(str(path)) > 240:
            raise OSError("resource cache path exceeds the Windows path budget")

    def _temp(self, operation_id: str, asset_id: str, scope: OwnerScope) -> Path:
        _bounded(operation_id, "operation_id")
        self._asset(asset_id)
        return self._staging / (
            self._name(operation_id, self._token(asset_id, scope)) + ".tmp"
        )

    def _pending(self, asset_id: str, scope: OwnerScope) -> Path:
        validate_contract(scope)
        return self._staging / (self._token(asset_id, scope) + ".pending")

    def _orphan(self, asset_id: str, scope: OwnerScope) -> Path:
        return self._pending(asset_id, scope).with_suffix(".orphan")

    def _mark_pending(self, stage: FileStage) -> None:
        marker = self._pending(stage.asset_id, stage.scope)
        self._prepare(marker)
        if not self._plain(marker):
            try:
                marker.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                if not self._plain(marker):
                    raise

    async def stage(
        self, operation_id: str, content: bytes, scope: OwnerScope
    ) -> FileStage:
        validate_contract(scope)
        _bounded(operation_id, "operation_id")
        if not isinstance(content, bytes):
            raise TypeError("resource content must be bytes")
        scope = OwnerScope_validate(scope)
        asset_id = await asyncio.to_thread(self.content_id, content, scope)
        path = self._temp(operation_id, asset_id, scope)
        self._check_write_path(path.with_suffix(".orphan"))
        self._check_write_path(self._pending(asset_id, scope))
        check_current_effect(getattr(self, "_effect_guard", None))
        try:
            await drain_on_cancel(asyncio.to_thread(self._write_stage, path, content))
        except asyncio.CancelledError:
            path.unlink(missing_ok=True)
            raise
        return FileStage(operation_id, asset_id, scope, len(content))

    def _write_stage(self, path: Path, content: bytes):
        check_current_effect(getattr(self, "_effect_guard", None))
        self._prepare(path)
        if self._plain(path):
            if path.read_bytes() != content:
                raise FileExistsError("staging operation already has different content")
        else:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            descriptor = os.open(path, flags, 0o600)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(content)
            except Exception:
                try:
                    path.unlink()
                except OSError:
                    pass
                raise

    async def commit(
        self, stage: FileStage, metadata: ResourceMetadata, *, placement=None
    ) -> ResourceMetadata:
        validate_contract(metadata)
        if not isinstance(stage, FileStage):
            raise TypeError("stage must be FileStage")
        if metadata.asset_id != stage.asset_id or metadata.scope != stage.scope:
            raise ValueError("file stage metadata does not match")
        if metadata.size_bytes != stage.size_bytes:
            raise ValueError("resource size does not match staged bytes")
        await drain_on_cancel(
            self._publish(
                stage,
                placement,
                metadata.media_type,
                "durable",
                managed=False,
                repair=False,
            )
        )
        return metadata

    async def _publish(
        self, stage, placement, media_type, cache_class, *, managed, repair
    ):
        write = partial(self._publish_sync, stage, managed=managed, repair=repair)
        await self._place(
            stage.asset_id, stage.scope, placement, media_type, cache_class, write
        )

    async def _place(self, asset_id, scope, placement, media_type, cache_class, write):
        async with self._address_lock(asset_id, scope):
            return await self._place_locked(
                asset_id, scope, placement, media_type, cache_class, write
            )

    async def _place_locked(
        self, asset_id, scope, placement, media_type, cache_class, write
    ):
        for attempt in range(2):
            target, published = await self._destination(
                asset_id, scope, placement, media_type, cache_class
            )
            try:
                installed = await asyncio.to_thread(write, target, published)
            except _OccupiedReservation:
                if self._index is None or published:
                    raise
                await self._index.release_unpublished(
                    asset_id,
                    scope,
                    target.relative_to(self.root).as_posix(),
                )
                if attempt:
                    raise
                continue
            except Exception:
                if self._index is not None and not published:
                    try:
                        missing = not await asyncio.to_thread(self._plain, target)
                    except OSError:
                        missing = False
                    if missing:
                        await self._index.release_unpublished(
                            asset_id,
                            scope,
                            target.relative_to(self.root).as_posix(),
                        )
                raise
            if installed and not published:
                await self._mark_published(asset_id, scope, target)
            return installed

    def _publish_sync(self, stage, target, owned_target, *, managed, repair):
        source = self._temp(stage.operation_id, stage.asset_id, stage.scope)
        if not self._plain(source):
            raise FileNotFoundError("staged resource is unavailable")
        if (
            managed
            and self.content_id(source.read_bytes(), stage.scope) != stage.asset_id
        ):
            raise ValueError("staged resource identity is invalid")
        check_current_effect(getattr(self, "_effect_guard", None))
        self._prepare(target)
        existing = self._existing((target, owned_target), stage.asset_id, stage.scope)
        found = self._plain(existing)
        if found and existing != target:
            # A computable legacy name alone does not establish ownership.
            found = self._matches_id(existing, stage.asset_id, stage.scope)
        allow_repair = repair and (existing != target or owned_target)
        if found and not allow_repair and not self._same_bytes(existing, source):
            raise FileExistsError("asset id already contains different bytes")
        if found and existing == target and not allow_repair:
            source.unlink()
            return True
        self._mark_pending(stage)
        check_current_effect(getattr(self, "_effect_guard", None))
        if self._plain(target):
            if repair and owned_target:
                os.replace(source, target)
            elif self._same_bytes(source, target):
                source.unlink()
            else:
                raise _OccupiedReservation("resource path is already occupied")
        else:
            # Publish without replacing an unregistered file at a stable key.
            # The stage and target are on the same volume.
            try:
                if os.name == "nt":
                    os.rename(source, target)
                else:
                    os.link(source, target)
                    source.unlink()
            except FileExistsError:
                if not self._plain(target) or not self._same_bytes(source, target):
                    raise _OccupiedReservation(
                        "resource path is already occupied"
                    ) from None
                source.unlink()
        if found and existing != target:
            existing.unlink()
        return True

    @staticmethod
    def _same_bytes(left: Path, right: Path) -> bool:
        if left.stat().st_size != right.stat().st_size:
            return False
        with left.open("rb") as first, right.open("rb") as second:
            while chunk := first.read(65536):
                if second.read(len(chunk)) != chunk:
                    return False
            return not second.read(1)

    async def confirm(self, metadata: ResourceMetadata) -> None:
        """Clear the commit marker after the corresponding index commit."""
        validate_contract(metadata)
        metadata = validate_contract(
            ResourceMetadata(
                metadata.asset_id,
                metadata.media_type,
                metadata.scope,
                metadata.size_bytes,
                metadata.expires_at,
                metadata.temporary,
                metadata.revision,
            )
        )
        await asyncio.to_thread(self._confirm, metadata)

    def _unlink(self, path):
        if self._plain(path):
            path.unlink(missing_ok=True)

    def _markers(self, asset_id, scope, suffix):
        yield self._pending(asset_id, scope).with_suffix(suffix)
        if self._shared_legacy_scope(scope):
            return
        yield self._legacy_root / "p" / (self._legacy_token(asset_id, scope) + suffix)
        old = self._old_final(asset_id, scope)
        if old is not None:
            yield old.with_suffix(suffix)

    def _confirm(self, metadata):
        for path in self._markers(metadata.asset_id, metadata.scope, ".pending"):
            self._unlink(path)

    async def replace_managed(
        self,
        stage: FileStage,
        *,
        placement=None,
        media_type=None,
        cache_class="default",
        repair_existing=False,
    ) -> None:
        """Replace a verified managed content address, retaining its crash marker."""
        await drain_on_cancel(
            self._publish(
                stage,
                placement,
                media_type,
                cache_class,
                managed=True,
                repair=repair_existing,
            )
        )

    async def remove_managed(self, asset_id: str, scope: OwnerScope) -> None:
        """Unlink the scoped address, then release its indexed pathname."""

        async def remove():
            async with self._address_lock(asset_id, scope):
                mapped = await self._mapped(asset_id, scope)
                await asyncio.to_thread(self._remove_managed, asset_id, scope, mapped)
                if self._index is not None:
                    await self._index.release(asset_id, scope)

        await drain_on_cancel(remove())

    def _remove_managed(self, asset_id, scope, mapped):
        check_current_effect(getattr(self, "_effect_guard", None))
        if mapped is not None:
            path, published = mapped
            if self._plain(path) and (
                published or self._matches_id(path, asset_id, scope)
            ):
                self._unlink(path)
        aliases = [self._standalone(asset_id, scope)]
        if not self._shared_legacy_scope(scope):
            aliases.extend(
                (self._short_legacy(asset_id, scope), self._old_final(asset_id, scope))
            )
        for path in aliases:
            if (
                path is not None
                and self._plain(path)
                and self._matches_id(path, asset_id, scope)
            ):
                self._unlink(path)
        for suffix in (".pending", ".orphan"):
            for marker in self._markers(asset_id, scope, suffix):
                self._unlink(marker)

    async def read(self, asset_id: str, scope: OwnerScope) -> bytes:
        try:
            path = await self.path_for(asset_id, scope)
            return await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError:
            # One-shot migration may have moved a legacy file since resolution.
            path = await self.path_for(asset_id, scope)
            try:
                return await asyncio.to_thread(path.read_bytes)
            except OSError as exc:
                raise FileNotFoundError("resource file is unavailable") from exc
        except OSError as exc:
            raise FileNotFoundError("resource file is unavailable") from exc

    async def identity(self, asset_id: str, scope: OwnerScope):
        """OS file version for an already cryptographically verified resource."""
        try:
            path = await self.path_for(asset_id, scope)
        except OSError as exc:
            raise FileNotFoundError("resource file is unavailable") from exc
        return await asyncio.to_thread(self._file_identity, path)

    @staticmethod
    def _file_identity(path):
        try:
            link = path.lstat()
            if (
                not stat.S_ISREG(link.st_mode)
                or getattr(link, "st_file_attributes", 0) & 0x400
            ):
                raise FileNotFoundError("resource file is unavailable")
            with path.open("rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or (link.st_dev, link.st_ino) != (
                    before.st_dev,
                    before.st_ino,
                ):
                    raise FileNotFoundError("resource file is unavailable")
                change = before.st_ctime_ns
                if os.name == "nt":
                    import ctypes
                    import msvcrt
                    from ctypes import wintypes

                    class BasicInfo(ctypes.Structure):
                        _fields_ = [
                            (name, ctypes.c_longlong)
                            for name in ("creation", "access", "write", "change")
                        ] + [("attributes", wintypes.DWORD)]

                    info = BasicInfo()
                    call = ctypes.windll.kernel32.GetFileInformationByHandleEx
                    call.argtypes = (
                        wintypes.HANDLE,
                        ctypes.c_int,
                        ctypes.c_void_p,
                        wintypes.DWORD,
                    )
                    call.restype = wintypes.BOOL
                    if not call(
                        msvcrt.get_osfhandle(stream.fileno()),
                        0,
                        ctypes.byref(info),
                        ctypes.sizeof(info),
                    ):
                        return None
                    change = info.change
                elif os.name != "posix":
                    return None
                after = os.fstat(stream.fileno())
                if (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                ) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                    raise FileNotFoundError("resource file changed")
                return (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                    change,
                )
        except (OSError, ValueError):
            raise FileNotFoundError("resource file is unavailable") from None

    async def discard(self, stage: FileStage) -> None:
        if not isinstance(stage, FileStage):
            raise TypeError("stage must be FileStage")
        await asyncio.to_thread(
            self._unlink, self._temp(stage.operation_id, stage.asset_id, stage.scope)
        )

    async def mark_orphan(self, stage: FileStage, reason: str) -> None:
        if not isinstance(stage, FileStage):
            raise TypeError("stage must be FileStage")
        _bounded(reason, "orphan reason")
        source = self._temp(stage.operation_id, stage.asset_id, stage.scope)
        target = await self.path_for(stage.asset_id, stage.scope)
        if self._plain(source):
            marker = source.with_suffix(".orphan")
            if not self._plain(marker):
                marker.touch(mode=0o600, exist_ok=False)
            return
        pending = self._pending(stage.asset_id, stage.scope)
        if self._plain(pending) and self._plain(target):
            pending.replace(self._orphan(stage.asset_id, stage.scope))

    async def recover_orphans(self) -> tuple[str, ...]:
        return await asyncio.to_thread(self._orphan_names)

    def _orphan_names(self) -> tuple[str, ...]:
        markers = []
        for directory in (
            self._staging,
            self._legacy_root / "p",
            self._legacy_root / "t",
            self._legacy_root / ".staging",
        ):
            if self._plain(directory, directory=True):
                markers.extend(
                    path.name
                    for path in directory.iterdir()
                    if path.suffix in (".orphan", ".pending")
                )
        for kind in ("public", "user", "authorized"):
            directory = self._legacy_root / kind
            if self._plain(directory, directory=True):
                for suffix in ("pending", "orphan"):
                    markers.extend(
                        path.name for path in directory.glob(f"*/*.{suffix}")
                    )
        return tuple(sorted(markers))


SafeFileStore = LocalSafeFileStore
SQLiteFileStore = LocalSafeFileStore

__all__ = ["LocalSafeFileStore", "SQLiteFileStore", "SafeFileStore"]
