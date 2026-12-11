"""Bounds and stable errors for installed release inventories."""

CORE_MAX_BYTES = 128 * 1024 * 1024
CORE_MAX_FILE_BYTES = 8 * 1024 * 1024
CORE_MAX_FILES = 4096
DLC_MAX_BYTES = 8 * 1024 * 1024
DLC_MAX_FILE_BYTES = 1 * 1024 * 1024
DLC_MAX_FILES = 256
MAX_TREE_ENTRIES = 8192
MAX_DEPTH = 24


class RuntimeBundleError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)
