//! Reviewed sysroot inputs and verified Rustdoc artifact handoff.

use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::{BufReader, Read, Seek},
    time::Instant,
};

use docs_mcp_core::{
    Result,
    builder::{
        Artifact, SYSROOT_BUNDLE_BYTES, SYSROOT_FORMAT, SYSROOT_MANIFEST_BYTES, SYSROOT_RELEASE,
    },
    git::{ObjectFormat, ObjectType, Oid},
    markdown::{Approval, GeneratedDocument, Input, clean_path, digest, valid_digest},
};
use docs_mcp_git::reader::{Batch, TreeMode};
use docs_mcp_storage::publication::read_sysroot_export;
use serde::{Deserialize, Serialize, de::IgnoredAny};
use serde_json::{Value, json};
use tokio_postgres::Client;

use super::{git, jobs::Job, registry, sysroot_projection};

pub use sysroot_projection::Error as ProjectionError;
pub const PROJECTION_VERSION: i16 = sysroot_projection::VERSION;

pub const REVIEW_NAME: &str = "sysroot-review.json";
pub const REVIEW_BYTES: usize = 32 * 1024 * 1024;
const BACKTRACE: &str = "library/backtrace";
const RELEASE_COMMIT: &str = "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf";
const RELEASE_TAG: &str = "cb66036c61403d002f3e093b9952d660eab7892c";
const BACKTRACE_COMMIT: &str = "d902726a1dcdc1e1c66f73d1162181b5423c645b";
const FILES: usize = 100_000;
const SINGLE_FILE: usize = 8 * 1024 * 1024;
const SOURCE_FACTS_BYTES: usize = 64 * 1024 * 1024;
const REGULAR: u32 = 0o100644;
const EXECUTABLE: u32 = 0o100755;
const RUSTC: &str = "rustc 1.100.1 (20ddd0171 2026-11-25)";
const RUSTDOC: &str = "rustdoc 1.100.1 (20ddd0171 2026-11-25)";
const CARGO: &str = "cargo 1.100.1 (3acc79c0c 2026-11-05)";

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Review {
    version: u8,
    pub(super) tag_oid: String,
    profile_sha256: String,
    pub(super) provision_sha256: String,
    backtrace_commit: String,
    source_files: Vec<Entry>,
    backtrace_files: Vec<Entry>,
    links: Vec<Link>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    path: String,
    oid: String,
    mode: u32,
    bytes: usize,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Link {
    path: String,
    oid: String,
    target: String,
}

fn blob_oid(value: &str) -> bool {
    value.len() == 40 && Oid::parse(ObjectFormat::Sha1, value.as_bytes()).is_ok()
}

fn regular_path(path: &str) -> bool {
    clean_path(path)
        && path
            .split('/')
            .all(|part| !part.eq_ignore_ascii_case(".git"))
        && !path.ends_with(".cargo/config")
        && !path.ends_with(".cargo/config.toml")
        && !path.chars().any(char::is_control)
}

fn below_backtrace(path: &str) -> bool {
    path.strip_prefix(BACKTRACE)
        .is_some_and(|tail| tail.starts_with('/'))
}

fn resolve_link(path: &str, target: &str) -> Option<String> {
    if target.is_empty()
        || target.len() > 1024
        || target.starts_with('/')
        || target
            .chars()
            .any(|ch| ch.is_control() || matches!(ch, '\\' | ':'))
    {
        return None;
    }
    let mut resolved: Vec<&str> = path.split('/').collect();
    resolved.pop()?;
    for part in target.split('/') {
        match part {
            ".." => {
                resolved.pop()?;
            }
            "." => {}
            "" => return None,
            _ => resolved.push(part),
        }
    }
    let resolved = resolved.join("/");
    regular_path(&resolved).then_some(resolved)
}

impl Review {
    pub fn validate(&self, approval: &Approval, fixtures: bool) -> Result<()> {
        let Input::RustSysrootRustdoc {
            release,
            commit_oid,
            approved_generation: Some(_),
            profile_sha256: Some(profile),
            review_sha256: Some(review),
            ..
        } = &approval.input
        else {
            return Err("missing immutable sysroot approval coordinates".into());
        };
        let total = self.source_files.len() + self.backtrace_files.len() + self.links.len();
        if self.version != 1
            || &self.profile_sha256 != profile
            || !valid_digest(&self.provision_sha256)
            || !blob_oid(&self.tag_oid)
            || !blob_oid(&self.backtrace_commit)
            || !blob_oid(commit_oid)
            || (!fixtures
                && (release != SYSROOT_RELEASE
                    || commit_oid != RELEASE_COMMIT
                    || self.tag_oid != RELEASE_TAG
                    || self.backtrace_commit != BACKTRACE_COMMIT))
            || total > FILES
            || self.source_files.is_empty()
            || self.backtrace_files.is_empty()
        {
            return Err("invalid sysroot review identity or inventory".into());
        }

        let mut paths = BTreeSet::new();
        let mut bytes = 0usize;
        for (entries, submodule) in [(&self.source_files, false), (&self.backtrace_files, true)] {
            if entries.windows(2).any(|pair| pair[0].path >= pair[1].path) {
                return Err("unordered sysroot review paths".into());
            }
            for entry in entries {
                if !regular_path(&entry.path)
                    || entry.path == BACKTRACE
                    || below_backtrace(&entry.path) != submodule
                    || !blob_oid(&entry.oid)
                    || !matches!(entry.mode, REGULAR | EXECUTABLE)
                    || entry.bytes > SINGLE_FILE
                    || !paths.insert(entry.path.as_str())
                {
                    return Err("invalid sysroot review entry".into());
                }
                bytes += entry.bytes;
                if bytes > SYSROOT_BUNDLE_BYTES {
                    return Err("sysroot review exceeds byte limit".into());
                }
            }
        }
        if self
            .links
            .windows(2)
            .any(|pair| pair[0].path >= pair[1].path)
        {
            return Err("unordered sysroot review links".into());
        }
        for link in &self.links {
            if !regular_path(&link.path)
                || below_backtrace(&link.path)
                || link.path == BACKTRACE
                || !blob_oid(&link.oid)
                || resolve_link(&link.path, &link.target)
                    .is_none_or(|target| Self::get(&self.source_files, &target).is_none())
                || !paths.insert(&link.path)
            {
                return Err("invalid or chained sysroot link".into());
            }
        }
        for path in paths {
            if path.match_indices('/').any(|(at, _)| {
                Self::get(&self.source_files, &path[..at]).is_some()
                    || Self::get(&self.backtrace_files, &path[..at]).is_some()
                    || self
                        .links
                        .binary_search_by(|link| link.path.as_str().cmp(&path[..at]))
                        .is_ok()
            }) {
                return Err("overlapping sysroot review paths".into());
            }
        }
        let encoded = serde_json::to_vec(self)?;
        if encoded.len() > REVIEW_BYTES || &digest(&encoded) != review {
            return Err("sysroot review differs from approved digest".into());
        }
        Ok(())
    }

    fn get<'a>(entries: &'a [Entry], path: &str) -> Option<&'a Entry> {
        let index = entries
            .binary_search_by(|entry| entry.path.as_str().cmp(path))
            .ok()?;
        entries.get(index)
    }

    pub(super) fn origin(&self, filename: &str) -> Option<&str> {
        let path = filename
            .strip_prefix("/work/run/workspace/")
            .unwrap_or(filename);
        let path = path.strip_prefix("./").unwrap_or(path);
        let find = |path| {
            Self::get(&self.source_files, path)
                .or_else(|| Self::get(&self.backtrace_files, path))
                .map(|entry| entry.path.as_str())
        };
        if path.len() > 1024 {
            return None;
        }
        if !path.contains("/../") && !path.contains("/./") {
            return find(path);
        }
        let mut parts = Vec::new();
        for part in path.split('/') {
            match part {
                ".." => {
                    if !self.contains_directory(&parts.join("/")) {
                        return None;
                    }
                    parts.pop()?;
                }
                "." => {}
                value if regular_path(value) => parts.push(value),
                _ => return None,
            }
        }
        find(&parts.join("/"))
    }

    fn contains_directory(&self, path: &str) -> bool {
        let prefix = format!("{path}/");
        [&self.source_files, &self.backtrace_files]
            .iter()
            .any(|entries| {
                let index = entries.partition_point(|entry| entry.path.as_str() < prefix.as_str());
                entries
                    .get(index)
                    .is_some_and(|entry| entry.path.starts_with(&prefix))
            })
    }

    pub(super) fn source_paths(&self) -> impl Iterator<Item = String> + '_ {
        self.source_files.iter().map(|file| file.path.clone())
    }
}

