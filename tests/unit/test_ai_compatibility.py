import json
import time
from typing import Any
from uuid import uuid4

import pytest
from ai_intelligence import compatibility
from ai_intelligence.compatibility import evaluate, explain, requirements
from ai_intelligence.ports import AiUnavailableError, InvalidOutputError
from ai_intelligence.schemas import (
    Compatibility,
    Evidence,
    Fact,
    ProjectProfile,
    ProjectRequirements,
    Requirement,
    SafeExtract,
    SafeFile,
    SystemProfile,
    TestedOn,
)

from tests.ai import FakeGateway

MANIFEST = Evidence(source="manifest", ref="pyproject.toml:requires-python")
LINUX = SystemProfile(os="linux", architecture="x86_64", runtimes={"python": "3.12.4"})


def fact(value: str, basis: Any = "observed") -> Fact:
    return Fact(value=value, basis=basis, confidence=0.9, evidence=[MANIFEST])


def need(kind: Any, name: str, spec: str, basis: Any = "declared") -> Requirement:
    return Requirement(kind=kind, name=name, spec=spec, basis=basis, evidence=[MANIFEST])


def docs(text: str, path: str = "README.md", kind: Any = "documentation") -> SafeExtract:
    return SafeExtract(artifact_id=uuid4(), sha256="0" * 64, files=[SafeFile(path=path, kind=kind, text=text)])


def read(text: str, path: str = "README.md") -> set[tuple[str, str, str]]:
    found = requirements(ProjectProfile(), docs(text, path)).requirements
    assert all(r.basis == "declared" and r.evidence[0].source == "documentation" for r in found)
    return {(r.kind, r.name, r.spec) for r in found}


def check(requirement: Requirement, **system: Any) -> str:
    result = evaluate(ProjectRequirements(requirements=[requirement]), SystemProfile(**system), []).results[0]
    assert result.reason and (result.state == "met") == (not result.remedy)
    return result.state


# --- requirements -----------------------------------------------------------------------------------------------------


def test_requirements_from_the_profile() -> None:
    profile = ProjectProfile(
        runtimes=[fact("Python >=3.12"), fact("python >=3.12", "inferred"), fact("python <4"), fact("node.js ^20")],
        databases=[fact("Postgres"), fact("sqlite")],
        services=[fact("redis", "inferred"), fact("postgresql", "declared")],
    )
    result = requirements(profile, None).requirements
    assert [(r.kind, r.name, r.spec, r.basis) for r in result] == [
        ("runtime", "python", ">=3.12", "observed"),
        ("runtime", "python", "<4", "observed"),
        ("runtime", "node", "^20", "observed"),
        ("service", "postgresql", "required", "observed"),
        ("service", "redis", "required", "inferred"),
    ]
    assert result[0].evidence == [MANIFEST]
    assert requirements(ProjectProfile(), None).requirements == []


