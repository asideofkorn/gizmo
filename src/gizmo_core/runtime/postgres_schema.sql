CREATE TABLE IF NOT EXISTS gizmo_pg_migrations (checksum text PRIMARY KEY CHECK(length(checksum)=64), applied_at timestamptz NOT NULL DEFAULT clock_timestamp());
-- Local operational schema v1. Each state publication and outbox position is
-- allocated under the same workspace row lock; sequence order is commit order.
CREATE TABLE IF NOT EXISTS gizmo_pg_schema (version integer PRIMARY KEY CHECK (version = 1));
INSERT INTO gizmo_pg_schema VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS gizmo_pg_workspaces (
 workspace text PRIMARY KEY, seq bigint NOT NULL DEFAULT 0 CHECK (seq >= 0));
CREATE TABLE IF NOT EXISTS gizmo_pg_revisions (
 workspace text NOT NULL REFERENCES gizmo_pg_workspaces, scope text NOT NULL CHECK (scope IN ('core','evolution','work')),
 revision text NOT NULL CHECK (revision LIKE 'pg:%'), seq bigint NOT NULL CHECK (seq >= 0), parent text,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY (workspace,revision), UNIQUE (workspace,scope,seq));
CREATE TABLE IF NOT EXISTS gizmo_pg_scopes (
 workspace text NOT NULL REFERENCES gizmo_pg_workspaces, scope text NOT NULL CHECK (scope IN ('core','evolution','work')),
 revision text NOT NULL, PRIMARY KEY (workspace,scope), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions);
CREATE TABLE IF NOT EXISTS gizmo_pg_records (
 workspace text NOT NULL, scope text NOT NULL, collection text NOT NULL, record_id text NOT NULL,
 kind text NOT NULL CHECK (kind IN ('input','entity','observation','task','claim','contract','candidate','repair','job','batch','source','withdrawal','identity','proposal','field','extension')),
 schema_version integer NOT NULL DEFAULT 1 CHECK(schema_version = 1), revision text NOT NULL,
 payload jsonb NOT NULL CHECK(jsonb_typeof(payload) = 'object'),
 status text, domain text, worker text, attempt integer CHECK(attempt >= 0), expires_at double precision,
 PRIMARY KEY(workspace,scope,collection,record_id), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions,
 CHECK(kind <> 'job' OR (status IN ('ready','claimed','blocked','complete','cancelled','awaiting_review','awaiting_apply') AND attempt IS NOT NULL)),
 CHECK(kind <> 'job' OR status <> 'claimed' OR (worker IS NOT NULL AND expires_at IS NOT NULL)));
CREATE INDEX IF NOT EXISTS gizmo_pg_ready ON gizmo_pg_records(workspace,scope,status,expires_at) WHERE kind='job';
CREATE UNIQUE INDEX IF NOT EXISTS gizmo_pg_active_batch ON gizmo_pg_records(workspace,scope,domain) WHERE kind='batch' AND status='active';
CREATE TABLE IF NOT EXISTS gizmo_pg_record_versions (
 workspace text NOT NULL, scope text NOT NULL, collection text NOT NULL, record_id text NOT NULL,
 revision text NOT NULL, seq bigint NOT NULL, payload jsonb,
 PRIMARY KEY(workspace,scope,collection,record_id,seq), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions,
 CHECK(payload IS NULL OR jsonb_typeof(payload)='object'));
CREATE TABLE IF NOT EXISTS gizmo_pg_files (
 workspace text NOT NULL, path text NOT NULL, revision text NOT NULL, seq bigint NOT NULL,
 content bytea, sha256 text, PRIMARY KEY(workspace,path,seq), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions,
 CHECK((content IS NULL AND sha256 IS NULL) OR (content IS NOT NULL AND length(sha256)=64)));
CREATE TABLE IF NOT EXISTS gizmo_pg_sources (
 workspace text NOT NULL, source_id text NOT NULL, path text, revision text NOT NULL,
 withdrawn boolean NOT NULL DEFAULT false, allowed_roles text[] NOT NULL DEFAULT ARRAY['operator','reader','proposer','reviewer'],
 coverage text, origin text, metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK(jsonb_typeof(metadata)='object'),
 PRIMARY KEY(workspace,source_id), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions);
