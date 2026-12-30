"""Whether a project fits a system: what files say, what packages say, and what only a run can prove."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from artifact_processing.compatibility import Compatibility, Proof, SystemProfile, env_names_required, evaluate, read
from artifact_processing.versions import disjoint
from pydantic import ValidationError

from tests.artifacts import look, zipped

LINUX = {"os": "linux", "architecture": "x86_64"}
PYTHON = {"pyproject.toml": '[project]\nname = "kit"\nrequires-python = ">=3.12"\n'}


def ask(files: dict[str, str], *tested: Proof, **system: Any) -> Compatibility:
    facts = look(zipped(files)).facts
    return evaluate(facts.needs, SystemProfile.model_validate(system), facts.dependencies, tested)


def run(succeeded: bool = True, python: str = "3.13.1", days: int = 0, **changes: Any) -> Proof:
    known = {"run_id": uuid4(), "succeeded": succeeded, "runtimes": {"python": python}, **LINUX}
    return Proof.model_validate(known | {"finished_at": datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days)} | changes)


# --- what files say ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text", "runtime", "spec", "evidence"),
    [
        ("setup.py", 'setup(python_requires=">=3.10")', "python", ">=3.10", "declared"),
        ("setup.cfg", "[options]\npython_requires = >=3.9\n", "python", ">=3.9", "declared"),
        ("composer.json", '{"require": {"php": "^8.2"}}', "php", "^8.2", "declared"),
        ("Gemfile", "source 'x'\nruby \"~> 3.2\"\n", "ruby", "~> 3.2", "declared"),
        ("pom.xml", "<properties><java.version>17</java.version></properties>", "java", ">=17", "declared"),
        ("pom.xml", "<maven.compiler.source>1.8</maven.compiler.source>", "java", ">=8", "declared"),
        ("build.gradle.kts", "languageVersion = JavaLanguageVersion.of(21)", "java", ">=21", "declared"),
        ("go.mod", "module x\n\ngo 1.23\n", "go", ">=1.23", "declared"),
        ("Cargo.toml", '[package]\nname = "x"\nrust-version = "1.80"\n', "rust", ">=1.80", "declared"),
        (".ruby-version", "3.3.1\n", "ruby", "3.3.1", "inferred"),
        ("runtime.txt", "python-3.12.1\n", "python", "3.12.1", "inferred"),
        ("global.json", '{"sdk": {"version": "8.0.100"}}', "dotnet", "8.0.100", "inferred"),
        (".tool-versions", "nodejs 20.1.0\n", "node", "20.1.0", "inferred"),
    ],
)
def test_runtimes_of_many_languages(name: str, text: str, runtime: str, spec: str, evidence: str) -> None:
    found = read({name: text}, [name], []).requirements
    assert [(r.name, r.spec, r.evidence) for r in found] == [(runtime, spec, evidence)]


def test_a_need_that_cannot_be_read_is_not_forgotten() -> None:
    answer = ask({"package.json": '{"engines": {"node": "lts/*"}}'}, runtimes={"node": "22.0.0"})
    assert (answer.verdict, [r.state for r in answer.results]) == ("unknown", ["unknown"])


@pytest.mark.parametrize(
    ("given", "verdict"),
    [
        ({"os": ["linux"]}, "likely_compatible"),
        ({"os": ["!win32"]}, "likely_compatible"),
        ({"os": ["!linux"]}, "incompatible"),
        ({"os": ["freebsd"]}, "incompatible"),  # not one of our systems, and still a need
        ({"cpu": ["arm64"]}, "incompatible"),
        ({"cpu": ["ia32"]}, "incompatible"),
        ({"cpu": ["x64", "arm64"]}, "likely_compatible"),
    ],
)
def test_systems_and_processors(given: dict[str, Any], verdict: str) -> None:
    files = {"package.json": json.dumps({"engines": {"node": ">=20"}} | given)}
    assert ask(files, runtimes={"nodejs": "v22.1.0"}, **LINUX).verdict == verdict
    if given != {"cpu": ["x64", "arm64"]}:
        assert ask(files, runtimes={"node": "22.1.0"}).verdict == "unknown"


def test_missing_and_unknown_things_are_never_likely() -> None:
    assert ask({"main.py": "1"}, runtimes={"python": "3.13"}).verdict == "unknown"
    assert ask(PYTHON).verdict == "unknown"
    assert ask(PYTHON, runtimes={"python": "newest"}).verdict == "unknown"
    assert ask(PYTHON, runtimes={"python": "3.13"}).verdict == "likely_compatible"


@pytest.mark.parametrize(
    ("one", "other", "clash"),
    [
        (">=3.12", "<3.11", True), (">=3.12", "3.11", True), (">=3.12", "3.12", False), ("3.12", "3.12.4", False),
        ("^3.11", ">=4", True), (">=18 <21", "20", False), ("18 || 20", "19", True), (">3.12", "<=3.12", True),
        ("18", "20", True), ("<3.9", "<3.12", False), ("not readable", "<3", False), ("~1.2", "~1.3", True),
    ],
)  # fmt: skip
def test_ranges_without_a_common_version(one: str, other: str, clash: bool) -> None:
    assert disjoint(one, other, "python") is disjoint(other, one, "python") is clash


def test_an_npm_project_for_one_system() -> None:
    package = {"name": "a", "engines": {"node": ">=18"}, "os": "win32"}
    facts = look(zipped({"package.json": json.dumps(package)})).facts
    system = SystemProfile.model_validate(LINUX | {"runtimes": {"node": "20"}})
    assert evaluate(facts.needs, system, facts.dependencies).verdict == "incompatible"


def test_php_projects_may_use_later_minor_versions() -> None:
    facts = look(zipped({"composer.json": '{"require": {"php": "~8.1"}}'})).facts
    system = SystemProfile.model_validate(LINUX | {"runtimes": {"php": "8.3.0"}})
    assert evaluate(facts.needs, system, facts.dependencies).verdict == "likely_compatible"


def test_a_project_that_contradicts_itself_is_unknown() -> None:
    poetry = '[project]\nrequires-python = ">=3.12"\n[tool.poetry.dependencies]\npython = "<3.11"\n'
    answer = ask({"pyproject.toml": poetry, "x": ""}, runtimes={"python": "3.13"})
    assert answer.verdict == "incompatible"  # it breaks one of the two in any case
    assert len(answer.conflicts) == 1
    pinned = PYTHON | {".python-version": "3.11\n"}
    assert ask(pinned, runtimes={"python": "3.12"}).verdict == "unknown"


# --- what packages say ------------------------------------------------------------------------------------------------

UV = """
[[package]]
name = "kit"
version = "0.1.0"
source = { virtual = "." }
dependencies = [{ name = "django" }, { name = "pywin32", marker = "sys_platform == 'win32'" }]

