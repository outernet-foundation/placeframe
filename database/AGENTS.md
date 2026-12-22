# Database

PostgreSQL schema files. `database-manager` bootstraps a fresh database from this directory. The `database-migrator` container applies the schema as pg-schema-diff migrations.

## Bootstrap

- Cluster-scope setup runs first, connected to the target database, from `images/database-manager/src/sql/configure_cluster.template.sql`: roles, database-level grants, extensions, ownership.
- Roles come from `database-manager`, which runs first.
- The cluster template installs extensions as admin. postgis is not a trusted extension, so the owner cannot create postgis. This directory's `00_extensions.sql` no-ops over the extensions.
- Hardening runs after the bootstrap, from `images/database-manager/src/sql/harden_schemas.template.sql`, once this directory has created the schemas.

## No migration path for dropped enum values

- Postgres cannot drop an enum value. pg-schema-diff plans a removed value as `DROP TYPE` + `CREATE TYPE`. That plan fails while a table still uses the type.
- Schema changes that remove enum values require rebuilding the database from this directory.

## Migration hazards

- The migrator always runs with `HAS_UNTRACKABLE_DEPENDENCIES` alone. Adding a table or changing grants against an existing database therefore aborts at the `AUTHZ_UPDATE` gate until an operator runs `uv run migrate --allow-hazard AUTHZ_UPDATE`.
- A drift-free re-up plans zero statements. pg-schema-diff prints `Schema matches expected. No plan generated`, exits 0, and applies no statements.

## Grants placement

- Grants use `ON ALL TABLES`, never `ALTER DEFAULT PRIVILEGES`. pg-schema-diff ignores default ACLs, so default-ACL grants would never leave pg-schema-diff's shadow database.
- The `99_` prefix sorts after every table file, covering future tables.
- Schema usage and function-EXECUTE grants are invisible to pg-schema-diff (pg-schema-diff tracks tables only), so the grants cannot be placed in this directory. The grants run in `harden_schemas.template.sql` after the bootstrap.
