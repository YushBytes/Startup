# Plans: sandbox, storage, GitHub, compatibility

Status: **proposals, except where it says "built".** Decisions are at the end.

## A. Sandbox

**Goal:** build and test a file once, and say what happened, without the code reaching anything of ours.

**Boundary.** Hostile code gets a machine of its own, not a container beside our database. A container shares the kernel with its host, so one flaw in the kernel is enough.

| Option | Boundary | Work for us |
| --- | --- | --- |
| Firecracker microVMs on hosts of our own | Own kernel | Much: images, hosts, updates |
| Containers with gVisor on hosts of our own | Kernel calls go through gVisor | Less, but weaker |
| A provider of sandboxes | Own kernel, usually | Little. The provider sees customers' source code |

I recommend microVMs, from a provider at first if the founders accept that it sees the code, and in an **account or project of its own** in any case.

| Limit for one job | Proposal |
| --- | --- |
| Processor and memory | 2 cores, 4 GB, no swap |
| Disk | 10 GB, deleted with the machine. The base image is read-only |
| Processes, open files | 512, 4096 |
| Time | 15 minutes, counted and enforced **outside** the machine |
| Output | 5 MB of log, and one result of 1 MB |
| Network | None while testing. While installing, only a proxy that passes on public registries |

- **Never inside:** keys, tokens, database addresses, the Docker socket, folders of the host, the cloud's metadata address (blocked at the host, for IPv4 and IPv6).
- **In and out:** the dispatcher copies the file in and reads one result file, which is as hostile as the upload: limited size, strict schema, text only.

**Built**, in `sandbox.py` and `execution.py`, and tested with made-up machines: the table `sandbox_runs`, states and their order, one run at a time for each
file, three attempts, limits, deadline, cancelling, recipes for Python and Node, checking of the result, evidence, removal of every machine, the report to Person 1,
`artifact.build_completed` and `tested` compatibility. These tests show that the control is right. They show nothing about isolation.

**Missing: one class that fulfils `ExecutionAdapter` in `sandbox.py`**, given to `build_pipeline`. Its four methods go by the ID of the run and can be repeated after a crash:

| Method | What it does |
| --- | --- |
| `start(job, file)` | Makes a machine from `job.image`, copies the file in, and runs `job.recipe.steps`. Does nothing if the run has a machine |
| `observe(run_id)` | Says whether it ended, which limit stopped it, the exit code, the result file and the end of the output |
| `destroy(run_id)` | Returns when machine and disk are gone |
| `machines()` | All that exist, so that forgotten ones are found |

**Needed from Person 4**

1. An account, project or hosts of its own that can start microVMs or full virtual machines, without a way to our network, database or keys.
2. The limits in the table above, enforced outside the machine, also when our worker is down.
3. A proxy for steps with `network: registries` that reaches public package registries only. All other traffic is blocked, with the metadata address, for IPv4 and IPv6.
4. An identity for the worker that can only start, look at and delete these machines.
5. A place for our images, addressed by digest. An image holds the language, a user without rights, and a small program that unpacks the file, runs the steps and writes `RunReport`.
   Person 3 writes that program with the adapter, because both depend on what is chosen in 1.
6. Alarms for leftover machines and for costs.

**Before launch, attacks that must fail:** reaching the metadata address, our network and the internet, filling disk and memory, endless processes, outliving the time limit, and a hostile
result file. Only the last one is tested today. Then `BUILT_PROJECT_TYPES` in the core API can name the kinds that must have a build.

## B. Storage

**Built:** the interface `Storage`, and `LocalStorage` for development, which shared environments refuse. Files go by `Key`, which is ID and SHA-256, and are never written over. `open_storage` in
`app.py` is the only place that names an adapter. `tests/unit/test_artifact_storage.py` has the tests that every adapter must pass; two pass them, and a file was uploaded, scanned, sold and downloaded with both.

**Missing:** an approved provider, its region, a private bucket and an identity for service and worker. Then: a class with the methods of `Storage`, its name in `ARTIFACTS_STORAGE`, and its settings.
Nothing else changes.

