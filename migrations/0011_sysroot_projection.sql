ALTER TABLE git_catalog.markdown_jobs
    ADD COLUMN sysroot_projection smallint
        CHECK (sysroot_projection IS NULL
            OR (sysroot_projection = 1 AND repository_id IS NOT NULL));

ALTER TABLE git_catalog.markdown_snapshots
    DROP CONSTRAINT markdown_snapshots_byte_count_check,
    ADD CONSTRAINT markdown_snapshot_bytes CHECK (
        byte_count BETWEEN 0 AND
            CASE WHEN source_kind = 'rust_sysroot_rustdoc' THEN 134217728 ELSE 33554432 END
    );

INSERT INTO git_catalog.migrations (version) VALUES (11);
