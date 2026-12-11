"""Signed Core anti-downgrade metadata, committed under the runtime owner lock."""

import json
import os
import tempfile
from pathlib import Path

from ..extensions.hot_update_protocol import _load
from ..extensions.release_limits import RuntimeBundleError
from .legacy_ledger import _PINS_LIMIT, LegacyLedgerReader, _plain, _read, _sync_dir


def _save(path, heads):
    payload = json.dumps(heads, sort_keys=True, separators=(",", ":")).encode()
    if len(payload) > _PINS_LIMIT:
        raise RuntimeBundleError("release_head_limit")
    fd, name = tempfile.mkstemp(prefix=".rh-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync_dir(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def migrate_release_heads(data_root):
    """Idempotent under the acquired Core owner. Ambiguous legacy records stop migration."""
    root = Path(data_root)
    _plain(root, directory=True)
    path = root / "release-heads.json"
    reader = LegacyLedgerReader(root / "runtime-artifacts-v1")
    if os.path.lexists(path):
        heads = _load(_read(path, _PINS_LIMIT), _PINS_LIMIT, depth=4, nodes=1024)
        reader._check_heads(heads)
    else:
        heads = {}
    if os.path.lexists(reader.root):
        _plain(reader.root, directory=True)
        _, _, previous = reader._load_pins()
        merged = dict(heads)
        for stream, old in previous.items():
            current = merged.get(stream)
            if current is None or old["release_sequence"] > current["release_sequence"]:
                merged[stream] = old
            elif (
                old["release_sequence"] == current["release_sequence"]
                and old != current
            ):
                raise RuntimeBundleError("core_release_sequence_conflict")
        if merged != heads:
            reader._check_heads(merged)
            _save(path, merged)
        heads = merged
    return heads


def admit_signed_core(data_root, bundle):
    heads = migrate_release_heads(data_root)
    doc = bundle.release_doc
    public = json.loads(bundle.read_resource("release-key.json"))
    stream = f"ygl_core:{public['key_id']}:{doc['channel']}"
    head = {
        "release_sequence": doc["release_sequence"],
        "digest": bundle.release_digest,
    }
    previous = heads.get(stream)
    if previous == head:
        return
    if (
        previous is not None
        and head["release_sequence"] <= previous["release_sequence"]
    ):
        raise RuntimeBundleError("core_release_replay")
    heads[stream] = head
    LegacyLedgerReader(data_root)._check_heads(heads)
    _save(Path(data_root) / "release-heads.json", heads)
