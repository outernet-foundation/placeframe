# deploy/

The score tier: one authored description per service. `generate-score` compiles the descriptions into two renderings — the Docker compose artifacts under `deploy/generated/compose/` and the Kubernetes manifest `deploy/generated/k8s/manifests.yaml`.

## Generate

- This checkout contains ignored dirt under the allowlist (`__pycache__`, `build/`, `egg-info/`, the vendored deep-image-retrieval `.venv`). The dirt contributes to the hashes.
- A regeneration run from this tree creates tags that only this machine can reproduce. CI's `generate-score --check` (clean checkout) fails against those tags.
- Regenerate for commit from a clean clone of the branch tip (`git clone --branch <branch> . /tmp/clean && cd /tmp/clean`, run the verb in `/tmp/clean`, copy `deploy/generated/**` back to this checkout).
- A regeneration run from the dirty tree is for local `up` only. The run's tags name daemon-local bits.

## Deploy: Docker

- `up` resolves the compose slots into `tree-<sha>` image tags. Those tags must exist before `up` runs. The working-tree shas can name tags that have never been built or pushed. In that case, the pull fails with `not found`.
- Build the missing services first (`uv run boatyard build --targets api`).

## Deploy: Kubernetes

- On the real cluster, Argo CD applies the k8s artifact (see the infra repo).
- Against a local cluster (k3d), generate with `--local`: the `--local` flag selects the `local-path` storage class and writes to the gitignored `deploy/generated/k8s/manifests.local.yaml`.
- If `local-path` reaches the real cluster, the Postgres and SeaweedFS volumes become unbindable on the next rebuild.
- Create the cluster with `k3d cluster create score-poc --no-lb --k3s-arg "--disable=traefik@server:0"`.
- Install KEDA next — the operator is cluster tier (infra's Pulumi release on the real cluster; the operator is not part of the artifact): `kubectl apply -f https://github.com/kedacore/keda/releases/download/v2.20.2/keda-2.20.2-core.yaml`.
- Without KEDA's CRDs the artifact's ScaledObject does not apply. Without the operator the reconstructor remains at zero replicas.
- k3d pulls through Docker Hub. Docker Hub's unauthenticated rate limit is low enough to fail a cold cluster. Preload slow images with `docker save <image> | docker exec -i k3d-score-poc-server-0 ctr -n k8s.io images import -`.

## Constraints

- **Keycloak realm.** The configurator create-or-updates the optional `SEED_TEST_USERS` pairs with `firstName`/`lastName`/`email` populated. A fresh 26.8.1 realm's default profile requires all three. Otherwise the first direct grant fails.
- `KeycloakRealmImport` cannot resolve slots.
- **Loki chart.** The chart validator still demands a structured `schema_config`. That demand is why the config override in `values/loki.yaml` uses `structuredConfig` rather than the `loki.config` string.
- **Argo CD Jobs**: create/migrate/bucket Jobs carry `argocd.argoproj.io/hook: Sync` + `BeforeHookCreation` because a Job's spec.template is immutable. Without the hook, an image tag bump makes every later sync fail with "field is immutable".
- **KEDA.** Boatyard's built-in scale-to-zero template sets `spec.replicas: 0` on any Deployment whose workload declares the resource. Argo's selfHeal conflicts with KEDA over the `spec.replicas` field unless the Application carries `ignoreDifferences` (infra-side config).
- **Score workload specs cannot carry runtime `${VAR}` slots**. Score validates placeholders as dotted resource references.
- ngrok's domain cannot be a resource ref inside `command` either (score does not substitute inside `command` and `$$`-escapes the slot to a compose literal), so ngrok's command is a `/bin/sh -c` wrapper. The wrapper expands `${NGROK_DOMAIN:-}` inside the container from the passthrough env.
- **Provisioner `manifests` values that carry quotes** (the KEDA trigger query's `'queued'`) must be manifest literals, never `{{ .State.x }}` templates. Templated values render after the compile's yaml dump. At that point no escaping can apply.

## See also

- [boatyard's `AGENTS.md`](https://github.com/outernet-foundation/boatyard/blob/main/AGENTS.md) — `generate-score` internals (placeholder expansion, bind inlining, determinism suite).
- `images/AGENTS.md` — the server-side stack.
