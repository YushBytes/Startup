import json
from datetime import UTC, datetime
from typing import get_args
from uuid import uuid4

import pytest
from artifact_processing import compatibility
from artifact_processing.compatibility import SystemProfile, evaluate, satisfies
from artifact_processing.dependencies import Dependencies, read
from artifact_processing.readiness import evaluate as readiness
from artifact_processing.sandbox import RunView, State
from artifact_processing.sbom import cyclonedx, purl
from cyclonedx.model.bom import Bom

from tests.artifacts import KIT, look, zipped


def deps(**files: str) -> Dependencies:
    named = {name.replace("__", "/").replace("_lock", ".lock"): text for name, text in files.items()}
    return read(named, list(named))


def names(found: Dependencies) -> list[str]:
    return [p.key for p in found.packages]


UV = """
[[package]]
name = "kit"
version = "1.0"
source = { virtual = "." }
dependencies = [{ name = "fastapi" }]

[[package]]
name = "FastAPI"
version = "0.115.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "starlette" }]

[[package]]
name = "starlette"
version = "0.38.0"
source = { registry = "https://pypi.org/simple" }
"""


def test_python() -> None:
    manifest = '[project]\ndependencies = ["fastapi>=0.1", "typo"]\n[dependency-groups]\ndev = ["ruff==0.9.1"]\n'
    found = read({"pyproject.toml": manifest, "uv.lock": UV}, ["pyproject.toml", "uv.lock"])
    assert names(found) == ["PyPI:fastapi@0.115.0", "PyPI:ruff@0.9.1", "PyPI:starlette@0.38.0", "PyPI:typo@"]
    fastapi = found.packages[0]
    assert (fastapi.direct, fastapi.depends_on, found.packages[2].direct) == (True, ["PyPI:starlette@0.38.0"], False)
    assert [p.name for p in found.unpinned] == ["typo"]  # the lock file does not settle it


def test_requirements_keep_no_addresses() -> None:
    text = (
        "Flask==3.0.0 --hash=sha256:abc\nrequests>=2,<3  # why\nnumpy==1.*\n-r other.txt\n"
        "git+https://user:hunter2@git.invalid/x.git\npkg @ https://user:hunter2@files.invalid/p.whl\n%%%\n"
    )
    found = read({"requirements.txt": text}, ["requirements.txt"])
    assert names(found) == ["PyPI:flask@3.0.0", "PyPI:numpy@", "PyPI:pkg@", "PyPI:requests@"]
    assert len(found.gaps) == 2
    assert "hunter2" not in found.model_dump_json()


def test_javascript_follows_the_rules_of_node() -> None:
    lock = {
        "lockfileVersion": 3,
        "packages": {
            "": {"dependencies": {"a": "^1"}},
            "node_modules/a": {"version": "1.2.0", "dependencies": {"b": "*"}},
            "node_modules/a/node_modules/b": {"version": "2.0.0", "dependencies": {"@s/c": "1"}},
            "node_modules/b": {"version": "1.0.0"},
            "node_modules/@s/c": {"version": "1.0.0"},
            "node_modules/own": {"link": True},
        },
    }
    files = {"package-lock.json": json.dumps(lock), "package.json": '{"dependencies": {"a": "^1", "z": "git+ssh://x"}}'}
    found = read(files, list(files))
    assert names(found) == ["npm:@s/c@1.0.0", "npm:a@1.2.0", "npm:b@1.0.0", "npm:b@2.0.0", "npm:z@"]
    by_key = {p.key: p for p in found.packages}
    assert by_key["npm:a@1.2.0"].depends_on == ["npm:b@2.0.0"]
    assert by_key["npm:b@2.0.0"].depends_on == ["npm:@s/c@1.0.0"]
    old = {"dependencies": {"a": {"version": "1.0.0", "dependencies": {"b": {"version": "2.0.0"}}}}}
    assert names(read({"package-lock.json": json.dumps(old)}, [])) == []
    assert names(read({"package-lock.json": json.dumps(old)}, ["package-lock.json"])) == ["npm:a@1.0.0", "npm:b@2.0.0"]