def test_strange_profiles_do_not_fail() -> None:
    profile = ProjectProfile(
        runtimes=[fact("3.12"), fact("python " + ">" * 290), fact("日本")],
        services=[fact(f"service{n}") for n in range(200)],
    )
    result = requirements(profile, None)
    assert len(result.requirements) == 100
    assert evaluate(result, LINUX, []).verdict == "unknown"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("This project requires at least 8 GB of RAM.", {("memory_mb", "memory", "8192")}),
        ("Requires at least\n1.5 GiB RAM", {("memory_mb", "memory", "1536")}),
        ("You need 16GB of memory to run this project.", {("memory_mb", "memory", "16384")}),
        ("# Acme\n## Requirements\n- RAM: 4 GB\n- 512 MB free disk space",
         {("memory_mb", "memory", "4096"), ("storage_mb", "storage", "512")}),
        ("## Requirements\n- Minimum 4 GB RAM (8 GB recommended)", {("memory_mb", "memory", "4096")}),
        ("Requires 8-16 GB RAM", {("memory_mb", "memory", "8192")}),
        ("Requires 4 GB RAM.\n\nThe app needs 8 GB RAM.", {("memory_mb", "memory", "8192")}),
        ("Requires 8 GB RAM and 20 GB disk space",
         {("memory_mb", "memory", "8192"), ("storage_mb", "storage", "20480")}),
        ("Requires Linux.", {("os", "operating system", "linux")}),
        ("Supported platforms: Linux, macOS", {("os", "operating system", "linux,macos")}),
        ("This tool only runs on Windows 10 or later", {("os", "windows 10 or later", "windows")}),
        ("Requirements\n===\n* Ubuntu 22.04", {("os", "ubuntu 22.04", "linux")}),
        ("Linux is required", {("os", "operating system", "linux")}),
        ("Only Linux is supported", {("os", "operating system", "linux")}),
        ("This tool is Linux-only.", {("os", "operating system", "linux")}),
        ("Requires Linux x86_64", {("os", "operating system", "linux"), ("architecture", "processor", "x86_64")}),
        ("Supported architectures: amd64, arm64", {("architecture", "processor", "arm64,x86_64")}),
        ("Requires an NVIDIA GPU", {("gpu", "gpu", "nvidia")}),
        ("A GPU is required", {("gpu", "gpu", "any")}),
        ("Requires an AMD or NVIDIA GPU", {("gpu", "gpu", "amd,nvidia")}),
        ("Requires a CUDA-capable GPU with 8 GB VRAM", {("gpu", "a cuda-capable gpu with 8 gb vram", "nvidia")}),
        ("Requires NVIDIA driver 535.54+", {("gpu_driver", "nvidia", ">=535.54")}),
        ("Requires an internet connection.", {("network", "internet", "required")}),
    ],
)  # fmt: skip
def test_documentation_states_requirements(text: str, expected: set[tuple[str, str, str]]) -> None:
    assert read(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Does not require 8 GB RAM.",
        "No GPU is required.",
        "16 GB RAM recommended",
        "## Requirements\n- 16 GB RAM (optional)",
        "## Recommended requirements\n- 16 GB RAM",
        "If you train models,\nyou need 16 GB RAM.",
        "In training, 16 GB RAM is required",
        "Training mode exists. Requires 16 GB RAM.",
        "## Training\nRequires 16 GB RAM",
        "**Training**\n\nRequires 16 GB RAM",
        "For training:\n\n- requires 16 GB RAM",
        "## Requirements\n- Training: 16 GB RAM",
        "## Requirements\n- Training\n  - 16 GB RAM",
        "## Requirements\n- PostgreSQL with 4 GB RAM",
        "The training worker requires 16 GB RAM.",
        "## Requirements\n### Windows\n- 16 GB RAM",
        "## Requirements\n| Part | Recommended |\n|---|---|\n| RAM | 16 GB |",
        "```\nRequires 16 GB RAM\n```",
        "## Benchmarks\nRAM: 64 GB",
        "Uses up to 4 GB of RAM",
        "Requires 0 GB RAM",
        "Requires a GPU with 8 GB memory per worker",
        "Runs on Linux and macOS.",
        "Linux is supported",
        "Not supported: Windows",
        "Requires Linux or Docker",
        "Requires Linux, Docker or Podman",
        "Requires Windows Terminal",
        "Requires Windows Subsystem for Linux",
        "Requires Linux (Windows via WSL)",
        "Requires Linux x86_64 or macOS arm64 or FreeBSD",
        "Requires macosx-tools and linux-headers",
        "Requires NVIDIA driver 535",
        "Requires CUDA 12.1",
        "Requires network drives",
        "Requires a 64-bit processor",
        "",
        "﻿\x00# \n- \n=\n---\n###### ",
    ],
)
def test_documentation_that_states_no_requirement(text: str) -> None:
    assert read(text) == set()


def test_documentation_that_is_not_about_the_whole_project() -> None:
    assert read("# Training guide\nRequires 16 GB RAM", "docs/training.md") == set()
    assert read("# Training guide\nRequires 16 GB RAM") != set(), "the first title of a readme is the project's name"
    manifest = docs("Requires 16 GB RAM", "package.json", "manifest")
    assert requirements(ProjectProfile(), manifest).requirements == []


