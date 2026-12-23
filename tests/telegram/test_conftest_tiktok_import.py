"""The Telegram conftest may skip tiktok isolation only when navig-download is absent.

It used to wrap the import in `except Exception`, so a `tiktok_actions` that was present
but broken turned the isolation fixtures off without a word.
"""
from __future__ import annotations

import contextlib
import importlib.abc
import sys
from collections.abc import Iterator

import pytest

import navig.telegram
from tests.fixtures.module_eviction import evicted_modules
from tests.telegram.conftest import _optional_tiktok_actions

_MOD = "navig.telegram.tiktok_actions"


class _Raising(importlib.abc.MetaPathFinder):
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def find_spec(self, fullname, path=None, target=None):  # noqa: ANN001
        if fullname == _MOD:
            raise self.exc
        return None


@contextlib.contextmanager
def _import_raises(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> Iterator[None]:
    with evicted_modules(monkeypatch, (_MOD,)):
        monkeypatch.delattr(navig.telegram, "tiktok_actions", raising=False)
        monkeypatch.setattr(sys, "meta_path", [_Raising(exc), *sys.meta_path])
        yield


def test_a_broken_tiktok_actions_is_not_mistaken_for_a_missing_plugin(monkeypatch):
    with _import_raises(monkeypatch, RuntimeError("broken at import")):
        with pytest.raises(RuntimeError, match="broken at import"):
            _optional_tiktok_actions()


def test_a_missing_dependency_of_its_own_still_fails(monkeypatch):
    with _import_raises(monkeypatch, ModuleNotFoundError("no yaml", name="yaml")):
        with pytest.raises(ModuleNotFoundError):
            _optional_tiktok_actions()


def test_an_absent_navig_download_plugin_is_tolerated(monkeypatch):
    missing = ModuleNotFoundError("no navig_download", name="navig_download.tiktok")
    with _import_raises(monkeypatch, missing):
        assert _optional_tiktok_actions() is None
