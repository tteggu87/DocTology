# Repository guidance

Read [current state](docs/CURRENT_STATE.md) for the public contract.

- **Fast path** covers local fixes that preserve contracts, entrypoints, and architecture. Run `python3 -B -m unittest discover -s tests -v` and keep edits to the affected implementation and tests.
- **Full gate** applies to structural or contract changes. Synchronize the affected canonical docs and use the bundled validator's finalization checks.
