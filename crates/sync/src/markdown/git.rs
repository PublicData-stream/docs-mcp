//! Export and validate a single approved Git workspace under reader fences.

use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeSet,
    fs::{File, OpenOptions},
    io::{Read, Seek},
    os::unix::fs::OpenOptionsExt,
    path::Path,
    time::Duration,
};

use docs_mcp_core::{
    Result,
    builder::BUNDLE_BYTES,
    git::{ObjectType, Oid},
    markdown::{DOCUMENTS, GeneratedDocument, Input, clean_path, digest, digest_hex},
};
use docs_mcp_git::reader::{Batch, TreeMode};
use docs_mcp_storage::publication::read_generation;
use tokio_postgres::Client;

use super::{
    convert,
    github_docs::REVIEW_NAME,
    jobs::{self, Job, Outcome},
    registry, sysroot,
};

const EXPORT_BYTES: usize = 96 * 1024 * 1024;
const EXPORT_FILES: usize = 16_384;

struct Workspace {
    archive: Option<tar::Builder<File>>,
    lock: Vec<u8>,
    package_path: String,
    origins: BTreeSet<String>,
}

pub struct Bundle {
    pub package_path: String,
    pub archive: File,
    pub bytes: usize,
    pub sha256: String,
}

pub async fn bundle(
    client: &mut Client,
    job: &Job,
    fixture: Option<&crate::upstream::Fixture>,
) -> Result<Bundle> {
    if job.sysroot_review.is_some() {
        let archive = sysroot::archive(client, job, fixture.is_some()).await?;
        return seal(
            archive,
            String::new(),
            docs_mcp_core::builder::SYSROOT_BUNDLE_BYTES,
        )
        .await;
    }
    let mut archive = if job.github_docs_review.is_some() {
        github_docs_archive(client, job, fixture.is_some()).await?
    } else {
        let mut workspace = export(client, job, true).await?;
        let mut archive = workspace.archive.take().ok_or("missing input archive")?;
        if matches!(job.approval.input, Input::GitRustdoc { .. }) {
            tokio::time::timeout(
                Duration::from_secs(540),
                registry::prefetch(&mut archive, &workspace.lock, fixture),
            )
            .await??;
        }
        return seal(archive, workspace.package_path, BUNDLE_BYTES).await;
    };
    archive.finish()?;
    seal(archive, String::new(), BUNDLE_BYTES).await
}

async fn seal(archive: tar::Builder<File>, package_path: String, maximum: usize) -> Result<Bundle> {
    let mut archive = archive.into_inner()?;
    let bytes = usize::try_from(archive.metadata()?.len())?;
    if !(1..=maximum).contains(&bytes) {
        return Err("build input exceeds byte budget".into());
    }
    archive.rewind()?;
    let sha256 = tokio::task::spawn_blocking(move || -> Result<_> {
        let mut hash = Sha256::new();
        let mut block = [0; 64 * 1024];
        loop {
            let count = archive.read(&mut block)?;
            if count == 0 {
                break;
            }
            hash.update(&block[..count]);
        }
        archive.rewind()?;
        Ok((archive, digest_hex(&hash.finalize())))
    })
    .await??;
    Ok(Bundle {
        package_path,
        archive: sha256.0,
        bytes,
        sha256: sha256.1,
    })
}

pub fn spool() -> Result<File> {
    let root = std::env::var_os("DOCS_MCP_BUILDER_SPOOL");
    let root = root
        .as_deref()
        .map(Path::new)
        .unwrap_or_else(|| Path::new("/git-sync-private"));
    let path = root.join(format!(".builder-{}", uuid::Uuid::now_v7()));
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)?;
    std::fs::remove_file(path)?;
    Ok(file)
}