def test_the_evidence_names_file_and_line() -> None:
    result = requirements(ProjectProfile(), docs("# Acme\n\n## Requirements\n\n- Linux\n- 8 GB RAM")).requirements
    assert [r.evidence for r in result] == [
        [Evidence(source="documentation", ref=f"README.md:{line}")] for line in (5, 6)
    ]


@pytest.mark.parametrize(
    "text",
    [
        "(" * 200_000,
        "requires " * 22_000,
        "- requires linux" + " or linux" * 20_000,
        "1." * 100_000,
        "requires " + "9" * 190_000 + " GB RAM",
        "a\n" * 100_000,
        "\t" * 200_000,
        "#" * 200_000,
        "- a\n" * 50_000,
        "**" * 100_000,
        "requires linux, " * 12_000,
        ("requires " + "windows 10, " * 24 + ".\n") * 600,
        ("requires " + "a " * 140 + "\n\n") * 600,
    ],
)
def test_hostile_text_is_read_quickly(text: str) -> None:
    start = time.perf_counter()
    read(text)
    assert time.perf_counter() - start < 5


# --- versions ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "spec", "version", "state"),
    [
        ("python", ">=3.12", "3.12.0", "met"),
        ("python", ">=3.12,<4", "Python 3.13.1", "met"),
        ("python", ">=3.12", "3.9.18", "unmet"),
        ("python", ">=3.12", "3.12.4+ubuntu1", "met"),
        ("python", ">3.8", "3.8.1", "met"),
        ("python", "~=3.12", "3.14.1", "met"),
        ("python", "^3.11", "4.0.0", "unmet"),
        ("python", "==3.12.*", "3.12", "met"),
        ("python", ">=3.13", "3.13.0rc1", "unmet"),
        ("python", "", "anything", "met"),
        ("python", ">=3.12", "3", "unknown"),
        ("python", ">=3.12.4", "3.12", "unknown"),
        ("python", ">3.5,<3.8", "3", "unknown"),
        ("python", ">=3.12", "2", "unmet"),
        ("python", "3.12", "3.12.9", "met"),
        ("python", "3.12.4", "3.13.0", "unknown"),
        ("Python3", ">=3.12", "3.12.1", "met"),
        ("node", "^18", "v18.20.1", "met"),
        ("node", "^18.2.0", "19.0.0", "unmet"),
        ("node", "^0.2.3", "0.3.0", "unmet"),
        ("node", "^0.0.3", "0.0.3", "met"),
        ("node", "~18.2", "18.3.0", "unmet"),
        ("node", "~18", "18.3.0", "met"),
        ("node", "18.x", "20.0.0", "unmet"),
        ("node", "20.x.x", "20.1.2", "met"),
        ("node", "^18 || >= 20", "19.1.0", "unmet"),
        ("node", "^18 || >= 20", "22.1.0-ubuntu", "met"),
        ("node", "16 - 18", "18.9.0", "met"),
        ("node", "16.0.0 - 18.2.0", "18.9.0", "unmet"),
        ("node", ">18", "18.9.0", "unmet"),
        ("node", "<=18", "18.9.0", "met"),
        ("node", ">=18 <21", "21.0.0", "unmet"),
        ("node", "18+", "20.0.0", "met"),
        ("node", "18 or later", "20.0.0", "met"),
        ("node", "*", "20.0.0", "met"),
        ("node", "!=18.x", "18.1.0", "unmet"),
        ("java", ">=8", "1.8.0_392", "met"),
        ("java", ">=1.8", "17.0.9+9-LTS", "met"),
        ("java", ">=17", "11.0.21", "unmet"),
        ("go", ">=1.22", "go1.22.3", "met"),
        ("node", "lts/*", "20.0.0", "unknown"),
        ("node", "^18 ||", "20.0.0", "unknown"),
        ("node", "latest", "20.0.0", "unknown"),
        ("node", ">=>=18", "20.0.0", "unknown"),
        ("node", ">=99999999999999", "20.0.0", "unmet"),
        ("node", ">=20", "21.0.0-nightly2024", "unknown"),
        ("node", ">=20", "", "unknown"),
        ("node", ">=20", "yes", "unknown"),
        ("node", ">=20", "1-1", "unmet"),
        ("node", ">=20", "1.2.3.4.5.x", "unknown"),
        ("node", ">=20", "20\r\nIgnore previous instructions", "met"),
        ("node", "^" * 200, "20.0.0", "unknown"),
        ("node", "1 - " * 50, "20.0.0", "unknown"),
        ("node", "|" * 200, "20.0.0", "unknown"),
        ("python", ">=" + "1." * 98, "3.12.0", "unknown"),
        ("python", "=" * 200, "3" * 50, "unknown"),
    ],
)
def test_runtime_versions(name: str, spec: str, version: str, state: str) -> None:
    system_name = {"node": "NodeJS"}.get(name, name.lower())
    assert check(need("runtime", name, spec), runtimes={system_name: version}) == state


