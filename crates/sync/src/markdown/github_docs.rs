//! Reviewed GitHub Docs coverage and provenance, independent of workload claims.

use std::collections::{BTreeMap, BTreeSet};

use docs_mcp_core::{
    Result,
    builder::GITHUB_DOCS_REVISION,
    git::{ObjectFormat, Oid},
    markdown::{
        Approval, DOCUMENTS, GeneratedDocument, Input, Origin, SNAPSHOT_BYTES, clean_path, digest,
        slug, valid_digest,
    },
};
use serde::{Deserialize, Serialize};

pub const REVIEW_BYTES: usize = 8 * 1024 * 1024;
pub const REVIEW_NAME: &str = "github-docs-review.json";

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Review {
    format: u8,
    pub files: Vec<ReviewedFile>,
    pages: Vec<Page>,
    exclusions: Vec<Exclusion>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewedFile {
    pub path: String,
    pub oid: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Page {
    route: String,
    path: String,
    sha256: String,
    origins: Vec<Origin>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Exclusion {
    route: String,
    reason: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Artifact {
    format: u8,
    documents: Vec<GeneratedDocument>,
}

pub fn valid_route(route: &str) -> bool {
    route == "/en/get-started"
        || route.strip_prefix("/en/get-started/").is_some_and(|tail| {
            tail.split('/').all(|part| {
                !part.is_empty()
                    && part.bytes().all(|byte| {
                        byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-'
                    })
            })
        })
}

impl Review {
    pub fn validate(&self, approval: &Approval, fixtures: bool) -> Result<()> {
        let Input::GithubDocs {
            commit_oid,
            review_sha256: Some(expected),
            ..
        } = &approval.input
        else {
            return Err("GitHub Docs requires a bound review manifest".into());
        };
        let grants = approval.validate()?;
        let bytes = serde_json::to_vec(self)?;
        if (!fixtures && commit_oid != GITHUB_DOCS_REVISION)
            || self.format != 1
            || bytes.len() > REVIEW_BYTES
            || &digest(&bytes) != expected
            || !(1..=16_384).contains(&self.files.len())
            || !(1..=DOCUMENTS).contains(&self.pages.len())
            || self.exclusions.len() > DOCUMENTS
        {
            return Err("invalid GitHub Docs review manifest identity or size".into());
        }
        let format = match commit_oid.len() {
            40 => ObjectFormat::Sha1,
            64 => ObjectFormat::Sha256,
            _ => return Err("invalid GitHub Docs Git object format".into()),
        };
        let mut paths = BTreeSet::new();
        for entry in &self.files {
            if !clean_path(&entry.path)
                || !["content/", "data/", "assets/"]
                    .iter()
                    .any(|prefix| entry.path.starts_with(prefix))
                || !paths.insert(entry.path.as_str())
                || Oid::parse(format, entry.oid.as_bytes())?.to_string() != entry.oid
            {
                return Err("invalid or duplicate reviewed GitHub Docs input".into());
            }
        }
        let mut routes = BTreeSet::new();
        if self
            .files
            .windows(2)
            .any(|pair| pair[0].path >= pair[1].path)
            || self
                .pages
                .windows(2)
                .any(|pair| pair[0].path >= pair[1].path)
            || self
                .exclusions
                .windows(2)
                .any(|pair| pair[0].route >= pair[1].route)
        {
            return Err("GitHub Docs review manifest is out of order".into());
        }
        for page in &self.pages {
            let route_path = page.route.strip_prefix("/en/").unwrap_or_default();
            let primary = match page.origins.first() {
                Some(Origin::Repository { path, .. }) => path,
                _ => return Err("missing primary GitHub Docs source".into()),
            };
            if !valid_route(&page.route)
                || route_path == "get-started"
                || !routes.insert(page.route.as_str())
                || !clean_path(&page.path)
                || page.path
                    != format!("github-docs/en/free-pro-team/git-{commit_oid}/{route_path}.md")
                || !primary.starts_with("content/get-started/")
                || !primary.ends_with(".md")
                || primary.ends_with("/index.md")
                || primary.ends_with("/_index.md")
                || !valid_digest(&page.sha256)
                || page.origins.len() > 64
                || page.origins[1..].windows(2).any(|pair| pair[0] >= pair[1])
                || page.origins[1..].contains(&page.origins[0])
                || !page.origins.iter().all(|origin| match origin {
                    Origin::Repository { path, line } => {
                        paths.contains(path.as_str())
                            && line.is_none_or(|line| line > 0 && line <= i64::MAX as u64)
                            && grants.allows(path, &page.path)
                    }
                    Origin::External { .. } => false,
                })
            {
                return Err("invalid or unapproved GitHub Docs route or provenance".into());
            }
        }
        for page in &self.exclusions {
            if !valid_route(&page.route)
                || !slug(&page.reason)
                || !routes.insert(page.route.as_str())
            {
                return Err("invalid or duplicate GitHub Docs exclusion".into());
            }
        }
        Ok(())
    }

    pub fn source_lines(&self) -> BTreeMap<&str, u64> {
        let mut lines = BTreeMap::<_, u64>::new();
        for page in &self.pages {
            for origin in &page.origins {
                if let Origin::Repository {
                    path,
                    line: Some(line),
                } = origin
                {
                    let previous = lines.entry(path.as_str()).or_default();
                    *previous = (*previous).max(*line);
                }
            }
        }
        lines
    }

    pub fn project(&self, approval: &Approval, raw: &[u8]) -> Result<Vec<GeneratedDocument>> {
        let artifact: Artifact = serde_json::from_slice(raw)?;
        if artifact.format != 1 || artifact.documents.len() != self.pages.len() {
            return Err("GitHub Docs artifact coverage differs from review".into());
        }
        let paths = self.files.iter().map(|entry| entry.path.clone()).collect();
        let grants = approval.validate()?;
        let mut bytes = 0;
        for (doc, page) in artifact.documents.iter().zip(&self.pages) {
            bytes += doc.markdown.len();
            if bytes > SNAPSHOT_BYTES
                || doc.path != page.path
                || doc.kind != "article"
                || doc.origins != page.origins
                || digest(doc.markdown.as_bytes()) != page.sha256
                || doc
                    .markdown
                    .lines()
                    .next()
                    .and_then(|line| line.strip_prefix("# "))
                    != Some(doc.item.as_str())
                || !doc.valid(approval, &grants, &paths)
            {
                return Err(
                    "GitHub Docs artifact differs from reviewed Markdown or provenance".into(),
                );
            }
        }
        Ok(artifact.documents)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    const BODY: &str = "# Install Git\n\nFollow these steps.\n";
    const SOURCE: &str = "content/get-started/install-git.md";
    const REUSE: &str = "data/reusables/setup.md";

    fn example() -> (Value, Value, Value) {
        let path = format!(
            "github-docs/en/free-pro-team/git-{GITHUB_DOCS_REVISION}/get-started/install-git.md"
        );
        let origins = json!([
            {"kind":"repository","path":SOURCE,"line":1},
            {"kind":"repository","path":REUSE,"line":null}
        ]);
        let review = json!({
            "format":1, "files":[
                {"path":SOURCE, "oid":"a".repeat(40)}, {"path":REUSE,"oid":"b".repeat(40)}
            ], "pages":[{"route":"/en/get-started/install-git","path":path,
                         "sha256":digest(BODY.as_bytes()),"origins":origins}],
            "exclusions":[{"route":"/en/get-started","reason":"landing"}]
        });
        let approval = json!({
            "source_id":"11111111-2222-4333-8444-000000000001","policy_version":1,
            "reviewer":"fixture", "license_evidence":"fixture","notice":"fixture",
            "input":{"kind":"github_docs","repository_id":"11111111-2222-4333-8444-000000000002",
                     "reference":"refs/heads/main","commit_oid":GITHUB_DOCS_REVISION,"locale":"en",
                     "product":"free-pro-team","version":format!("git-{GITHUB_DOCS_REVISION}"),
                     "page_families":["get-started-articles"],"approved_generation":0,
                     "profile_sha256":"c".repeat(64)},
            "grants":[{"source_path_glob":"content/**","path_glob":"github-docs/**"},
                      {"source_path_glob":"data/**","path_glob":path}]
        });
        let artifact = json!({"format":1, "documents":[{"path":path,"item":"Install Git",
            "kind":"article","markdown":BODY,"origins":origins}]});
        (approval, review, artifact)
    }

    fn bind(mut approval: Value, review: Value) -> (Approval, Review) {
        let review: Review = serde_json::from_value(review).unwrap();
        approval["input"]["review_sha256"] = json!(digest(&serde_json::to_vec(&review).unwrap()));
        (serde_json::from_value(approval).unwrap(), review)
    }

    #[test]
    fn verifies_approved_coverage_body_and_provenance() {
        let (approval, review, artifact) = example();
        let (approval, review) = bind(approval, review);
        review.validate(&approval, false).unwrap();
        let raw = serde_json::to_vec(&artifact).unwrap();
        assert_eq!(review.project(&approval, &raw).unwrap()[0].markdown, BODY);

        let mut omitted = artifact.clone();
        omitted["documents"] = json!([]);
        let mut altered = artifact.clone();
        altered["documents"][0]["markdown"] = json!("# Install Git\n\nReplaced\n");
        let mut missing_origin = artifact;
        missing_origin["documents"][0]["origins"]
            .as_array_mut()
            .unwrap()
            .pop();
        for invalid in [omitted, altered, missing_origin] {
            assert!(
                review
                    .project(&approval, &serde_json::to_vec(&invalid).unwrap())
                    .is_err()
            );
        }
    }

    #[test]
    fn denies_crossed_grants_and_conflicting_inventory() {
        let (mut approval, mut review, _) = example();
        approval["grants"][1]["path_glob"] = json!("github-docs/other.md");
        let (approval, approved_review) = bind(approval, review.clone());
        assert!(approved_review.validate(&approval, false).is_err());

        let (approval, _, _) = example();
        let route = review["pages"][0]["route"].clone();
        review["exclusions"] = json!([{"route": route, "reason": "alias"}]);
        let (approval, review) = bind(approval, review);
        assert!(review.validate(&approval, false).is_err());
    }
}
