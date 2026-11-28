//! Render approved routes and cross-links after provenance filtering.

use std::{collections::BTreeMap, fmt::Write as _, ops::Range};

use pulldown_cmark::{BrokenLink, CowStr, Event, Options, Parser, Tag, TagEnd};
use rustdoc_types::{self as rd, Id};

use super::{
    CRATES, Error, GeneratedDocument, Graph, Key, Origin, Result, Route, kind_name, markdown,
    segment, syntax,
};

const INDEX_ITEMS: usize = 256;

fn relative(from: &str, to: &str) -> String {
    let mut parent = from.split('/').collect::<Vec<_>>();
    parent.pop();
    let destination = to.split('/').collect::<Vec<_>>();
    let shared = parent
        .iter()
        .zip(&destination)
        .take_while(|(a, b)| a == b)
        .count();
    format!(
        "{}{}",
        "../".repeat(parent.len() - shared),
        destination[shared..].join("/")
    )
}

fn inline(text: &str) -> String {
    let fence = "`".repeat(text.split(|c| c != '`').map(str::len).max().unwrap_or(0) + 1);
    format!("{fence} {text} {fence}")
}

fn fenced(text: &str) -> String {
    let width = text.split(|c| c != '`').map(str::len).max().unwrap_or(0) + 1;
    let fence = "`".repeat(width.max(3));
    format!("{fence}rust\n{text}\n{fence}\n\n")
}

fn stability(out: &mut String, label: &str, value: Option<&rd::Stability>) {
    let text = match value {
        Some(rd::Stability {
            feature,
            level: rd::StabilityLevel::Unstable,
        }) => {
            format!("unstable ({})", inline(feature))
        }
        Some(rd::Stability {
            level: rd::StabilityLevel::Stable { since: Some(since) },
            ..
        }) => {
            format!("stable since {}", inline(since))
        }
        Some(rd::Stability {
            level: rd::StabilityLevel::Stable { since: None },
            ..
        }) => "stable, since version unavailable".into(),
        None => "unavailable".into(),
    };
    writeln!(out, "- {label}: {text}").expect("writing to a String");
}

fn navigation(paths: &[&Route], key: Key, graph: &Graph<'_>) -> Option<String> {
    let original = graph.crates[key.0]
        .paths
        .get(&key.1)
        .filter(|summary| summary.crate_id == 0)
        .map(|summary| summary.path.join("::"));
    paths
        .iter()
        .filter(|route| route.doc_allowed)
        .min_by_key(|route| {
            let name = &route.address.name;
            (
                Some(name) != original.as_ref(),
                name.contains("::prelude::"),
                name.matches("::").count(),
                name.as_str(),
            )
        })
        .map(|route| route.address.path.clone())
}

fn official(graph: &Graph<'_>, key: Key) -> Option<String> {
    let summary = graph.crates[key.0].paths.get(&key.1)?;
    let (name, modules) = summary.path.split_last()?;
    if !summary
        .path
        .first()
        .is_some_and(|name| CRATES.contains(&name.as_str()))
    {
        return None;
    }
    let path = summary
        .path
        .iter()
        .map(|part| segment(part))
        .collect::<Result<Vec<_>>>()
        .ok()?;
    if path
        .iter()
        .zip(&summary.path)
        .any(|(safe, original)| safe != original)
    {
        return None;
    }
    use rd::ItemKind::*;
    // Primitive methods link to their primitive page, not the same-named module.
    if summary.kind == Function && path.len() == 3 {
        let number = CRATES.iter().position(|name| name == &path[0])?;
        if graph
            .definitions
            .contains_key(&(number, &path[..2], Primitive))
        {
            return Some(format!(
                "https://doc.rust-lang.org/{}/{}/primitive.{}.html#method.{name}",
                graph.release, path[0], path[1],
            ));
        }
    }
    let relative = match summary.kind {
        Module => format!("{}/index.html", path.join("/")),
        Struct | Union | Enum | Function | TypeAlias | Constant | Trait | TraitAlias | Static
        | Macro | Primitive => format!(
            "{}/{}.{name}.html",
            modules.join("/"),
            kind_name(summary.kind)
        ),
        _ => return None,
    };
    Some(format!(
        "https://doc.rust-lang.org/{}/{relative}",
        graph.release
    ))
}