CREATE INDEX IF NOT EXISTS gizmo_pg_source_path ON gizmo_pg_sources(workspace,path);
CREATE TABLE IF NOT EXISTS gizmo_pg_receipts (
 workspace text NOT NULL, scope text NOT NULL, operation_id text NOT NULL, fingerprint text NOT NULL CHECK(length(fingerprint)=64),
 revision text NOT NULL, parent text NOT NULL, result jsonb NOT NULL, withdrawn_by text,
 PRIMARY KEY(workspace,scope,operation_id), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions);
CREATE TABLE IF NOT EXISTS gizmo_pg_events (
 workspace text NOT NULL, seq bigint NOT NULL CHECK(seq>0), scope text NOT NULL,
 revision text NOT NULL, operation_id text NOT NULL, kind text NOT NULL DEFAULT 'publication',
 -- Metadata only: historical payloads live in authorization-filtered version tables.
 metadata jsonb NOT NULL CHECK(jsonb_typeof(metadata)='object'),
 PRIMARY KEY(workspace,seq), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions,
 UNIQUE(workspace,scope,operation_id));
CREATE TABLE IF NOT EXISTS gizmo_pg_subscribers (
 workspace text NOT NULL REFERENCES gizmo_pg_workspaces, subscriber text NOT NULL,
 position bigint NOT NULL DEFAULT 0 CHECK(position>=0), generation bigint NOT NULL DEFAULT 0 CHECK(generation>=0),
 owner text, lease_until timestamptz, PRIMARY KEY(workspace,subscriber));
CREATE TABLE IF NOT EXISTS gizmo_pg_deliveries (
 workspace text NOT NULL, subscriber text NOT NULL, seq bigint NOT NULL,
 processed_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(workspace,subscriber,seq),
 FOREIGN KEY(workspace,subscriber) REFERENCES gizmo_pg_subscribers,
 FOREIGN KEY(workspace,seq) REFERENCES gizmo_pg_events);
CREATE TABLE IF NOT EXISTS gizmo_pg_projections (
 workspace text NOT NULL, subscriber text NOT NULL, key text NOT NULL, payload jsonb NOT NULL,
 PRIMARY KEY(workspace,subscriber,key), FOREIGN KEY(workspace,subscriber) REFERENCES gizmo_pg_subscribers);
-- Row-level security is defense in depth for non-superuser runtime connections.
-- The application binds a workspace per connection and also uses explicit predicates.
DO $policy$
DECLARE item text;
BEGIN
 FOREACH item IN ARRAY ARRAY['workspaces','revisions','scopes','records','record_versions','files','sources','receipts','events','subscribers','deliveries','projections'] LOOP
  EXECUTE format('ALTER TABLE gizmo_pg_%I ENABLE ROW LEVEL SECURITY',item);
  EXECUTE format('ALTER TABLE gizmo_pg_%I FORCE ROW LEVEL SECURITY',item);
  IF NOT EXISTS (SELECT FROM pg_policies WHERE tablename='gizmo_pg_'||item AND policyname='workspace_isolation') THEN
   EXECUTE format('CREATE POLICY workspace_isolation ON gizmo_pg_%I USING (workspace = current_setting(''gizmo.workspace'',true)) WITH CHECK (workspace = current_setting(''gizmo.workspace'',true))',item);
  END IF;
 END LOOP;
END $policy$;
-- Stable coordination and version identities are constrained independently from
-- evolving payloads. These rows are published in the same transaction as records.
CREATE TABLE IF NOT EXISTS gizmo_pg_batches (
 workspace text NOT NULL, scope text NOT NULL, batch_id text NOT NULL, domain text NOT NULL,
 status text NOT NULL CHECK(status IN ('active','activated','promoted','no_model_gap','abandoned','complete')),
 revision text NOT NULL, PRIMARY KEY(workspace,scope,batch_id),
 FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions);
