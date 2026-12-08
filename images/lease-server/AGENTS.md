# lease-server/

## What this is

The control-plane work queue for reconstruction jobs; the lifecycle state machine lives in `src/lease_server/routers/` (`leases.py`, `reconstructions.py`, `queue.py`).

## Constraints

- **PAUSED is excluded from every "holds no lease" set** — the reaper's stale filter, the fenced-write predicate, `/queue`'s `in_flight` — because a deliberately held row must never be reaped. Any new status filter must carry PAUSED through all of these.
- **The granted attempt is read from the claim UPDATE's `RETURNING`, never recomputed from the row object**: the ORM-synchronized row already carries the incremented value, so `row.lease_attempt + 1` in the response would double-increment and hand the worker an attempt the fence rejects.
- **The progress route issues a core `UPDATE` rather than ORM attribute mutation** precisely because SQLAlchemy skips no-op updates, and a diligently re-sent identical progress must still refresh the heartbeat.
- **The `REFUSAL_RESPONSE` wire model is declared `generate_examples=False`** — the example generator would embed a `LeaseRefusal` instance the OpenAPI spec dump (codegen) cannot serialize, and flipping it to `True` breaks the spec dump.

## See also

- `database/AGENTS.md` — no migration path for dropped enum values; the `reconstruction_status` enum cannot lose values.
- The wire contract lives in the OpenAPI schema and the generated client under `packages/generated/python/lease-server-client/`.