type Trees = BTreeMap<Oid, BTreeMap<Vec<u8>, (TreeMode, Oid)>>;

fn lookup(
    batch: &mut Batch<'_>,
    trees: &mut Trees,
    root: Oid,
    path: &str,
) -> Result<(TreeMode, Oid)> {
    let mut current = root;
    let mut parts = path.split('/').peekable();
    while let Some(part) = parts.next() {
        if let std::collections::btree_map::Entry::Vacant(entry) = trees.entry(current) {
            entry.insert(
                batch
                    .tree(current)?
                    .into_iter()
                    .map(|entry| (entry.name, (entry.mode, entry.oid)))
                    .collect(),
            );
        }
        let (mode, oid) = trees[&current]
            .get(part.as_bytes())
            .ok_or("reviewed sysroot path unavailable")?;
        if parts.peek().is_none() {
            return Ok((mode.clone(), *oid));
        }
        if *mode != TreeMode::Directory {
            return Err("sysroot path traverses a non-directory".into());
        }
        current = *oid;
    }
    Err("empty sysroot path".into())
}

fn export_blob(
    batch: &mut Batch<'_>,
    archive: &mut tar::Builder<File>,
    path: &str,
    oid: Oid,
    reviewed: &Entry,
    total: &mut usize,
) -> Result<()> {
    let info = batch.info(oid)?.ok_or("sysroot blob unavailable")?;
    if info.kind != ObjectType::Blob || info.size != reviewed.bytes {
        return Err("sysroot blob size or kind differs from review".into());
    }
    *total += info.size;
    if *total > SYSROOT_BUNDLE_BYTES {
        return Err("sysroot export exceeded byte budget".into());
    }
    let bytes = batch.contents(oid, ObjectType::Blob)?;
    registry::append(
        archive,
        &format!("workspace/{path}"),
        &bytes,
        reviewed.mode == EXECUTABLE,
    )
}

