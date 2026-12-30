"""The dependency surface the security gate reasons about.

`pip-audit` ignores one advisory on purpose (see the comment in ci.yml):
CVE-2026-137940 in Pillow, an integer-overflow trap in `ImageMath` arithmetic
over pixels of an untrusted mode-I TIFF. It is not reachable here because this
service never decodes an image — Pillow is a hard import of `reportlab`, and the
report draws text and vector shapes only.

That justification is only true while the application does not import PIL, so it
is checked here rather than trusted. If this test starts failing, the ignore in
the audit step must go too.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

APP_DIRS = ("services", "routers", "scripts")
APP_FILES = ("main.py", "worker.py", "bot.py", "api_docs.py", "config.py",
             "database.py", "dependencies.py", "rate_limit.py")


def _app_sources() -> list[Path]:
    files = [BACKEND / name for name in APP_FILES]
    for directory in APP_DIRS:
        files.extend(sorted((BACKEND / directory).rglob("*.py")))
    return [path for path in files if path.exists() and "legacy" not in path.parts]


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize("path", _app_sources(), ids=lambda p: p.name)
def test_the_application_never_imports_pillow(path):
    imported = {name.split(".")[0] for name in _imports(path)}

    assert "PIL" not in imported


def test_the_application_never_calls_imagemath():
    for path in _app_sources():
        source = path.read_text(encoding="utf-8")
        assert "ImageMath" not in source, path


def test_pillow_is_still_pinned_so_the_ignore_cannot_silently_expire():
    # If Pillow ever leaves the lock, the audit ignore above is dead weight and
    # should be removed together with this test.
    lock = (BACKEND / "requirements.lock").read_text(encoding="utf-8").lower()

    assert "pillow==" in lock