def test_other_ecosystems() -> None:
    go = "module x\ngo 1.22\nrequire (\n\tgithub.com/a/b v1.2.3\n\tgithub.com/c/d v0.1.0 // indirect\n)\n"
    cargo = (
        '[[package]]\nname = "own"\nversion = "0.1.0"\n'
        '[[package]]\nname = "serde"\nversion = "1.0.0"\nsource = "registry+x"\ndependencies = ["syn 2.0.0"]\n'
        '[[package]]\nname = "syn"\nversion = "2.0.0"\nsource = "registry+x"\n'
    )
    gems = (
        "GEM\n  remote: https://rubygems.org/\n  specs:\n    rails (7.1.0)\n      rack (>= 2)\n"
        "    nokogiri (1.16.0-x86_64-linux)\n"
    )
    composer = '{"packages": [{"name": "monolog/monolog", "version": "3.5.0"}]}'
    files = {"go.mod": go, "Cargo.lock": cargo, "Gemfile.lock": gems, "composer.lock": composer}
    found = read(files, list(files))
    assert names(found) == [
        "Go:github.com/a/b@v1.2.3",
        "Go:github.com/c/d@v0.1.0",
        "Packagist:monolog/monolog@3.5.0",
        "RubyGems:nokogiri@1.16.0",
        "RubyGems:rails@7.1.0",
        "crates.io:serde@1.0.0",
        "crates.io:syn@2.0.0",
    ]
    assert found.packages[5].depends_on == ["crates.io:syn@2.0.0"]


def test_what_cannot_be_read_is_named() -> None:
    files = {
        "package.json": "{",
        "pyproject.toml": "x = [",
        "a/package-lock.json": '{"packages": 5}',
        "b/package.json": "[" * 100_000,
        "c/uv.lock": "package = 3",
    }
    found = read(files, [*files, "bun.lock", "pom.xml", "Cargo.toml", "d/uv.lock"])
    assert found.unread_files == sorted([*files, "bun.lock", "pom.xml", "Cargo.toml", "d/uv.lock"])
    assert found.packages == []


def test_names_from_strangers_are_checked() -> None:
    found = read(
        {"package.json": json.dumps({"dependencies": {"../../x": "1.0.0", "a\nb": "1.0.0", "ok": "1.0.0"}})},
        ["package.json"],
    )
    assert (names(found), len(found.gaps)) == (["npm:ok@1.0.0"], 1)


# --- SBOM -------------------------------------------------------------------------------------------------------------


def test_sbom_is_valid_and_always_the_same() -> None:
    files = {**KIT, "kit/uv.lock": UV, "kit/web/package.json": '{"dependencies": {"@s/c": "^1"}}', "kit/bun.lock": ""}
    first, second = (cyclonedx(look(zipped(files)).facts) for _ in range(2))
    first["metadata"]["component"]["name"] = second["metadata"]["component"]["name"]  # the ID, new for each upload
    assert first == second
    read_back = Bom.from_json(json.loads(json.dumps(first)))  # type: ignore[attr-defined]
    assert sorted(str(c.purl) for c in read_back.components) == [
        "pkg:npm/%40s/c", "pkg:pypi/fastapi@0.115.0", "pkg:pypi/starlette@0.38.0",
    ]  # fmt: skip
    links = {d["ref"]: d["dependsOn"] for d in first["dependencies"]}
    assert links["pkg:pypi/fastapi@0.115.0"] == ["pkg:pypi/starlette@0.38.0"]
    known = {c["bom-ref"] for c in first["components"]} | {first["metadata"]["component"]["bom-ref"]}
    assert {ref for ref in links} | {r for refs in links.values() for r in refs} <= known
    unpinned = next(c for c in first["components"] if c["name"] == "@s/c")
    assert "version" not in unpinned
    assert {"name": "startup:unpinned", "value": "^1"} in unpinned["properties"]
    assert {"name": "startup:unread-file", "value": "bun.lock"} in first["metadata"]["properties"]
    assert purl("Go", "github.com/a/b", "v1.0.0+x") == "pkg:golang/github.com/a/b@v1.0.0%2Bx"


