# Database

PostgreSQL schema files — `database-manager` bootstraps a fresh database from this directory and the `database-migrator` container applies it as pg-schema-diff migrations.

## No migration path for dropped enum values

Postgres cannot drop an enum value, and pg-schema-diff plans a removed value as `DROP TYPE` + `CREATE TYPE`, which fails while a table still uses the type. Schema changes that remove enum values therefore require rebuilding the database from this directory — no migration path exists.

## Migration hazards

The migrator always runs with `HAS_UNTRACKABLE_DEPENDENCIES` alone, so adding a table or changing grants against an existing database aborts at the `AUTHZ_UPDATE` gate until an operator runs `uv run migrate --allow-hazard AUTHZ_UPDATE`; a drift-free re-up plans zero authz statements and passes untouched.
