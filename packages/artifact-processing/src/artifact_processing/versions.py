"""Version ranges as Python, npm, Composer, Ruby and others write them.

The same text means different things: "~3.1" ends before 3.2 in npm and Poetry, and before 4 in Composer and Ruby, and
"<=18" includes 18.19 only in npm. So whoever compares has to say which language or registry the text comes from.
"""

import re
from functools import lru_cache

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel


class Conflict(BaseModel):
    """Two statements of a project that cannot both be right."""

    message: str
    sources: list[str]


_LITERAL = {"python", "pypi", "php", "packagist", "ruby", "rubygems"}  # here "<=3.1" means up to 3.1.0
_TILDE_TO_MAJOR = {"php", "packagist", "ruby", "rubygems"}


def _comparator(text: str, language: str) -> str | None:
    """One part of a range in the notation of Python."""
    if text in ("*", "x", "latest"):
        return ">=0"
    match = re.fullmatch(r"(\^|~>?|>=|<=|>|<|==?|!=)?\s*v?(\d+)(?:\.(\d+|[x*]))?(?:\.(\d+|[x*]))?", text)
    if not match:
        return None
    sign = match[1] or ""
    numbers = [int(part) for part in match.groups()[1:] if part and part.isdigit()]
    version = ".".join(map(str, numbers))
    if sign == "^":
        fixed = next((i for i, n in enumerate(numbers) if n), len(numbers) - 1)
        above = [*numbers[:fixed], numbers[fixed] + 1]
        return f">={version},<{'.'.join(map(str, above))}"
    if sign in ("~", "~>"):
        short = len(numbers) < (3 if language in _TILDE_TO_MAJOR else 2)
        above = [numbers[0] + 1] if short else [numbers[0], numbers[1] + 1]
        return f">={version},<{'.'.join(map(str, above))}"
    if sign in ("", "=", "=="):
        return f"=={version}" + (".*" if len(numbers) < 3 else "")
    partial = len(numbers) < 3 and language not in _LITERAL
    if sign == ">" and partial:  # above 18 means from 19
        return f">={'.'.join(map(str, [*numbers[:-1], numbers[-1] + 1]))}"
    if sign == "<=" and partial:
        return f"<{'.'.join(map(str, [*numbers[:-1], numbers[-1] + 1]))}"
    return f"{sign}{version}"


def _specifiers(text: str) -> SpecifierSet | None:
    try:
        return SpecifierSet(text)
    except InvalidSpecifier:
        return None


@lru_cache(maxsize=10_000)
def satisfies(spec: str, version: str, language: str) -> bool | None:
    """`language`: the name of a runtime, or of the registry of a package.

    None: the range or the version is not readable, so nothing is known."""
    try:
        actual = Version(version.strip().removeprefix("v"))
    except InvalidVersion:
        return None
    language = language.lower()
    answers = []
    for choice in re.split(r"\|\|?", spec):
        choice = re.sub(r"([<>=!~^]+)\s+", r"\1", choice.strip())
        if between := re.fullmatch(r"([\d.]+)\s+-\s+([\d.]+)", choice):
            choice = f">={between[1]} <={between[2]}"
        parts = [part for part in re.split(r"[,\s]+", choice) if part]
        translated = [_comparator(part, language) for part in parts]
        ways = [",".join(parts), ",".join(filter(None, translated)) if None not in translated else ""]
        if language not in _LITERAL:
            ways.reverse()
        ranges = next((made for way in ways if way and (made := _specifiers(way)) is not None), None)
        if ranges is None:
            return None
        answers.append(ranges.contains(actual, prereleases=True))
    return any(answers)


def disjoint(one: str, other: str, language: str) -> bool:
    """Whether no version at all fits both ranges. A range that is not readable is never a contradiction."""
    numbers = {m for m in re.findall(r"\d+(?:\.\d+){0,3}", f"{one} {other}")[:20]}
    # Where two ranges meet, the meeting begins at a number that one of them names, just above it, or at the next one.
    tried = {"0"}
    for number in numbers:
        parts = [int(part) for part in number.split(".")]
        tried |= {number, ".".join([*map(str, parts), *["0"] * (4 - len(parts)), "1"])}
        tried |= {".".join(map(str, [*parts[:i], parts[i] + 1])) for i in range(len(parts))}
    for version in tried:
        first, second = satisfies(one, version, language), satisfies(other, version, language)
        if first is None or second is None or (first and second):
            return False
    return True