pub(super) async fn archive(
    client: &mut Client,
    job: &Job,
    fixtures: bool,
) -> Result<tar::Builder<File>> {
    let review = job
        .sysroot_review
        .as_ref()
        .ok_or("missing sysroot review")?;
    review.validate(&job.approval, fixtures)?;
    let manifest = serde_json::to_vec(review)?;
    let (_, reference, _) = job
        .approval
        .input
        .git_coordinates()
        .ok_or("missing sysroot ref")?;
    let reference = reference.as_bytes().to_vec();
    let snapshot = job.git.as_ref().ok_or("missing sysroot Git generation")?;
    let commit = snapshot.commit;
    let policy = snapshot.policy;

    read_sysroot_export(
        client,
        snapshot.repository,
        snapshot.generation,
        move |generation, reader| {
            let review: Review = serde_json::from_slice(&manifest)?;
            let approval = generation
                .exploration
                .as_ref()
                .ok_or("missing sysroot Git approval")?;
            if approval.policy_version != policy
                || generation.format != ObjectFormat::Sha1
                || (!fixtures
                    && !matches!(
                        approval.identity.as_str(),
                        "https://github.com/rust-lang/rust"
                            | "https://github.com/rust-lang/rust.git"
                    ))
                || !generation.refs.iter().any(|entry| {
                    entry.name.bytes() == reference
                        && entry.peeled_commit == Some(commit)
                        && entry.target.to_string() == review.tag_oid
                        && (fixtures || entry.kind == ObjectType::Tag)
                })
            {
                return Err("sysroot approved ref, origin or generation changed".into());
            }
            let mut trees = Trees::new();
            let root = reader.with_batch(|batch| -> Result<_> {
                let root = batch.commit(commit)?.tree;
                let (mode, oid) = lookup(batch, &mut trees, root, BACKTRACE)?;
                if mode != TreeMode::Gitlink || oid.to_string() != review.backtrace_commit {
                    return Err("sysroot backtrace Gitlink differs from review".into());
                }
                Ok(root)
            })?;
            let mut archive = tar::Builder::new(git::spool()?);
            registry::append(&mut archive, REVIEW_NAME, &manifest, false)?;

            let mut total = manifest.len();
            let mut pending = review.source_files.as_slice();
            while !pending.is_empty() {
                reader.with_batch(|batch| -> Result<_> {
                    let mut group_bytes = 0;
                    while let Some((entry, rest)) = pending.split_first() {
                        let (mode, oid) = lookup(batch, &mut trees, root, &entry.path)?;
                        if !approval
                            .policy
                            .scope
                            .allows_leaf_path(entry.path.as_bytes())
                            || mode
                                != if entry.mode == EXECUTABLE {
                                    TreeMode::Executable
                                } else {
                                    TreeMode::Regular
                                }
                            || oid.to_string() != entry.oid
                        {
                            return Err("sysroot blob differs from approved Git entry".into());
                        }
                        export_blob(batch, &mut archive, &entry.path, oid, entry, &mut total)?;
                        pending = rest;
                        group_bytes += entry.bytes;
                        if group_bytes >= 48 * 1024 * 1024
                            || (review.source_files.len() - pending.len()).is_multiple_of(4096)
                        {
                            break;
                        }
                    }
                    Ok(())
                })?;
            }
            for link in &review.links {
                reader.with_batch(|batch| -> Result<_> {
                    let (mode, oid) = lookup(batch, &mut trees, root, &link.path)?;
                    if !approval.policy.scope.allows_leaf_path(link.path.as_bytes())
                        || mode != TreeMode::Symlink
                        || oid.to_string() != link.oid
                        || batch.contents(oid, ObjectType::Blob)? != link.target.as_bytes()
                    {
                        return Err("sysroot link differs from approved Git entry".into());
                    }
                    let path =
                        resolve_link(&link.path, &link.target).ok_or("invalid sysroot link")?;
                    let target = Review::get(&review.source_files, &path)
                        .ok_or("unreviewed sysroot link target")?;
                    let oid = Oid::parse(ObjectFormat::Sha1, target.oid.as_bytes())?;
                    export_blob(batch, &mut archive, &link.path, oid, target, &mut total)
                })?;
            }
            archive.finish()?;
            Ok(archive)
        },
    )
    .await
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Manifest {
    version: u8,
    build_key: String,
    bundle_sha256: String,
    release: String,
    commit_oid: String,
    target: String,
    format: u32,
    rustc: String,
    rustdoc: String,
    cargo: String,
    artifacts: Vec<Artifact>,
}

#[derive(Deserialize)]
struct Header {
    root: u64,
    includes_private: bool,
    format_version: u32,
    target: Target,
}

#[derive(Deserialize)]
struct Target {
    triple: String,
}

#[derive(Deserialize)]
struct Item {
    id: u64,
    name: Option<String>,
    crate_id: u32,
    visibility: Value,
    inner: RootKind,
}

#[derive(Deserialize)]
struct RootKind {
    module: Module,
}

#[derive(Deserialize)]
struct Module {
    is_crate: bool,
}

#[derive(Deserialize)]
struct SourceFields<'a> {
    #[serde(borrow)]
    span: Option<Span<'a>>,
}

