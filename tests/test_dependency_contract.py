"""Offline runtime-lock consistency and MCP SDK 2.x dependency contracts."""

import re
from importlib import metadata
from pathlib import Path

import pytest
import yaml
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version


ROOT = Path(__file__).resolve().parents[1]


def _mcp_requirement() -> str:
    for raw_line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        requirement = raw_line.split("#", 1)[0].strip()
        if re.match(r"^mcp(?:\s|[<>=!~])", requirement, flags=re.IGNORECASE):
            return requirement
    raise AssertionError("requirements.txt must declare the mcp runtime dependency")


def test_mcp_runtime_stays_on_the_mcpserver_compatible_major() -> None:
    requirement = _mcp_requirement()
    assert re.search(r">=\s*2\.", requirement) and re.search(r"<\s*3(?:\D|$)", requirement), (
        "Hatun imports mcp.server.mcpserver (SDK 2.x) and must fail closed before mcp 3.x"
    )

    installed_version = metadata.version("mcp")
    assert installed_version.split(".", 1)[0] == "2", installed_version

    from mcp.server.mcpserver import MCPServer

    assert MCPServer is not None


def test_dependabot_cannot_reopen_the_mcp_major_version_outage() -> None:
    config = yaml.safe_load(
        (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    )
    pip_root = next(
        update
        for update in config["updates"]
        if update["package-ecosystem"] == "pip" and update["directory"] == "/"
    )
    mcp_ignore = next(
        rule for rule in pip_root["ignore"] if rule["dependency-name"] == "mcp"
    )
    assert mcp_ignore["update-types"] == ["version-update:semver-major"]


def _requirement_entries(text: str) -> list[Requirement]:
    """Read uv's requirement headers; pip still verifies every artifact hash."""
    entries = []
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip().removesuffix("\\").strip()
        if not line or line.startswith("--hash="):
            continue
        entries.append(Requirement(line))
    return entries


def _assert_runtime_lock_satisfies(
    requirements_text: str, lock_text: str, python_version: str
) -> None:
    required = _requirement_entries(requirements_text)
    locked = _requirement_entries(lock_text)
    if not required or not locked:
        raise AssertionError("Runtime requirements and lock must both be nonempty")

    environment = default_environment()
    environment.update(
        python_version=python_version,
        python_full_version=f"{python_version}.0",
        implementation_name="cpython",
        implementation_version=f"{python_version}.0",
        platform_python_implementation="CPython",
    )

    def active(requirement: Requirement) -> bool:
        return requirement.marker is None or requirement.marker.evaluate(environment)

    pins = {}
    for entry in locked:
        specifiers = list(entry.specifier)
        if (
            entry.url
            or len(specifiers) != 1
            or specifiers[0].operator != "=="
            or "*" in specifiers[0].version
        ):
            raise AssertionError(f"Lock must contain exact version pins: {entry}")
        if active(entry):
            name = canonicalize_name(entry.name)
            if name in pins:
                raise AssertionError(f"Multiple active lock pins for {name}")
            pins[name] = Version(specifiers[0].version)

    for requirement in required:
        if requirement.url or not requirement.specifier:
            raise AssertionError(f"Runtime input must declare a version range: {requirement}")
        if not active(requirement):
            continue
        name = canonicalize_name(requirement.name)
        if name not in pins:
            raise AssertionError(f"Missing active lock pin for {name} on Python {python_version}")
        if pins[name] not in requirement.specifier:
            raise AssertionError(
                f"Locked {name}=={pins[name]} does not satisfy {requirement} "
                f"on Python {python_version}; regenerate requirements/ci/runtime.txt"
            )


@pytest.mark.parametrize("python_version", ["3.12", "3.15"])
def test_runtime_lock_satisfies_declared_ranges(python_version: str) -> None:
    """Offline source check for CI Python and the Space image's Python series."""
    _assert_runtime_lock_satisfies(
        (ROOT / "requirements.txt").read_text(encoding="utf-8"),
        (ROOT / "requirements/ci/runtime.txt").read_text(encoding="utf-8"),
        python_version,
    )


@pytest.mark.parametrize(
    ("requirement", "stale_pin"),
    [
        ("cryptography>=51.0.1", "cryptography==50.0.2"),
        ("mcp>=2.4.0,<3", "mcp==2.3.0"),
        ("starlette>=1.11.2", "starlette==1.10.0"),
        ("uvicorn[standard]>=0.58.0", "uvicorn[standard]==0.57.0"),
        ("mcp>=2.4.0,<3", "mcp==3.0.0"),
    ],
)
def test_runtime_lock_rejects_stale_or_incompatible_pin(
    requirement: str, stale_pin: str
) -> None:
    # Version-only fixtures exercise parsing; no synthetic package hashes.
    with pytest.raises(AssertionError, match="does not satisfy"):
        _assert_runtime_lock_satisfies(requirement, stale_pin, "3.12")


@pytest.mark.parametrize("lock_text", ["", "# generated lock\n", "httpx==0.29.0"])
def test_runtime_lock_rejects_empty_or_missing_pin(lock_text: str) -> None:
    with pytest.raises(AssertionError, match="nonempty|Missing active lock pin"):
        _assert_runtime_lock_satisfies("mcp>=2.4.0,<3", lock_text, "3.12")


@pytest.mark.parametrize("lock_text", ["mcp>=2.4.0", "mcp==2.4.*"])
def test_runtime_lock_rejects_nonexact_pin(lock_text: str) -> None:
    with pytest.raises(AssertionError, match="exact version pins"):
        _assert_runtime_lock_satisfies("mcp>=2.4.0,<3", lock_text, "3.12")


def test_runtime_lock_rejects_duplicate_active_pins() -> None:
    with pytest.raises(AssertionError, match="Multiple active lock pins"):
        _assert_runtime_lock_satisfies(
            "mcp>=2.4.0,<3", "mcp==2.4.0\nmcp==2.5.0", "3.12"
        )


def test_runtime_lock_accepts_extras_and_normalized_names() -> None:
    _assert_runtime_lock_satisfies(
        "py_ecc>=8.0.0\nuvicorn[standard]>=0.58.0",
        "py-ecc==8.0.0\nuvicorn[standard]==0.58.0",
        "3.15",
    )


def test_runtime_lock_evaluates_python_markers() -> None:
    requirements = (
        'mcp>=2.3.0,<3; python_version < "3.15"\n'
        'mcp>=2.4.0,<3; python_version >= "3.15"'
    )
    lock = (
        'mcp==2.3.0; python_version < "3.15"\n'
        'mcp==2.4.0; python_version >= "3.15"'
    )
    for python_version in ("3.12", "3.15"):
        _assert_runtime_lock_satisfies(requirements, lock, python_version)
    with pytest.raises(AssertionError, match="Missing active lock pin"):
        _assert_runtime_lock_satisfies(
            requirements, 'mcp==2.3.0; python_version < "3.15"', "3.15"
        )