[[package]]
name = "django"
version = "5.1.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "fast" }]

[[package]]
name = "fast"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }
wheels = [
  { url = "https://files.pythonhosted.org/fast-1.0.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl" },
  { url = "https://files.pythonhosted.org/fast-1.0.0-cp313-cp313-macosx_11_0_universal2.whl" },
]

[[package]]
name = "pywin32"
version = "306"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://files.pythonhosted.org/pywin32-306-cp313-cp313-win_amd64.whl" }]
"""


def manifest(*needs: str) -> dict[str, str]:
    text = f'[project]\nname = "kit"\nrequires-python = ">=3.12"\ndependencies = {json.dumps(needs)}\n'
    return {"pyproject.toml": text}


def test_packages_that_exist_for_some_systems_only() -> None:
    files = manifest("django>=5", "pywin32; sys_platform == 'win32'") | {"uv.lock": UV}
    system = {"runtimes": {"python": "3.13"}}
    good = ask(files, **system, **LINUX)
    assert (good.verdict, good.packages.fitting, good.packages.not_fitting) == ("likely_compatible", 1, 0)
    assert ask(files, **system, os="macos", architecture="arm64").verdict == "likely_compatible"
    bad = ask(files, **system, os="windows", architecture="x86_64")
    assert bad.verdict == "incompatible"
    assert [r.requirement.source for r in bad.results if r.state == "unmet"] == ["uv.lock: fast 1.0.0"]
    with_source = UV.replace('name = "fast"\nversion', 'name = "fast"\nsdist = { url = "x.tar.gz" }\nversion')
    built = ask(files | {"uv.lock": with_source}, **system, os="windows", architecture="x86_64")
    assert built.verdict == "likely_compatible"


def test_packages_that_need_another_language_version() -> None:
    row = '[[package]]\nname = "numpy"\nversion = "2.3.0"\npython-versions = ">=3.13"\ngroups = ["{}"]\n'
    for group, verdict in (("main", "incompatible"), ("dev", "likely_compatible")):
        files = manifest() | {"poetry.lock": row.format(group)}
        assert ask(files, runtimes={"python": "3.12"}).verdict == verdict
    lock = {"packages": {"": {}, "node_modules/vite": {"version": "6.0.0", "engines": {"node": ">=22"}}}}
    files = {"package.json": '{"engines": {"node": ">=20"}}', "package-lock.json": json.dumps(lock)}
    assert ask(files, runtimes={"node": "20.1.0"}).verdict == "unknown"  # npm installs it all the same
    assert ask(files, runtimes={"node": "22.1.0"}).verdict == "likely_compatible"
    lock["packages"]["node_modules/vite"]["os"] = ["darwin"]
    files["package-lock.json"] = json.dumps(lock)
    assert ask(files, runtimes={"node": "22.1.0"}, **LINUX).verdict == "incompatible"


def test_frameworks_that_the_system_has_already() -> None:
    files = manifest("django>=5,<6") | {"uv.lock": UV}

    def with_django(version: str, name: str = "Django") -> Compatibility:
        return ask(files, runtimes={"python": "3.13"}, packages={name: version})

    assert with_django("5.2.1").verdict == "likely_compatible"
    assert with_django("4.2", "PyPI:django").verdict == "incompatible"
    stranger = with_django("3.0", "npm:react")
    assert stranger.verdict == "likely_compatible"
    assert "The project does not name npm:react." in stranger.not_checked


def test_a_lock_file_that_does_not_fit_its_manifest_is_a_contradiction() -> None:
    answer = ask(manifest("django>=6") | {"uv.lock": UV}, runtimes={"python": "3.13"})
    assert (answer.verdict, [c.message for c in answer.conflicts]) == (
        "unknown", ["django: >=6 does not fit the locked 5.1.0"],
    )  # fmt: skip
    only_there = manifest("django>=6; python_version < '3.10'", "django>=5") | {"uv.lock": UV}
    assert ask(only_there, runtimes={"python": "3.13"}).conflicts == []


def test_settings_without_a_default() -> None:
    code = """
