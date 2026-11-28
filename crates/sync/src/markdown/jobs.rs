//! Durable admission and atomic publication for generated Markdown.

use std::{io::Write, path::Path, time::Duration};

use docs_mcp_core::{
    Result,
    builder::Profile,
    git::{ObjectFormat, Oid, RepositoryId},
    markdown::{
        Approval, DOCUMENTS, Document, GeneratedDocument, SNAPSHOT_BYTES, SYSROOT_SNAPSHOT_BYTES,
        digest, digest_hex,
    },
};
use docs_mcp_git::store::{LockMode, LockScope};
use docs_mcp_storage::publication::filesystem_fence;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio_postgres::{Client, Row, Transaction};
use uuid::Uuid;

use super::{
    github_docs::{REVIEW_BYTES, Review},
    sysroot,
};

const LEASE_SECONDS: i32 = 1800;
const RETRIES: i32 = 3;
const QUOTA: i64 = 1024 * 1024 * 1024;

pub struct Job {
    pub id: Uuid,
    pub attempt: i32,
    pub approval: Approval,
    pub git: Option<GitSnapshot>,
    pub etag: Option<String>,
    pub build_key: Option<String>,
    pub build_identity: Option<Value>,
    pub lease_seconds: i32,
    pub sysroot_projection: Option<i16>,
    pub(super) github_docs_review: Option<Review>,
    pub(super) sysroot_review: Option<sysroot::Review>,
    runner_fingerprint: Option<String>,
}

pub struct GitSnapshot {
    pub repository: RepositoryId,
    pub generation: i64,
    pub commit: Oid,
    pub policy: i64,
}

