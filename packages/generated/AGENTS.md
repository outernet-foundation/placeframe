# packages/generated/

- **Do not hand-edit anything in this directory**. Every file in this directory is generated from upstream sources. The next codegen run overwrites every file.
- The pipeline ordering constraints are stated in the root `AGENTS.md`.
- Pass `--no-cache` to force regeneration when only the templates changed (the spec-unchanged short-circuit is implemented in `_dump_openapi_spec`).
- The zed-capture spec dump needs `CODEGEN=1 ZED_BOX_ID=codegen` in the environment.
- If something in this directory looks wrong, fix the source — the OpenAPI spec (in the relevant `images/<service>/` or `workloads/`), the SQL schema (`database/*.sql`), or the openapi-generator template patches in `build/openapi-generator/templates-patches/<lang>/`.
