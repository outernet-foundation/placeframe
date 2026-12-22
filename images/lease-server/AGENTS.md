# lease-server/

## What this is

The control-plane work queue for reconstruction jobs. The lifecycle state machine is implemented in `src/lease_server/routers/` (`leases.py`, `reconstructions.py`, `queue.py`).

## Constraints

- **PAUSED rows are excluded from every "holds no lease" filter** — the reaper's stale filter, the fenced-write predicate, `/queue`'s `in_flight` — because the reaper must never reap a deliberately held row. Each filter negates a status tuple that includes PAUSED (`NON_WORKING_STATUSES` in `leases.py`; `NON_ACTIVE_STATUSES` in `queue.py` — two separately-defined tuples that must stay in sync). Any new status filter must include the PAUSED status in the tuple the filter negates, so the filter never selects a PAUSED row.
- **The granted attempt is read from the claim UPDATE's `RETURNING`, never recomputed from the row object**: the ORM-synchronized row already carries the incremented value. `row.lease_attempt + 1` in the response would therefore double-increment and hand the worker an attempt the fence rejects.
- **The progress route issues a core `UPDATE` rather than ORM attribute mutation** precisely because SQLAlchemy skips no-op updates. A diligently re-sent identical progress must still refresh the heartbeat.
- **The `REFUSAL_RESPONSE` wire model is declared `generate_examples=False`** — the example generator would embed a `LeaseRefusal` instance the OpenAPI spec dump (codegen) cannot serialize. Setting `generate_examples` to `True` breaks the spec dump.

## See also

- `database/AGENTS.md` — no migration path for dropped enum values; the `reconstruction_status` enum cannot lose values.
- The wire contract is defined in the OpenAPI schema and the generated client under `packages/generated/python/lease-server-client/`.
