# deploy/

The score tier: one authored description per service, compiled into two renderings — the
Docker compose artifacts under `deploy/generated/compose/` and the Kubernetes manifest
`deploy/generated/k8s/manifests.yaml`.

## Generate

This checkout carries ignored dirt under the allowlist (`__pycache__`, `build/`,
`egg-info/`, the vendored deep-image-retrieval `.venv`), and dirt hashes: a regeneration
run from this tree mints tags only this machine can reproduce, and CI's
`generate-score --check` (clean checkout) fails against them. Regenerate for commit from
a clean clone of the branch tip (`git clone --branch <branch> . /tmp/clean && cd /tmp/clean`,
run the verb there, copy `deploy/generated/**` back); a regeneration run from the dirty
tree is for local `up` only — its tags name daemon-local bits.

## Deploy: Docker

The `tree-<sha>` image tags `up` resolves the compose slots into must exist before it
runs — the working-tree shas can name tags that have never been built or pushed, and the
pull fails with `not found`. Build the missing services first (`uv run boatyard build
--targets api`).

## Deploy: Kubernetes

On the real cluster Argo CD applies the k8s artifact (see the infra repo). Against a
local cluster (k3d), generate with `--local`: it selects the `local-path` storage class
and writes to the gitignored `deploy/generated/k8s/manifests.local.yaml` — `local-path`
reaching the real cluster leaves the Postgres and SeaweedFS volumes unbindable on the
next rebuild. Create the cluster with
`k3d cluster create score-poc --no-lb --k3s-arg "--disable=traefik@server:0"`. Install KEDA
next — the operator is cluster tier (infra's Pulumi release on the real cluster; nothing
rides the artifact): `kubectl apply -f https://github.com/kedacore/keda/releases/download/v2.20.2/keda-2.20.2-core.yaml`
— without its CRDs the artifact's ScaledObject does not apply, and without the operator
the reconstructor sits at zero replicas.

k3d pulls through Docker Hub, whose unauthenticated rate limit is low enough to fail a
cold cluster; preload slow images with `docker save <image> | docker exec -i
k3d-score-poc-server-0 ctr -n k8s.io images import -`.

## Constraints

- **Keycloak realm.** The optional `SEED_TEST_USERS` pairs are create-or-updated by the
  configurator with `firstName`/`lastName`/`email` populated — a fresh 26.8.1 realm's
  default profile requires all three, or the first direct grant fails.
  KeycloakRealmImport cannot resolve slots.
- **Loki chart.** The chart validator still demands a structured `schema_config`, which
  is why the config override in `values/loki.yaml` rides `structuredConfig` rather than
  the `loki.config` string.
- **Argo CD Jobs**: create/migrate/bucket Jobs carry `argocd.argoproj.io/hook: Sync` +
  `BeforeHookCreation` because a Job's spec.template is immutable — without the hook an
  image tag bump makes every later sync fail with "field is immutable".
- **KEDA.** Boatyard's built-in scale-to-zero template sets `spec.replicas: 0` on any
  Deployment whose workload declares the resource — Argo's selfHeal fights KEDA over that
  field unless the Application carries `ignoreDifferences` (infra-side config).
- **Score workload specs cannot carry runtime `${VAR}` slots** — score validates
  placeholders as dotted resource references. ngrok's domain cannot be a resource ref
  inside `command` either (score does not substitute there and `$$`-escapes the slot to a
  compose literal), so its command is a `/bin/sh -c` wrapper expanding `${NGROK_DOMAIN:-}`
  inside the container from the passthrough env.
- **Provisioner `manifests` values that carry quotes** (the KEDA trigger query's
  `'queued'`) must be manifest literals, never `{{ .State.x }}` templates: templated
  values render after the compile's yaml dump, where no escaping can apply.

## See also

- [`boatyard's `AGENTS.md`](https://github.com/outernet-foundation/boatyard/blob/main/AGENTS.md)
  — `generate-score` internals (placeholder expansion, bind inlining, determinism suite).
- `images/AGENTS.md` — the running stack.