#[derive(Deserialize)]
struct Span<'a> {
    #[serde(borrow)]
    filename: std::borrow::Cow<'a, str>,
}

pub(super) struct BoundedRead<'a> {
    pub(super) file: &'a mut File,
    pub(super) deadline: Instant,
}

impl Read for BoundedRead<'_> {
    fn read(&mut self, output: &mut [u8]) -> std::io::Result<usize> {
        if Instant::now() >= self.deadline {
            return Err(std::io::Error::new(
                std::io::ErrorKind::TimedOut,
                "sysroot validation timed out",
            ));
        }
        self.file.read(output)
    }
}

#[derive(Clone, Copy)]
struct Scan<'a> {
    review: &'a Review,
    header: &'a Header,
    name: &'a str,
}

impl<'de> serde::de::Visitor<'de> for Scan<'_> {
    type Value = usize;

    fn expecting(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        output.write_str("Rustdoc crate with a public local root")
    }

    fn visit_map<A: serde::de::MapAccess<'de>>(
        self,
        mut map: A,
    ) -> std::result::Result<usize, A::Error> {
        use serde::de::Error as _;
        let mut index = None;
        while let Some(key) = map.next_key::<String>()? {
            if key == "index" {
                if index.is_some() {
                    return Err(A::Error::duplicate_field("index"));
                }
                index = Some(map.next_value_seed(Index(self))?);
            } else {
                map.next_value::<IgnoredAny>()?;
            }
        }
        index.ok_or_else(|| A::Error::missing_field("index"))
    }
}

