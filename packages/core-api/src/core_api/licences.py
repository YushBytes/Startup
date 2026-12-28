"""The licences an offer can use, and warnings about combinations that a person has to look at.

Nothing here decides a legal question. A warning means that a reviewer has to look before approving.
"""

from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, Field

Family = Literal["permissive", "weak_copyleft", "strong_copyleft"]
CUSTOM = "custom"


class Licence(BaseModel):
    code: str = Field(description="SPDX identifier. The version is part of it")
    name: str
    family: Family
    url: str


def _licence(code: str, name: str, family: Family) -> Licence:
    return Licence(code=code, name=name, family=family, url=f"https://spdx.org/licenses/{code}.html")


LICENCES = {
    found.code: found
    for found in (
        _licence("MIT", "MIT License", "permissive"),
        _licence("Apache-2.0", "Apache License 2.0", "permissive"),
        _licence("BSD-2-Clause", 'BSD 2-Clause "Simplified" License', "permissive"),
        _licence("BSD-3-Clause", 'BSD 3-Clause "New" or "Revised" License', "permissive"),
        _licence("ISC", "ISC License", "permissive"),
        _licence("MPL-2.0", "Mozilla Public License 2.0", "weak_copyleft"),
        _licence("LGPL-2.1-only", "GNU Lesser General Public License v2.1 only", "weak_copyleft"),
        _licence("LGPL-3.0-only", "GNU Lesser General Public License v3.0 only", "weak_copyleft"),
        _licence("GPL-2.0-only", "GNU General Public License v2.0 only", "strong_copyleft"),
        _licence("GPL-3.0-only", "GNU General Public License v3.0 only", "strong_copyleft"),
        _licence("AGPL-3.0-only", "GNU Affero General Public License v3.0 only", "strong_copyleft"),
    )
}

Flag = Literal["unknown_component_licence", "components_not_listed", "copyleft_component", "mixed_offer_licences"]


def flags(has_components: bool, components: Iterable[str], offered: Iterable[str]) -> list[Flag]:
    """What a reviewer must look at: `components` are licences of work by others, `offered` those of the offers."""
    listed, offers = set(components), set(offered)
    found: list[Flag] = []
    if has_components and not listed:
        found.append("components_not_listed")
    if listed - LICENCES.keys():
        found.append("unknown_component_licence")
    copyleft = {code for code in listed & LICENCES.keys() if LICENCES[code].family != "permissive"}
    if copyleft and offers - copyleft:
        found.append("copyleft_component")
    if len(offers) > 1:
        found.append("mixed_offer_licences")
    return found
