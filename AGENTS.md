# Agent instructions

## Scope and documentation

- Do not update `README.md` unless the user explicitly directs you to do so. Keep it unchanged during routine code, documentation, dependency and release work, including when other guidance calls for keeping documentation consistent.
- Read `CONTRIBUTING.md` before making changes; it defines development, validation, dependency and release requirements.
- User and developer guides live in the separate GitHub Wiki. Follow the documentation workflow in `CONTRIBUTING.md` when a task requires those changes; keep duplicate guides and generated Wiki snapshots out of this repository.
- Preserve unrelated local changes and keep each change focused on the requested task.

## Implementation and validation

- Read `SECURITY.md` before changing credential handling, discovery, pairing, recovery, storage or diagnostics. Preserve its identity, permission, persistence and privacy guarantees.
- Add meaningful behavioural tests for runtime changes and retain the coverage requirements in `CONTRIBUTING.md` without exclusions or suppressions.
- Run `sh scripts/validate.sh` before submitting changes. Use the focused checks documented in `CONTRIBUTING.md` while developing.
- Report the checks actually run and any failures or unavailable prerequisites. Keep local validation, hosted CI, publication, installation and real-device verification distinct.

## Private data and live systems

- Use generated disposable identities and documentation-only endpoints in tests and examples. Keep real credentials, identifiers, addresses, exports, logs and private diagnostics out of source, artifacts and tool output.
- Ordinary development uses offline tests and synthetic fixtures. Live Home Assistant/HomePod access, real keychains or backups, signing and host security changes require separate explicit user direction and the applicable workflows in `CONTRIBUTING.md` and `SECURITY.md`.

## Repository map and coding conventions

- Read the Architecture page linked from CONTRIBUTING.md before cross-cutting work. Runtime code lives in custom_components/homepod_sensor_link/, regression tests in tests/, validation tools in scripts/ and pinned environments in devtools/.
- Follow existing Home Assistant patterns and use specific exceptions. Keep I/O asynchronous and drain blocking file operations in the executor. Preserve cancellation, cleanup and fresh authentication boundaries.
- Use typed interfaces, lazy logging and Ruff formatting. Never include raw exceptions or payloads in diagnostics.
- Test observable HA behaviour, failure paths and teardown with synthetic fixtures. Preserve the recovery, discovery and performance invariants in CONTRIBUTING.md.
- Change strings.json and translations/en.json together. Check services.yaml when changing an action. Record user-visible changes under Unreleased.

## Pull requests

1. Inspect git status and the diff against the intended base. Preserve unrelated work. Stage named paths and review the staged diff.
2. Run focused checks from CONTRIBUTING.md during development, then the complete gate on final changes. Report exact commands and evidence gaps.
3. Use a focused imperative commit subject. When submission is requested, check for an existing PR for the branch before creating one.
4. Complete the repository PR template with sanitised evidence and rollback considerations. Verify the base, head and hosted checks after submission.
5. Keep merging, tagging, publication, deployment and device access separate from PR submission.
