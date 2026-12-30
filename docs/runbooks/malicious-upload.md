# Malicious upload

Person 3 owns scanning and the sandbox. This covers the platform's side.

1. **Do not open or run the file.** Leave the original where it is, as evidence.
2. Stop distribution: decide the case with `suspend_project` (or `revoke_access` for one release), so customers cannot get it.
3. Tell Person 3. If the sandbox may have been escaped, stop the build workers and rotate every credential they could reach.
4. Find who downloaded it, from `artifact.downloaded` events for the project. The founders decide what to tell them.
5. Place a legal hold on the uploader's account if the matter may become legal: `POST /api/v1/admin/legal-holds`.
6. **Stale scanner signatures:** pause approvals until they are updated, then rescan what was approved meanwhile:
   `artifact-processing rescan --all`.
7. **`StoredFileChanged`:** someone or something changed a stored file. It was not sent. Compare its checksum with Person 1's record,
   restore the file from the backup, and find out who can write to the storage.
8. **`SandboxMachineLeftOver`:** a machine with uploaded code outlived its run. The worker removes it. Check at the provider that it is
   gone, and pause builds if it happens again.