CREATE UNIQUE INDEX IF NOT EXISTS gizmo_pg_one_active_batch ON gizmo_pg_batches(workspace,scope,domain) WHERE status='active';
CREATE TABLE IF NOT EXISTS gizmo_pg_jobs (
 workspace text NOT NULL, scope text NOT NULL, job_id text NOT NULL, work_type text NOT NULL, spec_version integer NOT NULL CHECK(spec_version>0),
 batch_id text, status text NOT NULL CHECK(status IN ('ready','claimed','blocked','complete','cancelled','awaiting_review','awaiting_apply')),
 attempt integer NOT NULL CHECK(attempt>=0), worker text, lease_expires_at double precision, revision text NOT NULL,
 PRIMARY KEY(workspace,scope,job_id), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions,
 FOREIGN KEY(workspace,scope,batch_id) REFERENCES gizmo_pg_batches DEFERRABLE INITIALLY DEFERRED,
 CHECK(status<>'claimed' OR (attempt>0 AND worker IS NOT NULL AND lease_expires_at IS NOT NULL)));
CREATE TABLE IF NOT EXISTS gizmo_pg_attempts (
 workspace text NOT NULL, scope text NOT NULL, job_id text NOT NULL, attempt integer NOT NULL CHECK(attempt>0),
 worker text NOT NULL, status text NOT NULL, lease_expires_at double precision NOT NULL,
 checkpoint jsonb, result jsonb, revision text NOT NULL,
 PRIMARY KEY(workspace,scope,job_id,attempt), FOREIGN KEY(workspace,scope,job_id) REFERENCES gizmo_pg_jobs,
 FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions);
CREATE TABLE IF NOT EXISTS gizmo_pg_dependencies (
 workspace text NOT NULL, scope text NOT NULL, job_id text NOT NULL, depends_on text NOT NULL,
 PRIMARY KEY(workspace,scope,job_id,depends_on), CHECK(job_id<>depends_on),
 FOREIGN KEY(workspace,scope,job_id) REFERENCES gizmo_pg_jobs DEFERRABLE INITIALLY DEFERRED,
 FOREIGN KEY(workspace,scope,depends_on) REFERENCES gizmo_pg_jobs DEFERRABLE INITIALLY DEFERRED);
CREATE TABLE IF NOT EXISTS gizmo_pg_claim_versions (
 workspace text NOT NULL, claim_id text NOT NULL, version integer NOT NULL CHECK(version>0),
 domain text NOT NULL, protected boolean NOT NULL, payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'), revision text NOT NULL,
 PRIMARY KEY(workspace,claim_id,version), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions);
CREATE TABLE IF NOT EXISTS gizmo_pg_contract_versions (
 workspace text NOT NULL, domain text NOT NULL, version integer NOT NULL CHECK(version>0),
 candidate_id text, active boolean NOT NULL, payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'), revision text NOT NULL,
 PRIMARY KEY(workspace,domain,version), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions);
CREATE UNIQUE INDEX IF NOT EXISTS gizmo_pg_one_active_contract ON gizmo_pg_contract_versions(workspace,domain) WHERE active;
CREATE TABLE IF NOT EXISTS gizmo_pg_evaluations (
 workspace text NOT NULL, candidate_id text NOT NULL, revision text NOT NULL, passed boolean NOT NULL,
 assessment text NOT NULL, payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'),
 PRIMARY KEY(workspace,candidate_id,revision), FOREIGN KEY(workspace,revision) REFERENCES gizmo_pg_revisions);
DO $policy$
DECLARE item text;
BEGIN
 FOREACH item IN ARRAY ARRAY['batches','jobs','attempts','dependencies','claim_versions','contract_versions','evaluations'] LOOP
  EXECUTE format('ALTER TABLE gizmo_pg_%I ENABLE ROW LEVEL SECURITY',item);
  EXECUTE format('ALTER TABLE gizmo_pg_%I FORCE ROW LEVEL SECURITY',item);
  IF NOT EXISTS (SELECT FROM pg_policies WHERE tablename='gizmo_pg_'||item AND policyname='workspace_isolation') THEN
   EXECUTE format('CREATE POLICY workspace_isolation ON gizmo_pg_%I USING (workspace = current_setting(''gizmo.workspace'',true)) WITH CHECK (workspace = current_setting(''gizmo.workspace'',true))',item);
  END IF;
 END LOOP;
