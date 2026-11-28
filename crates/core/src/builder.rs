//! Identity and artifact contracts shared by the executable Markdown pipeline.

use serde::{Deserialize, Serialize};

use crate::{
    Result,
    markdown::{Input, digest, valid_digest},
};

pub const PROTOCOL: u8 = 2;
pub const CONTRACT: u8 = 1;
pub const BUNDLE_BYTES: usize = 256 * 1024 * 1024;
pub const CARGO_TARGET: &str = "x86_64-unknown-linux-gnu";
pub const CARGO_TOOLCHAIN: &str = "nightly-2026-11-25";
pub const DOCS_RS_REVISION: &str = "f2201305fdb6da6a980bbe4ff5176d14e5030bc4";
pub const GITHUB_DOCS_REVISION: &str = "6dd875c27b0a1262bb71679e979059c80ff8de72";
pub const GITHUB_DOCS_IMPLEMENTATION: &str = "github-docs-1";
pub const GITHUB_DOCS_TOOLCHAIN: &str = "node-26_13_1-npm-11_20_0";
pub const SYSROOT_IMPLEMENTATION: &str = "rust-sysroot-1";
pub const SYSROOT_TOOLCHAIN: &str = "rust-1_100_1";
pub const SYSROOT_RELEASE: &str = "1.100.1";
pub const SYSROOT_FORMAT: u32 = 61;
pub const SYSROOT_BUNDLE_BYTES: usize = 512 * 1024 * 1024;
pub const SYSROOT_OUTPUT_BYTES: usize = 512 * 1024 * 1024;
pub const SYSROOT_MANIFEST: &str = "sysroot-manifest.json";
pub const SYSROOT_MANIFEST_BYTES: usize = 256 * 1024;
const SYSROOT_CRATE_BYTES: usize = 192 * 1024 * 1024;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Builder {
    GitRustdoc,
    GithubDocs,
    RustSysrootRustdoc,
}

impl Builder {
    pub fn from_input(input: &Input) -> Option<Self> {
        match input {
            Input::GitRustdoc { .. } => Some(Self::GitRustdoc),
            Input::GithubDocs { .. } => Some(Self::GithubDocs),
            Input::RustSysrootRustdoc { .. } => Some(Self::RustSysrootRustdoc),
            Input::DocsrsRustdoc { .. } => None,
        }
    }

    pub fn kind(self) -> &'static str {
        match self {
            Self::GitRustdoc => "git_rustdoc",
            Self::GithubDocs => "github_docs",
            Self::RustSysrootRustdoc => "rust_sysroot_rustdoc",
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    pub builder: Builder,
    pub contract: u8,
    pub image_digest: String,
    pub implementation: String,
    pub toolchain: String,
    pub provision_manifest: String,
}

impl Profile {
    pub fn github_docs(&self) -> bool {
        self.builder == Builder::GithubDocs
            && self.implementation == GITHUB_DOCS_IMPLEMENTATION
            && self.toolchain == GITHUB_DOCS_TOOLCHAIN
    }

    pub fn fingerprint(&self) -> Result<String> {
        Ok(digest(&serde_json::to_vec(self)?))
    }

    pub fn sysroot(&self) -> bool {
        self.builder == Builder::RustSysrootRustdoc
            && self.implementation == SYSROOT_IMPLEMENTATION
            && self.toolchain == SYSROOT_TOOLCHAIN
    }

    pub fn execution_seconds(&self) -> i32 {
        if self.sysroot() {
            5400
        } else if self.github_docs() {
            1800
        } else {
            1050
        }
    }

    pub fn transfer_seconds(&self) -> u64 {
        if self.sysroot() { 240 } else { 90 }
    }

    pub fn artifacts(&self) -> &'static [(&'static str, usize)] {
        match self.builder {
            Builder::GitRustdoc => &[("rustdoc.json", crate::markdown::JSON_BYTES)],
            _ if self.implementation == "synthetic-1" => &[("projection.json", 40 * 1024 * 1024)],
            Builder::GithubDocs => &[("documents.json", 40 * 1024 * 1024)],
            Builder::RustSysrootRustdoc => &[
                (SYSROOT_MANIFEST, SYSROOT_MANIFEST_BYTES),
                ("alloc.json", SYSROOT_CRATE_BYTES),
                ("core.json", SYSROOT_CRATE_BYTES),
                ("std.json", SYSROOT_CRATE_BYTES),
            ],
        }
    }

    pub fn validate(&self) -> Result<()> {
        if self.contract != CONTRACT
            || !valid_digest(&self.image_digest)
            || !valid_digest(&self.provision_manifest)
            || !crate::markdown::slug(&self.implementation)
            || !crate::markdown::slug(&self.toolchain)
            || (self.builder == Builder::GitRustdoc
                && (self.toolchain != CARGO_TOOLCHAIN || self.implementation != DOCS_RS_REVISION))
            || (self.builder == Builder::GithubDocs
                && self.implementation != "synthetic-1"
                && !self.github_docs())
            || (self.builder == Builder::RustSysrootRustdoc
                && self.implementation != "synthetic-1"
                && !self.sysroot())
        {
            return Err("invalid documentation builder profile".into());
        }
        Ok(())
    }
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Artifact {
    pub name: String,
    pub bytes: usize,
    pub sha256: String,
}

#[derive(Serialize)]
pub struct BuildIdentity<'a> {
    pub profile: &'a Profile,
    pub source_id: &'a str,
    pub markdown_policy: i64,
    pub repository: String,
    pub generation: i64,
    pub git_policy: i64,
    pub object_format: &'a str,
    pub commit_oid: String,
    pub coordinates: &'a Input,
    pub bundle_sha256: &'a str,
    pub converter_version: u8,
}

impl BuildIdentity<'_> {
    pub fn key(&self) -> Result<String> {
        let mut bytes = b"docs-mcp-build-identity-v1\0".to_vec();
        bytes.extend(serde_json::to_vec(self)?);
        Ok(digest(&bytes))
    }
}
