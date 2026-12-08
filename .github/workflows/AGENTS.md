# Workflow Conventions

The YAML is the description; github-actions-toolkit's `AGENTS.md` owns the full consumer contract for every `uses:` call here.

- The `release-${{ github.ref }}` concurrency group has NO cancel — the queue is the policy: the `main` group is the release mutex, and serialization makes the CalVer count-and-cut and the `dev-*` sweep safe.
- Every `uses:` ref to `outernet-foundation/github-actions-toolkit` is a full 40-hex SHA, all of them the same SHA, enforced by `lint-workflows`.
- `NUGET_USER` is a per-repo secret (never org-level — org secrets are fleet-visible and would switch the login on everywhere); the secrets context never crosses into composite-land, so it is mapped once in workflow-level `env` — the composite's NuGet login gates on its presence.
- `release.yml` must never be renamed: the npm and nuget trusted publishers are bound to the filename. PyPI/npm/nuget publishers are all environment-less, matching the jobs.
