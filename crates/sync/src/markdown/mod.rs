//! Durable ingestion for generated Markdown sources.

mod convert;
pub mod git;
mod github_docs;
pub mod hosted;
pub mod jobs;
mod registry;
pub mod sysroot;
mod sysroot_projection;
