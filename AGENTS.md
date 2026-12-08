# Repository guidance

This repository uses the root `/workspace/AGENTS.md` instructions. Use the narrower guidance below for project-local work.

## Temporary files, caches and disposable tests

The canonical temporary root for this repository is `<project-temp-base>/umcp`.

* Local development on the Piclaw host uses `/workspace/tmp/umcp` when that path is writable.
* CI prefers `RUNNER_TEMP`, then the inherited `TMPDIR`, then the platform temporary directory.
* Local development elsewhere prefers the inherited `TMPDIR`, then the platform temporary directory.
* `PROJECT_TMP_BASE=/absolute/base` selects `/absolute/base/umcp`.
* `PROJECT_TMP_ROOT=/absolute/path/umcp` is the compatibility override. If both overrides exist, they must select the same root.
* Relative or unusable overrides are errors. No command may silently fall back to an unrelated top-level directory.

Run `scripts/project_tmp.py` through `make`; it validates the root. `Makefile` exports the resolved value as `PROJECT_TMP_ROOT`, and routes `TMPDIR`, `TMP`, `TEMP`, `PYTHONPYCACHEPREFIX`, `PIP_CACHE_DIR`, `UV_CACHE_DIR`, coverage files and pytest scratch beneath it.

Use this layout:

```text
cache/
  pip/
  pycache/
  specs/
  uv/
build/
tests/
logs/
runs/<purpose>/<run-id>/
```

Tests must keep filesystem mutations in their `tmp_path` beneath the resolved test root. Do not put disposable output in `tests/`, `docs/`, `examples/`, evidence directories or random top-level `/tmp` paths. `make clean` removes only named disposable children of this repository's root, plus standard source-tree caches. Preserve source, installed dependencies and intentional release files.

Raw profiles, matching binaries, traces and disposable run logs are retained only while they are being analysed. Delete them at the next safe boundary. Keep concise before/after measurements in the final report, documentation or commit message.

## OpenAPI implementation

Keep `umcp_openapi.py` API-agnostic. Put API-specific converters or subclasses in separate modules and examples. `OpenAPIMCPServer` and `AsyncOpenAPIMCPServer` must stay in sync for discovery, prompts, validation and request handling. The standard-library path must work without PyYAML; YAML loading is the `yaml` optional dependency.

Progressive disclosure is the default. Any full-disclosure mode must remain explicit. Generated search vocabulary comes from the loaded schema and converter output; do not add Proxmox or Portainer word lists to the core searcher.
