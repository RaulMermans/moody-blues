"""Distribution readiness tests: packaging metadata, installed-mode paths, SDK discovery, CLI."""

from __future__ import annotations

import importlib.util
import tomllib
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from moody_blues import __version__, cli
from moody_blues.config import Settings
from moody_blues.explorer import paths
from moody_blues.external import bundle
from moody_blues_sdk.protocol import PROTOCOL_VERSION, SDK_VERSION
from tests.conftest import make_settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_package_versions_match_pyproject_metadata() -> None:
    backend_meta = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text("utf-8"))
    sdk_meta = tomllib.loads((REPO_ROOT / "sdk" / "python" / "pyproject.toml").read_text("utf-8"))
    assert backend_meta["project"]["version"] == __version__
    assert sdk_meta["project"]["version"] == SDK_VERSION
    assert PROTOCOL_VERSION == "mb-agent/1"
    sdist_cfg = backend_meta["tool"]["hatch"]["build"]["targets"]["sdist"]
    assert "/backend/moody_blues" in sdist_cfg["include"]
    assert "/frontend" not in sdist_cfg["include"]


def test_cli_version_flag_reports_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(["--version"])
    assert exited.value.code == 0
    assert capsys.readouterr().out.strip() == f"moody-blues {__version__}"


def test_checkout_detection_finds_repo_root_and_installed_mode_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert paths.CHECKOUT_ROOT == REPO_ROOT
    assert paths.REPO_ROOT == REPO_ROOT

    fake_site_file = (
        tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "moody_blues" / "explorer"
    )
    fake_site_file.mkdir(parents=True)
    fake_paths_py = fake_site_file / "paths.py"
    fake_paths_py.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(paths, "__file__", str(fake_paths_py))
    assert paths._detect_checkout_root() is None  # pyright: ignore[reportPrivateUsage]


def test_sdk_root_falls_back_to_installed_package_outside_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed_sdk = tmp_path / "site-packages" / "moody_blues_sdk"
    installed_sdk.mkdir(parents=True)
    (installed_sdk / "__init__.py").write_text("", encoding="utf-8")
    fake_bundle_py = tmp_path / "site-packages" / "moody_blues" / "external" / "bundle.py"
    fake_bundle_py.parent.mkdir(parents=True)
    fake_bundle_py.write_text("# stub\n", encoding="utf-8")

    def fake_find_spec(name: str) -> SimpleNamespace | None:
        if name == bundle.SDK_PACKAGE:
            return SimpleNamespace(submodule_search_locations=[str(installed_sdk)])
        return None

    monkeypatch.setattr(bundle, "__file__", str(fake_bundle_py))
    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    assert bundle._default_sdk_root() == installed_sdk  # pyright: ignore[reportPrivateUsage]


def test_doctor_treats_checkout_tools_as_optional_in_installed_package_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "CHECKOUT_ROOT", None)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)

    def fake_version(cmd: Sequence[str]) -> str | None:
        if cmd[0] == "docker":
            return "Docker version 29.0.0"
        return None

    monkeypatch.setattr(cli, "_version", fake_version)

    class _FakeImages:
        def get(self, _name: str) -> object:
            return object()

    class _FakeClient:
        images = _FakeImages()

        def info(self) -> dict[str, int]:
            return {"MemTotal": 4 * 2**30}

    class _FakeRunner:
        docker_host = "unix:///var/run/docker.sock"
        docker_host_source = "test"

        def ping(self) -> None:
            return None

        def _docker(self) -> _FakeClient:
            return _FakeClient()

        def list_sandbox_containers(self) -> list[object]:
            return []

    def fake_from_settings(_cls: type[object], _settings: Settings) -> _FakeRunner:
        return _FakeRunner()

    monkeypatch.setattr(cli.DockerSandboxRunner, "from_settings", classmethod(fake_from_settings))
    code = cli.doctor(make_settings())
    out = capsys.readouterr().out
    assert code == 0
    assert "install-mode" in out
    assert "installed package" in out
    assert "All required checks passed." in out


def test_backend_uses_only_declared_runtime_http_client() -> None:
    """Regression guard (Sprint 30 §7): backend must import httpx2, never dev-only httpx."""
    import ast

    backend_root = REPO_ROOT / "backend" / "moody_blues"
    offenders: list[str] = []
    for py_file in sorted(backend_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "httpx" or alias.name.startswith("httpx."):
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module is not None
                and (node.module == "httpx" or node.module.startswith("httpx."))
            ):
                offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
    assert offenders == [], f"undeclared dev-only httpx import(s) found: {offenders}"
