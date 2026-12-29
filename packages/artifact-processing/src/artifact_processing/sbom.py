"""A CycloneDX 1.6 list of what is in a file. The same file always gives the same document, so it carries no time."""

from typing import Any
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

from artifact_processing.facts import Facts

_TYPES = {
    "PyPI": "pypi", "npm": "npm", "Go": "golang", "crates.io": "cargo", "Packagist": "composer", "RubyGems": "gem",
}  # fmt: skip


def purl(ecosystem: str, name: str, version: str) -> str:
    path = "/".join(quote(part, safe="") for part in name.split("/"))
    return f"pkg:{_TYPES[ecosystem]}/{path}" + (f"@{quote(version, safe='')}" if version else "")


def cyclonedx(facts: Facts) -> dict[str, Any]:
    """Versions that the project does not fix are left out of `version`, and named as a range instead."""
    refs: dict[str, str] = {}
    components = []
    for package in facts.dependencies.packages:
        address = purl(package.ecosystem, package.name, package.version)
        ref = address if package.version else f"{address}#{package.constraint or 'any'}"
        refs[package.key] = ref
        properties = [{"name": "startup:source", "value": source} for source in package.sources]
        properties.append({"name": "startup:direct", "value": str(package.direct).lower()})
        if not package.version:
            properties.append({"name": "startup:unpinned", "value": package.constraint or "any version"})
        component = {"type": "library", "bom-ref": ref, "name": package.name, "purl": address, "properties": properties}
        components.append(component | ({"version": package.version} if package.version else {}))
    root = f"artifact:{facts.sha256}"
    direct = sorted({c["bom-ref"] for c, p in zip(components, facts.dependencies.packages, strict=True) if p.direct})  # type: ignore[type-var]
    links = [{"ref": root, "dependsOn": direct}]
    links += [
        {"ref": refs[p.key], "dependsOn": sorted({refs[key] for key in p.depends_on})}
        for p in facts.dependencies.packages
        if p.depends_on
    ]
    gaps = [{"name": "startup:gap", "value": gap} for gap in facts.dependencies.gaps]
    gaps += [{"name": "startup:unread-file", "value": path} for path in facts.dependencies.unread_files]
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": f"urn:uuid:{uuid5(NAMESPACE_URL, f'{facts.schema_version}:{facts.sha256}')}",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "bom-ref": root,
                "name": str(facts.artifact_id),
                "hashes": [{"alg": "SHA-256", "content": facts.sha256}],
            },
            "properties": gaps,
        },
        "components": components,
        "dependencies": links,
    }
