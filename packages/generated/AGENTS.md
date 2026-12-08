# packages/generated/

**Do not hand-edit anything in this directory.** Every file here is generated from upstream sources and gets overwritten on the next codegen run. The pipeline ordering constraints live in the root `AGENTS.md`; two gotchas not stated there: pass `--no-cache` to force regeneration when only the templates changed (the spec-unchanged short-circuit lives in `_dump_openapi_spec`), and the zed-capture spec dump needs `CODEGEN=1 ZED_BOX_ID=codegen` in the environment.

If something here looks wrong, fix the source — the OpenAPI spec (in the relevant `images/<service>/` or `workloads/`), the SQL schema (`database/*.sql`), or the openapi-generator template patches in `build/openapi-generator/templates-patches/<lang>/`.