struct Index<'a>(Scan<'a>);

impl<'de> serde::de::DeserializeSeed<'de> for Index<'_> {
    type Value = usize;

    fn deserialize<D: serde::Deserializer<'de>>(
        self,
        input: D,
    ) -> std::result::Result<usize, D::Error> {
        input.deserialize_map(self)
    }
}

impl<'de> serde::de::Visitor<'de> for Index<'_> {
    type Value = usize;

    fn expecting(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        output.write_str("bounded Rustdoc item index")
    }

    fn visit_map<A: serde::de::MapAccess<'de>>(
        self,
        mut map: A,
    ) -> std::result::Result<usize, A::Error> {
        use serde::de::Error as _;
        let root = self.0.header.root;
        let mut ids = BTreeSet::new();
        let mut mapped = 0;
        while let Some(id) = map.next_key::<String>()? {
            let id: u64 = id.parse().map_err(A::Error::custom)?;
            if !ids.insert(id) || ids.len() > 1_000_000 {
                return Err(A::Error::custom(
                    "invalid Rustdoc index size or repeated item",
                ));
            }
            if id == root {
                let item: Item = map.next_value()?;
                if item.id != root
                    || item.name.as_deref() != Some(self.0.name)
                    || item.crate_id != 0
                    || item.visibility != "public"
                    || !item.inner.module.is_crate
                {
                    return Err(A::Error::custom("invalid Rustdoc public crate root"));
                }
            } else {
                let item: SourceFields<'_> = map.next_value()?;
                if item
                    .span
                    .is_some_and(|span| self.0.review.origin(&span.filename).is_some())
                {
                    mapped += 1;
                }
            }
        }
        if !ids.contains(&root) {
            return Err(A::Error::custom("Rustdoc crate root missing"));
        }
        Ok(mapped)
    }
}

pub fn verify(
    job: &Job,
    descriptors: &[Artifact],
    files: &mut [File],
    deadline: Instant,
) -> Result<Value> {
    use serde::Deserializer as _;
    let review = job
        .sysroot_review
        .as_ref()
        .ok_or("unreviewed sysroot completion")?;
    if files.len() != 4 || descriptors.len() != 4 {
        return Err("incomplete sysroot artifact set".into());
    }
    let mut manifest = Vec::new();
    (&mut files[0])
        .take(SYSROOT_MANIFEST_BYTES as u64 + 1)
        .read_to_end(&mut manifest)?;
    if manifest.len() > SYSROOT_MANIFEST_BYTES {
        return Err("oversized sysroot manifest".into());
    }
    let manifest: Manifest = serde_json::from_slice(&manifest)?;
    let identity = job
        .build_identity
        .as_ref()
        .ok_or("sysroot build identity missing")?;
    let Input::RustSysrootRustdoc {
        release,
        commit_oid,
        target,
        ..
    } = &job.approval.input
    else {
        return Err("unexpected sysroot approval kind".into());
    };
    if manifest.version != 1
        || Some(&manifest.build_key) != job.build_key.as_ref()
        || identity.get("bundle_sha256").and_then(Value::as_str) != Some(&manifest.bundle_sha256)
        || &manifest.release != release
        || &manifest.commit_oid != commit_oid
        || &manifest.target != target
        || manifest.format != SYSROOT_FORMAT
        || manifest.rustc != RUSTC
        || manifest.rustdoc != RUSTDOC
        || manifest.cargo != CARGO
        || manifest.artifacts != descriptors[1..]
    {
        return Err("sysroot manifest differs from verified lease and artifacts".into());
    }
    let mut crates = Vec::with_capacity(3);
    for ((name, file), descriptor) in ["alloc", "core", "std"]
        .into_iter()
        .zip(&mut files[1..])
        .zip(&descriptors[1..])
    {
        let header: Header =
            serde_json::from_reader(BufReader::new(BoundedRead { file, deadline }))?;
        if header.format_version != SYSROOT_FORMAT {
            return Err(ProjectionError::Format.into());
        }
        if header.includes_private || header.target.triple != *target {
            return Err("wrong sysroot target or visibility".into());
        }
        file.rewind()?;
        let mut data =
            serde_json::Deserializer::from_reader(BufReader::new(BoundedRead { file, deadline }));
        let origins = data.deserialize_map(Scan {
            review,
            header: &header,
            name,
        })?;
        data.end()?;
        file.rewind()?;
        crates.push(json!({"crate":name,"bytes":descriptor.bytes,"sha256":descriptor.sha256,"mapped_spans":origins}));
    }
    Ok(json!({
        "version":1, "release":release, "target":target, "format":SYSROOT_FORMAT,
        "rustc":manifest.rustc, "rustdoc":manifest.rustdoc, "cargo":manifest.cargo,
        "manifest_sha256":descriptors[0].sha256, "crates":crates,
    }))
}