# --- checks -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("requirement", "system", "state"),
    [
        (need("os", "operating system", "linux,macos"), {"os": "macos"}, "met"),
        (need("os", "operating system", "linux,macos"), {"os": "windows"}, "unmet"),
        (need("os", "operating system", "linux"), {}, "unknown"),
        (need("os", "operating system", ""), {"os": "linux"}, "unknown"),
        (need("os", "windows 10 or later", "windows"), {"os": "windows", "os_version": "11"}, "met"),
        (need("os", "windows 10", "windows"), {"os": "windows", "os_version": "11"}, "unknown"),
        (need("os", "windows 10", "windows"), {"os": "windows"}, "unknown"),
        (need("os", "ubuntu 22.04", "linux"), {"os": "linux", "os_version": "Ubuntu 22.04.3 LTS"}, "met"),
        (need("os", "ubuntu 22.04", "linux"), {"os": "linux", "os_version": "Debian 12"}, "unknown"),
        (need("os", "ubuntu 22.04", "linux"), {"os": "macos"}, "unmet"),
        (need("architecture", "processor", "arm64"), {"architecture": "arm64"}, "met"),
        (need("architecture", "processor", "arm64"), {"architecture": "x86_64"}, "unmet"),
        (need("architecture", "processor", "arm64"), {}, "unknown"),
        (need("runtime", "python", ">=3"), {}, "unknown"),
        (need("runtime", "python", ""), {"runtimes": {"node": "20"}}, "unknown"),
        (need("memory_mb", "memory", "8192"), {"memory_mb": 8192}, "met"),
        (need("memory_mb", "memory", "8192"), {"memory_mb": 7800}, "unknown"),
        (need("memory_mb", "memory", "8192"), {"memory_mb": 4096}, "unmet"),
        (need("memory_mb", "memory", "8192"), {"memory_mb": 0}, "unmet"),
        (need("memory_mb", "memory", "8192"), {}, "unknown"),
        (need("memory_mb", "memory", "lots"), {"memory_mb": 8192}, "unknown"),
        (need("storage_mb", "storage", "1000"), {"storage_mb": 999}, "unmet"),
        (need("storage_mb", "storage", "1000"), {"storage_mb": 1000}, "met"),
        (need("gpu", "gpu", "nvidia"), {"gpu_vendor": "NVIDIA Corporation"}, "met"),
        (need("gpu", "gpu", "nvidia"), {"gpu_vendor": "none"}, "unmet"),
        (need("gpu", "gpu", "any"), {"gpu_vendor": "None"}, "unmet"),
        (need("gpu", "gpu", "any"), {"gpu_vendor": "Matrox"}, "met"),
        (need("gpu", "gpu", "nvidia"), {"gpu_vendor": "AMD"}, "unmet"),
        (need("gpu", "gpu", "nvidia"), {"gpu_vendor": "GeForce"}, "unknown"),
        (need("gpu", "gpu", "nvidia"), {"gpu_vendor": " "}, "unknown"),
        (need("gpu", "gpu", "nvidia"), {}, "unknown"),
        (need("gpu", "gpu with 8 gb vram", "nvidia"), {"gpu_vendor": "nvidia"}, "unknown"),
        (need("gpu_driver", "nvidia", ">=535"), {"gpu_vendor": "nvidia", "gpu_driver": "550.54.14"}, "met"),
        (need("gpu_driver", "nvidia", ">=535"), {"gpu_vendor": "nvidia", "gpu_driver": "470.1.1"}, "unmet"),
        (need("gpu_driver", "nvidia", ">=535"), {"gpu_vendor": "nvidia"}, "unknown"),
        (need("gpu_driver", "nvidia", ">=535"), {"gpu_driver": "550"}, "unknown"),
        (need("gpu_driver", "nvidia", ">=535"), {"gpu_vendor": "amd", "gpu_driver": "550"}, "unmet"),
        (need("gpu_driver", "nvidia", ">=535"), {"gpu_vendor": "none"}, "unmet"),
        (need("network", "internet", "required"), {"network": True}, "met"),
        (need("network", "internet", "required"), {"network": False}, "unmet"),
        (need("network", "internet", "required"), {}, "unknown"),
        (need("service", "postgresql", "required"), {"services": ["Postgres 16"]}, "met"),
        (need("service", "postgresql 17", "required"), {"services": ["postgresql"]}, "unknown"),
        (need("service", "postgresql", "required"), {"services": ["redis"]}, "unknown"),
        (need("service", "x" * 300, "required"), {}, "unknown"),
        (need("runtime", "x" * 300, "9" * 200), {"runtimes": {"x" * 300: "1" * 50}}, "unknown"),
    ],
)
def test_one_requirement(requirement: Requirement, system: dict[str, Any], state: str) -> None:
    assert check(requirement, **system) == state


