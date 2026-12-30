# Handover: Person 3, artifacts and security

Status: **uploads, scans, evidence and downloads work and are tested with the real core API, ClamAV and OSV. It is not deployed. The control
of builds is finished and tested with machines that are made up, but there is no isolated machine, so nothing is built or run. Imports from
GitHub do not exist. The only storage is a local folder for development.** The routes are in the [contract](../contracts/artifacts-http.md), the dangers
in the [threat model](threat-model.md), what a review found in the [review](review.md), and what comes next in the [plans](plans.md).

## What it does

`packages/artifact-processing` is a service (port 8002) and a worker (metrics on port 9101). The API never opens an archive; the worker does.

| Part | File | What it does |
| --- | --- | --- |
| Service | `app.py`, `core_client.py` | Uploads, results, downloads. Asks Person 1's API on every request |
| Pipeline | `pipeline.py`, `checks.py` | One run after another, retries, the result, the report to Person 1 |
| Reader | `inspector.py` | Reads the archive in a process without settings or keys, which is stopped when it needs too long or too much memory |
| Archive | `archive.py` | Reads zip, tar and tar.gz without ever unpacking to disk, and refuses dangerous ones |
| Facts | `facts.py`, `dependencies.py`, `sbom.py` | Files, languages, manifests, packages, CycloneDX 1.6 |
| Rules | `secret_rules.py`, `pattern_rules.py` | Passwords and keys, and signs of dangerous code |
| Scanners | `scanners.py` | ClamAV for malware, OSV for known vulnerabilities |
| Advice | `compatibility.py`, `readiness.py` | What the files say about their needs, and what is missing |
| Versions | `versions.py` | Whether a version fits, and whether two requirements exclude each other |
| Storage | `storage.py` | The interface `Storage`, and `LocalStorage` for development. Files go by ID and checksum |
| Builds | `sandbox.py`, `execution.py` | Rules, states, evidence and control of runs. **No adapter that runs anything** |

## From the upload to a result

1. The service asks Person 1's API who the person is and whether they may edit the project. Only then does it read the file.
2. It writes the file with its SHA-256 to `incoming`, checks size and type, moves it to its place, and commits the row and
   `artifact.uploaded` together. Person 1 gets a report with the state `pending`.
3. The event wakes the worker. It claims the file for 20 minutes and runs the checks, one file at a time. No transaction is open meanwhile.
4. It stores the result and `artifact.scan_completed` together, and reports to Person 1.

| Check | Stops a publication when | Warns when |
| --- | --- | --- |
| `integrity` | the stored file is not the uploaded one | |
| `archive` | a path leaves the archive, a bomb, hidden or damaged content, devices, links to the outside | names differ only in upper and lower case |
| `secrets` | a key or token has a known format | something looks like a password |
| `patterns` | never | code hides itself, runs downloads, contains programs or turns off TLS |
| `malware` | ClamAV finds something | |
| `vulnerabilities` | a known flaw is `high` or worse, or has no rating | lower ones, and packages without a fixed version |

A check that did not run is `error` or `skipped`, and then the result is `error` and never `passed`. Failed attempts are repeated after 1, 2,
4 and 8 minutes. After the fifth, `status` is `failed`. When a repeated scan cannot finish, the last full result stays.

Every minute the worker also looks for files whose event, retry or report was lost. After an `error`, uploading the same file again starts another try.

## Run it

```bash
OPTIONAL_CHECKS='["vulnerabilities"]' docker compose --profile app --profile artifacts up -d --build --wait
```

ClamAV needs about 1.5 GB of memory and downloads its signatures first. With `OSV_API_URL=https://api.osv.dev` instead, packages are checked too.

- `artifact-processing worker`: the worker
- `artifact-processing orphans`: files without a row, left by a crash. `--delete` removes them; never use it after a restore of the database
- `artifact-processing rescan --all`, or `--artifact ID`: scan again, for example with new signatures