fn destination(
    graph: &Graph<'_>,
    current: &Route,
    primary: &BTreeMap<Key, String>,
    id: Id,
    link: &str,
) -> Option<String> {
    let id = Key(current.key.0, id);
    let fragment = link
        .rsplit_once('#')
        .map(|(_, anchor)| anchor)
        .filter(|anchor| {
            !anchor.is_empty()
                && anchor
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
        });
    let key = graph.resolve(id);
    let mut url = if let Some(path) = key.and_then(|key| primary.get(&key)) {
        if path == &current.address.path && fragment.is_some() {
            String::new()
        } else {
            relative(&current.address.path, path)
        }
    } else {
        official(graph, id)?
    };
    if let Some(fragment) = fragment.filter(|_| !url.contains('#')) {
        url.push('#');
        url.push_str(fragment);
    }
    Some(url)
}

fn links(
    graph: &mut Graph<'_>,
    route: &Route,
    primary: &BTreeMap<Key, String>,
    item: &rd::Item,
    text: &str,
) -> Result<String> {
    let mut callback = |link: BrokenLink<'_>| {
        item.links
            .get(link.reference.as_ref())
            .map(|_| (CowStr::from(link.reference.into_string()), CowStr::from("")))
    };
    let mut replacements = Vec::new();
    let mut open: Option<(Range<usize>, String)> = None;
    for (event, range) in Parser::new_with_broken_link_callback(
        text,
        Options::ENABLE_TABLES | Options::ENABLE_STRIKETHROUGH | Options::ENABLE_FOOTNOTES,
        Some(&mut callback),
    )
    .into_offset_iter()
    {
        match event {
            Event::Start(Tag::Link { dest_url, .. })
                if item.links.contains_key(dest_url.as_ref()) =>
            {
                graph.budget.edge()?;
                open = Some((range, dest_url.into_string()));
            }
            Event::End(TagEnd::Link) => {
                if let Some((start, link)) = open.take() {
                    let range = start.start..range.end;
                    let Some(label) = link_label(&text[range.clone()]) else {
                        continue;
                    };
                    let replacement = if let Some(url) =
                        destination(graph, route, primary, item.links[&link], &link)
                    {
                        format!("[{label}]({url})")
                    } else {
                        graph.coverage.record("unresolved_links");
                        format!("{label} (unresolved Rustdoc link)")
                    };
                    graph.budget.charge(replacement.len() + 64)?;
                    replacements.push((range, replacement));
                }
            }
            _ => {}
        }
    }
    let mut rendered = String::new();
    let mut at = 0;
    for (range, replacement) in replacements {
        if range.start < at
            || rendered
                .len()
                .saturating_add(range.start - at)
                .saturating_add(replacement.len())
                > markdown::DOCUMENT_BYTES
        {
            return Err(Error::Budget);
        }
        rendered.push_str(&text[at..range.start]);
        rendered.push_str(&replacement);
        at = range.end;
    }
    if text.len() - at > markdown::DOCUMENT_BYTES.saturating_sub(rendered.len()) {
        return Err(Error::Budget);
    }
    rendered.push_str(&text[at..]);
    Ok(rendered)
}

fn link_label(text: &str) -> Option<&str> {
    let mut nested = 0usize;
    let mut escaped = false;
    let mut code = None;
    let mut bytes = text.strip_prefix('[')?.bytes().enumerate().peekable();
    while let Some((offset, byte)) = bytes.next() {
        if escaped {
            escaped = false;
            continue;
        }
        match byte {
            b'`' => {
                let mut count = 1;
                while bytes.peek().is_some_and(|&(_, byte)| byte == b'`') {
                    bytes.next();
                    count += 1;
                }
                if code == Some(count) {
                    code = None;
                } else if code.is_none() {
                    code = Some(count);
                }
            }
            _ if code.is_some() => {}
            b'\\' => escaped = true,
            b'[' => nested += 1,
            b']' if nested == 0 => return Some(&text[1..offset + 1]),
            b']' => nested -= 1,
            _ => {}
        }
    }
    None
}

