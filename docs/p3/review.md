# Security review of the artifact service

Status: **three looks by the same author, not an independent review.** Everything marked "fixed" was reproduced or shown by a test that fails without
the fix, except M11 and L2, which were only checked by hand in running containers. Tests are in `tests/unit/test_artifact_security.py`,
`tests/unit/test_artifact_scanners.py` and `tests/integration/test_artifacts_security.py`. Those for the third look are beside the tests of the part.

A **finding** is something that a person can use or that gives a wrong answer. Paths are below `packages/artifact-processing/src/artifact_processing`.

## High

| # | Where | Problem and impact | How to reproduce | State |
| --- | --- | --- | --- | --- |
| H1 | `archive.py`, zip reader | A link was only seen as a link when the archive said it came from Unix. One made "on macOS" pointed to `../../etc/passwd` and passed | Set `create_system` to 19 on a link | Fixed |
| H2 | `archive.py`, zip reader | Data could be hidden from every check: inside a folder entry, between two files, in a file that the end record does not count, or behind a second end record or zip64 locator | One archive for each | Fixed: every byte must belong to something we have read |
| H3 | `archive.py`, tar reader | Other programs unpack another path than we check: GNU prefix bytes, two long names, links reached by other spelling (`A` and `a`) on macOS and Windows | Three hand-made tar files | Fixed: refused |
| H4 | `facts.py` | One NUL byte, or UTF-16, switched off the search for secrets, and the check still said `pass` | A token in a UTF-16 script | Fixed: UTF-16 is read, and known formats are searched in all files |
| H5 | `dependencies.py` | A package from a foreign address was treated as the one of the same name in the public registry, so the vulnerability check vouched for code it had never seen | `resolved: https://evil.invalid/…` in a lock file | Fixed: a warning names the file |
| H6 | `dependencies.py`, `facts.py` | Small files used gigabytes of memory or minutes of processor time: long paths, repeated requirements, nested lock files, millions of findings | 57 KB took 14 s, growing with the square | Fixed: limits, and the reader is a process of its own that is stopped (`inspector.py`) |

## Medium

| # | Where | Problem and impact | State |
| --- | --- | --- | --- |
| M1 | `pipeline.py` | A database transaction stayed open for the whole scan, up to 22 minutes. The handover said the opposite | Fixed: an event only wakes the worker |
| M2 | `pipeline.py` | A worker that had lost its claim could overwrite the facts of the newer run | Fixed: written while the row is locked |
| M3 | `pipeline.py` | Five reports that Person 1's API kept refusing to take held up all scans | Fixed: scans and reports are chosen separately |
| M4 | `app.py`, upload | When the answer to a commit was lost, the file was deleted although its row existed | Fixed: checked first, and in doubt the file stays |
| M5 | `app.py`, upload | A file whose scan was given up, or whose content was lost, stayed broken for ever, because the same upload changed nothing | Fixed: the same upload heals it |
| M6 | `app.py`, upload | Permission was asked only before an upload that can take 15 minutes | Fixed: asked again before the file is kept |
| M7 | `app.py`, upload | One person could take all upload places, and nothing stopped a full disk | Fixed: 2 for each person, 507 when the disk is nearly full |
| M8 | `app.py` | JSON bodies had no limit and were read before the sign-in | Fixed: 64 KB |
| M9 | `app.py`, download | Between a failed scan and the report about it, the file could still be downloaded | Fixed: we refuse as well |
| M10 | `scanners.py`, OSV | An answer that drips in slowly was never too late | Fixed: one time limit for all |
| M11 | `docker-compose.yml` | ClamAV, which opens hostile files as root at its start, shared a network with the database and kept all its rights | Fixed for local use: own network, five rights |
| M12 | `app.py` | No CORS rules, so our own website could not have called it | Fixed: same settings as the core API |

## Low

| # | Problem | State |
| --- | --- | --- |
| L1 | Names like `.. `, invisible characters, and empty gzip parts that delay the time limit | Fixed |
| L2 | The folder `files` could be read by other users of the machine. The new name of a file was not written to disk at once | Fixed |
| L3 | Dependencies inside copies such as `node_modules` were left out without a word | Fixed: a warning |
| L4 | An error of the reader could have put text from the file into the log | Fixed: it stays in the other process |
| L5 | A version in `.python-version` or a base image counted as a requirement | Fixed: see [compatibility](plans.md#d-compatibility) |

## Third look: builds, storage and compatibility

| # | Severity | Where | Problem and impact | State |
| --- | --- | --- | --- | --- |
| T1 | High | `sandbox.py`, `normalise` | When our recipe changed during a run, an empty report from the machine counted as `succeeded`, and so as `compatible`. No machine existed, so nobody could use it | Fixed |
| T2 | Medium | `versions.py` | One notation for all languages. `~8.1` of Composer, `~> 3.1` of Ruby and `<=18` of npm gave a wrong `incompatible` | Fixed: the language decides |
| T3 | Medium | `pipeline.py` | Stored facts that are not readable, or an empty entry in `COMPATIBILITY_SYSTEMS`, stopped every report about a file, and the rest of the round with it | Fixed: no facts, a refused setting, and one file or run cannot hold up others |
| T4 | Low | `execution.py` | A run that never started got evidence that names a sandbox | Fixed: no evidence |
| T5 | Low | `compatibility.py`, `dependencies.py` | npm's `"os": "linux"`, a name and not a list, was ignored or read letter by letter | Fixed |
| T6 | Low | `storage.py` | After a power cut, the new folder of a file could be missing | Fixed, by reading only |
| T7 | Medium | `readiness.py` | A file whose content could not be read was still called ready when its scan had passed | Fixed: it blocks |

## Checked, and nothing found

Access to other projects by guessed IDs, service keys (compared in constant time, two different ones), the checksum at download (on the open file that is
sent), scanners that are down or old, secrets in results and logs, routes against the contract, and the Docker socket (nowhere mounted).

## What remains

| Severity | Risk |
| --- | --- |
| High | Nothing runs the code, so nobody knows what it does. The control of builds exists, the isolated machine does not ([plan](plans.md#a-sandbox)) |
| Medium | The reader's own process is a limit and not a sandbox: same user, same container, which can reach the database |
| Medium | There is no production storage. The local one is refused in shared environments ([plan](plans.md#b-storage)) |
| Medium | No limit for one person over many projects, and none for requests in a minute. Person 4's nginx could have the second |
| Medium | The service uses the same database account as the platform, so a break-in reaches more than our three tables |
| Low | Files over 2 MB are searched for secrets only at the beginning (the check warns), other files with binary content only for known formats |
| Low | `artifact.downloaded` is lost when the process ends just after sending |
| Low | A crash between storing a file and its row leaves a file that nobody names. It is private and needs space only. `artifact-processing orphans` lists them |
| Low | A scan that runs longer than the 40 seconds at a shutdown starts again after its 20 minutes |