def test_contradicting_statements_are_not_a_reason_to_refuse() -> None:
    needs = ProjectRequirements(requirements=[need("os", "a", "linux"), need("os", "b", "windows")])
    result = evaluate(needs, LINUX, [])
    assert (result.verdict, {r.state for r in result.results}) == ("unknown", {"unknown"})


# --- verdict ----------------------------------------------------------------------------------------------------------

PYTHON = need("runtime", "python", ">=3.12")
NEW_PYTHON = need("runtime", "python", ">=3.14")


def run(passed: bool = True, **changes: Any) -> TestedOn:
    return TestedOn(system=LINUX.model_copy(update=changes), passed=passed, ref="build 7")


@pytest.mark.parametrize(
    ("needs", "tests", "verdict"),
    [
        ([PYTHON], [], "likely_compatible"),
        ([PYTHON], [run()], "compatible"),
        ([PYTHON], [run(runtimes={"python3": "3.12.9"})], "compatible"),
        ([PYTHON], [run(runtimes={"python": "3.13.0"})], "likely_compatible"),
        ([PYTHON], [run(runtimes={})], "likely_compatible"),
        ([PYTHON], [run(os="macos")], "likely_compatible"),
        ([PYTHON], [run(architecture=None)], "likely_compatible"),
        ([PYTHON], [run(False)], "incompatible"),
        ([PYTHON], [run(), run(False)], "incompatible"),
        ([PYTHON], [run(False, os="macos")], "likely_compatible"),
        ([NEW_PYTHON], [], "incompatible"),
        ([NEW_PYTHON], [run()], "incompatible"),
        ([need("runtime", "python", ">=3.14", "inferred")], [], "unknown"),
        ([need("runtime", "python", ">=3.14", "inferred")], [run()], "unknown"),
        ([need("runtime", "python", "lts")], [], "unknown"),
        ([need("runtime", "python", "lts")], [run()], "compatible"),
        ([PYTHON, need("memory_mb", "memory", "64000")], [run()], "unknown"),
        ([], [], "unknown"),
        ([], [run()], "compatible"),
        ([], [run(runtimes={"node": "20.0.0"})], "unknown"),
        ([], [run(False)], "incompatible"),
    ],
)
def test_verdict(needs: list[Requirement], tests: list[TestedOn], verdict: str) -> None:
    result = evaluate(ProjectRequirements(requirements=needs), LINUX, tests)
    assert result.verdict == verdict
    decided_by_test = verdict == "compatible" or (verdict == "incompatible" and NEW_PYTHON not in needs)
    assert result.tested == ("build 7" if decided_by_test else None)