END $policy$;
-- Derived search index: one row per current input with exactly the terms retrieval
-- scores on, heading and body kept apart because they are weighted differently.
-- Rebuildable and not backed up. A missing or stale row makes search fall back to
-- a full scan; it never hides a match.
CREATE TABLE IF NOT EXISTS gizmo_pg_input_terms (
 workspace text NOT NULL, source_id text NOT NULL,
 fingerprint text NOT NULL CHECK(length(fingerprint)=64),
 heading_terms text[] NOT NULL, body_terms text[] NOT NULL,
 PRIMARY KEY(workspace,source_id));
DO $policy$
BEGIN
 ALTER TABLE gizmo_pg_input_terms ENABLE ROW LEVEL SECURITY;
 ALTER TABLE gizmo_pg_input_terms FORCE ROW LEVEL SECURITY;
 IF NOT EXISTS (SELECT FROM pg_policies WHERE tablename='gizmo_pg_input_terms' AND policyname='workspace_isolation') THEN
  CREATE POLICY workspace_isolation ON gizmo_pg_input_terms USING (workspace = current_setting('gizmo.workspace',true)) WITH CHECK (workspace = current_setting('gizmo.workspace',true));
 END IF;
END $policy$;
-- The local personal operator seals a workspace-wide active batch, not one per
-- domain; all roots settle before another batch can be admitted.
CREATE UNIQUE INDEX IF NOT EXISTS gizmo_pg_workspace_active_batch ON gizmo_pg_batches(workspace,scope) WHERE status='active';
CREATE UNIQUE INDEX IF NOT EXISTS gizmo_pg_workspace_active_batch_record ON gizmo_pg_records(workspace,scope) WHERE kind='batch' AND status='active';
-- Where a workspace keeps the original bytes of its images, PDFs and videos. No row means files, in the private
-- originals folder; gizmo-core-postgres move-originals changes it once every original is copied and verified.
CREATE TABLE IF NOT EXISTS gizmo_pg_original_location (
 workspace text PRIMARY KEY REFERENCES gizmo_pg_workspaces,
 location text NOT NULL CHECK(location IN ('files','database')));
-- The bytes, for a workspace that keeps them here. The database itself checks the size and hash of every row. A login
-- with only SELECT and INSERT can read and add originals, never change or erase one.
CREATE TABLE IF NOT EXISTS gizmo_pg_originals (
 workspace text NOT NULL REFERENCES gizmo_pg_workspaces, source_id text NOT NULL,
 sha256 text NOT NULL, size_bytes bigint NOT NULL CHECK(size_bytes>0), content bytea NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(workspace,source_id),
 CHECK(octet_length(content)=size_bytes), CHECK(encode(sha256(content),'hex')=sha256));
-- Images, PDFs and videos are already compressed.
ALTER TABLE gizmo_pg_originals ALTER COLUMN content SET STORAGE EXTERNAL;
DO $policy$
DECLARE item text;
BEGIN
 FOREACH item IN ARRAY ARRAY['original_location','originals'] LOOP
  EXECUTE format('ALTER TABLE gizmo_pg_%I ENABLE ROW LEVEL SECURITY',item);
  EXECUTE format('ALTER TABLE gizmo_pg_%I FORCE ROW LEVEL SECURITY',item);
  IF NOT EXISTS (SELECT FROM pg_policies WHERE tablename='gizmo_pg_'||item AND policyname='workspace_isolation') THEN
   EXECUTE format('CREATE POLICY workspace_isolation ON gizmo_pg_%I USING (workspace = current_setting(''gizmo.workspace'',true)) WITH CHECK (workspace = current_setting(''gizmo.workspace'',true))',item);
  END IF;
 END LOOP;
END $policy$;