fn metadata(graph: &Graph<'_>, route: &Route, item: &rd::Item, out: &mut String) {
    let kind = kind_name(item.inner.item_kind());
    let canonical = graph.crates[route.key.0]
        .paths
        .get(&route.key.1)
        .filter(|item| item.crate_id == 0)
        .map_or_else(
            || CRATES[route.key.0].to_owned(),
            |item| item.path.join("::"),
        );
    write!(
        out,
        "# {}\n\n- Kind: {kind}\n- Definition: {}\n- Release: {}\n- Target: {}\n",
        inline(&route.address.name),
        inline(&canonical),
        inline(graph.release),
        inline(graph.target)
    )
    .expect("writing to a String");
    if let Some((_, path, span)) = graph.origin(route.key) {
        writeln!(
            out,
            "- Source: {} lines {}–{}",
            inline(path),
            span.begin.0,
            span.end.0
        )
        .expect("writing to a String");
    }
    stability(out, "Definition stability", item.stability.as_deref());
    if item.const_stability.is_some()
        || matches!(&item.inner, rd::ItemEnum::Function(function) if function.header.is_const)
    {
        stability(out, "Const stability", item.const_stability.as_deref());
    }
    if let Some(deprecation) = &item.deprecation {
        writeln!(
            out,
            "- Deprecated: {}",
            deprecation
                .since
                .as_deref()
                .unwrap_or("since version unavailable")
        )
        .expect("writing to a String");
        if let Some(note) = &deprecation.note {
            writeln!(out, "- Deprecation note: {}", inline(note)).expect("writing to a String");
        }
    }
    let gated = route
        .aliases
        .iter()
        .chain(&route.containers)
        .filter_map(|&key| graph.item(key))
        .filter_map(|item| item.stability.as_deref())
        .filter(|stability| stability.level == rd::StabilityLevel::Unstable)
        .map(|stability| stability.feature.as_str())
        .collect::<std::collections::BTreeSet<_>>();
    if !gated.is_empty() {
        writeln!(
            out,
            "- Public path or owner feature gates: {}",
            gated.into_iter().map(inline).collect::<Vec<_>>().join(", ")
        )
        .expect("writing to a String");
    }
    for attribute in &item.attrs {
        if let rd::Attribute::TargetFeature { enable } = attribute {
            writeln!(
                out,
                "- Required CPU features: {}",
                enable
                    .iter()
                    .map(|word| inline(word))
                    .collect::<Vec<_>>()
                    .join(", ")
            )
            .expect("writing to a String");
        }
    }
    out.push_str("- Additional platform or cfg availability: unavailable.\n\n");
}

fn index(markdown: &mut String, from: &str, children: &[(String, String)]) {
    if !children.is_empty() {
        markdown.push_str("## Public members\n\n");
        for (path, item) in children {
            writeln!(markdown, "- [{}]({})", inline(item), relative(from, path))
                .expect("writing to a String");
        }
        markdown.push('\n');
    }
}

struct Output {
    documents: Vec<GeneratedDocument>,
    bytes: usize,
}

impl Output {
    fn push(&mut self, graph: &mut Graph<'_>, doc: GeneratedDocument) -> Result<()> {
        let metadata = doc.path.len()
            + doc.item.len()
            + doc.kind.len()
            + doc.primary().ok_or(Error::Invalid)?.0.len()
            + 32
            + serde_json::to_vec(&doc.origins)
                .map_err(|_| Error::Invalid)?
                .len();
        let bytes = metadata
            .checked_add(doc.markdown.len())
            .ok_or(Error::Budget)?;
        self.bytes = self.bytes.checked_add(bytes).ok_or(Error::Budget)?;
        graph.budget.charge(bytes + metadata + 256)?;
        if self.documents.len() >= markdown::DOCUMENTS
            || self.bytes > markdown::SYSROOT_SNAPSHOT_BYTES
            || doc.markdown.len() > markdown::DOCUMENT_BYTES
        {
            return Err(Error::Budget);
        }
        self.documents.push(doc);
        Ok(())
    }
}

