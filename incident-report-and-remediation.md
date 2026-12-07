# publish-compose failure on job-lifecycle-redux: incident report and remediation proposal

## Incident

The first CI run of PR #182 (Job lifecycle redux, `job-lifecycle-redux` → `dev`, head `c2e1f81e42c987233436de8525e34ca165989ed2`, run 47591933925, 2026-12-06) failed one leg: `build-docker / publish-compose` (job 145902868418). Every other leg passed — mirror-images, preflight, compile-check-unity, all three docker build legs — and `release-pr-builds` skipped as its dependent. The placeframe-capture-tool repin PR (#25) ran fully green in parallel; the failure is confined to placeframe's compose publishing.

The job publishes the seam bundles sequentially; auth-keycloak completed, and the job died loading core-cuda:

```
failed to load compose file /home/runner/work/placeframe/placeframe/stack/generated/compose/compose.core-cuda.yaml: decoding failed due to the following error(s):
'services[localizer].deploy.replicas' strconv.Atoi: parsing "${GPU_SLOTS:?GPU_SLOTS must be set in boatyard.values.yaml}": invalid syntax
'services[reconstructor].deploy.replicas' strconv.Atoi: parsing "${GPU_SLOTS:?GPU_SLOTS must be set in boatyard.values.yaml}": invalid syntax
```

core-rocm and any remaining bundles were never attempted.

## Regression window

