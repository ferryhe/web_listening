from __future__ import annotations

import os
import py_compile
from pathlib import Path

import pytest

from web_listening import site_skill_registry as registry


@pytest.mark.skipif(
    not registry._REGISTRY_SUPPORTED, reason="requires directory descriptor support"
)
def test_cache_first_source_rewrite_with_same_identity_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "recipe.py"
    source.write_bytes(b"VALUE = 'A'\n")
    py_compile.compile(
        str(source),
        doraise=True,
        invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
    )
    original_info = source.stat()
    original_identity = registry._identity
    original_stat = os.stat
    source_stat_calls = 0

    def identity_with_unchanged_ctime(info):
        identity = original_identity(info)
        if identity[:2] == (original_info.st_dev, original_info.st_ino):
            # Simulate a filesystem reporting the same ctime for both writes.
            return (*identity[:-1], original_info.st_ctime_ns)
        return identity

    def rewrite_between_cache_and_package_read(path, *args, **kwargs):
        nonlocal source_stat_calls
        if path == source.name and kwargs.get("dir_fd") is not None:
            source_stat_calls += 1
            if source_stat_calls == 2:
                source.write_bytes(b"VALUE = 'B'\n")
                os.utime(
                    source, ns=(original_info.st_atime_ns, original_info.st_mtime_ns)
                )
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(registry, "_identity", identity_with_unchanged_ctime)
    monkeypatch.setattr(os, "stat", rewrite_between_cache_and_package_read)
    diagnostics = []

    assert registry._read_tree(tmp_path, diagnostics) == []
    assert source.read_bytes() == b"VALUE = 'B'\n"
    assert identity_with_unchanged_ctime(source.stat()) == original_identity(
        original_info
    )
    assert [(item.code, item.path) for item in diagnostics] == [
        ("path.tree_changed", source.name)
    ]
