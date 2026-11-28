//! Reviewed Markdown input and output coordinates shared by Sync and Serve.

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::{
    Result,
    git::{BytePath, Oid, RefName, RepositoryId},
    path_glob::PathGlob,
};

pub const FORMAT: u32 = 61;
pub const DOCUMENT_BYTES: usize = 1024 * 1024;
pub const SNAPSHOT_BYTES: usize = 32 * 1024 * 1024;
pub const SYSROOT_SNAPSHOT_BYTES: usize = 128 * 1024 * 1024;
pub const DOCUMENTS: usize = 50_000;
pub const JSON_BYTES: usize = 128 * 1024 * 1024;

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Approval {
    pub source_id: String,
    pub policy_version: i64,
    pub input: Input,
    pub reviewer: String,
    pub license_evidence: String,
    pub notice: String,
    #[serde(default)]
    pub search: bool,
    pub grants: Vec<Grant>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub external_origins: Vec<String>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Input {
    GitRustdoc {
        repository_id: String,
        reference: String,
        workspace: Option<String>,
        package: String,
        target: String,
    },
    DocsrsRustdoc {
        package: String,
        version: String,
        target: String,
        format: u32,
    },
    GithubDocs {
        repository_id: String,
        reference: String,
        commit_oid: String,
        locale: String,
        product: String,
        version: String,
        page_families: Vec<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        approved_generation: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        profile_sha256: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        review_sha256: Option<String>,
    },
    RustSysrootRustdoc {
        repository_id: String,
        reference: String,
        commit_oid: String,
        release: String,
        target: String,
        api_scope: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        approved_generation: Option<i64>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        profile_sha256: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        review_sha256: Option<String>,
    },
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Grant {
    pub source_path_glob: String,
    pub path_glob: String,
}

pub struct Grants(Vec<(PathGlob, PathGlob)>);

impl Grants {
    pub fn allows(&self, source_path: &str, path: &str) -> bool {
        self.0.iter().any(|(source, output)| {
            source.matches(source_path.as_bytes()) && output.matches(path.as_bytes())
        })
    }
}

impl Input {
    pub fn github_docs_profile(&self) -> Option<&str> {
        match self {
            Self::GithubDocs { profile_sha256, .. } => profile_sha256.as_deref(),
            _ => None,
        }
    }

    pub fn sysroot_profile(&self) -> Option<&str> {
        match self {
            Self::RustSysrootRustdoc { profile_sha256, .. } => profile_sha256.as_deref(),
            _ => None,
        }
    }

    pub fn kind(&self) -> &'static str {
        match self {
            Self::GitRustdoc { .. } => "git_rustdoc",
            Self::DocsrsRustdoc { .. } => "docsrs_rustdoc",
            Self::GithubDocs { .. } => "github_docs",
            Self::RustSysrootRustdoc { .. } => "rust_sysroot_rustdoc",
        }
    }

    pub fn package_target(&self) -> Option<(&str, &str)> {
        match self {
            Self::GitRustdoc {
                package, target, ..
            }
            | Self::DocsrsRustdoc {
                package, target, ..
            } => Some((package, target)),
            _ => None,
        }
    }

    pub fn git_coordinates(&self) -> Option<(&str, &str, Option<&str>)> {
        match self {
            Self::GitRustdoc {
                repository_id,
                reference,
                ..
            } => Some((repository_id, reference, None)),
            Self::GithubDocs {
                repository_id,
                reference,
                commit_oid,
                ..
            }
            | Self::RustSysrootRustdoc {
                repository_id,
                reference,
                commit_oid,
                ..
            } => Some((repository_id, reference, Some(commit_oid))),
            Self::DocsrsRustdoc { .. } => None,
        }
    }
}

impl Approval {
    pub fn validate(&self) -> Result<Grants> {
        self.source_id.parse::<RepositoryId>()?;
        if self.policy_version < 1
            || self
                .input
                .package_target()
                .is_some_and(|(package, target)| !slug(package) || !slug(target))
            || [&self.reviewer, &self.license_evidence, &self.notice]
                .iter()
                .any(|value| value.trim().is_empty() || value.len() > 4096 || value.contains('\0'))
            || !(1..=64).contains(&self.grants.len())
            || self.external_origins.len() > 64
            || !self
                .external_origins
                .iter()
                .all(|identity| valid_digest(identity))
            || self
                .external_origins
                .windows(2)
                .any(|pair| pair[0] >= pair[1])
        {
            return Err("invalid Markdown source approval".into());
        }
        if let Some((repository, reference, commit)) = self.input.git_coordinates() {
            repository.parse::<RepositoryId>()?;
            RefName::new(reference.as_bytes().to_vec())?;
            if !(reference.starts_with("refs/heads/") || reference.starts_with("refs/tags/"))
                || commit.is_some_and(|oid| {
                    let format = match oid.len() {
                        40 => crate::git::ObjectFormat::Sha1,
                        64 => crate::git::ObjectFormat::Sha256,
                        _ => return true,
                    };
                    Oid::parse(format, oid.as_bytes()).is_err()
                })
            {
                return Err("invalid Markdown Git coordinates".into());
            }
        }
        match &self.input {
            Input::GitRustdoc {
                workspace, target, ..
            } if workspace.as_ref().is_some_and(|path| !clean_path(path))
                || target != "x86_64-unknown-linux-gnu" =>
            {
                return Err("invalid Git Rustdoc build coordinates".into());
            }
            Input::DocsrsRustdoc {
                version, format, ..
            } if !exact_version(version) || *format != FORMAT => {
                return Err("unsupported docs.rs release coordinates".into());
            }
            Input::GithubDocs {
                locale,
                product,
                version,
                page_families,
                commit_oid,
                approved_generation,
                profile_sha256,
                review_sha256,
                ..
            } if !slug(locale)
                || !slug(product)
                || !version.split('.').all(slug)
                || version.len() > 128
                || matches!(version.as_str(), "latest" | "stable" | "main")
                || !(1..=16).contains(&page_families.len())
                || !page_families.iter().all(|family| slug(family))
                || page_families.windows(2).any(|pair| pair[0] >= pair[1])
                || !(match (approved_generation, profile_sha256, review_sha256) {
                    (None, None, None) => true,
                    (Some(generation), Some(profile), Some(review)) => {
                        *generation >= 0
                            && valid_digest(profile)
                            && valid_digest(review)
                            && locale == "en"
                            && product == "free-pro-team"
                            && *version == format!("git-{commit_oid}")
                            && page_families == &["get-started-articles"]
                            && self.external_origins.is_empty()
                    }
                    _ => false,
                }) =>
            {
                return Err("invalid GitHub Docs partition".into());
            }
            Input::RustSysrootRustdoc {
                reference,
                release,
                target,
                api_scope,
                approved_generation,
                profile_sha256,
                review_sha256,
                ..
            } if !exact_version(release)
                || release.contains(['-', '+'])
                || reference.strip_prefix("refs/tags/") != Some(release)
                || !slug(target)
                || !slug(api_scope)
                || !match (approved_generation, profile_sha256, review_sha256) {
                    (None, None, None) => true,
                    (Some(generation), Some(profile), Some(review)) => {
                        *generation >= 0
                            && valid_digest(profile)
                            && valid_digest(review)
                            && target == crate::builder::CARGO_TARGET
                            && api_scope == "public_std"
                    }
                    _ => false,
                } =>
            {
                return Err("invalid Rust sysroot partition".into());
            }
            _ => {}
        }
        self.grants
            .iter()
            .map(|grant| {
                Ok((
                    PathGlob::compile(grant.source_path_glob.as_bytes())?,
                    PathGlob::compile(grant.path_glob.as_bytes())?,
                ))
            })
            .collect::<Result<Vec<_>>>()
            .map(Grants)
    }
}

pub fn slug(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value.as_bytes()[0].is_ascii_alphanumeric()
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
}

pub fn exact_version(value: &str) -> bool {
    value.len() <= 96
        && semver::Version::parse(value).is_ok_and(|parsed| parsed.to_string() == value)
}

pub fn clean_path(path: &str) -> bool {
    BytePath::encode(path.as_bytes()).is_ok()
        && path.len() <= 1024
        && !path.contains('\\')
        && !path.contains(':')
        && !path.chars().any(char::is_control)
        && !path
            .split('/')
            .any(|part| part.eq_ignore_ascii_case(".git"))
}

pub fn digest(bytes: &[u8]) -> String {
    digest_hex(&Sha256::digest(bytes))
}

pub fn digest_hex(bytes: &[u8]) -> String {
    use std::fmt::Write;
    let mut text = String::with_capacity(64);
    for byte in bytes {
        write!(&mut text, "{byte:02x}").expect("write to string");
    }
    text
}

pub fn valid_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Document {
    pub path: String,
    pub source_path: String,
    pub item: String,
    pub kind: String,
    pub line: u64,
    pub markdown: String,
}

impl Document {
    pub fn valid(&self) -> bool {
        clean_path(&self.path)
            && self.path.starts_with("rustdoc/")
            && self.path.ends_with(".md")
            && clean_path(&self.source_path)
            && self.source_path.ends_with(".rs")
            && !self.item.is_empty()
            && self.item.len() <= 1024
            && !self.item.chars().any(char::is_control)
            && slug(&self.kind)
            && self.line > 0
            && self.line <= i64::MAX as u64
            && !self.markdown.is_empty()
            && self.markdown.len() <= DOCUMENT_BYTES
            && !self.markdown.contains('\0')
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Origin {
    Repository {
        path: String,
        line: Option<u64>,
    },
    External {
        input_digest: String,
        path: String,
        line: Option<u64>,
    },
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct GeneratedDocument {
    pub path: String,
    pub item: String,
    pub kind: String,
    pub markdown: String,
    // First origin identifies the authored article or original definition.
    pub origins: Vec<Origin>,
}

impl GeneratedDocument {
    pub fn primary(&self) -> Option<(&str, Option<u64>)> {
        match self.origins.first()? {
            Origin::Repository { path, line } => Some((path, *line)),
            Origin::External { .. } => None,
        }
    }

    pub fn valid(
        &self,
        approval: &Approval,
        grants: &Grants,
        exported: &std::collections::BTreeSet<String>,
    ) -> bool {
        let Some((primary, _)) = self.primary() else {
            return false;
        };
        let namespace = match &approval.input {
            Input::GithubDocs { .. } if primary.ends_with(".md") => "github-docs/",
            Input::RustSysrootRustdoc { .. }
                if primary.ends_with(".rs")
                    && ["library/core/", "library/alloc/", "library/std/"]
                        .iter()
                        .any(|prefix| primary.starts_with(prefix)) =>
            {
                "rust-sysroot/"
            }
            _ => return false,
        };
        clean_path(&self.path)
            && self.path.starts_with(namespace)
            && self.path.ends_with(".md")
            && !self.item.is_empty()
            && self.item.len() <= 1024
            && !self.item.chars().any(char::is_control)
            && slug(&self.kind)
            && !self.markdown.is_empty()
            && self.markdown.len() <= DOCUMENT_BYTES
            && !self.markdown.contains('\0')
            && self.origins.len() <= 64
            && self.origins[1..].windows(2).all(|pair| pair[0] < pair[1])
            && !self.origins[1..].contains(&self.origins[0])
            && self.origins.iter().all(|origin| {
                let (path, line, approved) = match origin {
                    Origin::Repository { path, line } => (path, line, exported.contains(path)),
                    Origin::External {
                        input_digest,
                        path,
                        line,
                    } => (
                        path,
                        line,
                        approval
                            .external_origins
                            .binary_search(input_digest)
                            .is_ok(),
                    ),
                };
                approved
                    && clean_path(path)
                    && line.is_none_or(|n| n > 0 && n <= i64::MAX as u64)
                    && grants.allows(path, &self.path)
            })
    }
}
