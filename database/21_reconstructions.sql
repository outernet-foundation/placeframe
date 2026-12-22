CREATE TYPE reconstruction_status AS ENUM (
  'queued',
  'working',
  'succeeded',
  'failed',
  'paused'
);

CREATE TYPE reconstruction_phase AS ENUM (
  'canonicalizing_images',
  'extracting_features',
  'training_opq_matrix',
  'training_product_quantizer',
  'matching_features',
  'verifying_geometry',
  'reconstructing',
  'resuming'
);

CREATE TABLE reconstructions(
  tenant_id uuid
    NOT NULL
    REFERENCES auth.tenants(id)
    ON DELETE RESTRICT
    DEFAULT current_tenant(),
  created_at timestamptz
    NOT NULL
    DEFAULT now(),
  updated_at timestamptz
    NOT NULL
    DEFAULT now(),
  capture_session_id uuid
    NOT NULL
    REFERENCES capture_sessions(id)
    ON DELETE RESTRICT,
  status reconstruction_status
    NOT NULL
    DEFAULT 'queued',
  phase reconstruction_phase,
  error text,
  progress_current integer,
  progress_total integer,
  progress_attempt integer,

  error_count integer
    NOT NULL
    DEFAULT 0,

  lease_attempt integer
    NOT NULL
    DEFAULT 0,
  lease_heartbeat_at timestamptz,

  manifest jsonb NOT NULL,
  manifest_version smallint NOT NULL,

  id uuid
    PRIMARY KEY
    DEFAULT uuid_generate_v4()
);

ALTER TABLE reconstructions ENABLE ROW LEVEL SECURITY;

CREATE POLICY reconstructions_rls_policy ON reconstructions
  FOR ALL
    USING (tenant_id = current_tenant())
    WITH CHECK (tenant_id = current_tenant());

-- Allow orchestrator role to bypass RLS for all operations
CREATE POLICY reconstructions_orchestrator_rls_policy ON reconstructions
  FOR ALL
    TO placeframe_orchestration_user
    USING (true)
    WITH CHECK (true);

CREATE TRIGGER reconstructions_touch_updated_at_trigger
  BEFORE UPDATE ON reconstructions
  FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