key = os.environ["API_KEY"]
os.environ["SET_HERE"] = "1"
old = os.environ.get("OPTIONAL")
"""
    assert env_names_required(code + "ENV.fetch('RUBY_KEY')") == {"API_KEY", "RUBY_KEY"}
    files = PYTHON | {"main.py": code, "tests/test_x.py": 'os.environ["ONLY_IN_TESTS"]'}
    system = {"runtimes": {"python": "3.13"}}
    silent = ask(files, **system)
    assert silent.verdict == "likely_compatible"
    assert "It needs settings, for example API_KEY." in silent.not_checked
    assert ask(files, **system, settings=[]).verdict == "unknown"
    assert ask(files, **system, settings=["API_KEY"]).verdict == "likely_compatible"


# --- what only a run can prove ----------------------------------------------------------------------------------------


def test_only_a_run_on_exactly_this_system_gives_compatible() -> None:
    here = {"runtimes": {"python": "3.13.1"}, **LINUX}
    answer = ask(PYTHON, run(), **here)
    assert (answer.verdict, answer.basis) == ("compatible", "tested")
    others: list[dict[str, Any]] = [
        here | {"runtimes": {"python": "3.13.2"}}, here | {"runtimes": {"python": "3.13"}}, here | {"os": "macos"},
        here | {"architecture": "arm64"}, here | {"packages": {"django": "5"}},
        here | {"runtimes": {"python": "3.13.1", "node": "22"}}, {"runtimes": {"python": "3.13.1"}},
    ]  # fmt: skip
    for system in others:
        guessed = ask(PYTHON, run(), **system)
        assert (guessed.verdict, guessed.basis, guessed.tested) == ("likely_compatible", "inferred", None), system


def test_a_run_against_the_files_leaves_it_open() -> None:
    here = {"runtimes": {"python": "3.13.1"}, **LINUX}
    failed = ask(PYTHON, run(succeeded=False), **here)
    assert (failed.verdict, failed.basis) == ("unknown", "inferred")
    assert failed.tested is not None
    old = {"runtimes": {"python": "3.9.0"}, **LINUX}
    assert ask(PYTHON, run(python="3.9.0"), **old).verdict == "unknown"  # the project itself refuses 3.9
    assert ask(PYTHON, run(succeeded=False, python="3.9.0"), **old).verdict == "incompatible"
    # The latest run counts, in whatever order they come.
    assert ask(PYTHON, run(days=2), run(False, days=1), **here).verdict == "compatible"
    assert ask(PYTHON, run(days=1), run(False, days=2), **here).verdict == "unknown"


def test_the_same_question_has_the_same_answer() -> None:
    files, one = manifest("django>=5") | {"uv.lock": UV}, run(run_id=UUID(int=1))
    system = {"runtimes": {"python": "3.13.1"}, **LINUX}
    assert ask(files, one, **system) == ask(dict(reversed(files.items())), one, **system)


def test_profiles_are_small_and_strict() -> None:
    for wrong in ({"settings": ["A=secret"]}, {"packages": {"x" * 300: "1"}}, {"os": "beos"}, {"extra": 1}):
        with pytest.raises(ValidationError):
            SystemProfile.model_validate(wrong)
    assert (
        SystemProfile.model_validate(LINUX | {"runtimes": {"python": "3.13"}}).label() == "linux, x86_64, python 3.13"
    )