pub async fn register(
    client: &Client,
    path: &Path,
    manifest: Option<&Path>,
    fixtures: bool,
) -> Result<()> {
    use std::io::Read;
    let mut bytes = Vec::new();
    std::fs::File::open(path)?
        .take(128 * 1024 + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() > 128 * 1024 {
        return Err("Markdown approval exceeds byte limit".into());
    }
    let mut approval: Approval = serde_json::from_slice(&bytes)?;
    approval.validate()?;
    let review = match (approval.input.kind(), manifest) {
        ("github_docs", Some(path)) => {
            let mut bytes = Vec::new();
            std::fs::File::open(path)?
                .take(REVIEW_BYTES as u64 + 1)
                .read_to_end(&mut bytes)?;
            if bytes.len() > REVIEW_BYTES {
                return Err("GitHub Docs review manifest exceeds byte limit".into());
            }
            let review: Review = serde_json::from_slice(&bytes)?;
            review.validate(&approval, fixtures)?;
            let (_, _, commit) = approval
                .input
                .git_coordinates()
                .ok_or("missing GitHub Docs revision")?;
            let commit = commit.ok_or("missing GitHub Docs commit")?;
            approval.notice = format!(
                "GitHub Docs by GitHub, Inc., licensed under CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). Source revision {commit}. Rendered and adapted to Markdown. {}",
                approval.notice
            );
            approval.validate()?;
            Some(review)
        }
        ("github_docs", None) => return Err("GitHub Docs requires --manifest-file".into()),
        ("rust_sysroot_rustdoc", _) => {
            return Err("Markdown builder registration is disabled".into());
        }
        (_, Some(_)) => return Err("--manifest-file requires a GitHub Docs approval".into()),
        _ => None,
    };
    let (repository, reference) = match approval.input.git_coordinates() {
        Some((repository, reference, _)) => (
            Some(repository.parse::<RepositoryId>()?.uuid()),
            Some(reference.as_bytes()),
        ),
        None => (None, None),
    };
    let source = approval.source_id.parse::<RepositoryId>()?.uuid();
    let mut policy = serde_json::to_value(&approval)?;
    if let Some(review) = review {
        policy["github_docs_review"] = serde_json::to_value(review)?;
    }
    if client
        .execute(
            "INSERT INTO git_catalog.markdown_approvals AS a
          (source_id, policy_version, repository_id, ref_name, policy)
         VALUES ($1,$2,$3,$4,$5)
         ON CONFLICT (source_id) DO UPDATE SET
           policy_version = excluded.policy_version, policy = excluded.policy,
           revoked = false, next_due = clock_timestamp()
         WHERE excluded.policy_version > a.policy_version
           AND a.policy -> 'input' = excluded.policy -> 'input'",
            &[
                &source,
                &approval.policy_version,
                &repository,
                &reference,
                &policy,
            ],
        )
        .await?
        != 1
    {
        return Err("Markdown approval requires a higher policy version for the same input".into());
    }
    Ok(())
}

pub async fn revoke(client: &Client, source: RepositoryId) -> Result<()> {
    if client
        .execute(
            "UPDATE git_catalog.markdown_approvals SET revoked = true WHERE source_id = $1",
            &[&source.uuid()],
        )
        .await?
        != 1
    {
        return Err("Markdown source unavailable".into());
    }
    Ok(())
}

/// A sysroot approval schedules only the explicitly named request.
pub async fn queue_sysroot(
    client: &mut Client,
    approval_path: &Path,
    review_path: &Path,
    request: Uuid,
    fixtures: bool,
    publish: bool,
) -> Result<()> {
    fn read(path: &Path, limit: usize) -> Result<Vec<u8>> {
        use std::io::Read;
        let mut bytes = Vec::new();
        std::fs::File::open(path)?
            .take(limit as u64 + 1)
            .read_to_end(&mut bytes)?;
        if bytes.len() > limit {
            return Err("sysroot input exceeds byte limit".into());
        }
        Ok(bytes)
    }
    if request.is_nil() {
        return Err("sysroot request ID must be a nonzero UUID".into());
    }
    let approval: Approval = serde_json::from_slice(&read(approval_path, 128 * 1024)?)?;
    approval.validate()?;
    let review: sysroot::Review =
        serde_json::from_slice(&read(review_path, sysroot::REVIEW_BYTES)?)?;
    review.validate(&approval, fixtures)?;
    let (repository, reference, _) = approval
        .input
        .git_coordinates()
        .ok_or("missing sysroot ref")?;
    let repo = repository.parse::<RepositoryId>()?.uuid();
    let source = approval.source_id.parse::<RepositoryId>()?.uuid();
    let version = approval.policy_version;
    let projection = publish.then_some(sysroot::PROJECTION_VERSION);
    let mut policy = serde_json::to_value(&approval)?;
    policy["sysroot_review"] = serde_json::to_value(&review)?;

    let tx = client.transaction().await?;
    tx.execute(
        "INSERT INTO git_catalog.markdown_approvals(source_id, policy_version, repository_id, ref_name, policy)
         VALUES ($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING",
        &[&source, &version, &repo, &reference.as_bytes(), &policy],
    ).await?;
    let row = tx
        .query_one(
            "SELECT policy_version, policy = $2::jsonb AS matches, revoked,
                policy -> 'input' = $2::jsonb -> 'input' AS same_input
         FROM git_catalog.markdown_approvals WHERE source_id = $1 FOR UPDATE",
            &[&source, &policy],
        )
        .await?;
    let previous: i64 = row.get("policy_version");
    let revoked: bool = row.get("revoked");
    let matches: bool = row.get("matches");
    if let Some(old) = tx
        .query_opt(
            "SELECT source_id, policy_version, sysroot_projection FROM git_catalog.markdown_jobs WHERE job_id = $1",
            &[&request],
        )
        .await?
    {
        if old.get::<_, Uuid>("source_id") != source
            || old.get::<_, i64>("policy_version") != version
            || old.get::<_, Option<i16>>("sysroot_projection") != projection
            || !matches
        {
            return Err("sysroot request ID already belongs to a different approval".into());
        }
        tx.commit().await?;
        return Ok(());
    }
    if revoked || !matches {
        if previous >= version || !row.get::<_, bool>("same_input") {
            return Err("sysroot approval changed or was revoked; use a higher policy version for the same input".into());
        }
        tx.execute(
            "UPDATE git_catalog.markdown_approvals SET policy_version = $2, policy = $3, revoked = false
             WHERE source_id = $1", &[&source, &version, &policy],
        ).await?;
    }
    let queued = tx.execute(
        &format!("WITH {GIT_TIPS}
         INSERT INTO git_catalog.markdown_jobs
            (job_id,source_id,policy_version,repository_id,generation_id,commit_oid,git_policy_version,state,sysroot_projection)
         SELECT $1, tip.source_id,$3,tip.repository_id,tip.generation_id,tip.peeled_commit,tip.policy_version,'queued',$6
         FROM tips tip WHERE tip.source_id = $2 AND tip.object_format = 'sha1'
            AND encode(tip.target_oid, 'hex') = $4 AND ($5 OR (tip.target_type = 'tag'
               AND tip.canonical_identity IN ('https://github.com/rust-lang/rust','https://github.com/rust-lang/rust.git')))"),
        &[&request, &source, &version, &review.tag_oid, &fixtures, &projection],
    ).await?;
    if queued != 1 {
        return Err("approved sysroot Git generation is unavailable".into());
    }
    tx.commit().await?;
    Ok(())
}

pub async fn status(client: &Client, source: RepositoryId, retry: bool) -> Result<Value> {
    let id = source.uuid();
    if retry {
        if client.query_opt(
            "SELECT 1 FROM git_catalog.markdown_approvals WHERE source_id = $1 AND policy ? 'sysroot_review'",
            &[&id],
        ).await?.is_some() {
            return Err("queue a new request ID to rerun sysroot validation".into());
        }
        client
            .execute(
                "UPDATE git_catalog.markdown_approvals SET next_due = clock_timestamp()
              WHERE source_id = $1 AND NOT revoked",
                &[&id],
            )
            .await?;
        client.execute(
            "DELETE FROM git_catalog.markdown_jobs j USING git_catalog.markdown_approvals a
              WHERE j.source_id = $1 AND j.source_id = a.source_id AND j.policy_version = a.policy_version
                AND NOT a.revoked AND j.state = 'failed'", &[&id],
        ).await?;
    }
    Ok(client.query_opt(
        "SELECT jsonb_build_object('source_id',a.source_id,'policy_version',a.policy_version::text,
            'revoked',a.revoked,'next_due',a.next_due,
            'jobs',coalesce((SELECT jsonb_agg(to_jsonb(j)
                          - CASE WHEN j.sysroot_validation IS NULL THEN 'sysroot_validation' ELSE '' END
                          - CASE WHEN j.sysroot_projection IS NULL THEN 'sysroot_projection' ELSE '' END) FROM (
                SELECT job_id, state, attempts, reason, generation_id::text, due, lease_until,
                    CASE WHEN reason = 'sysroot_artifacts_verified'
                         THEN build_identity -> 'sysroot_validation' END AS sysroot_validation,
                    (SELECT jsonb_build_object('snapshot_digest', r.snapshot_digest, 'receipt',r.receipt)
                     FROM git_catalog.markdown_build_receipts r
                     WHERE sysroot_projection IS NOT NULL AND (r.job_id, r.attempt) = (q.job_id, q.attempts))
                    AS sysroot_projection
                FROM git_catalog.markdown_jobs q WHERE source_id = a.source_id
                 ORDER BY CASE WHEN a.policy ? 'sysroot_review' THEN due END DESC,
                          job_id DESC LIMIT 10) j),'[]'))
         FROM git_catalog.markdown_approvals a WHERE a.source_id = $1",
        &[&id],
    ).await?.ok_or("Markdown source unavailable")?.get(0))
}

// Resolve the authorized Git tip once before joining jobs. Joining both readable
// views into the scheduling queries expands the same publication joins twice.
const GIT_TIPS: &str = "
    tips AS MATERIALIZED (
        SELECT a.source_id, g.repository_id, g.generation_id, g.policy_version,
               g.object_format, g.canonical_identity, f.target_oid, f.target_type, f.peeled_commit
        FROM git_catalog.markdown_approvals a
        JOIN git_catalog.exploration_generations g ON g.repository_id = a.repository_id
        JOIN git_catalog.generation_refs f ON (f.repository_id, f.generation_id) = (g.repository_id, g.generation_id)
        WHERE NOT a.revoked AND g.is_active AND f.ref_name = a.ref_name
          AND f.peeled_commit IS NOT NULL
          AND (a.policy #>> '{input,commit_oid}' IS NULL OR
               a.policy #>> '{input,commit_oid}' = encode(f.peeled_commit, 'hex'))
          AND (a.policy #>> '{input,approved_generation}' IS NULL OR
               a.policy #>> '{input,approved_generation}' = g.generation_id::text)
    )";

/// Tick under the existing scheduler owner's connection.
pub async fn schedule(client: &Client, fixtures: bool) -> Result<()> {
    client.execute(&format!(
        "WITH {GIT_TIPS}
         UPDATE git_catalog.markdown_jobs j SET state = 'cancelled', reason = 'superseded', lease_until = NULL
         FROM git_catalog.markdown_approvals a LEFT JOIN tips tip USING (source_id)
         WHERE j.source_id = a.source_id AND j.state IN ('queued','running')
           AND (a.revoked OR j.policy_version <> a.policy_version
             OR (j.generation_id, j.commit_oid, j.git_policy_version)
                   IS DISTINCT FROM (tip.generation_id, tip.peeled_commit, tip.policy_version))"
    ), &[]).await?;
    client.execute(
        "UPDATE git_catalog.markdown_jobs SET state = CASE WHEN attempts < $1 THEN 'queued' ELSE 'failed' END,
              reason = 'lease_expired', due = clock_timestamp() + interval '1 minute', lease_until = NULL
         WHERE state = 'running' AND lease_until <= clock_timestamp()", &[&RETRIES],
    ).await?;
    let rows = client
        .query(
            &format!(
                "WITH {GIT_TIPS}
         SELECT a.source_id, a.policy_version, tip.repository_id, tip.generation_id,
            tip.peeled_commit, tip.policy_version AS git_policy
         FROM git_catalog.markdown_approvals a LEFT JOIN tips tip USING (source_id)
         WHERE NOT a.revoked AND a.next_due <= clock_timestamp()
            AND (a.policy #>> '{{input,kind}}' IN ('git_rustdoc','docsrs_rustdoc') OR ($1 AND NOT a.policy ? 'sysroot_review')
                 OR (a.policy #>> '{{input,kind}}' = 'github_docs' AND a.policy ? 'github_docs_review'))
            AND (a.repository_id IS NULL OR tip.generation_id IS NOT NULL)
            AND NOT EXISTS (SELECT FROM git_catalog.markdown_jobs j WHERE j.source_id = a.source_id
            AND (j.state IN ('queued','running') OR
              (a.repository_id IS NOT NULL AND j.policy_version = a.policy_version
                AND j.generation_id = tip.generation_id AND j.state IN ('succeeded','failed'))
              OR (a.repository_id IS NULL AND j.policy_version = a.policy_version
                  AND j.state = 'failed' AND j.reason = 'lease_expired'
                  AND j.due > clock_timestamp() - interval '1 day')))
         ORDER BY a.next_due, a.source_id LIMIT 32"
            ),
            &[&fixtures],
        )
        .await?;
    for row in rows {
        let id: Uuid = row.get("source_id");
        let policy: i64 = row.get("policy_version");
        let repo: Option<Uuid> = row.get("repository_id");
        let generation: Option<i64> = row.get("generation_id");
        let commit: Option<&[u8]> = row.get("peeled_commit");
        let git_policy: Option<i64> = row.get("git_policy");
        // Enrollment may be superseded concurrently. Claim rechecks the current policy.
        client.execute(
            "INSERT INTO git_catalog.markdown_jobs
             (job_id,source_id,policy_version,repository_id,generation_id,commit_oid,git_policy_version,state)
             VALUES ($1,$2,$3,$4,$5,$6,$7,'queued') ON CONFLICT DO NOTHING",
            &[&Uuid::now_v7(), &id, &policy, &repo, &generation, &commit, &git_policy],
        ).await?;
    }
    Ok(())
}

pub async fn claim(
    client: &Client,
    kind: &str,
    runner: Option<(&str, &Profile)>,
) -> Result<Option<Job>> {
    let fingerprint = runner.map(|(fingerprint, _)| fingerprint);
    let profile = runner
        .map(|(_, profile)| profile)
        .filter(|profile| profile.github_docs() || profile.sysroot());
    let profile_sha256 = profile.map(Profile::fingerprint).transpose()?;
    let provision = profile
        .filter(|profile| profile.sysroot())
        .map(|profile| &profile.provision_manifest);
    let lease = if provision.is_some() {
        7200
    } else if profile.is_some() {
        2700
    } else {
        LEASE_SECONDS
    };
    let row = client
        .query_opt(
            &format!(
                "WITH {GIT_TIPS}, picked AS (
             SELECT j.job_id FROM git_catalog.markdown_jobs j
             JOIN git_catalog.markdown_approvals a USING (source_id, policy_version)
             LEFT JOIN tips tip USING (source_id)
             WHERE j.state = 'queued' AND j.due <= clock_timestamp() AND NOT a.revoked
                AND a.policy #>> '{{input,kind}}' = $1
                AND (a.policy #>> '{{input,profile_sha256}}') IS NOT DISTINCT FROM $4::text
                AND (a.policy #>> '{{sysroot_review,provision_sha256}}') IS NOT DISTINCT FROM $5::text
                AND ($3::text IS NULL OR NOT EXISTS (
                    SELECT FROM git_catalog.markdown_jobs active
                    WHERE active.runner_fingerprint IS NOT NULL AND active.state = 'running'
                      AND active.lease_until > clock_timestamp()
                ))
                AND (j.generation_id, j.commit_oid, j.git_policy_version)
                     IS NOT DISTINCT FROM (tip.generation_id, tip.peeled_commit, tip.policy_version)
             ORDER BY j.due, j.job_id FOR UPDATE OF j SKIP LOCKED LIMIT 1
         ), claimed AS (
             UPDATE git_catalog.markdown_jobs j SET state = 'running', attempts = attempts + 1,
                 lease_until = clock_timestamp() + make_interval(secs => $2::integer),
                 runner_fingerprint = $3, build_key = NULL, build_identity = NULL
             FROM picked WHERE j.job_id = picked.job_id RETURNING j.*
         )
         SELECT j.*, a.policy, tip.object_format,
            GREATEST(floor(extract(epoch FROM (j.lease_until - clock_timestamp())))::integer, 0) AS lease_seconds,
            (SELECT m.etag FROM git_catalog.markdown_snapshots m
              WHERE m.source_id = j.source_id AND m.policy_version = j.policy_version
                AND m.retired_at IS NULL AND m.repository_id IS NULL) AS etag
         FROM claimed j JOIN git_catalog.markdown_approvals a USING (source_id, policy_version)
         LEFT JOIN tips tip USING (source_id)"
            ),
            &[&kind, &lease, &fingerprint, &profile_sha256, &provision],
        )
        .await?;
    row.map(read_job).transpose()
}

pub async fn active_job(
    client: &Client,
    id: Uuid,
    attempt: i32,
    runner: &str,
) -> Result<Option<Job>> {
    let row = client
        .query_opt(
            &format!(
                "WITH {GIT_TIPS}
         SELECT j.*, a.policy, tip.object_format,
            GREATEST(floor(extract(epoch FROM (j.lease_until - clock_timestamp())))::integer, 0) AS lease_seconds, NULL::text AS etag
         FROM git_catalog.markdown_jobs j
         JOIN git_catalog.markdown_approvals a USING (source_id, policy_version)
         JOIN tips tip ON tip.source_id = j.source_id AND tip.generation_id = j.generation_id
             AND tip.peeled_commit = j.commit_oid AND tip.policy_version = j.git_policy_version
         WHERE j.job_id = $1 AND j.attempts = $2 AND j.runner_fingerprint = $3 AND NOT a.revoked AND j.state = 'running'
           AND j.lease_until > clock_timestamp()"
            ),
            &[&id, &attempt, &runner],
        )
        .await?;
    row.map(read_job).transpose()
}

pub async fn bind_build(
    client: &Client,
    job: &Job,
    runner: &str,
    key: &str,
    identity: &Value,
) -> Result<Option<Job>> {
    if client
        .execute(
            "UPDATE git_catalog.markdown_jobs SET build_key = $4, build_identity = $5
         WHERE job_id = $1 AND attempts = $2 AND runner_fingerprint = $3
           AND state = 'running' AND lease_until > clock_timestamp() AND build_key IS NULL",
            &[&job.id, &job.attempt, &runner, &key, identity],
        )
        .await?
        != 1
    {
        return Ok(None);
    }
    active_job(client, job.id, job.attempt, runner).await
}

fn read_job(row: Row) -> Result<Job> {
    let mut policy: Value = row.get("policy");
    let review = policy
        .as_object_mut()
        .ok_or("invalid Markdown approval")?
        .remove("github_docs_review");
    let sysroot_review = policy
        .as_object_mut()
        .ok_or("invalid Markdown approval")?
        .remove("sysroot_review");
    let approval: Approval = serde_json::from_value(policy)?;
    approval.validate()?;
    if review.is_some() != approval.input.github_docs_profile().is_some() {
        return Err("missing or unexpected GitHub Docs review".into());
    }
    if sysroot_review.is_some() != approval.input.sysroot_profile().is_some() {
        return Err("missing or unexpected sysroot review".into());
    }
    let sysroot_projection: Option<i16> = row.get("sysroot_projection");
    if sysroot_projection
        .is_some_and(|version| version != sysroot::PROJECTION_VERSION || sysroot_review.is_none())
    {
        return Err("invalid sysroot projection version".into());
    }
    let git = if let Some(repo) = row.get::<_, Option<Uuid>>("repository_id") {
        let format: ObjectFormat = row.get::<_, &str>("object_format").parse()?;
        Some(GitSnapshot {
            repository: RepositoryId::new(repo)?,
            generation: row.get("generation_id"),
            commit: Oid::from_bytes(format, row.get("commit_oid"))?,
            policy: row.get("git_policy_version"),
        })
    } else {
        None
    };
    Ok(Job {
        id: row.get("job_id"),
        attempt: row.get("attempts"),
        approval,
        git,
        etag: row.get("etag"),
        build_key: row.get("build_key"),
        build_identity: row.get("build_identity"),
        lease_seconds: row.get("lease_seconds"),
        sysroot_projection,
        github_docs_review: review.map(serde_json::from_value).transpose()?,
        sysroot_review: sysroot_review.map(serde_json::from_value).transpose()?,
        runner_fingerprint: row.get("runner_fingerprint"),
    })
}

async fn recheck(tx: &Transaction<'_>, job: &Job) -> Result<bool> {
    let source = job.approval.source_id.parse::<RepositoryId>()?.uuid();
    if tx
        .query_opt(
            "SELECT source_id FROM git_catalog.markdown_approvals
           WHERE source_id = $1 AND policy_version = $2 AND NOT revoked FOR UPDATE",
            &[&source, &job.approval.policy_version],
        )
        .await?
        .is_none()
    {
        return Ok(false);
    }
    Ok(tx
        .query_opt(
            &format!(
                "WITH {GIT_TIPS}
         SELECT j.job_id FROM git_catalog.markdown_jobs j
         JOIN git_catalog.markdown_approvals a USING (source_id, policy_version)
         LEFT JOIN tips tip USING (source_id)
         WHERE j.job_id = $1 AND j.attempts = $2 AND j.state = 'running'
           AND j.lease_until > clock_timestamp()
           AND ($3::text IS NULL OR (j.build_key = $3 AND j.runner_fingerprint = $4))
           AND j.sysroot_projection IS NOT DISTINCT FROM $5::smallint
           AND (j.generation_id, j.commit_oid, j.git_policy_version)
               IS NOT DISTINCT FROM (tip.generation_id, tip.peeled_commit, tip.policy_version)
         FOR UPDATE OF j"
            ),
            &[
                &job.id,
                &job.attempt,
                &job.build_key
                    .as_ref()
                    .filter(|_| job.sysroot_review.is_some()),
                &job.runner_fingerprint,
                &job.sysroot_projection,
            ],
        )
        .await?
        .is_some())
}

pub async fn finish(client: &mut Client, job: &Job, status: Outcome<'_>) -> Result<bool> {
    let _fence = if let Some(git) = &job.git {
        Some(filesystem_fence(git.repository, LockScope::Repository, LockMode::Shared).await?)
    } else {
        None
    };
    let tx = client.transaction().await?;
    if !recheck(&tx, job).await? {
        return Ok(false);
    }
    let source = job.approval.source_id.parse::<RepositoryId>()?.uuid();
    let mut summary = None;
    let (state, reason, delay) = match status {
        Outcome::Publish {
            artifact,
            docs,
            etag,
            receipt,
        } => {
            publish(
                &tx,
                job,
                source,
                artifact,
                Projected::Legacy(docs),
                etag,
                receipt,
            )
            .await?;
            ("succeeded", None, 0)
        }
        Outcome::Generated {
            artifact,
            docs,
            receipt,
        } => {
            if job.sysroot_review.is_some() {
                return Err(
                    "sysroot requires a projection receipt and explicit publication mode".into(),
                );
            }
            publish(
                &tx,
                job,
                source,
                artifact,
                Projected::Generated(docs),
                None,
                Some(receipt),
            )
            .await?;
            ("succeeded", None, 0)
        }
        Outcome::ProjectedSysroot {
            artifact,
            docs,
            receipt,
        } => {
            if job.sysroot_projection != Some(sysroot::PROJECTION_VERSION)
                || job.sysroot_review.is_none()
                || job.build_key.is_none()
                || job.runner_fingerprint.is_none()
                || docs.is_empty()
            {
                return Err("sysroot publication requires an active bound projection".into());
            }
            publish(
                &tx,
                job,
                source,
                artifact,
                Projected::Generated(docs),
                None,
                Some(receipt),
            )
            .await?;
            ("succeeded", Some("sysroot_markdown_published"), 0)
        }
        Outcome::Unchanged => ("succeeded", None, 0),
        Outcome::VerifiedSysroot(verified) => {
            if job.sysroot_review.is_none()
                || job.sysroot_projection.is_some()
                || job.build_key.is_none()
                || job.runner_fingerprint.is_none()
            {
                return Err("sysroot verification requires an active bound build".into());
            }
            summary = Some(verified);
            ("succeeded", Some("sysroot_artifacts_verified"), 0)
        }
        Outcome::Failure { reason, retry } => match retry.filter(|_| job.attempt < RETRIES) {
            Some(delay) => (
                "queued",
                Some(reason),
                delay.as_secs().clamp(60, 86_400) as i32,
            ),
            None => ("failed", Some(reason), 0),
        },
    };
    if tx
        .execute(
            "UPDATE git_catalog.markdown_jobs SET state = $2, reason = $3, lease_until = NULL,
             due = clock_timestamp() + make_interval(secs => $4::integer),
             build_identity = CASE WHEN $5::jsonb IS NULL THEN build_identity
                   ELSE jsonb_build_object('identity',build_identity,'sysroot_validation',$5::jsonb) END
         WHERE job_id = $1 AND lease_until > clock_timestamp()",
            &[&job.id, &state, &reason, &delay, &summary],
        )
        .await?
        != 1
    {
        return Ok(false);
    }
    if job.git.is_none() && state != "queued" {
        tx.execute(
            "UPDATE git_catalog.markdown_approvals SET next_due = clock_timestamp() + interval '1 day'
              WHERE source_id = $1", &[&source],
        ).await?;
    }
    tx.commit().await?;
    Ok(true)
}

pub enum Outcome<'a> {
    VerifiedSysroot(&'a Value),
    ProjectedSysroot {
        artifact: &'a str,
        docs: &'a [GeneratedDocument],
        receipt: &'a Value,
    },
    Publish {
        artifact: &'a str,
        docs: &'a [Document],
        etag: Option<&'a str>,
        receipt: Option<&'a Value>,
    },
    Generated {
        artifact: &'a str,
        docs: &'a [GeneratedDocument],
        receipt: &'a Value,
    },
    Unchanged,
    Failure {
        reason: &'static str,
        retry: Option<Duration>,
    },
}

enum Projected<'a> {
    Legacy(&'a [Document]),
    Generated(&'a [GeneratedDocument]),
}

struct Projection<'a> {
    path: &'a str,
    source_path: &'a str,
    item: &'a str,
    kind: &'a str,
    line: Option<i64>,
    markdown: &'a str,
    origins: Option<Value>,
}

#[derive(Debug)]
pub enum PublicationError {
    Quota,
    Divergence,
}

impl PublicationError {
    pub fn reason(&self) -> &'static str {
        match self {
            Self::Quota => "sysroot_projection_budget",
            Self::Divergence => "sysroot_projection_nondeterministic",
        }
    }
}

impl std::fmt::Display for PublicationError {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        output.write_str(self.reason())
    }
}
impl std::error::Error for PublicationError {}

fn sysroot_snapshot_digest(source: Uuid, job: &Job, docs: &[GeneratedDocument]) -> Result<String> {
    struct HashWriter(Sha256);
    impl Write for HashWriter {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.update(bytes);
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    let git = job.git.as_ref().ok_or("missing sysroot generation")?;
    let mut writer = HashWriter(Sha256::new());
    writer.write_all(b"docs-mcp-sysroot-markdown-v1\0")?;
    serde_json::to_writer(
        &mut writer,
        &(
            source,
            job.approval.policy_version,
            git.generation,
            git.commit.bytes(),
            git.policy,
        ),
    )?;
    serde_json::to_writer(&mut writer, docs)?;
    Ok(digest_hex(&writer.0.finalize()))
}

async fn publish(
    tx: &Transaction<'_>,
    job: &Job,
    source: Uuid,
    artifact: &str,
    docs: Projected<'_>,
    etag: Option<&str>,
    receipt: Option<&Value>,
) -> Result<()> {
    let grants = job.approval.validate()?;
    let (repo, generation, commit, git_policy) = if let Some(git) = &job.git {
        (
            Some(git.repository.uuid()),
            Some(git.generation),
            Some(git.commit.bytes()),
            Some(git.policy),
        )
    } else {
        (None, None, None, None)
    };
    let source_kind = job.approval.input.kind();
    let sysroot = job.sysroot_projection.is_some();
    let maximum = if sysroot {
        SYSROOT_SNAPSHOT_BYTES
    } else {
        SNAPSHOT_BYTES
    };
    let (snapshot, docs) = match docs {
        Projected::Legacy(docs) => {
            if docs
                .iter()
                .any(|doc| !doc.valid() || !grants.allows(&doc.source_path, &doc.path))
            {
                return Err("invalid approved Markdown projection".into());
            }
            let snapshot = digest(&serde_json::to_vec(&json!([
                source,
                job.approval.policy_version,
                generation,
                commit,
                git_policy,
                docs,
            ]))?);
            let rows = docs
                .iter()
                .map(|doc| Projection {
                    path: &doc.path,
                    source_path: &doc.source_path,
                    item: &doc.item,
                    kind: &doc.kind,
                    line: Some(doc.line as i64),
                    markdown: &doc.markdown,
                    origins: None,
                })
                .collect::<Vec<_>>();
            (snapshot, rows)
        }
        Projected::Generated(docs) => {
            let snapshot = if sysroot {
                sysroot_snapshot_digest(source, job, docs)?
            } else {
                digest(&serde_json::to_vec(&json!([
                    "docs-mcp-generated-markdown-v1",
                    source_kind,
                    source,
                    job.approval.policy_version,
                    generation,
                    commit,
                    git_policy,
                    docs,
                ]))?)
            };
            let rows = docs
                .iter()
                .map(|doc| -> Result<Projection<'_>> {
                    let (path, line) = doc.primary().ok_or("missing primary origin")?;
                    Ok(Projection {
                        path: &doc.path,
                        source_path: path,
                        item: &doc.item,
                        kind: &doc.kind,
                        line: line.map(|line| line as i64),
                        markdown: &doc.markdown,
                        origins: Some(serde_json::to_value(&doc.origins)?),
                    })
                })
                .collect::<Result<Vec<_>>>()?;
            (snapshot, rows)
        }
    };
    let mut byte_count = 0usize;
    for doc in &docs {
        let record = doc.markdown.len()
            + doc.path.len()
            + doc.source_path.len()
            + doc.item.len()
            + doc.kind.len()
            + 32;
        if let Some(origins) = &doc.origins {
            byte_count = byte_count
                .checked_add(serde_json::to_vec(origins)?.len())
                .ok_or("Markdown projection exceeds byte limit")?;
        }
        byte_count = byte_count
            .checked_add(record)
            .ok_or("Markdown projection exceeds byte limit")?;
        if byte_count > maximum {
            return Err("Markdown projection exceeds byte limit".into());
        }
    }
    if docs.len() > DOCUMENTS || docs.windows(2).any(|docs| docs[0].path >= docs[1].path) {
        return Err("invalid approved Markdown projection".into());
    }
    tx.query_one("SELECT pg_advisory_xact_lock(-4::bigint)", &[])
        .await?;
    if sysroot
        && tx
            .query_one(
                "SELECT EXISTS (SELECT 1 FROM git_catalog.markdown_snapshots
         WHERE source_id = $1 AND policy_version = $2 AND generation_id = $3 AND digest <> $4)",
                &[
                    &source,
                    &job.approval.policy_version,
                    &generation,
                    &snapshot,
                ],
            )
            .await?
            .get::<_, bool>(0)
    {
        return Err(PublicationError::Divergence.into());
    }
    let (count, existing): (i64, bool) = {
        let row = tx.query_one(
            "SELECT (coalesce(sum(byte_count),0) + (SELECT coalesce(sum(octet_length(receipt::text)),0)
                         FROM git_catalog.markdown_build_receipts))::bigint, coalesce(bool_or(source_id = $1 AND digest = $2),false)
             FROM git_catalog.markdown_snapshots",
            &[&source, &snapshot],
        ).await?;
        (row.get(0), row.get(1))
    };
    let receipt_bytes = receipt
        .map(serde_json::to_vec)
        .transpose()?
        .map_or(0, |bytes| bytes.len() as i64);
    if count
        .checked_add(receipt_bytes)
        .and_then(|bytes| bytes.checked_add(if existing { 0 } else { byte_count as i64 }))
        .is_none_or(|bytes| bytes > QUOTA)
    {
        if sysroot {
            return Err(PublicationError::Quota.into());
        }
        return Err("Markdown storage quota exceeded".into());
    }
    if repo.is_none() {
        tx.execute(
            "UPDATE git_catalog.markdown_snapshots SET retired_at = clock_timestamp()
             WHERE source_id = $1 AND digest <> $2 AND retired_at IS NULL",
            &[&source, &snapshot],
        )
        .await?;
    }
    if existing && repo.is_none() {
        tx.execute(
            "UPDATE git_catalog.markdown_snapshots SET retired_at = NULL, etag = $3, artifact_digest = $4
             WHERE source_id = $1 AND digest = $2",
            &[&source, &snapshot, &etag, &artifact],
        ).await?;
    }
    if !existing {
        tx.execute(
            "INSERT INTO git_catalog.markdown_snapshots
               (source_id,digest,artifact_digest,policy_version,repository_id,generation_id,commit_oid,git_policy_version,byte_count,etag,source_kind)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            &[&source,&snapshot,&artifact,&job.approval.policy_version,&repo,&generation,&commit,&git_policy,&(byte_count as i64),&etag,&source_kind],
        ).await?;
        for batch in docs.chunks(256) {
            let paths: Vec<_> = batch.iter().map(|doc| doc.path).collect();
            let source_paths: Vec<_> = batch.iter().map(|doc| doc.source_path).collect();
            let items: Vec<_> = batch.iter().map(|doc| doc.item).collect();
            let kinds: Vec<_> = batch.iter().map(|doc| doc.kind).collect();
            let lines: Vec<_> = batch.iter().map(|doc| doc.line).collect();
            let bodies: Vec<_> = batch.iter().map(|doc| doc.markdown.as_bytes()).collect();
            let origins: Vec<_> = batch.iter().map(|doc| doc.origins.as_ref()).collect();
            tx.execute(
                "INSERT INTO git_catalog.markdown_documents
                   (source_id,digest,path,source_path,item,kind,line,markdown,source_kind,origins)
                 SELECT $1,$2,p,s,i,k,l,b,$9,o FROM
                 unnest($3::text[],$4::text[],$5::text[],$6::text[],$7::bigint[],$8::bytea[],$10::jsonb[])
                 AS docs(p,s,i,k,l,b,o)",
                &[&source,&snapshot,&paths,&source_paths,&items,&kinds,&lines,&bodies,&source_kind,&origins],
            ).await?;
        }
    }
    if let Some(receipt) = receipt {
        let key = job.build_key.as_deref().ok_or("missing build identity")?;
        tx.execute(
            "INSERT INTO git_catalog.markdown_build_receipts
              (job_id,attempt,source_id,snapshot_digest,build_key,receipt) VALUES ($1,$2,$3,$4,$5,$6)",
            &[&job.id, &job.attempt, &source, &snapshot, &key, &receipt],
        ).await?;
    }
    Ok(())
}

pub async fn prune(client: &Client) -> Result<()> {
    // Keep previous hosted snapshots through outstanding cursors and Git snapshots through generation retention.
    client
        .execute(
            "DELETE FROM git_catalog.markdown_snapshots m USING git_catalog.markdown_approvals a
          WHERE m.source_id = a.source_id AND (a.revoked OR m.policy_version <> a.policy_version
            OR m.retired_at <= clock_timestamp() - interval '24 hours'
            OR (m.repository_id IS NOT NULL AND NOT EXISTS (
                SELECT FROM git_catalog.exploration_generations g
                 WHERE (g.repository_id,g.generation_id,g.policy_version) =
                       (m.repository_id,m.generation_id,m.git_policy_version))))",
            &[],
        )
        .await?;
    client.execute(
        "DELETE FROM git_catalog.markdown_jobs j USING git_catalog.markdown_approvals a
          WHERE j.source_id = a.source_id AND j.state NOT IN ('queued','running')
            AND j.due < clock_timestamp() - interval '30 days'
            AND (j.repository_id IS NULL OR j.state = 'cancelled' OR a.revoked OR j.policy_version <> a.policy_version
              OR NOT EXISTS (SELECT FROM git_catalog.exploration_generations g WHERE g.is_active
                    AND (g.repository_id,g.generation_id,g.policy_version) =
                        (j.repository_id,j.generation_id,j.git_policy_version)))", &[],
    ).await?;
    Ok(())
}