pub(super) fn documents(graph: &mut Graph<'_>) -> Result<Vec<GeneratedDocument>> {
    let nodes = std::mem::take(&mut graph.nodes);
    let mut references: BTreeMap<Key, Vec<&Route>> = BTreeMap::new();
    let mut indexes: BTreeMap<&str, Vec<(String, String)>> = BTreeMap::new();
    for route in nodes.values() {
        graph
            .budget
            .charge(256 + route.address.path.len() + route.address.name.len())?;
        references.entry(route.key).or_default().push(route);
        if let Some(parent) = &route.address.parent {
            indexes
                .entry(parent)
                .or_default()
                .push((route.address.path.clone(), route.address.name.clone()));
        }
    }
    let mut locations = BTreeMap::new();
    for (key, paths) in references {
        if let Some(path) = navigation(&paths, key, graph) {
            locations.insert(key, path);
        }
    }
    let mut output = Output {
        documents: Vec::new(),
        bytes: 0,
    };
    for route in nodes.values() {
        graph.budget.edge()?;
        let item = graph.item(route.key).ok_or(Error::Invalid)?;
        let mut body = String::new();
        metadata(graph, route, item, &mut body);
        if let Some((signature, partial)) =
            syntax::declaration(item, &route.address.segment, route.inherited)
                .map_err(|_| Error::Budget)?
        {
            if partial {
                graph.coverage.record("partial_declarations");
                body.push_str("Rustdoc supplies a partial declaration for this item.\n\n");
            }
            body.push_str(&fenced(&signature));
        } else {
            graph.coverage.record("declarations_unavailable");
            body.push_str("A Rust declaration is unavailable in the Rustdoc data.\n\n");
        }
        if let Some(docs) = &item.docs {
            if docs.is_empty() {
                body.push_str("The upstream docstring is empty.\n\n");
            } else if !route.doc_allowed {
                graph.coverage.record("docstrings_withheld");
                body.push_str("The upstream docstring is withheld because a contributing origin is unavailable or outside the grants.\n\n");
            } else if let Some(destination) = locations
                .get(&route.key)
                .filter(|&path| path != &route.address.path)
            {
                writeln!(
                    body,
                    "[Upstream documentation]({})\n",
                    relative(&route.address.path, destination)
                )
                .expect("writing to a String");
            } else {
                body.push_str(&links(graph, route, &locations, item, docs)?);
                body.push_str("\n\n");
            }
        } else {
            graph.coverage.record("no_docstring");
            body.push_str("No upstream docstring.\n\n");
        }
        let children = indexes
            .get(route.address.path.as_str())
            .map_or([].as_slice(), Vec::as_slice);
        if children.len() <= INDEX_ITEMS
            && body.len() < markdown::DOCUMENT_BYTES.saturating_sub(children.len() * 2200 + 32)
        {
            index(&mut body, &route.address.path, children);
        } else {
            let mut links = Vec::new();
            for (number, members) in children.chunks(INDEX_ITEMS).enumerate() {
                let path = format!("{}/index-members-{}.md", route.address.base, number + 1);
                let name = format!("{} members {}", route.address.name, number + 1);
                let grants_allow = route.origins.iter().all(|origin| match origin {
                    Origin::Repository { path: source, .. } => graph.grants.allows(source, &path),
                    Origin::External { .. } => false,
                });
                if !grants_allow {
                    graph.coverage.record("index_continuations_excluded");
                    continue;
                }
                let mut markdown = format!("# {}\n\n", inline(&name));
                index(&mut markdown, &path, members);
                links.push((path.clone(), name.clone()));
                output.push(
                    graph,
                    GeneratedDocument {
                        path,
                        item: name,
                        kind: "index".into(),
                        markdown,
                        origins: route.origins.clone(),
                    },
                )?;
            }
            index(&mut body, &route.address.path, &links);
        }
        output.push(
            graph,
            GeneratedDocument {
                path: route.address.path.clone(),
                item: route.address.name.clone(),
                kind: kind_name(item.inner.item_kind()).into(),
                markdown: body,
                origins: route.origins.clone(),
            },
        )?;
    }
    output
        .documents
        .sort_unstable_by(|left, right| left.path.cmp(&right.path));
    let exported = graph.review.source_paths().collect();
    if output
        .documents
        .windows(2)
        .any(|pair| pair[0].path == pair[1].path)
        || output
            .documents
            .iter()
            .any(|doc| !doc.valid(graph.approval, &graph.grants, &exported))
    {
        return Err(Error::Invalid);
    }
    graph.coverage.bytes = output.bytes;
    graph.coverage.documents = output.documents.len();
    Ok(output.documents)
}