Tests: `uv run pytest -n 4 -k artifact`. They need PostgreSQL and no network. Dangerous archives are made in memory, and nothing in them runs.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `ARTIFACTS_SERVICE_KEY`, `AI_SERVICE_KEY` | local ones | The same as in the core API. Shared environments need two different ones with 32 characters |
| `CORE_API_URL` | `http://127.0.0.1:8000` | |
| `ARTIFACTS_STORAGE` | `local` | The only adapter. **Shared environments refuse to start with it**, see [storage](plans.md#b-storage) |
| `ARTIFACTS_STORAGE_DIR` | `.artifacts` | The service and all workers need the same folder. Back it up |
| `CLAMAV_HOST`, `CLAMAV_PORT` | unset, 3310 | Required in shared environments |
| `SIGNATURES_MAX_AGE_DAYS` | 3 | Older ones do not count |
| `OSV_API_URL` | unset | Receives names and versions of packages, nothing else |
| `OPTIONAL_CHECKS` | `[]` | Checks that may be missing: `malware` (local only), `vulnerabilities` |
| `VULNERABILITIES_BLOCK_FROM` | `high` | Or `critical` |
| `RESCAN_DAYS` | 0 (never) | A repeated scan can take a version that is on sale out of the shop |
| `MAX_UPLOAD_BYTES`, `MAX_PROJECT_BYTES` | 200 MB, 2 GB | ClamAV's limits in `infrastructure/clamav/clamd.conf` must fit |
| `MAX_EXPANDED_BYTES`, `MAX_ENTRIES`, `MAX_RATIO` | 1 GB, 20000, 200 | |
| `MAX_UPLOADS`, `MAX_UPLOADS_PER_PERSON` | 8, 2 | At the same time, for each process |
| `UPLOAD_SECONDS`, `INSPECTION_SECONDS` | 900, 300 | |
| `MIN_FREE_BYTES` | 1 GB | Below that, and the size of one upload, uploads get 507 |
| `COMPATIBILITY_SYSTEMS` | `[]` | Systems that the public page says something about, as JSON: `[{"os": "linux", "architecture": "x86_64", "runtimes": {"python": "3.13"}}]` |
| `SANDBOX_IMAGES`, `SANDBOX_LIMITS`, `MAX_RUNS_PER_DAY` | none, 10 minutes and 2 GB, 5 | Used once there is an execution adapter |
| `PUBLIC_BASE_URL`, `CORS_ORIGINS` | as in the core API | The websites that may call the service |

## Decisions

- **A service of its own.** Reading hostile files must not share a process, key or memory limit with accounts and payments.
- **The body is the file.** No multipart parser is needed, and the size is limited while reading.
- **Own checks around `zipfile` and `tarfile`.** Python's readers accept archives that other programs read differently, so something
  could hide from the scan. We refuse every such archive.
- **Facts are files, not rows.** They are large, private and always read whole.
- **No links to download.** Person 1 decides at each download, so a link that can be passed on would weaken that.
- **`compatible` needs a run** on exactly that system. Without a sandbox nobody ever gets this verdict.
- **A file goes by ID and checksum.** Other bytes have another key, so nothing can be stored over a file.

## Not possible yet

| What | Why |
| --- | --- |
| Builds in a sandbox | Everything up to the machine exists. [What a machine has to provide](plans.md#a-sandbox) is Person 4's part. A container beside the database is not enough for hostile code. The report says `unsupported` |
| Import from GitHub | The [token route](../contracts/core-http.md) is only proposed, and private repositories need wider access that nobody approved |
| Deleting files | Nobody tells us whether a version still names a file, and customers keep what they bought |
| Production storage | No provider is approved. [What an adapter has to do](plans.md#b-storage). Until then the service cannot run in a shared environment |
| 7z, rar, tar.xz, tar.bz2, encrypted archives | Refused at upload, or `unsupported` |
| Bun, Maven, Gradle and NuGet packages | The files are named as not read, and the vulnerability check warns |

The rules for secrets and patterns are heuristics: they miss things, and only ClamAV looks for malware. ClamAV finds known malware only.
Files over 2 MB are searched for secrets only at the beginning, and the check then warns. Programs and other binary files are searched for known formats only. An archive inside an archive is not opened by our rules, only by ClamAV.

## For the others

**Person 1**
- `docs/contracts/core-http.md` works as written. Please confirm it, so that it is no longer a proposal.
- Needed for deletion: a route that says whether a version names a file, or an event when a project is erased.
- The same bytes cannot be used for a second version, because a file belongs to one version. Is that intended?

**Person 2**
- `ExtractSource` works with our route: set `ARTIFACTS_API_URL=http://artifacts:8002`. Files are `SafeExtract` as you proposed.
- Known secrets are not in it, because such files fail. A password of an unknown format can be.

**Person 4**
- **The isolated machine:** [the exact list](plans.md#a-sandbox). It is the only thing that is missing for builds.
- Alarms are possible on `sandbox_leftover_machines_total` (must stay 0) and `sandbox_runs_total{state="unavailable"}`.
- Not in the production `compose.yml` or in nginx yet, because both are yours. The local `docker-compose.yml` shows the services. For nginx:

```nginx
location ^~ /api/v1/artifacts {
    limit_req zone=artifacts burst=20 nodelay;  # and beside the server: limit_req_zone $binary_remote_addr zone=artifacts:10m rate=5r/s;
    client_max_body_size 200m;
    proxy_request_buffering off;
    proxy_buffering off;
    proxy_read_timeout 900s;
    set $artifacts http://artifacts:8002;  # a variable, or nginx does not start while the service is off. Needs a resolver
    proxy_pass $artifacts;
}
```

- ClamAV belongs in a network with the worker only, as in the local file. Files of ours never need the Docker socket.
- `/api/v1/internal/` must stay blocked. The volume with the files needs a backup together with the database.
- The [malicious upload runbook](../runbooks/malicious-upload.md) fits. `artifact-processing rescan --all` is the rescan in its last step.
- New alert `StoredFileChanged`. Two tables in migration `0017_artifacts` and one in `0018_sandbox_runs`. No table holds a user's ID, so there is nothing to erase per person;
  the log names who uploaded.

**Founders** (all open decisions are in the [plans](plans.md#decisions))
- May names and versions of packages go to osv.dev? Without it, set `OPTIONAL_CHECKS`, and say publicly that packages are not checked.
- Should `high` vulnerabilities stop a publication? Many real projects have one.
- Should files on sale be scanned again (`RESCAN_DAYS`)?