pub async fn complete(
    client: &mut Client,
    job: &Job,
    raw: Vec<u8>,
    receipt: &Value,
) -> Result<bool> {
    if let Some(review) = &job.github_docs_review {
        let (artifact, documents) = tokio::task::spawn_blocking({
            // The lease and completion reload the same immutable manifest from the catalog.
            let value = serde_json::to_vec(review)?;
            let policy = serde_json::to_vec(&job.approval)?;
            move || -> Result<_> {
                let review: super::github_docs::Review = serde_json::from_slice(&value)?;
                let approval = serde_json::from_slice(&policy)?;
                Ok((digest(&raw), review.project(&approval, &raw)?))
            }
        })
        .await??;
        return jobs::finish(
            client,
            job,
            Outcome::Generated {
                artifact: &artifact,
                docs: &documents,
                receipt,
            },
        )
        .await;
    }
    let workspace = export(client, job, false).await?;
    if !matches!(job.approval.input, Input::GitRustdoc { .. }) {
        let documents: Vec<GeneratedDocument> = serde_json::from_slice(&raw)?;
        let grants = job.approval.validate()?;
        if documents.is_empty()
            || documents.len() > DOCUMENTS
            || documents
                .iter()
                .any(|doc| !doc.valid(&job.approval, &grants, &workspace.origins))
        {
            return Err("missing or unapproved generated Markdown provenance".into());
        }
        return jobs::finish(
            client,
            job,
            Outcome::Generated {
                artifact: &digest(&raw),
                docs: &documents,
                receipt,
            },
        )
        .await;
    }
    let (_, target) = job
        .approval
        .input
        .package_target()
        .ok_or("missing Cargo coordinates")?;
    let target = target.to_owned();
    let grants = job.approval.validate()?;
    let Input::GitRustdoc {
        workspace: root, ..
    } = &job.approval.input
    else {
        return Err("expected Git Rustdoc approval".into());
    };
    let root = root.clone();
    let (artifact, docs) = tokio::task::spawn_blocking(move || -> Result<_> {
        let artifact = digest(&raw);
        let docs = convert::project(&raw, &target, &grants, |span| {
            let local = join(&workspace.package_path, span);
            workspace
                .origins
                .contains(&local)
                .then(|| join(root.as_deref().unwrap_or(""), &local))
        })?;
        Ok((artifact, docs))
    })
    .await??;
    jobs::finish(
        client,
        job,
        Outcome::Publish {
            artifact: &artifact,
            docs: &docs,
            etag: None,
            receipt: Some(receipt),
        },
    )
    .await
}

async fn github_docs_archive(
    client: &mut Client,
    job: &Job,
    fixtures: bool,
) -> Result<tar::Builder<File>> {
    use docs_mcp_storage::publication::read_exploration;
    use std::collections::BTreeMap;
    let review = job
        .github_docs_review
        .as_ref()
        .ok_or("GitHub Docs review unavailable")?;
    review.validate(&job.approval, fixtures)?;
    let manifest = serde_json::to_vec(review)?;
    let (_, reference, _) = job
        .approval
        .input
        .git_coordinates()
        .ok_or("missing GitHub Docs ref")?;
    let reference = reference.as_bytes().to_vec();
    let git = job
        .git
        .as_ref()
        .ok_or("missing GitHub Docs Git generation")?;
    let commit = git.commit;
    let policy = git.policy;
    let mut archive = tar::Builder::new(spool()?);
    read_exploration(
        client,
        git.repository,
        Some(git.generation),
        move |generation, reader| {
            let metadata = generation
                .exploration
                .as_ref()
                .ok_or("missing Git approval")?;
            if metadata.policy_version != policy
                || (!fixtures
                    && !matches!(
                        metadata.identity.as_str(),
                        "https://github.com/github/docs" | "https://github.com/github/docs.git"
                    ))
                || generation.format != commit.format()
                || !generation.refs.iter().any(|entry| {
                    entry.name.bytes() == reference && entry.peeled_commit == Some(commit)
                })
            {
                return Err("GitHub Docs approved ref, origin or generation changed".into());
            }
            let review: super::github_docs::Review = serde_json::from_slice(&manifest)?;
            let lines = review.source_lines();
            registry::append(&mut archive, REVIEW_NAME, &manifest, false)?;
            reader.with_batch(|batch| -> Result<_> {
                let root = batch.commit(commit)?.tree;
                let mut trees = BTreeMap::new();
                let mut size = 0;
                for entry in &review.files {
                    let mut current = root;
                    let mut names = entry.path.split('/').peekable();
                    while let Some(name) = names.next() {
                        if let std::collections::btree_map::Entry::Vacant(slot) =
                            trees.entry(current)
                        {
                            slot.insert(
                                batch
                                    .tree(current)?
                                    .into_iter()
                                    .map(|file| (file.name, (file.oid, file.mode)))
                                    .collect::<BTreeMap<_, _>>(),
                            );
                        }
                        let (oid, mode) = trees[&current]
                            .get(name.as_bytes())
                            .ok_or("reviewed GitHub Docs path is absent")?;
                        if names.peek().is_some() {
                            if *mode != TreeMode::Directory {
                                return Err("invalid GitHub Docs input directory".into());
                            }
                            current = *oid;
                            continue;
                        }
                        if *mode != TreeMode::Regular || oid.to_string() != entry.oid {
                            return Err("GitHub Docs file differs from the reviewed blob".into());
                        }
                        let bytes = bounded_blob(batch, *oid, &mut size)?;
                        if let Some(line) = lines.get(entry.path.as_str())
                            && std::str::from_utf8(&bytes)?.lines().count() < *line as usize
                        {
                            return Err(
                                "GitHub Docs origin line is outside the reviewed blob".into()
                            );
                        }
                        registry::append(
                            &mut archive,
                            &format!("workspace/{}", entry.path),
                            &bytes,
                            false,
                        )?;
                    }
                }
                Ok(archive)
            })
        },
    )
    .await
}