| Topic | Proposal |
| --- | --- |
| Adapter | `open` has to give a real local file, because the reader is another process. The worker copies a file to a private temporary file, compares its checksum, and scans that |
| Privacy | A bucket for this only, no public access possible, no public links. Downloads still go through the service, so Person 1 decides each time |
| Encryption | TLS, and keys of the provider's key service with yearly rotation. The bucket refuses unencrypted writes |
| Access | Service: write new, read. Worker: read files, write facts. Nobody may overwrite or delete a file, except the job for deletion. No long-lived keys: the machine's own identity |
| Integrity | The key is ID and checksum, never the name. Write only if absent, with SHA-256. We keep the object's version ID beside the checksum, and read exactly that version |
| Backup | Versions switched on, and a copy in another place. A test that restores database and files together |
| Retention | Sold files as long as someone has a right to them. Files no version ever named: 90 days. Lost uploads: 1 day |
| Deletion | Mark, wait 30 days, delete, and note it. Only after Person 1 says that no version, order, dispute or legal hold needs the file |

**Move:** write to both, copy the old ones with a comparison of checksums, read from the new one, then switch the old one off. It needs a migration for the version ID.

## C. GitHub

Not started, because three things are not approved:

1. **The route.** `GET /internal/users/{user_id}/github-token` is only proposed. It gives the token of any person to whoever has the service key. I propose that it also asks for the
   person's own bearer token, like the routes for uploads and downloads.
2. **Private repositories.** Today's OAuth app reads public ones only, and the scope for private ones also allows writing. A GitHub App with `Contents: read` for chosen repositories is the way, with tokens
   that last an hour. Person 1 owns that.
3. **Whose code it is.** Someone can import a public repository of others. The founders decide what a person must declare.

After approval: the person names repository and commit, and we resolve the branch to a **commit SHA** and store it. We load the tarball from GitHub's fixed addresses only, with redirects only to
`codeload.github.com`, never send the token there, and stream it through the same code as an upload with the same limits and scans. No `git clone`, no hooks, no submodules, no LFS. The token is never stored or logged.
An access that was withdrawn stops the import. It does not remove files that were imported before.

## D. Compatibility

**Built:** each requirement has `evidence`.

| `evidence` | Meaning | When it does not fit |
| --- | --- | --- |
| `declared` | The project says that it needs this (`requires-python`, `engines`, `go`) | `incompatible` |
| `inferred` | It was made or packed with this (`.python-version`, `.nvmrc`, the base image) | `unknown`, never `incompatible` |

It reads runtimes, operating systems, processors, frameworks, packages with the systems of their wheels, and required settings, and finds requirements that exclude each other. A run in the
sandbox counts only for exactly the system it ran on. A project that declares no runtime is `unknown`, also when the inferred ones fit.

**Next:** ports and services from Compose files, as `inferred`.

## Decisions

| # | Question | Who | My proposal |
| --- | --- | --- | --- |
| 1 | Sandbox: provider or hosts of our own, and may a provider see the code? | Founders, Person 4 | A provider in an account of its own |
| 2 | Which storage provider and which region? | Founders, Person 4 | The one that will host the rest |
| 3 | How long do we keep files, and when may they be deleted? | Founders, with counsel | The table in B |
| 4 | May names and versions of packages go to osv.dev? Names of private ones are among them | Founders | Yes, and say it in the privacy notice |
| 5 | Do `high` vulnerabilities stop a publication? Are files on sale scanned again? | Founders | Yes. Yes, weekly, after a trial that only warns |
| 6 | Confirm `core-http.md`, `artifacts-http.md` and the extract | Persons 1, 2 and 3 | As they are written now |
| 7 | A route that says whether a version, order or hold needs a file | Person 1 | `GET /internal/projects/{project_id}/files/{artifact_id}/usage` |
| 8 | May the same bytes be used for two versions? Today no | Person 1 | Keep it |
| 9 | The token route also asks for the person's bearer token. A GitHub App for private repositories | Person 1 | Yes |
| 10 | Put service, worker and ClamAV into production, with the nginx part in the handover | Person 4 | After 2 |
| 11 | A database account for this service that sees only its tables, the outbox and the event tables | Person 4 | Yes |
| 12 | Who stores images and videos of project pages? `publishing.md` expects Person 3, nothing exists | Persons 1 and 3 | A separate, public bucket, never this one |
| 13 | A person's 429 at `/internal/downloads` and our `not_scanned` are shown to customers. Which words? | Person 1 | |
