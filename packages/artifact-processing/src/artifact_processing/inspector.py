"""Reads an archive in a process of its own, which gets no settings, no key and no database, and which can be stopped.

Parsers of hostile files can hang or use all memory, whatever limits they have themselves. A thread cannot be stopped,
a process can. It runs as the same user on the same machine, so it is a limit for accidents and floods, and **not a
sandbox** against someone who takes over the interpreter.
"""

import json
import os
import subprocess
import sys
from dataclasses import astuple
from typing import IO, Any
from uuid import UUID

from pydantic import ValidationError

from artifact_processing.archive import Format, Limits, RefusedError, TooSlowError, UnsupportedError
from artifact_processing.facts import Inspection, inspect

MEMORY = 768 * 1024 * 1024  # less than the container has, so that the worker itself survives
GRACE = 30.0  # seconds for starting, and for what comes after the last file


class InspectionError(Exception):
    """The reader broke. Its own words stay with it, because they can quote the file."""


def inspect_apart(
    file: IO[bytes], form: Format, size: int, limits: Limits, artifact_id: UUID, sha256: str, *, grace: float = GRACE
) -> Inspection:
    job = json.dumps([form, size, astuple(limits), str(artifact_id), sha256])
    # Windows cannot start Python without this one.
    env = {key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ}
    # Both processes share one position in the file, and the buffer of `file` relies on it.
    position = os.lseek(file.fileno(), 0, os.SEEK_CUR)
    try:
        done = subprocess.run(  # noqa: S603  # our own interpreter and module, and no shell
            [sys.executable, "-I", "-m", "artifact_processing.inspector", job],
            stdin=file,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=limits.seconds + grace,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise TooSlowError from None
    finally:
        os.lseek(file.fileno(), position, os.SEEK_SET)
    if done.returncode:
        raise InspectionError
    kind, _, answer = done.stdout.partition(b"\n")
    if kind == b"refused":
        raise RefusedError(*json.loads(answer))
    if kind == b"unsupported":
        raise UnsupportedError(json.loads(answer))
    if kind == b"slow":
        raise TooSlowError
    try:
        found = Inspection.model_validate_json(answer) if kind == b"done" else None
    except ValidationError:
        found = None
    if found is None:
        raise InspectionError
    return found


def _limit_resources(seconds: float) -> None:
    if sys.platform == "win32":
        return  # for development only. The time limit is there all the same
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (int(seconds) + 1, int(seconds) + 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))


def main() -> None:
    form, size, limits, artifact_id, sha256 = json.loads(sys.argv[1])
    allowed = Limits(*limits)
    _limit_resources(allowed.seconds + GRACE)
    kind, answer = "done", ""
    try:
        with os.fdopen(0, "rb", closefd=False) as file:
            answer = inspect(file, form, size, allowed, UUID(artifact_id), sha256).model_dump_json()
    except RefusedError as exc:
        found: Any = [exc.rule, exc.message, exc.subject]
        kind, answer = "refused", json.dumps(found)
    except UnsupportedError as exc:
        kind, answer = "unsupported", json.dumps(str(exc))
    except TooSlowError:
        kind = "slow"
    sys.stdout.buffer.write(f"{kind}\n".encode() + answer.encode())


if __name__ == "__main__":
    main()