# --- compatibility ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "version", "fits"),
    [
        (">=3.12", "3.13.1", True), (">=3.12,<4", "4.0", False), ("^3.11", "3.13", True), ("^3.11", "4.0", False),
        ("^0.2.3", "0.3.0", False), ("~1.2", "1.3.0", False), ("~=3.11", "3.13", True), (">=18 <21", "20.1.0", True),
        ("18.x", "18.4.0", True), ("18 || 20", "19.0.0", False), ("18 || >= 20", "22.0.0", True),
        ("16 - 18", "17.0.0", True), ("*", "1.0", True), ("3.12", "3.12.9", True), ("3.12.1", "3.12.9", False),
        ("lts", "20", None), (">=3.12", "newest", None), ("", "3", None),
    ],
)  # fmt: skip
def test_ranges(spec: str, version: str, fits: bool | None) -> None:
    assert satisfies(spec, version, "python") is fits


@pytest.mark.parametrize(
    ("language", "spec", "version", "fits"),
    [
        ("npm", "~3.1", "3.2.0", False), ("PyPI", "~3.1", "3.2.0", False),
        ("php", "~8.1", "8.3.0", True), ("php", "~8.1", "9.0.0", False), ("php", "~8.1.2", "8.2.0", False),
        ("ruby", "~> 3.1", "3.3.0", True), ("ruby", "~> 3.1.2", "3.2.0", False), ("ruby", "~> 3", "4.0", False),
        ("node", "<=18", "18.19.0", True), ("node", "<=18", "19.0.0", False), ("node", ">18", "18.5.0", False),
        ("node", ">18", "19.0.0", True), ("node", "16 - 18", "18.19.0", True),
        ("node", ">=18.0.0-rc.1", "18.0.0", True),
        ("python", "<=3.12", "3.12.5", False), ("php", "<=8.2", "8.2.5", False),
        ("Packagist", "^7.4|^8.0", "8.3.1", True), ("Packagist", "^7.4|^8.0", "9.0.0", False),
    ],
)  # fmt: skip
def test_the_same_range_means_something_else_elsewhere(language: str, spec: str, version: str, fits: bool) -> None:
    assert satisfies(spec, version, language) is fits


def test_npm_lock_with_a_single_name_instead_of_a_list() -> None:
    row = {"version": "1.0.0", "os": "linux", "cpu": "x64"}
    lock = {"packages": {"": {}, "node_modules/a": row}}
    found = look(zipped({"package-lock.json": json.dumps(lock)})).facts.dependencies
    assert found.packages[0].systems == ["linux-x86_64"]


def needs(**files: str) -> compatibility.Needs:
    texts = {name.replace("_", "."): text for name, text in files.items()}
    return compatibility.read(texts, list(texts), ["API_URL"])


def test_the_verdict_never_promises_more_than_is_known() -> None:
    stated = needs(pyproject_toml='[project]\nrequires-python = ">=3.12"\n')
    verdict = lambda **system: evaluate(stated, SystemProfile.model_validate(system)).verdict  # noqa: E731
    assert verdict(runtimes={"python": "3.13"}) == "likely_compatible"
    assert verdict(runtimes={"python": "3.9"}) == "incompatible"
    assert verdict(os="linux") == "unknown"
    assert evaluate(needs(), SystemProfile(runtimes={"python": "3.13"})).verdict == "unknown"
    assert evaluate(stated, SystemProfile(runtimes={"python": "3.13"})).not_checked


def test_requirements_name_their_source_and_contradictions_are_found() -> None:
    files = {
        "package.json": '{"engines": {"node": ">=20"}, "os": ["linux", "darwin"], "cpu": ["x64"],'
        ' "scripts": {"start": "x"}}',
        ".nvmrc": "v18\n",
        ".env.example": "DATABASE_URL=postgres://x\n# note\nexport TOKEN=\n",
        "api/.python-version": "3.11",
        "pyproject.toml": '[project]\nrequires-python = ">=3.12"\n',
    }
    found = compatibility.read(files, list(files), ["API_URL"])
    assert {(r.kind, r.spec, r.source) for r in found.requirements} >= {
        ("runtime", ">=20", "package.json:engines.node"),
        ("os", "linux,macos", "package.json:os"),
        ("architecture", "x86_64", "package.json:cpu"),
    }
    assert [c.sources for c in found.conflicts] == [[".nvmrc", "package.json:engines.node"]]
    assert (found.env_documented, found.env_used) == (["DATABASE_URL", "TOKEN"], ["API_URL"])
    assert found.entry_points == ["package.json:scripts.start"]
    answer = evaluate(
        found, SystemProfile(os="linux", architecture="x86_64", runtimes={"node": "20", "python": "3.12"})
    )
    assert answer.verdict in ("incompatible", "unknown")


