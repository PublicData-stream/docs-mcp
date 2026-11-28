-- Preserve existing document bytes and historical snapshot keys.
ALTER TABLE git_catalog.markdown_snapshots ADD COLUMN source_kind text;
UPDATE git_catalog.markdown_snapshots
   SET source_kind = CASE WHEN repository_id IS NULL THEN 'docsrs_rustdoc' ELSE 'git_rustdoc' END;
ALTER TABLE git_catalog.markdown_snapshots ALTER COLUMN source_kind SET NOT NULL;
ALTER TABLE git_catalog.markdown_snapshots ADD CONSTRAINT markdown_snapshot_kind CHECK (
    (source_kind = 'docsrs_rustdoc' AND repository_id IS NULL)
    OR (source_kind IN ('git_rustdoc', 'github_docs', 'rust_sysroot_rustdoc') AND repository_id IS NOT NULL)
);
ALTER TABLE git_catalog.markdown_snapshots ADD UNIQUE (source_id, digest, source_kind);

ALTER TABLE git_catalog.markdown_documents ADD COLUMN source_kind text;
UPDATE git_catalog.markdown_documents d SET source_kind = s.source_kind
  FROM git_catalog.markdown_snapshots s WHERE (s.source_id, s.digest) = (d.source_id, d.digest);
ALTER TABLE git_catalog.markdown_documents
    ALTER COLUMN source_kind SET NOT NULL,
    ALTER COLUMN line DROP NOT NULL,
    ADD COLUMN origins jsonb,
    ADD FOREIGN KEY (source_id, digest, source_kind)
        REFERENCES git_catalog.markdown_snapshots (source_id, digest, source_kind) ON DELETE CASCADE,
    ADD CONSTRAINT markdown_document_origin CHECK (
        (source_kind IN ('git_rustdoc', 'docsrs_rustdoc') AND line IS NOT NULL AND origins IS NULL
            AND path LIKE 'rustdoc/%.md' AND source_path LIKE '%.rs')
        OR (source_kind IN ('github_docs', 'rust_sysroot_rustdoc') AND origins IS NOT NULL
            AND (CASE WHEN jsonb_typeof(origins) = 'array'
                 THEN jsonb_array_length(origins) BETWEEN 1 AND 64 ELSE false END)
            AND ((source_kind = 'github_docs' AND path LIKE 'github-docs/%.md' AND source_path LIKE '%.md')
              OR (source_kind = 'rust_sysroot_rustdoc' AND path LIKE 'rust-sysroot/%.md'
                  AND source_path ~ '^library/(core|alloc|std)/.+[.]rs$')))
    );

CREATE OR REPLACE VIEW git_catalog.readable_markdown_documents AS
    SELECT d.* FROM git_catalog.markdown_documents d
    JOIN git_catalog.readable_markdown_snapshots s USING (source_id, digest);

ALTER TABLE git_catalog.markdown_jobs
    ADD COLUMN runner_fingerprint text CHECK (runner_fingerprint ~ '^[0-9a-f]{64}$'),
    ADD COLUMN build_identity jsonb,
    ADD COLUMN build_key text CHECK (build_key ~ '^[0-9a-f]{64}$');

CREATE UNIQUE INDEX markdown_one_executable_lease ON git_catalog.markdown_jobs ((true))
    WHERE state = 'running' AND runner_fingerprint IS NOT NULL;

CREATE TABLE git_catalog.markdown_build_receipts (
    job_id uuid NOT NULL,
    attempt integer NOT NULL CHECK (attempt > 0),
    source_id uuid NOT NULL,
    snapshot_digest text NOT NULL,
    build_key text NOT NULL CHECK (build_key ~ '^[0-9a-f]{64}$'),
    receipt jsonb NOT NULL CHECK (octet_length(receipt::text) BETWEEN 1 AND 65536),
    PRIMARY KEY (job_id, attempt),
    FOREIGN KEY (source_id, snapshot_digest)
        REFERENCES git_catalog.markdown_snapshots (source_id, digest) ON DELETE CASCADE
);
GRANT SELECT, INSERT ON git_catalog.markdown_build_receipts TO gh_docs_sync;

-- Legacy running Git leases cannot authenticate protocol 2. Preserve attempt
-- numbers, and leave hosted acquisition and pending jobs available.
UPDATE git_catalog.markdown_jobs
   SET state = CASE WHEN attempts < 3 THEN 'queued' ELSE 'failed' END,
       reason = 'runner_protocol_upgrade', lease_until = NULL, due = clock_timestamp()
 WHERE state = 'running' AND repository_id IS NOT NULL;

INSERT INTO git_catalog.migrations (version) VALUES (10);