- placeframe `d0b4d327` — adds `boatyard/replicas: "${GPU_SLOTS:?…}"` to `stack/score/localizer.yaml` and `reconstructor.yaml`. The no-default is deliberate: the instance pool is created from it at `up`, and the `GPU_CONTENDED` migration mapping depends on the operator choosing a value (`boatyard.values.sample.yml` documents the refusal).
- boatyard `2b4d59f` — the score patch template rides the marker as the `boatyard/replicas` service label (score-compose's typed output model refuses a non-int `replicas`), and boatyard's post-generation pass materializes the label into `deploy.replicas` in the compose artifact.
- placeframe `a76f0557` ("Run generate-score") — bakes the templated `deploy.replicas` into the committed artifacts.
- boatyard `7e07940` (pinned here by `dd57329e`) — publish stubs unresolved vars with `0` so interpolated typed fields cast cleanly. The fix protects the interpolating pass of `docker compose publish`, but not the pass that fails (below).

This is the branch's first CI run; nothing on `dev` regressed.

## Root cause

Reproduced locally against both compose implementations — the plugin v5.1.3 and boatyard's pinned standalone v5.6.1 — with identical behavior:

| Experiment | Result |
| --- | --- |
| `publish`, empty environment | interpolation error, the designed refusal: `required variable GPU_SLOTS is missing a value: GPU_SLOTS must be set in boatyard.values.yaml` |
| `publish`, every unresolved var stubbed to `0` (boatyard's exact stub set, per `src/boatyard/verbs/publish.py`) | the runner's failure verbatim: decode error, `strconv.Atoi` on the raw template |
| previous, with `${GPU_SLOTS:?…}` rewritten to plain `${GPU_SLOTS}` | identical decode failure on the raw template |
| the auth-keycloak bundle (templates in string slots only) | published green in the same CI job |

Four facts follow:

1. `docker compose publish`'s bundle encoder requires typed scalars (`deploy.replicas`) to be literal in the file. Its decode reads the file without interpolation, so no environment value — stub or real — can reach the typed field.
2. String-typed slots may carry `${VAR}` templates; they decode as literal strings and publish fine.
3. An interpolating pass runs first, which is why the empty-environment case surfaces the designed refusal. boatyard's env stubs satisfy that pass — which is exactly why the runner saw the opaque `strconv.Atoi` decode error instead of the designed message.
4. `GPU_SLOTS` is the first values-knob whose destination is a typed field; every other knob (`S3_SECRET_KEY`, `PUBLIC_URL`, …) lands in a string slot and publishes. Neither the `:?` syntax nor the missing environment is implicated.

The design tension in one sentence: a published compose bundle must be schema-valid without interpolation, but the GPU-slot knob is deliberately unfinalized (no default, values-resolved at `up`) — and `deploy.replicas` was made to carry deploy-time variance, which neither compose's file schema (typed) nor its publish encoder (literal-only decode) supports. Docker's own architecture puts deploy-time replica counts in up-time mechanisms (`--scale`, override documents) and treats `deploy.replicas` as a static file declaration.

```
stack/score/*.yaml ──generate-score──▶ stack/generated/compose/*.yaml ──publish──▶ ghcr bundle
  boatyard/replicas label: ${GPU_SLOTS:?…}   string slot  ✓ decodes, publishes
  deploy.replicas:          ${GPU_SLOTS:?…}   typed slot   ✗ decode fails, Atoi on the template

deployment (unchanged, works): boatyard up = values → env file + override document → docker compose up
```

## Options considered

- **A — single carrier, string slot** (proposed): drop the `deploy.replicas` materialization; the `boatyard/replicas` label is the knob's only home, and `boatyard up` resolves it into its existing per-bundle override document. The published bundle carries the label template, a valid string. Nothing real is lost: bare `docker compose up` on a bundle is already contractually dead (the repo forbids it, and every env slot in the bundle is templated anyway, so a bare up can never resolve).
- **B — bake a literal at publish time**: the publish bake substitutes a numeric placeholder textually into typed slots. Mechanically sufficient, but the published artifact diverges from the repo's render and carries an inert wrong number; safe only while nothing consumes bundles, a lie the moment a consumer appears.
- **C — publish raw bytes, not a docker bundle**: push the YAML as a plain OCI artifact with `crane` (already in the toolchain) so no compose loader ever decodes it. The only option that serves a future checkout-less deployer end-to-end; leaves docker's compose-bundle ecosystem, which nothing uses today. Choosing C now would be forecasting that consumer.
- **D — give `GPU_SLOTS` a default**: rejected twice over. The no-default refusal is load-bearing by design, and mechanically a `:-` template in a typed field is still a template — it fails the encoder identically.

The choice among A/B/C turns on who the published bundles are for — a consumer question the current system leaves unspecified (nothing consumes them today). A is correct in the world as it exists; B only in a bundles-are-snapshots world; C only if a checkout-less deployer becomes a real requirement.

## Proposed remediation (Option A)

The invariant: the committed/published artifact carries the knob only in the string label; `deploy.replicas` is written only into `up`'s ephemeral override document, resolved from values at run time. Line numbers are from boatyard `7e07940d` and placeframe `c2e1f81e`. Nothing in this section has been applied.

### boatyard

**`src/boatyard/score_compose.py:213-224`** — delete the post-generation pass:

```python
        # Materialize the replicas marker label into deploy.replicas: score-compose's
        # typed output model refuses a non-int replicas value, so the label carries the
        # marker and compose's own interpolation enforces the unset slot at up
        for service in document.services.values():
            marker = (service.labels or {}).get(REPLICAS_ANNOTATION)
            if marker is None:
                continue
            if service.deploy is None:
                service.deploy = ComposeDeploy()
            service.deploy.replicas = marker
```

`ComposeDeploy` (lines 131-135) becomes dead and goes with it — the service model's `extra="allow"` passes authored `deploy:` stanzas through regardless. The `score_patch_templates/replicas.tpl` header comment's sentence about the post-pass is rewritten to name the override-document resolution instead. The label emission itself (the template) stays.

**`src/boatyard/resolve.py:43-54`** — `BundleProject` gains `replica_markers: dict[str, str]`, populated where `services`/`held_services` are adopted (lines 181-219) by reading each service's `labels["boatyard/replicas"]` from the same compose parse.

**`src/boatyard/verbs/up.py:219-249`** — `render_override_document` gains the resolved count per marked service (signature gains `plan.env`; the call site at lines 127-131 passes it), inside the per-service loop after the ports block:

```python
        marker = bundle.replica_markers.get(service_name)
        if marker is not None:
            lines.append("    deploy:")
            lines.append(f"      replicas: {resolve_replica_marker(marker, plan.env)}")
```

`resolve_replica_marker` substitutes `${GPU_SLOTS}` / `${GPU_SLOTS:?msg}` against `plan.env` — the same values dict that writes the per-run env file — and raises the marker's own message when absent. The refusal therefore still fires at `up` twice: once from this resolution, once from compose interpolating the label from the env file in the same invocation (both empirically produce the designed message).

Boatyard's commit carries the flipped `tests/test_score_generate.py` assertions (label present, `deploy.replicas` absent), a new test for the override resolution (resolved count, missing-value refusal), and a publish test asserting a replicas-marker compose survives the publish stubs.

### placeframe

- **`scripts/tests/test_score_compose_generation.py:118-126`** — drop the `service["deploy"]["replicas"] == GPU_SLOTS_MARKER` assertion; keep the label assertion; add `assert service.get("deploy", {}).get("replicas") is None`. Committed as code.
- **`stack/score/localizer.yaml` / `reconstructor.yaml`** — no change; the authored annotation stays as-is. The k8s artifact is untouched (its twin consumes nothing by design).
- **`stack/generated/compose/compose.core-cuda.yaml`** — the regen removes exactly two lines: `replicas: ${GPU_SLOTS:?…}` under the reconstructor stanza's `deploy:` (line 105) and under the localizer's (line 140). The annotation and label lines (100/103 and 135/138) stay. `compose.core-rocm.yaml` mirrors (105, 142). Committed as canonical `Run generate-score`.
- **`stack/AGENTS.md`** — the bullet "The GPU instance pool size rides `boatyard/replicas`…" rewrites its mechanism sentence ("boatyard's post-generation pass materializes the label into `deploy.replicas` in the compose artifact" → the up-time override document). Committed as its own prose commit.
- **boatyard repin** — `scripts/pyproject.toml` git ref + `uv.lock`, the `dd57329e` pattern, landing last since it points at the new boatyard SHA.

Order: boatyard fix first, then the placeframe test commit, the AGENTS.md prose commit, the `Run generate-score` regen (from a clean clone of the branch tip, per the score-tier regeneration rule), and the repin. Regeneration from a dirty tree mints machine-local tree tags and fails CI's `generate-score --check`.

### Verification

- Before/after local repro (no registry contact — the load fails first): export every unresolved var to `0` and run `docker compose -f stack/generated/compose/compose.core-cuda.yaml publish <any-reference> --yes`. Before the fix: the `strconv.Atoi` decode error. After: the load succeeds and the command proceeds to (auth) failure.
- `uv run boatyard up` with `GPU_SLOTS` absent from `boatyard.values.yaml` still refuses with the designed message; with it set, the materialized override document carries `deploy.replicas: <N>` and the pool comes up at N.
- CI: the `publish-compose` leg publishes all four bundles; `release-pr-builds` un-skips; `generate-score --check` stays green against the regenerated artifacts.

## Out of scope

Options B and C remain available if the bundle-consumer question later resolves differently (snapshots-only, or a checkout-less deployer). The `boatyard.values.sample.yml` GPU_SLOTS documentation, the gpu-orchestrator's live-tunable knobs, and the k8s twin's KEDA activation are all unchanged by this proposal.
