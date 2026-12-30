# Artifact service: HTTP contract

Status: **proposed by Person 3, awaiting review by Persons 1, 2 and 4.** The full schemas are on `/docs` of a running service. A test
fails if this table and the code disagree. How it works is in the [handover](../p3/handover.md).

The service runs on port 8002 and is a process of its own. Errors are `application/problem+json` with a stable `code`.

- People send the same `Authorization: Bearer` token as to the core API. The service asks the [core API](core-http.md) each time what the
  person may do. An unknown file and a file of someone else's project both give 404.
- The AI service sends `X-Service-Key` with `AI_SERVICE_KEY`. Keep `/api/v1/internal/` off the internet.

| Method | Path | Access | Request | Response |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/artifacts` | Editor of the project | The file | `ArtifactView` |
| GET | `/api/v1/artifacts` | Team of the project | - | list of `ArtifactView` |
| GET | `/api/v1/artifacts/{artifact_id}` | Team of the project | - | `ArtifactDetail` |
| GET | `/api/v1/artifacts/{artifact_id}/inventory` | Team of the project | - | `Inventory` |
| GET | `/api/v1/artifacts/{artifact_id}/dependencies` | Team of the project | - | `Dependencies` |
| GET | `/api/v1/artifacts/{artifact_id}/sbom` | Team of the project | - | JSON object |
| GET | `/api/v1/artifacts/{artifact_id}/readiness` | Team of the project | - | `Readiness` |
| POST | `/api/v1/artifacts/{artifact_id}/compatibility` | Team of the project | `SystemProfile` | `CompatibilityAnswer` |
| GET | `/api/v1/artifacts/{artifact_id}/build` | Team of the project | - | `BuildView` |
| POST | `/api/v1/artifacts/{artifact_id}/build` | Editor of the project | - | `BuildView` |
| POST | `/api/v1/artifacts/{artifact_id}/build/cancel` | Editor of the project | - | `BuildView` |
| GET | `/api/v1/artifacts/releases/{release_id}/download` | Whoever the core API allows | - | The file |
| GET | `/api/v1/internal/artifacts/{artifact_id}/extract` | AI service | - | JSON object |

## Upload

```bash
curl -X POST "$ARTIFACTS/api/v1/artifacts?project_id=$PROJECT&filename=kit.zip" -H "Authorization: Bearer $TOKEN" \
  -H "X-Content-SHA256: $(sha256sum kit.zip | cut -d' ' -f1)" --data-binary @kit.zip
```

The body is the file itself. `X-Content-SHA256` is optional; when it is there, a damaged upload is refused. The same bytes again in the
same project give the same artifact with status 200 instead of 201. If its scan had ended as `error`, that starts another one. Because a file belongs to one version, a new version needs a new file.

| Status | `code` | Meaning |
| --- | --- | --- |
| 403 | `not_allowed` | The person may look at the project, but not change it |
| 409 | `project_full` | The project has reached `MAX_PROJECT_BYTES` |
| 400, 408 | `upload_cut_off`, `upload_too_slow` | |
| 413 | `file_too_large` | Larger than `MAX_UPLOAD_BYTES` |
| 415 | `unsupported_type` | Not a zip, tar.gz, tgz or tar, or the content does not match the name |
| 422 | `checksum_mismatch`, `empty_file`, `invalid_filename` | |
| 429 | `too_many_uploads` | This person has two uploads running |
| 503 | `busy`, `core_unavailable` | Try again after `Retry-After` |
| 507 | `storage_full` | We cannot store files at the moment |

## States

`status` is `queued`, `processing`, `completed`, or `failed` when the service gave up. `scan_state` has the words of
[Person 1's contract](../p1/publishing.md#for-person-3-results), and only `passed` allows a publication.

| `scan_state` | Meaning |
| --- | --- |
| `pending` | No result yet |
| `passed` | Every required check ran, and none found a reason to stop. There can be warnings |
| `failed` | A check found a reason to stop, for example malware, a password or an unsafe path |
| `error` | A required check did not run. Nothing is known, and that is not a pass |
| `unsupported` | The archive cannot be read, for example because it is encrypted |

A check itself is `pass`, `fail`, `warning`, `error` or `skipped`, with its tool, version, time, findings and the reason when it did not run.

## Compatibility

Each requirement has `evidence`: `declared` when the project says that it needs it, `inferred` when it was only made with it. Only a declared one can make
the verdict `incompatible`. When the project contradicts itself, for example two versions that exclude each other, the answer is `unknown`. Bodies can have 64 KB.

| `verdict` | Meaning |
| --- | --- |
| `compatible` | It was installed and built in the sandbox on exactly this system. `basis` is `tested`, and `tested` names the run |
| `likely_compatible` | Everything that the files declare fits. Nothing was run on this system |
| `incompatible` | The project declares something that does not fit |
| `unknown` | The project says too little, contradicts itself, or a run and the files disagree |

`basis` is `inferred` for every answer that comes from reading files. `not_checked` lists what nobody looked at.

## Build

After a passed scan the file is installed and built on an isolated machine, with commands that are ours. **There is no such machine yet**: `available` is
`false`, both POST routes change nothing (503 `execution_unavailable`, 409 `nothing_to_cancel`), and Person 1 gets the state `unsupported`.

| `state` of a run | Meaning | For Person 1 |
| --- | --- | --- |
| `queued`, `starting`, `running` | Not finished | `pending` |
| `succeeded` | Every step ended with code 0 | `passed` |
| `failed`, `timed_out`, `out_of_resources` | A step failed, or a limit was reached | `failed` |
| `cancelled`, `unavailable`, `error` | We know nothing about the project | `error` |

`evidence` names the image, the recipe, the limits, the steps and the checksum of the output. `log_end` is text from a stranger's program: show it as text only.
Other answers: 409 `not_scanned`, 409 `unsupported_project`, 429 `too_many_runs`.

## Download

The response has `X-Content-SHA256`, so the customer can compare. The service sends nothing when the core API does not answer, when it
does not allow it (403 with its `reason` as `code`), when our own scan failed and the core API does not know it yet (403 `not_scanned`), or when the stored file has changed (500 `file_damaged`).

## Extract, for Person 2

What `SafeExtract` in `packages/ai-intelligence/src/ai_intelligence/schemas.py` proposes. It exists only for files whose scan passed, otherwise 404. A test reads it with
Person 2's own client. All text in it comes from strangers.
