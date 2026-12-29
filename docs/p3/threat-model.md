# Threat model: artifacts

Status: **reviewed by its author only, three times** ([findings](review.md)). An independent review and a penetration test are still needed before launch.

Every upload is hostile until shown otherwise, and also afterwards: a passed scan means that our checks found nothing, not that it is safe.

## Boundaries

1. **Internet to service.** Person 1's API checks the person's token on each request. The service keeps no session and no answer.
2. **Service to worker.** Only through the database and the storage folder. The service never opens an archive.
3. **Worker to file.** A process of its own reads it as a stream, without settings, keys or database address. Nothing is unpacked to disk, imported, built or run. It has the
   same user and network as the worker, so it limits accidents and floods and is not a sandbox.
4. **Worker to ClamAV.** The file goes to a separate container without our keys.
5. **Worker to OSV.** Names and versions of packages only, and only when it is switched on.

## Threats

| Threat | Protection |
| --- | --- |
| Someone reads or changes another team's file | Access is asked by project each time. Unknown and foreign files give the same 404 |
| A file ID or an old link is used to download | No route takes a file ID for a download. Person 1 decides by version, person and moment |
| Paths, links or devices that reach outside | Refused, and nothing is ever written under a name from an archive |
| Decompression bombs, many files, endless headers | Limits on size, ratio, number and time while reading. The reading process is stopped from outside, and has less memory than the container |
| Content that our reader does not see but the customer's does | Refused: gaps, content in folders, two directories or ends, different names, sizes or checksums in headers, data after the end |
| A file that stops the worker | A claim ends after 20 minutes, and after 5 attempts the file is given up as `error` |
| A stored file is exchanged | Its SHA-256 is compared at the scan, before a build and at each download, on the open file that is sent. The checksum is part of its key, so nothing is written over it |
| Code in a build lies about its result | Only our steps count, the host's view comes first, and anything odd is `error` |
| A machine outlives its run | Our own deadline, removal that is repeated until it worked, and a search for machines without a run |
| Something that isolates nothing is used as a sandbox | An adapter names its isolation, and a test double is refused outside of tests |
| A scanner is down, old or not set up | The result is `error`. Person 1's API then refuses the publication |
| Two workers, repeated events, late reports | One claim, a run number, and `reported_at` as the time of the change |
| Secrets reach logs, results or the AI | Findings name rule, file and line. The extract exists only for passed files |
| Slow patterns on long lines | Blocks of at most 4000 characters |
| Packages with false names steer requests | Names are checked, and only sent as JSON to one configured address without redirects |
| Uploads fill the disk | Limits per file, per project, and per person at the same time, and a reserve on the disk. **There is no limit for one person over many projects** |

## What remains

- No isolated machine, so what the code does when it runs is unknown. The control of builds was tested with made-up machines only.
- The local storage has no encryption and no copies. It is for development, and shared environments refuse it.
- Someone with access to both database and storage can change a file and its checksum. Person 1's copy of the checksum still differs.
- The scan does not know new malware, and the rules can be avoided by someone who reads them.