def test_settings_that_the_code_reads() -> None:
    text = "os.environ['A1'] os.environ.get(\"B1\") os.getenv('C1') process.env.D1 ENV['E1'] process.env.lower"
    assert compatibility.env_names_used(text) == {"A1", "B1", "C1", "D1", "E1"}


# --- readiness --------------------------------------------------------------------------------------------------------


def test_only_a_passed_scan_makes_a_file_ready() -> None:
    facts = look(zipped(KIT)).facts
    assert readiness("passed", [], facts).ready
    for state in ("pending", "failed", "error", "unsupported"):
        found = readiness(state, [], facts)  # type: ignore[arg-type]
        assert (found.ready, found.blockers) == (False, ["security_scan"])
    # Without its content, nobody can say that the project does not contradict itself.
    assert readiness("passed", [], None).blockers == ["content"]


def test_readiness_repeats_only_what_a_build_showed() -> None:
    facts, now = look(zipped(KIT)).facts, datetime.now(UTC)
    made = {"run_id": uuid4(), "reason": "why", "recipe": "x", "recipe_version": "1", "created_at": now}
    made |= {"started_at": now, "finished_at": now, "evidence": None}

    def build(run: RunView | None) -> str:
        return {i.name: i.state for i in readiness("passed", [], facts, run).items}["build"]

    states = {state: build(RunView.model_validate(made | {"state": state})) for state in get_args(State)}
    assert [s for s, shown in states.items() if shown == "pass"] == ["succeeded"]
    assert [s for s, shown in states.items() if shown == "fail"] == ["failed", "timed_out", "out_of_resources"]
    assert build(None) == "unknown"


def test_readiness_warns_about_required_settings_and_a_wrong_lock_file() -> None:
    files = KIT | {
        "kit/main.py": "import os\nTOKEN = os.environ['STRIPE_KEY']\n",
        "kit/uv.lock": '[[package]]\nname = "fastapi"\nversion = "0.99.0"\n',
        "kit/pyproject.toml": '[project]\nname = "kit"\nversion = "1"\ndependencies = ["fastapi>=0.115"]\n',
    }
    found = {i.name: i for i in readiness("passed", [], look(zipped(files)).facts).items}
    assert (found["required_settings"].state, found["required_settings"].evidence) == ("warning", ["STRIPE_KEY"])
    assert found["lock_file"].state == "warning"
    files["kit/.env.example"] = "STRIPE_KEY=\n"
    found = {i.name: i for i in readiness("passed", [], look(zipped(files)).facts).items}
    assert found["required_settings"].state == "pass"


def test_readiness_names_what_is_missing() -> None:
    files = {"app.py": "import os\nos.environ['TOKEN_X']", "package.json": '{"dependencies": {"a": "^1"}}'}
    found = readiness("passed", [], look(zipped(files)).facts)
    assert {"readme", "licence", "fixed_versions", "runtime", "settings", "build"} <= set(found.warnings)
    assert next(i for i in found.items if i.name == "settings").evidence == ["TOKEN_X"]
    clash = {**KIT, "kit/.python-version": "3.9"}
    assert readiness("passed", [], look(zipped(clash)).facts).blockers == ["contradiction"]


# --- more lock files --------------------------------------------------------------------------------------------------

