//! Private mutual-TLS transport for the isolated Git documentation runner.

use std::{
    collections::BTreeMap,
    future::pending,
    io::Read as _,
    net::{IpAddr, SocketAddr},
    sync::Arc,
    time::{Duration, Instant},
};

use docs_mcp_core::{
    Result,
    builder::{Artifact, BuildIdentity, Builder, PROTOCOL, Profile, SYSROOT_OUTPUT_BYTES},
    markdown::{digest, digest_hex, valid_digest},
};
use docs_mcp_storage::connect;
use docs_mcp_sync::markdown::{
    git,
    jobs::{self, Outcome},
    sysroot,
};
use rustls::{
    RootCertStore, ServerConfig,
    pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
    server::WebPkiClientVerifier,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tokio::{
    io::{AsyncReadExt, AsyncSeekExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::{Mutex, Semaphore},
};
use tokio_rustls::{TlsAcceptor, server::TlsStream};
use uuid::Uuid;

const HEADER_BYTES: usize = 16 * 1024;
const SECRET_DIR: &str = "/run/secrets";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    version: u8,
    request: Request,
}

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case", deny_unknown_fields)]
enum Request {
    Lease,
    Active {
        job_id: Uuid,
        attempt: i32,
        build_key: String,
    },
    Complete {
        job_id: Uuid,
        attempt: i32,
        build_key: String,
        artifacts: Vec<Artifact>,
    },
    Fail {
        job_id: Uuid,
        attempt: i32,
        build_key: String,
        reason: Failure,
    },
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Failure {
    WorkloadFailed,
    Timeout,
    ResourceLimit,
    MissingPrerequisite,
    Confinement,
    InvalidArtifact,
}

impl Failure {
    fn disposition(&self) -> (&'static str, Option<Duration>) {
        match self {
            Self::WorkloadFailed => ("builder_workload_failed", Some(Duration::from_secs(60))),
            Self::Timeout => ("builder_timeout", Some(Duration::from_secs(60))),
            Self::ResourceLimit => ("builder_resource_limit", None),
            Self::MissingPrerequisite => ("builder_missing_prerequisite", None),
            Self::Confinement => ("builder_confinement", None),
            Self::InvalidArtifact => ("builder_invalid_artifact", None),
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Authorized {
    certificate_sha256: String,
    profile: Profile,
}

fn authorization(fixtures: bool) -> Result<BTreeMap<String, Profile>> {
    let path = format!("{SECRET_DIR}/rustdoc-profiles.json");
    let mut bytes = Vec::new();
    std::fs::File::open(path)?
        .take(32769)
        .read_to_end(&mut bytes)?;
    if bytes.len() > 32768 {
        return Err("builder profile configuration too large".into());
    }
    let registrations: Vec<Authorized> = serde_json::from_slice(&bytes)?;
    let mut profiles = BTreeMap::new();
    for entry in registrations {
        entry.profile.validate()?;
        if !valid_digest(&entry.certificate_sha256)
            || (entry.profile.builder != Builder::GitRustdoc
                && !entry.profile.github_docs()
                && !entry.profile.sysroot()
                && (!fixtures || entry.profile.implementation != "synthetic-1"))
            || profiles
                .insert(entry.certificate_sha256, entry.profile)
                .is_some()
        {
            return Err("invalid builder profile authorization".into());
        }
    }
    if profiles.is_empty() || profiles.len() > 16 {
        return Err("invalid number of builder profiles".into());
    }
    Ok(profiles)
}

pub async fn serve() -> Result<()> {
    let bind: SocketAddr = match std::env::var("DOCS_MCP_RUSTDOC_RUNNER_BIND") {
        Ok(value) if !value.is_empty() => value.parse()?,
        Ok(_) | Err(std::env::VarError::NotPresent) => return pending().await,
        Err(error) => return Err(error.into()),
    };
    if bind.ip().is_unspecified() || bind.port() == 0 {
        return Err("Rustdoc runner link requires an explicit private bind address".into());
    }
    match bind.ip() {
        IpAddr::V4(ip)
            if ip.is_private()
                || ip.is_loopback()
                || (cfg!(feature = "phase6-fixtures")
                    && matches!(ip.octets(), [198, 18 | 19, ..])) => {}
        IpAddr::V6(ip) if ip.is_unique_local() || ip.is_loopback() => (),
        _ => return Err("Rustdoc runner link requires a private bind address".into()),
    }

    let profiles = Arc::new(authorization(crate::control::fixture()?.is_some())?);
    let leasing = Arc::new(Mutex::new(()));
    let tls = acceptor()?;
    let listener = TcpListener::bind(bind).await?;
    let slots = Arc::new(Semaphore::new(2));
    let mut handlers = tokio::task::JoinSet::new();
    loop {
        tokio::select! {
            result = listener.accept() => {
                let (socket, _) = result?;
                let Ok(permit) = slots.clone().try_acquire_owned() else { continue; };
                let tls = tls.clone();
                let profiles = profiles.clone();
                let leasing = leasing.clone();
                handlers.spawn(async move {
                    let _permit = permit;
                    if let Err(_error) = handle(tls, socket, &profiles, &leasing).await {
                        #[cfg(feature = "phase6-fixtures")]
                        eprintln!("synthetic Rustdoc runner request failed: {_error:?}");
                    }
                });
            }
            _ = handlers.join_next(), if !handlers.is_empty() => (),
        }
    }
}

fn acceptor() -> Result<TlsAcceptor> {
    let mut roots = RootCertStore::empty();
    for certificate in CertificateDer::pem_file_iter(format!("{SECRET_DIR}/rustdoc-client-ca.crt"))?
    {
        roots.add(certificate?)?;
    }
    let certs = CertificateDer::pem_file_iter(format!("{SECRET_DIR}/rustdoc-server.crt"))?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    let key = PrivateKeyDer::from_pem_file(format!("{SECRET_DIR}/rustdoc-server.key"))?;
    let config =
        ServerConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
            .with_safe_default_protocol_versions()?
            .with_client_cert_verifier(
                WebPkiClientVerifier::builder_with_provider(
                    Arc::new(roots),
                    Arc::new(rustls::crypto::ring::default_provider()),
                )
                .build()?,
            )
            .with_single_cert(certs, key)?;
    Ok(TlsAcceptor::from(Arc::new(config)))
}

async fn handle(
    tls: TlsAcceptor,
    socket: TcpStream,
    profiles: &BTreeMap<String, Profile>,
    leasing: &Mutex<()>,
) -> Result<()> {
    let mut stream = tokio::time::timeout(Duration::from_secs(8), tls.accept(socket)).await??;
    let peer = stream
        .get_ref()
        .1
        .peer_certificates()
        .and_then(|certificates| certificates.first())
        .ok_or("missing runner certificate")?;
    let fingerprint = digest(peer.as_ref());
    let profile = profiles
        .get(&fingerprint)
        .ok_or("unauthorized runner certificate")?;
    let request = tokio::time::timeout(Duration::from_secs(8), read_header(&mut stream)).await??;
    let (mut client, mut driver) = connect("gh_docs_sync").await?;
    let result = tokio::select! {
        result = handle_request(&mut client, &mut stream, request, profile, &fingerprint, leasing) => result,
        _ = &mut driver => Err("builder runner database connection closed".into()),
    };
    driver.abort();
    result
}

async fn read_header(stream: &mut TlsStream<TcpStream>) -> Result<Request> {
    let count = stream.read_u32().await? as usize;
    if count == 0 || count > HEADER_BYTES {
        return Err("invalid Rustdoc runner request size".into());
    }
    let mut header = vec![0; count];
    stream.read_exact(&mut header).await?;
    let envelope: Envelope = serde_json::from_slice(&header)?;
    if envelope.version != PROTOCOL {
        return Err("unsupported builder runner protocol".into());
    }
    Ok(envelope.request)
}

async fn respond(
    stream: &mut TlsStream<TcpStream>,
    header: Value,
    body: Option<(std::fs::File, usize)>,
) -> Result<()> {
    respond_with_deadline(stream, header, body, Duration::from_secs(90)).await
}

async fn respond_with_deadline(
    stream: &mut TlsStream<TcpStream>,
    header: Value,
    body: Option<(std::fs::File, usize)>,
    deadline: Duration,
) -> Result<()> {
    let header = serde_json::to_vec(&header)?;
    if header.len() > HEADER_BYTES {
        return Err("builder response header too large".into());
    }
    tokio::time::timeout(deadline, async {
        stream.write_u32(header.len() as u32).await?;
        stream.write_all(&header).await?;
        if let Some((file, bytes)) = body {
            let mut file = tokio::fs::File::from_std(file).take(bytes as u64);
            if tokio::io::copy(&mut file, stream).await? != bytes as u64 {
                return Err(std::io::Error::other("truncated builder spool"));
            }
        }
        stream.shutdown().await
    })
    .await??;
    Ok(())
}

async fn lease(
    client: &mut tokio_postgres::Client,
    stream: &mut TlsStream<TcpStream>,
    profile: &Profile,
    fingerprint: &str,
    leasing: &Mutex<()>,
) -> Result<()> {
    let job = {
        let _permit = leasing.lock().await;
        jobs::claim(client, profile.builder.kind(), Some((fingerprint, profile))).await?
    };
    let Some(job) = job else {
        return respond(stream, json!({"status":"idle"}), None).await;
    };
    let bundle = match git::bundle(client, &job, crate::control::fixture()?.as_ref()).await {
        Ok(bundle) => bundle,
        Err(_error) => {
            #[cfg(feature = "phase6-fixtures")]
            eprintln!("fixture builder input unavailable: {_error:?}");
            jobs::finish(
                client,
                &job,
                Outcome::Failure {
                    reason: "git_input_unavailable",
                    retry: (!profile.sysroot()).then_some(Duration::from_secs(60)),
                },
            )
            .await?;
            return respond(stream, json!({"status":"input_unavailable"}), None).await;
        }
    };
    let git = job.git.as_ref().ok_or("missing builder Git binding")?;
    let identity = BuildIdentity {
        profile,
        source_id: &job.approval.source_id,
        markdown_policy: job.approval.policy_version,
        repository: git.repository.to_string(),
        generation: git.generation,
        git_policy: git.policy,
        object_format: git.commit.format().name(),
        commit_oid: git.commit.to_string(),
        coordinates: &job.approval.input,
        bundle_sha256: &bundle.sha256,
        converter_version: if job.sysroot_projection.is_some() {
            2
        } else {
            1
        },
    };
    let key = identity.key()?;
    let identity = serde_json::to_value(identity)?;
    let Some(job) = jobs::bind_build(client, &job, fingerprint, &key, &identity).await? else {
        return respond(stream, json!({"status":"rejected"}), None).await;
    };
    let remaining = if job.lease_seconds > 120 {
        job.lease_seconds - 120
    } else {
        0
    };
    respond_with_deadline(
        stream,
        json!({
            "status":"job", "version": PROTOCOL, "job_id":job.id, "attempt":job.attempt,
            "build_key":key, "identity":identity, "package_path":bundle.package_path,
            "body_bytes":bundle.bytes, "execution_seconds":remaining.min(profile.execution_seconds()),
            "expected_artifacts":profile.artifacts(),
        }),
        Some((bundle.archive, bundle.bytes)),
        Duration::from_secs(profile.transfer_seconds()),
    )
    .await
}

async fn handle_request(
    client: &mut tokio_postgres::Client,
    stream: &mut TlsStream<TcpStream>,
    request: Request,
    profile: &Profile,
    fingerprint: &str,
    leasing: &Mutex<()>,
) -> Result<()> {
    let (job_id, attempt, key) = match &request {
        Request::Lease => return lease(client, stream, profile, fingerprint, leasing).await,
        Request::Active {
            job_id,
            attempt,
            build_key,
        }
        | Request::Complete {
            job_id,
            attempt,
            build_key,
            ..
        }
        | Request::Fail {
            job_id,
            attempt,
            build_key,
            ..
        } => (*job_id, *attempt, build_key),
    };
    let Some(job) = jobs::active_job(client, job_id, attempt, fingerprint).await? else {
        return respond(stream, json!({"status":"rejected"}), None).await;
    };
    if job.build_key.as_ref() != Some(key)
        || Builder::from_input(&job.approval.input) != Some(profile.builder)
        || job.build_identity.as_ref().and_then(|v| v.get("profile"))
            != Some(&serde_json::to_value(profile)?)
    {
        return respond(stream, json!({"status":"rejected"}), None).await;
    }
    let accepted = match request {
        Request::Lease => unreachable!(),
        Request::Active { .. } => true,
        Request::Fail { reason, .. } => {
            let (reason, retry) = reason.disposition();
            jobs::finish(client, &job, Outcome::Failure { reason, retry }).await?
        }
        Request::Complete { artifacts, .. } => {
            let expected = profile.artifacts();
            if artifacts.len() != expected.len()
                || artifacts.iter().zip(expected).any(|(entry, (name, max))| {
                    entry.name != *name
                        || !(1..=*max).contains(&entry.bytes)
                        || !valid_digest(&entry.sha256)
                })
                || (profile.sysroot()
                    && artifacts
                        .iter()
                        .try_fold(0usize, |sum, part| sum.checked_add(part.bytes))
                        .is_none_or(|total| total > SYSROOT_OUTPUT_BYTES))
            {
                if profile.sysroot() {
                    jobs::finish(
                        client,
                        &job,
                        Outcome::Failure {
                            reason: "builder_invalid_artifact",
                            retry: None,
                        },
                    )
                    .await?;
                }
                return respond(stream, json!({"status":"rejected"}), None).await;
            }
            if profile.sysroot() {
                return complete_sysroot(client, stream, profile, job, artifacts).await;
            }
            let mut staged = tokio::time::timeout(Duration::from_secs(90), async {
                let mut files = Vec::with_capacity(artifacts.len());
                for artifact in &artifacts {
                    files.push(stage_artifact(stream, artifact).await?);
                }
                Ok::<_, Box<dyn std::error::Error + Send + Sync>>(files)
            })
            .await??;
            let receipt = json!({"identity":job.build_identity, "artifacts":artifacts});
            if staged.len() == 1
                && let Some(mut file) = staged.pop().flatten()
            {
                let mut body = Vec::with_capacity(artifacts[0].bytes);
                file.read_to_end(&mut body).await?;
                match git::complete(client, &job, body, &receipt).await {
                    Ok(result) => {
                        return respond(
                            stream,
                            json!({"status":if result { "accepted" } else { "rejected" }}),
                            None,
                        )
                        .await;
                    }
                    Err(_error) => {
                        #[cfg(feature = "phase6-fixtures")]
                        eprintln!("fixture builder result rejected: {_error:?}");
                    }
                }
            }
            jobs::finish(
                client,
                &job,
                Outcome::Failure {
                    reason: "builder_invalid_artifact",
                    retry: None,
                },
            )
            .await?;
            false
        }
    };
    respond(
        stream,
        json!({"status":if accepted { "accepted" } else { "rejected" }}),
        None,
    )
    .await
}

async fn complete_sysroot(
    client: &mut tokio_postgres::Client,
    stream: &mut TlsStream<TcpStream>,
    profile: &Profile,
    job: jobs::Job,
    artifacts: Vec<Artifact>,
) -> Result<()> {
    let staged = tokio::time::timeout(Duration::from_secs(profile.transfer_seconds()), async {
        let mut files = Vec::with_capacity(artifacts.len());
        for descriptor in &artifacts {
            files.push(
                stage_artifact(stream, descriptor)
                    .await?
                    .ok_or("wrong sysroot artifact digest")?
                    .into_std()
                    .await,
            );
        }
        Ok::<_, Box<dyn std::error::Error + Send + Sync>>(files)
    })
    .await;
    let projection = job.sysroot_projection.is_some();
    let start = Instant::now();
    let deadline = start + Duration::from_secs(if projection { 180 } else { 240 });
    let (job, files, verified) = match staged {
        Ok(Ok(mut files)) => {
            tokio::task::spawn_blocking(move || {
                let verified = sysroot::verify(&job, &artifacts, &mut files, deadline);
                let verified = if projection && Instant::now() >= deadline {
                    Err(sysroot::ProjectionError::Budget.into())
                } else {
                    verified
                };
                (job, files, verified)
            })
            .await?
        }
        Ok(Err(error)) => (job, Vec::new(), Err(error)),
        Err(error) => (job, Vec::new(), Err(error.into())),
    };
    if projection {
        let (job, result) = match verified {
            Ok(summary) => {
                let fixtures = crate::control::fixture()?.is_some();
                sysroot::project(client, job, files, summary, deadline, fixtures).await
            }
            Err(error) => (job, Err(error)),
        };
        let acceptance = if let Ok((documents, receipt)) = &result {
            let artifact = receipt["artifacts"]["manifest_sha256"]
                .as_str()
                .ok_or("missing verified sysroot manifest digest")?;
            let limit = start + Duration::from_secs(235);
            tokio::time::timeout_at(
                limit.into(),
                jobs::finish(
                    client,
                    &job,
                    Outcome::ProjectedSysroot {
                        artifact,
                        docs: documents,
                        receipt,
                    },
                ),
            )
            .await
            .unwrap_or_else(|_| Err(sysroot::ProjectionError::Budget.into()))
        } else {
            Ok(false)
        };
        let accepted = match (result, acceptance) {
            (Ok(_), Ok(accepted)) => accepted,
            (Err(error), _) | (_, Err(error)) => {
                #[cfg(feature = "phase6-fixtures")]
                eprintln!("sysroot projection rejected: {error}");
                let reason = error
                    .downcast_ref::<sysroot::ProjectionError>()
                    .map(sysroot::ProjectionError::reason)
                    .or_else(|| {
                        error
                            .downcast_ref::<jobs::PublicationError>()
                            .map(jobs::PublicationError::reason)
                    })
                    .unwrap_or("builder_invalid_artifact");
                jobs::finish(
                    client,
                    &job,
                    Outcome::Failure {
                        reason,
                        retry: None,
                    },
                )
                .await?;
                false
            }
        };
        return respond(
            stream,
            json!({"status":if accepted { "accepted" } else { "rejected" }}),
            None,
        )
        .await;
    }
    let outcome = match &verified {
        Ok(summary) => Outcome::VerifiedSysroot(summary),
        Err(_error) => {
            #[cfg(feature = "phase6-fixtures")]
            eprintln!("sysroot result rejected: {_error}");
            Outcome::Failure {
                reason: "builder_invalid_artifact",
                retry: None,
            }
        }
    };
    let accepted = jobs::finish(client, &job, outcome).await? && verified.is_ok();
    respond(
        stream,
        json!({"status":if accepted { "accepted" } else { "rejected" }}),
        None,
    )
    .await
}

async fn stage_artifact(
    stream: &mut TlsStream<TcpStream>,
    artifact: &Artifact,
) -> Result<Option<tokio::fs::File>> {
    let mut output = tokio::fs::File::from_std(git::spool()?);
    let mut remaining = artifact.bytes;
    let mut buffer = [0; 64 * 1024];
    let mut hash = Sha256::new();
    while remaining > 0 {
        let count = remaining.min(buffer.len());
        stream.read_exact(&mut buffer[..count]).await?;
        output.write_all(&buffer[..count]).await?;
        hash.update(&buffer[..count]);
        remaining -= count;
    }
    if digest_hex(&hash.finalize()) != artifact.sha256 {
        return Ok(None);
    }
    output.flush().await?;
    output.rewind().await?;
    Ok(Some(output))
}
