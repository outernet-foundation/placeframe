# Workflow Conventions

The YAML is the description. github-actions-toolkit's `AGENTS.md` defines the full consumer contract for every `uses:` call in this directory.

- The `release-${{ github.ref }}` concurrency group has NO cancel — the queue is the policy. The `main` group is the release mutex. Serialization makes the CalVer count-and-cut and the `dev-*` sweep safe.
- Every `uses:` ref to `outernet-foundation/github-actions-toolkit` is a full 40-hex SHA. All the refs are the same SHA. `lint-workflows` enforces these constraints.
- `NUGET_USER` is a repository-level secret, never org-level. An org-level `NUGET_USER` resolves in every repo its visibility covers, so the composite's `env.NUGET_USER != ''` gate opens and the NuGet login runs in every covered repo's release workflow — including repos that skip the login by shipping without the secret.
- The secrets context is never available inside composite actions, so the workflow maps the secrets context once in workflow-level `env`. The composite's NuGet login gates on the env's presence.
- Never rename `release.yml`: the npm and nuget trusted publishers are bound to the filename.
- The PyPI/npm/nuget publishers are all environment-less, matching the jobs.