YARN = """# yarn lockfile v1


"@babel/core@^7.0.0", "@babel/core@^7.1.0":
  version "7.26.0"
  resolved "https://registry.yarnpkg.com/@babel/core/-/core-7.26.0.tgz#abc"

lodash@^4.17.0:
  version "4.17.21"
  resolved "https://evil.invalid/lodash.tgz"
  dependencies:
    version "^1.0.0"

"old@npm:lodash@^3.0.0":
  version "3.10.1"
  resolved "https://registry.yarnpkg.com/lodash/-/lodash-3.10.1.tgz"
"""
BERRY = """__metadata:
  version: 8

"kit@workspace:.":
  version: 0.0.0-use.local
  resolution: "kit@workspace:."

"@babel/core@npm:^7.0.0":
  version: 7.26.0
  resolution: "@babel/core@npm:7.26.0"
"""
PNPM_9 = """lockfileVersion: '9.0'

importers:

  .:
    dependencies: {}

packages:

  '@babel/core@7.26.0':
    resolution: {integrity: sha512-x}

  lodash@4.17.21:
    resolution: {integrity: sha512-x}

snapshots:

  '@babel/core@7.26.0(supports-color@9.0.0)':
    dependencies: {}
"""
PNPM_6 = "packages:\n\n  /@babel/core@7.26.0(x@9.0.0):\n    dev: false\n\n  /lodash@4.17.21:\n    dev: true\n"
PNPM_5 = "packages:\n\n  /@babel/core/7.26.0:\n    dev: false\n\n  /lodash/4.17.21_react@18.0.0:\n    dev: true\n"
PDM = """[[package]]
name = "fastapi"
version = "0.115.0"
requires_python = ">=3.8"
groups = ["default"]
dependencies = ["starlette<1,>=0.37"]

[[package]]
name = "starlette"
version = "0.38.0"
groups = ["default"]
"""


@pytest.mark.parametrize(
    ("name", "text", "packages", "gaps"),
    [
        ("yarn.lock", YARN, {"@babel/core@7.26.0", "lodash@4.17.21", "lodash@3.10.1"}, 1),
        ("yarn.lock", BERRY, {"@babel/core@7.26.0"}, 0),
        ("pnpm-lock.yaml", PNPM_9, {"@babel/core@7.26.0", "lodash@4.17.21"}, 0),
        ("pnpm-lock.yaml", PNPM_6, {"@babel/core@7.26.0", "lodash@4.17.21"}, 0),
        ("pnpm-lock.yaml", PNPM_5, {"@babel/core@7.26.0", "lodash@4.17.21"}, 0),
        ("pnpm-lock.yaml", "packages:\n\n  github.com/evil/x/abc123:\n    dev: false\n", set(), 1),
        ("pdm.lock", PDM, {"fastapi@0.115.0", "starlette@0.38.0"}, 0),
    ],
)
def test_other_lock_files(name: str, text: str, packages: set[str], gaps: int) -> None:
    found = read({name: text}, [name])
    assert {f"{p.name}@{p.version}" for p in found.packages} == packages
    assert (len(found.gaps), found.unread_files) == (gaps, [])


def test_setup_cfg_names_packages() -> None:
    text = "[options]\ninstall_requires =\n    django>=5\n    six==1.17.0\n[options.extras_require]\ndocs = sphinx\n"
    found = read({"setup.cfg": text}, ["setup.cfg"])
    assert {(p.name, p.version) for p in found.packages} == {("django", ""), ("six", "1.17.0"), ("sphinx", "")}
    assert read({"setup.cfg": "no section"}, ["setup.cfg"]).unread_files == ["setup.cfg"]


def test_edges_of_pdm_are_kept() -> None:
    found = {p.name: p for p in read({"pdm.lock": PDM}, ["pdm.lock"]).packages}
    assert found["fastapi"].depends_on == ["PyPI:starlette@0.38.0"]
    assert (found["fastapi"].required, found["fastapi"].runtime) == (True, ">=3.8")


@pytest.mark.parametrize("version", [1, 3])
@pytest.mark.parametrize(
    ("resolved", "gaps"),
    [
        (None, 0),  # npm leaves it out with `omit-lockfile-registry-resolved`
        ("https://registry.npmjs.org/a/-/a-1.0.0.tgz", 0),
        ("https://registry.yarnpkg.com/a/-/a-1.0.0.tgz", 0),
        ("git+ssh://git@github.com/x/a.git#1", 1),
        ("https://registry.npmjs.org.evil.example/a.tgz", 1),
    ],
)
def test_npm_packages_that_come_from_elsewhere(version: int, resolved: str | None, gaps: int) -> None:
    row = {"version": "1.0.0"} | ({"resolved": resolved} if resolved else {})
    lock = {"dependencies": {"a": row}} if version == 1 else {"packages": {"": {}, "node_modules/a": row}}
    found = look(zipped({"package-lock.json": json.dumps(lock)})).facts.dependencies
    assert ([p.name for p in found.packages], len(found.gaps)) == (["a"], gaps)