fn doc_includes(review: &Review, path: &str, bytes: &[u8]) -> Vec<(usize, Option<String>)> {
    let Ok(source) = std::str::from_utf8(bytes) else {
        return Vec::new();
    };
    source
        .lines()
        .enumerate()
        .filter_map(|(number, line)| {
            let attribute = line.trim_start();
            if !attribute.starts_with('#')
                || !attribute.contains("doc")
                || !attribute.contains("include_str!")
            {
                return None;
            }
            let target = attribute
                .split_once("include_str!")
                .and_then(|(_, rest)| rest.trim_start().strip_prefix('('))
                .and_then(|rest| rest.trim_start().strip_prefix('"'))
                .and_then(|rest| rest.split_once('"').map(|(target, _)| target))
                .filter(|target| !target.contains(['\\', ':']) && !target.starts_with('/'))
                .and_then(|target| {
                    let source_dir = path.rsplit_once('/')?.0;
                    review
                        .origin(&format!("{source_dir}/{target}"))
                        .map(str::to_owned)
                });
            Some((number + 1, target))
        })
        .collect()
}

/// Validate source coordinates using the same immutable Git generation as the
/// reviewed lease. This read has its own fence and completion rechecks the tip.
pub async fn project(
    client: &mut Client,
    job: Job,
    mut files: Vec<File>,
    verified: Value,
    deadline: Instant,
    fixtures: bool,
) -> (Job, Result<(Vec<GeneratedDocument>, Value)>) {
    let projection = async {
        let snapshot = job.git.as_ref().ok_or("missing sysroot Git generation")?;
        let source = job.approval.source_id.clone();
        let review = serde_json::to_vec(
            job.sysroot_review
                .as_ref()
                .ok_or("missing sysroot review")?,
        )?;
        let approval = serde_json::to_vec(&job.approval)?;
        let commit = snapshot.commit;
        read_sysroot_export(
            client,
            snapshot.repository,
            snapshot.generation,
            move |generation, reader| {
                let review: Review = serde_json::from_slice(&review)?;
                let approval: Approval = serde_json::from_slice(&approval)?;
                let policy = &generation
                    .exploration
                    .as_ref()
                    .ok_or("missing sysroot Git approval")?
                    .policy;
                let mut trees = Trees::new();
                let mut sources = BTreeMap::new();
                let mut fact_bytes = 0usize;
                let root =
                    reader.with_batch(|batch| -> Result<_> { Ok(batch.commit(commit)?.tree) })?;
                let mut entries = review
                    .source_files
                    .iter()
                    .filter(|entry| {
                        entry.path.starts_with("library/") && entry.path.ends_with(".rs")
                    })
                    .peekable();
                while entries.peek().is_some() {
                    reader.with_batch(|batch| -> Result<()> {
                        let mut read = 0usize;
                        for entry in entries.by_ref().take(1024) {
                            if Instant::now() >= deadline {
                                return Err(ProjectionError::Budget.into());
                            }
                            let (mode, oid) = lookup(batch, &mut trees, root, &entry.path)?;
                            if !policy.scope.allows_leaf_path(entry.path.as_bytes())
                                || !matches!(mode, TreeMode::Executable | TreeMode::Regular)
                                || oid.to_string() != entry.oid
                                || batch.info(oid)?.is_none_or(|info| info.size != entry.bytes)
                            {
                                return Err(
                                    "sysroot provenance differs from approved Git entry".into()
                                );
                            }
                            let bytes = batch.contents(oid, ObjectType::Blob)?;
                            read += bytes.len();
                            let lines = bytes.iter().filter(|&&byte| byte == b'\n').count() + 1;
                            let includes = doc_includes(&review, &entry.path, &bytes);
                            let facts = 128
                                + entry.path.len()
                                + lines * size_of::<u32>()
                                + includes
                                    .iter()
                                    .map(|(_, path)| 64 + path.as_ref().map_or(0, String::len))
                                    .sum::<usize>();
                            fact_bytes = fact_bytes
                                .checked_add(facts)
                                .ok_or(ProjectionError::Budget)?;
                            if fact_bytes > SOURCE_FACTS_BYTES {
                                return Err(ProjectionError::Budget.into());
                            }
                            sources.insert(
                                entry.path.clone(),
                                sysroot_projection::SourceFile {
                                    columns: bytes
                                        .split(|&byte| byte == b'\n')
                                        .map(|line| line.len() as u32)
                                        .collect(),
                                    doc_includes: includes,
                                },
                            );
                            if read >= 32 * 1024 * 1024 {
                                break;
                            }
                        }
                        Ok(())
                    })?;
                }
                let (documents, coverage) = sysroot_projection::project(
                    &mut files[1..],
                    &review,
                    &sources,
                    &approval,
                    deadline,
                    fixtures,
                )?;
                Ok((
                    documents,
                    json!({
                        "version": PROJECTION_VERSION,
                        "source_id": source,
                        "api_scope": "public_std",
                        "coverage": coverage,
                        "artifacts": verified,
                    }),
                ))
            },
        )
        .await
    }
    .await;
    (job, projection)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde::Deserializer as _;

    #[test]
    fn links_materialize_only_a_contained_target() {
        assert_eq!(
            resolve_link("src/tools/license", "../../LICENSE-MIT").as_deref(),
            Some("LICENSE-MIT")
        );
        for target in ["../../../escape", "/host", "../.git/config", "../", "a\\b"] {
            assert_eq!(resolve_link("src/tools/license", target), None);
        }
    }

    #[test]
    fn crate_index_requires_a_public_local_module_and_counts_only_reviewed_spans() {
        let review = Review {
            version: 1,
            tag_oid: RELEASE_TAG.into(),
            profile_sha256: "a".repeat(64),
            provision_sha256: "b".repeat(64),
            backtrace_commit: BACKTRACE_COMMIT.into(),
            source_files: vec![Entry {
                path: "library/alloc/src/lib.rs".into(),
                oid: RELEASE_COMMIT.into(),
                mode: REGULAR,
                bytes: 1,
            }],
            backtrace_files: vec![],
            links: vec![],
        };
        fn scan(review: &Review, value: &Value) -> Result<usize> {
            let encoded = value.to_string();
            let header: Header = serde_json::from_str(&encoded)?;
            let mut json = serde_json::Deserializer::from_str(&encoded);
            let result = json.deserialize_map(Scan {
                review,
                header: &header,
                name: "alloc",
            })?;
            json.end()?;
            Ok(result)
        }
        let good = json!({
            "format_version":61, "root":4, "includes_private":false,
            "target":{"triple":"x86_64-unknown-linux-gnu"},
            "index":{
                "4":{"id":4,"name":"alloc","crate_id":0,"visibility":"public","inner":{"module":{"is_crate":true}}},
                "5":{"span":{"filename":"/work/run/workspace/library/alloc/src/lib.rs"}},
                "6":{"span":{"filename":"/unmapped/library/alloc/src/lib.rs"}},
                "7":{"span":{"filename":"library/alloc/src/../src/lib.rs"}},
                "8":{"span":{"filename":"unknown/../library/alloc/src/lib.rs"}}
            }
        });
        assert_eq!(scan(&review, &good).unwrap(), 2);
        for (field, replacement) in [
            ("visibility", json!("default")),
            ("crate_id", json!(12)),
            ("id", json!(321)),
            ("name", json!("std")),
        ] {
            let mut invalid = good.clone();
            invalid["index"]["4"][field] = replacement;
            assert!(scan(&review, &invalid).is_err());
        }
        let mut missing = good;
        missing["root"] = json!(71);
        assert!(scan(&review, &missing).is_err());
    }
}