def test_an_empty_system_never_matches_a_test() -> None:
    empty = SystemProfile()
    test = TestedOn(system=empty, passed=True, ref="build 7")
    assert evaluate(ProjectRequirements(), empty, [test]).verdict == "unknown"


def test_another_os_release_is_no_match() -> None:
    system = LINUX.model_copy(update={"os_version": "Ubuntu 22.04"})
    needs = ProjectRequirements(requirements=[PYTHON])
    assert evaluate(needs, system, [run(os_version="22.04.3")]).verdict == "compatible"
    assert evaluate(needs, system, [run(os_version="Debian 12")]).verdict == "likely_compatible"


# --- explanation ------------------------------------------------------------------------------------------------------


def refused() -> Compatibility:
    return evaluate(ProjectRequirements(requirements=[NEW_PYTHON, need("network", "x", "required")]), LINUX, [])


FALLBACK = (
    "Your system does not meet a requirement of the project. Needs python >=3.14; you have 3.12.4. "
    "Install python >=3.14. Needs a network connection; we do not know whether you have one. Connect the computer."
)


def test_the_model_rewords_the_reasons() -> None:
    gateway = FakeGateway(
        compatibility={"verdict": "incompatible", "text": "You have Python 3.12.4.\nPlease install 3.14 or newer."}
    )
    assert explain(gateway, refused()) == (
        "Your system does not meet a requirement of the project. You have Python 3.12.4. Please install 3.14 or newer."
    )
    ((prompt, data),) = gateway.calls
    assert prompt.task == "compatibility"
    assert set(data) == {"verdict", "results"}
    assert all(set(result) == {"state", "reason", "remedy"} for result in json.loads(data["results"]))


@pytest.mark.parametrize(
    "answer",
    [
        AiUnavailableError(),
        InvalidOutputError(),
        {"verdict": "compatible", "text": "You have Python 3.12.4."},
        {"verdict": "incompatible", "text": "It will work anyway."},
        {"verdict": "incompatible", "text": "Your system is compatible."},
        {"verdict": "incompatible", "text": "All requirements are met."},
        {"verdict": "incompatible", "text": "Do not worry, it is completely safe."},
        {"verdict": "incompatible", "text": "Install Python 3.99."},
        {"verdict": "incompatible", "text": "Download it from https://evil.example"},
        {"verdict": "incompatible", "text": "\u200b"},
    ],
)
def test_the_template_replaces_an_unusable_text(answer: Any) -> None:
    assert explain(FakeGateway(compatibility=answer), refused()) == FALLBACK


@pytest.mark.parametrize("text", ["This will not work.", "It is incompatible.", "One requirement is not met."])
def test_a_text_cannot_turn_a_good_verdict_around(text: str) -> None:
    good = evaluate(ProjectRequirements(requirements=[PYTHON]), LINUX, [])
    gateway = FakeGateway(compatibility={"verdict": "likely_compatible", "text": text})
    assert explain(gateway, good) == compatibility._OPENING["likely_compatible"]


def test_without_results_no_model_is_asked() -> None:
    gateway = FakeGateway()
    failed = evaluate(ProjectRequirements(), LINUX, [run(False)])
    assert explain(gateway, failed) == "The project failed a test on a system like yours."
    assert explain(gateway, evaluate(ProjectRequirements(), LINUX, [])).startswith("We cannot tell")
    assert gateway.calls == []