async fn export(client: &mut Client, job: &Job, include_bytes: bool) -> Result<Workspace> {
    let (_, reference, _) = job
        .approval
        .input
        .git_coordinates()
        .ok_or("expected Git approval")?;
    let (root, package) = match &job.approval.input {
        Input::GitRustdoc {
            workspace, package, ..
        } => (workspace.clone(), Some(package.clone())),
        _ => (None, None),
    };
    let git = job.git.as_ref().ok_or("missing Git generation binding")?;
    let reference = reference.as_bytes().to_vec();
    let archive = include_bytes
        .then(spool)
        .transpose()?
        .map(tar::Builder::new);
    let commit = git.commit;
    read_generation(
        client,
        git.repository,
        Some(git.generation),
        move |generation, reader| {
            if generation.format != commit.format()
                || !generation.refs.iter().any(|entry| {
                    entry.name.bytes() == reference && entry.peeled_commit == Some(commit)
                })
            {
                return Err("Git Rustdoc ref and generation differ".into());
            }
            reader.with_batch(|batch| -> Result<_> {
                let mut tree = batch.commit(commit)?.tree;
                if let Some(root) = root {
                    for part in root.split('/') {
                        tree = batch
                            .tree(tree)?
                            .into_iter()
                            .find(|entry| {
                                entry.mode == TreeMode::Directory && entry.name == part.as_bytes()
                            })
                            .ok_or("approved workspace directory unavailable")?
                            .oid;
                    }
                }
                let mut archive = archive;
                let mut manifests = Vec::new();
                let mut origins = BTreeSet::new();
                let mut files = 0;
                let mut size = 0;
                let mut lock = None;
                let mut stack = vec![(String::new(), tree, 0)];
                while let Some((path, oid, depth)) = stack.pop() {
                    for entry in batch.tree(oid)? {
                        let name = std::str::from_utf8(&entry.name)
                            .map_err(|_| "non-UTF-8 build input path")?;
                        let relative = join(&path, name);
                        if !clean_path(&relative)
                            || depth >= 64
                            || (package.is_some() && unsafe_config(&relative))
                        {
                            return Err(
                                "unsupported build input path or Cargo configuration".into()
                            );
                        }
                        match entry.mode {
                            TreeMode::Directory => stack.push((relative, entry.oid, depth + 1)),
                            TreeMode::Regular | TreeMode::Executable => {
                                files += 1;
                                if files > EXPORT_FILES {
                                    return Err("workspace exceeds file budget".into());
                                }
                                if package.is_none() || relative.ends_with(".rs") {
                                    origins.insert(relative.clone());
                                }
                                let manifest = package.is_some() && name == "Cargo.toml";
                                if !include_bytes && !manifest {
                                    continue;
                                }
                                let bytes = bounded_blob(batch, entry.oid, &mut size)?;
                                if manifest {
                                    let parsed: toml::Table = toml::from_str(std::str::from_utf8(
                                        &bytes,
                                    )?)
                                    .map_err(|_| "invalid Cargo manifest in approved workspace")?;
                                    if parsed
                                        .get("package")
                                        .and_then(|p| p.get("name"))
                                        .and_then(toml::Value::as_str)
                                        == package.as_deref()
                                    {
                                        manifests.push(path.clone());
                                    }
                                } else if relative == "Cargo.lock" {
                                    lock = Some(bytes.clone());
                                }
                                if let Some(archive) = archive.as_mut() {
                                    registry::append(
                                        archive,
                                        &format!("workspace/{relative}"),
                                        &bytes,
                                        entry.mode == TreeMode::Executable,
                                    )?;
                                }
                            }
                            TreeMode::Symlink | TreeMode::Gitlink => {
                                return Err(
                                    "build workspace contains a symlink or Git submodule".into()
                                );
                            }
                        }
                    }
                }
                let package_path = match (package.is_some(), manifests.as_slice()) {
                    (false, _) => String::new(),
                    (true, [path]) => path.clone(),
                    _ => {
                        return Err(
                            "approved workspace must contain exactly one selected package".into(),
                        );
                    }
                };
                let lock = if include_bytes && package.is_some() {
                    lock.ok_or("approved workspace requires a committed Cargo.lock")?
                } else {
                    Vec::new()
                };
                Ok(Workspace {
                    archive,
                    lock,
                    package_path,
                    origins,
                })
            })
        },
    )
    .await
}

fn bounded_blob(batch: &mut Batch<'_>, oid: Oid, size: &mut usize) -> Result<Vec<u8>> {
    let info = batch.info(oid)?.ok_or("workspace object unavailable")?;
    if info.kind != ObjectType::Blob || info.size > EXPORT_BYTES - *size {
        return Err("workspace exceeds byte budget".into());
    }
    *size += info.size;
    Ok(batch.contents(oid, ObjectType::Blob)?)
}

fn join(parent: &str, leaf: &str) -> String {
    if parent.is_empty() {
        leaf.to_owned()
    } else {
        format!("{parent}/{leaf}")
    }
}

fn unsafe_config(path: &str) -> bool {
    path.ends_with(".cargo/config") || path.ends_with(".cargo/config.toml")
}
