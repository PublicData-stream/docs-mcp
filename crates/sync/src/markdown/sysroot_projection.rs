//! Bounded projection of the Rust 1.100.1 public sysroot.

mod render;
mod syntax;
#[cfg(test)]
mod tests;

use std::{
    collections::{BTreeMap, BTreeSet, HashMap, HashSet},
    fs::File,
    io::{BufReader, Read, Seek},
    time::Instant,
};

use docs_mcp_core::markdown::{self, Approval, GeneratedDocument, Grants, Origin};
use rustdoc_types::{self as rd, Id, ItemEnum as Item};
use serde::Deserialize;

use super::sysroot::{BoundedRead, Review};

pub(super) const VERSION: i16 = 1;
const ITEMS: usize = 256_000;
const EDGES: usize = 4_000_000;
const ROUTES: usize = 200_000;
const DEPTH: usize = 128;
const MEMORY: usize = 1024 * 1024 * 1024;
const CRATES: [&str; 3] = ["alloc", "core", "std"];
const REQUIRED: [&str; 9] = [
    "std::vec::Vec",
    "std::vec::Vec::push",
    "std::string::String",
    "std::boxed::Box",
    "std::option::Option",
    "std::result::Result",
    "std::iter::Iterator",
    "std::sync::Arc",
    "std::fs::File",
];

#[derive(Debug, Clone, Copy)]
pub enum Error {
    Invalid,
    Format,
    Coverage,
    Budget,
}

impl Error {
    pub fn reason(&self) -> &'static str {
        match self {
            Self::Invalid => "builder_invalid_artifact",
            Self::Format => "sysroot_unsupported_format",
            Self::Coverage => "sysroot_incomplete_coverage",
            Self::Budget => "sysroot_projection_budget",
        }
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        output.write_str(self.reason())
    }
}

impl std::error::Error for Error {}

type Result<T> = std::result::Result<T, Error>;

#[derive(Default, serde::Serialize)]
pub(super) struct Coverage {
    pub documents: usize,
    pub bytes: usize,
    pub required_before_grants: usize,
    pub required_published: usize,
    pub counts: BTreeMap<&'static str, usize>,
}

impl Coverage {
    fn record(&mut self, category: &'static str) {
        *self.counts.entry(category).or_default() += 1;
    }
}

struct Budget {
    deadline: Instant,
    memory: usize,
    edges: usize,
    routes: usize,
}

impl Budget {
    fn charge(&mut self, bytes: usize) -> Result<()> {
        self.memory = self.memory.checked_add(bytes).ok_or(Error::Budget)?;
        if self.memory > MEMORY || Instant::now() >= self.deadline {
            return Err(Error::Budget);
        }
        Ok(())
    }

    fn edge(&mut self) -> Result<()> {
        self.edges += 1;
        if self.edges > EDGES || Instant::now() >= self.deadline {
            return Err(Error::Budget);
        }
        Ok(())
    }

    fn route(&mut self, depth: usize) -> Result<()> {
        self.routes += 1;
        if depth > DEPTH || self.routes > ROUTES {
            return Err(Error::Budget);
        }
        self.charge(512)
    }
}

fn unique_map<'de, D, K, V>(input: D) -> std::result::Result<HashMap<K, V>, D::Error>
where
    D: serde::Deserializer<'de>,
    K: Deserialize<'de> + Eq + std::hash::Hash,
    V: Deserialize<'de>,
{
    struct Entries<K, V>(std::marker::PhantomData<(K, V)>);

    impl<'de, K, V> serde::de::Visitor<'de> for Entries<K, V>
    where
        K: Deserialize<'de> + Eq + std::hash::Hash,
        V: Deserialize<'de>,
    {
        type Value = HashMap<K, V>;

        fn expecting(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            output.write_str("a map with unique Rustdoc IDs")
        }

        fn visit_map<A: serde::de::MapAccess<'de>>(
            self,
            mut map: A,
        ) -> std::result::Result<Self::Value, A::Error> {
            let mut values = HashMap::new();
            while let Some(key) = map.next_key()? {
                if values.contains_key(&key) || values.len() == ITEMS {
                    return Err(serde::de::Error::custom("duplicate or excess Rustdoc IDs"));
                }
                values.insert(key, map.next_value()?);
            }
            Ok(values)
        }
    }
    input.deserialize_map(Entries(std::marker::PhantomData))
}

#[derive(Deserialize)]
struct Crate {
    root: Id,
    includes_private: bool,
    target: rd::Target,
    format_version: u32,
    #[serde(deserialize_with = "unique_map")]
    index: HashMap<Id, rd::Item>,
    #[serde(deserialize_with = "unique_map")]
    paths: HashMap<Id, rd::ItemSummary>,
    #[serde(deserialize_with = "unique_map")]
    external_crates: HashMap<u32, rd::ExternalCrate>,
}

// Charge retained schema values before Serde allocates them. JSON punctuation and
// scalar starts account for collection slots. Strings account for copies and
// escaped characters conservatively by their encoded length.
fn check_json(file: &mut File, budget: &mut Budget) -> Result<()> {
    let mut buffer = [0u8; 64 * 1024];
    let mut depth = 0usize;
    let mut string = None;
    let mut escaped = false;
    let mut bytes = 0usize;
    loop {
        let len = file.read(&mut buffer).map_err(|_| Error::Invalid)?;
        if len == 0 {
            break;
        }
        bytes = bytes.checked_add(len).ok_or(Error::Budget)?;
        if bytes > 192 * 1024 * 1024 {
            return Err(Error::Budget);
        }
        let mut charge = len.checked_mul(2).ok_or(Error::Budget)?;
        for &byte in &buffer[..len] {
            if let Some(count) = &mut string {
                if byte == b'"' && !escaped {
                    string = None;
                } else {
                    *count += 1;
                    if *count > markdown::DOCUMENT_BYTES {
                        return Err(Error::Budget);
                    }
                    escaped = byte == b'\\' && !escaped;
                }
                continue;
            }
            match byte {
                b'"' => {
                    string = Some(0usize);
                    charge += 24;
                }
                b'{' | b'[' => {
                    depth += 1;
                    if depth > DEPTH {
                        return Err(Error::Budget);
                    }
                    charge += 48;
                }
                b'}' | b']' => depth = depth.checked_sub(1).ok_or(Error::Invalid)?,
                b',' | b':' => charge += 64,
                _ => {}
            }
        }
        budget.charge(charge)?;
    }
    if depth != 0 || string.is_some() {
        return Err(Error::Invalid);
    }
    file.rewind().map_err(|_| Error::Invalid)
}

fn parse(files: &mut [File], target: &str, budget: &mut Budget) -> Result<Vec<Crate>> {
    let mut crates = Vec::with_capacity(CRATES.len());
    let mut items: usize = 0;
    for (name, file) in CRATES.into_iter().zip(files) {
        check_json(file, budget)?;
        let data: Crate = serde_json::from_reader(BufReader::new(BoundedRead {
            file,
            deadline: budget.deadline,
        }))
        .map_err(|error| {
            if error.io_error_kind() == Some(std::io::ErrorKind::TimedOut) {
                Error::Budget
            } else {
                Error::Invalid
            }
        })?;
        budget.charge(0)?;
        if data.format_version != rd::FORMAT_VERSION || rd::FORMAT_VERSION != 61 {
            return Err(Error::Format);
        }
        items = items.checked_add(data.index.len()).ok_or(Error::Budget)?;
        if items > ITEMS {
            return Err(Error::Budget);
        }
        let root = data.index.get(&data.root).ok_or(Error::Invalid)?;
        if data.includes_private
            || data.target.triple != target
            || root.crate_id != 0
            || root.name.as_deref() != Some(name)
            || root.visibility != rd::Visibility::Public
            || !matches!(&root.inner, Item::Module(module) if module.is_crate && !module.is_stripped)
            || data.index.iter().any(|(id, item)| id != &item.id)
            || data.external_crates.contains_key(&0)
            || data.external_crates.len() > 128
            || data.paths.iter().any(|(id, summary)| {
                summary.path.is_empty()
                    || summary.path.len() > DEPTH
                    || summary
                        .path
                        .iter()
                        .any(|part| part.len() > 256 || part.chars().any(char::is_control))
                    || (summary.crate_id != 0
                        && !data.external_crates.contains_key(&summary.crate_id))
                    || data.index.get(id).is_some_and(|item| {
                        item.crate_id != summary.crate_id || item.inner.item_kind() != summary.kind
                    })
            })
        {
            return Err(Error::Invalid);
        }
        crates.push(data);
    }
    if crates.len() != CRATES.len() {
        return Err(Error::Invalid);
    }
    Ok(crates)
}

#[derive(Clone, Copy, Debug, Eq, Hash, Ord, PartialEq, PartialOrd)]
struct Key(usize, Id);

#[derive(Clone)]
struct Export {
    key: Key,
    name: String,
    aliases: Vec<Key>,
    glob: bool,
}

#[derive(Clone)]
struct Address {
    name: String,
    segment: String,
    base: String,
    path: String,
    parent: Option<String>,
}

fn kind_name(kind: rd::ItemKind) -> &'static str {
    use rd::ItemKind::*;
    match kind {
        Module => "module",
        ExternCrate => "extern-crate",
        Use => "use",
        Struct => "struct",
        StructField => "field",
        Union => "union",
        Enum => "enum",
        Variant => "variant",
        Function => "fn",
        TypeAlias => "type",
        Constant => "constant",
        Trait => "trait",
        TraitAlias => "trait-alias",
        Impl => "impl",
        Static => "static",
        ExternType => "extern-type",
        Macro => "macro",
        ProcAttribute => "attr",
        ProcDerive => "derive",
        AssocConst => "associatedconstant",
        AssocType => "associatedtype",
        Primitive => "primitive",
        Keyword => "keyword",
        Attribute => "attribute",
    }
}

fn namespace(kind: rd::ItemKind) -> u8 {
    use rd::ItemKind::*;
    match kind {
        Function | Constant | Static => 1,
        Macro | ProcAttribute | ProcDerive => 2,
        Primitive => 3,
        _ => 0,
    }
}

fn segment(name: &str) -> Result<String> {
    use std::fmt::Write;
    if name.is_empty() || name.len() > 256 || name.chars().any(char::is_control) {
        return Err(Error::Invalid);
    }
    let mut escaped = String::new();
    for byte in name.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-') {
            escaped.push(char::from(byte));
        } else {
            write!(&mut escaped, "~{byte:02X}").expect("writing to a String");
        }
    }
    Ok(escaped)
}

impl Address {
    fn child(&self, name: &str, kind: rd::ItemKind, qualifier: Option<&str>) -> Result<Self> {
        let escaped = segment(name)?;
        let base = match (kind, qualifier) {
            (rd::ItemKind::Module, _) => format!("{}/{escaped}", self.base),
            (_, Some(qualifier)) => {
                format!("{}/{}.{escaped}~{qualifier}", self.base, kind_name(kind))
            }
            _ => format!("{}/{}.{escaped}", self.base, kind_name(kind)),
        };
        let path = if kind == rd::ItemKind::Module {
            format!("{base}/index.md")
        } else {
            format!("{base}.md")
        };
        let qualified = format!("{}::{name}", self.name);
        if !markdown::clean_path(&path) || qualified.len() > 1024 {
            return Err(Error::Budget);
        }
        Ok(Self {
            name: qualified,
            segment: name.into(),
            base,
            path,
            parent: Some(self.path.clone()),
        })
    }
}

// The trusted side reads these facts from the verified Git generation.
pub(super) struct SourceFile {
    pub columns: Vec<u32>,
    pub doc_includes: Vec<(usize, Option<String>)>,
}

#[derive(Clone)]
struct Route {
    key: Key,
    address: Address,
    origins: Vec<Origin>,
    aliases: Vec<Key>,
    containers: Vec<Key>,
    inherited: bool,
    doc_allowed: bool,
}

struct Graph<'a> {
    crates: &'a [Crate],
    definitions: HashMap<(usize, &'a [String], rd::ItemKind), Option<Key>>,
    review: &'a Review,
    sources: &'a BTreeMap<String, SourceFile>,
    grants: Grants,
    approval: &'a Approval,
    target: &'a str,
    release: &'a str,
    budget: Budget,
    coverage: Coverage,
    nodes: BTreeMap<String, Route>,
    required: BTreeSet<String>,
}

impl<'a> Graph<'a> {
    fn item(&self, key: Key) -> Option<&'a rd::Item> {
        self.crates[key.0].index.get(&key.1)
    }

    fn resolve(&self, key: Key) -> Option<Key> {
        let data = &self.crates[key.0];
        if data
            .index
            .get(&key.1)
            .is_some_and(|item| item.crate_id == 0)
        {
            return Some(key);
        }
        let summary = data.paths.get(&key.1)?;
        let external = data.external_crates.get(&summary.crate_id)?;
        let destination = CRATES.iter().position(|&name| name == external.name)?;
        if summary.path.first()? != &external.name
            || external.html_root_url.as_deref() != Some("https://doc.rust-lang.org/1.100.1/")
            || data
                .external_crates
                .values()
                .filter(|entry| entry.name == external.name)
                .count()
                != 1
        {
            return None;
        }
        self.definitions
            .get(&(destination, summary.path.as_slice(), summary.kind))
            .copied()
            .flatten()
    }

    fn origin(&self, key: Key) -> Option<(Origin, &str, &rd::Span)> {
        let item = self.item(key)?;
        let span = item.span.as_ref()?;
        let path = self.review.origin(span.filename.to_str()?)?;
        let source = self.sources.get(path)?;
        if !["library/core/", "library/alloc/", "library/std/"]
            .iter()
            .any(|prefix| path.starts_with(prefix))
            || span.end < span.begin
            || [span.begin, span.end].iter().any(|&(line, column)| {
                line == 0
                    || column == 0
                    || source
                        .columns
                        .get(line - 1)
                        .is_none_or(|&length| column > length as usize + 1)
            })
        {
            return None;
        }
        Some((
            Origin::Repository {
                path: path.into(),
                line: Some(span.begin.0 as u64),
            },
            path,
            span,
        ))
    }

    fn excluded(item: &rd::Item) -> bool {
        item.attrs.iter().any(|attr| match attr {
            rd::Attribute::Other(text) => text
                .split_whitespace()
                .collect::<String>()
                .starts_with("#[doc(hidden"),
            _ => false,
        })
    }

    fn visible(item: &rd::Item, inherited: bool) -> bool {
        !Self::excluded(item)
            && (item.visibility == rd::Visibility::Public
                || (inherited && item.visibility == rd::Visibility::Default))
    }

    fn exports(
        &mut self,
        module: Key,
        stack: &mut HashSet<Key>,
        depth: usize,
    ) -> Result<Vec<Export>> {
        self.budget.route(depth)?;
        if !stack.insert(module) {
            self.coverage.record("cycles");
            return Ok(Vec::new());
        }
        let Some(rd::Item {
            inner: Item::Module(item),
            ..
        }) = self.item(module)
        else {
            return Err(Error::Invalid);
        };
        let mut candidates: BTreeMap<(String, u8), Vec<Export>> = BTreeMap::new();
        for &id in &item.items {
            self.budget.edge()?;
            let child = Key(module.0, id);
            let Some(item) = self.item(child) else {
                self.coverage.record("dangling_exports");
                continue;
            };
            if !Self::visible(item, false) {
                self.coverage.record("hidden_or_private");
                continue;
            }
            let mut exports = if matches!(item.inner, Item::Use(_)) {
                self.expand_use(child, stack, depth + 1)?
            } else if let Some(name) = &item.name {
                self.resolve(child).map_or_else(Vec::new, |key| {
                    vec![Export {
                        key,
                        name: name.clone(),
                        aliases: Vec::new(),
                        glob: false,
                    }]
                })
            } else {
                Vec::new()
            };
            for export in exports.drain(..) {
                self.budget.edge()?;
                self.budget
                    .charge(144 + export.name.len() + export.aliases.len() * size_of::<Key>())?;
                let kind = self
                    .item(export.key)
                    .ok_or(Error::Invalid)?
                    .inner
                    .item_kind();
                candidates
                    .entry((export.name.clone(), namespace(kind)))
                    .or_default()
                    .push(export);
            }
        }
        stack.remove(&module);
        let mut exports = Vec::new();
        for mut choices in candidates.into_values() {
            if choices.iter().any(|export| !export.glob) {
                choices.retain(|export| !export.glob);
            }
            if choices.iter().any(|export| export.key != choices[0].key) {
                self.coverage.record("ambiguous_exports");
            } else {
                exports.extend(choices);
            }
        }
        Ok(exports)
    }

    fn expand_use(
        &mut self,
        key: Key,
        stack: &mut HashSet<Key>,
        depth: usize,
    ) -> Result<Vec<Export>> {
        self.budget.route(depth)?;
        if !stack.insert(key) {
            self.coverage.record("cycles");
            return Ok(Vec::new());
        }
        let Some(rd::Item {
            inner: Item::Use(import),
            ..
        }) = self.item(key)
        else {
            return Err(Error::Invalid);
        };
        let mut exports = Vec::new();
        if let Some(target) = import.id.and_then(|id| self.resolve(Key(key.0, id))) {
            let item = self.item(target).ok_or(Error::Invalid)?;
            if matches!(item.inner, Item::Use(_)) && Self::visible(item, false) {
                exports = self.expand_use(target, stack, depth + 1)?;
            } else if import.is_glob
                && matches!(item.inner, Item::Module(_))
                && !Self::excluded(item)
            {
                exports = self.exports(target, stack, depth + 1)?;
            } else if !import.is_glob && Self::visible(item, false) {
                exports.push(Export {
                    key: target,
                    name: import.name.clone(),
                    aliases: Vec::new(),
                    glob: false,
                });
            }
        } else {
            self.coverage.record("unresolved_exports");
        }
        for export in &mut exports {
            if !import.is_glob {
                export.name.clone_from(&import.name);
            }
            export.aliases.push(key);
            export.glob = import.is_glob;
        }
        stack.remove(&key);
        Ok(exports)
    }

    fn visit(
        &mut self,
        key: Key,
        address: Address,
        aliases: &[Key],
        containers: &[Key],
        inherited: bool,
        depth: usize,
    ) -> Result<()> {
        self.budget.route(depth)?;
        let item = self.item(key).ok_or(Error::Invalid)?;
        if !Self::visible(item, inherited) {
            self.coverage.record("hidden_or_private");
            return Ok(());
        }
        if matches!(&item.inner, Item::Module(module) if module.is_stripped) {
            self.coverage.record("stripped_modules");
            return Ok(());
        }
        if containers.contains(&key) {
            self.coverage.record("cycles");
            return Ok(());
        }
        let mut chain = containers.to_vec();
        chain.push(key);
        if let Some((primary, path, span)) = self.origin(key) {
            let mut secondary = BTreeSet::new();
            let mut attributable = true;
            for &contributor in aliases.iter().chain(containers.iter().filter(|&&parent| {
                self.item(parent)
                    .is_some_and(|parent| !matches!(parent.inner, Item::Module(_)))
            })) {
                if let Some((origin, _, _)) = self.origin(contributor) {
                    if origin != primary {
                        secondary.insert(origin);
                    }
                } else {
                    attributable = false;
                }
            }
            let mut doc_allowed = true;
            if item.docs.as_ref().is_some_and(|docs| !docs.is_empty()) {
                let relevant = self.sources[path].doc_includes.iter().filter(|(line, _)| {
                    (*line <= span.begin.0 && *line >= span.begin.0.saturating_sub(32))
                        || (matches!(&item.inner, Item::Module(_))
                            && *line <= span.begin.0 + 32
                            && *line <= span.end.0)
                });
                for (_, dependency) in relevant {
                    if let Some(path) = dependency {
                        let origin = Origin::Repository {
                            path: path.clone(),
                            line: None,
                        };
                        if !self.grants.allows(path, &address.path) {
                            doc_allowed = false;
                        } else if origin != primary {
                            secondary.insert(origin);
                        }
                    } else {
                        doc_allowed = false;
                    }
                }
            }
            if secondary.len() >= 64 {
                return Err(Error::Budget);
            }
            if attributable {
                if REQUIRED.contains(&address.name.as_str()) {
                    self.required.insert(address.name.clone());
                }
                let origins: Vec<_> = std::iter::once(primary).chain(secondary).collect();
                if origins.iter().all(|origin| match origin {
                    Origin::Repository { path, .. } => self.grants.allows(path, &address.path),
                    Origin::External { .. } => false,
                }) {
                    self.budget.charge(
                        512 + address.path.len() * 3
                            + address.name.len()
                            + origins
                                .iter()
                                .map(|origin| match origin {
                                    Origin::Repository { path, .. }
                                    | Origin::External { path, .. } => path.len() + 64,
                                })
                                .sum::<usize>(),
                    )?;
                    let route = Route {
                        key,
                        address: address.clone(),
                        origins,
                        aliases: aliases.to_vec(),
                        containers: containers.to_vec(),
                        inherited,
                        doc_allowed,
                    };
                    match self.nodes.entry(address.path.clone()) {
                        std::collections::btree_map::Entry::Vacant(slot) => {
                            slot.insert(route);
                        }
                        std::collections::btree_map::Entry::Occupied(mut slot) => {
                            if slot.get().key != key {
                                #[cfg(feature = "fixtures")]
                                eprintln!(
                                    "sysroot route collision {} {:?} {:?}",
                                    address.path,
                                    slot.get().key,
                                    key
                                );
                                return Err(Error::Coverage);
                            }
                            if (route.origins.as_slice(), !route.doc_allowed)
                                < (slot.get().origins.as_slice(), !slot.get().doc_allowed)
                            {
                                slot.insert(route);
                            }
                        }
                    }
                } else {
                    self.coverage.record("excluded_by_grant");
                }
            } else {
                self.coverage.record("unmapped_contributing_origin");
            }
        } else {
            self.coverage.record("unmapped_definition");
        }

        match &item.inner {
            Item::Module(_) => {
                for export in self.exports(key, &mut HashSet::new(), depth + 1)? {
                    let mut origin_chain = aliases.to_vec();
                    origin_chain.extend(export.aliases);
                    let kind = self
                        .item(export.key)
                        .ok_or(Error::Invalid)?
                        .inner
                        .item_kind();
                    if kind == rd::ItemKind::ExternCrate {
                        self.coverage.record("outside_scope");
                        continue;
                    }
                    self.visit(
                        export.key,
                        address.child(&export.name, kind, None)?,
                        &origin_chain,
                        &chain,
                        false,
                        depth + 1,
                    )?;
                }
            }
            Item::Trait(value) => {
                self.members(key, &address, aliases, &chain, &value.items, true)?
            }
            Item::Enum(value) => {
                self.members(key, &address, aliases, &chain, &value.variants, true)?;
                self.impls(key, &address, aliases, &chain, &value.impls, depth)?;
            }
            Item::Struct(value) => {
                match &value.kind {
                    rd::StructKind::Unit => {}
                    rd::StructKind::Tuple(fields) => self.members(
                        key,
                        &address,
                        aliases,
                        &chain,
                        &fields.iter().flatten().copied().collect::<Vec<_>>(),
                        false,
                    )?,
                    rd::StructKind::Plain { fields, .. } => {
                        self.members(key, &address, aliases, &chain, fields, false)?
                    }
                }
                self.impls(key, &address, aliases, &chain, &value.impls, depth)?;
            }
            Item::Union(value) => {
                self.members(key, &address, aliases, &chain, &value.fields, false)?;
                self.impls(key, &address, aliases, &chain, &value.impls, depth)?;
            }
            Item::Variant(value) => match &value.kind {
                rd::VariantKind::Plain => {}
                rd::VariantKind::Tuple(fields) => self.members(
                    key,
                    &address,
                    aliases,
                    &chain,
                    &fields.iter().flatten().copied().collect::<Vec<_>>(),
                    true,
                )?,
                rd::VariantKind::Struct { fields, .. } => {
                    self.members(key, &address, aliases, &chain, fields, true)?
                }
            },
            Item::Primitive(value) => {
                self.impls(key, &address, aliases, &chain, &value.impls, depth)?
            }
            _ => {}
        }
        Ok(())
    }

    fn members(
        &mut self,
        owner: Key,
        address: &Address,
        aliases: &[Key],
        chain: &[Key],
        ids: &[Id],
        inherited: bool,
    ) -> Result<()> {
        for &id in ids {
            self.budget.edge()?;
            let key = Key(owner.0, id);
            let Some(item) = self.item(key) else {
                self.coverage.record("dangling_members");
                continue;
            };
            let Some(name) = &item.name else {
                self.coverage.record("unnamed_members");
                continue;
            };
            self.visit(
                key,
                address.child(name, item.inner.item_kind(), None)?,
                aliases,
                chain,
                inherited,
                chain.len(),
            )?;
        }
        Ok(())
    }

    fn impls(
        &mut self,
        owner: Key,
        address: &Address,
        aliases: &[Key],
        chain: &[Key],
        ids: &[Id],
        depth: usize,
    ) -> Result<()> {
        let mut methods = BTreeMap::<(String, &'static str), Vec<(Key, Key)>>::new();
        for &id in ids {
            self.budget.edge()?;
            let key = Key(owner.0, id);
            let Some(
                item @ rd::Item {
                    inner: Item::Impl(block),
                    ..
                },
            ) = self.item(key)
            else {
                self.coverage.record("dangling_impls");
                continue;
            };
            if Self::excluded(item) {
                continue;
            }
            if block.is_synthetic || block.blanket_impl.is_some() {
                self.coverage.record(if block.is_synthetic {
                    "synthetic_impls"
                } else {
                    "blanket_impls"
                });
            } else if let Some(trait_) = &block.trait_ {
                let Some(trait_key) = self.resolve(Key(key.0, trait_.id)) else {
                    self.coverage.record("external_impls");
                    continue;
                };
                if self
                    .item(trait_key)
                    .is_none_or(|item| !Self::visible(item, false))
                {
                    self.coverage.record("hidden_or_private");
                    continue;
                }
                let (declaration, _) = syntax::declaration(item, "", true)
                    .map_err(|_| Error::Budget)?
                    .ok_or(Error::Invalid)?;
                let Some((origin, _, _)) = self.origin(key) else {
                    self.coverage.record("unmapped_definition");
                    continue;
                };
                let canonical_trait = self.crates[trait_key.0]
                    .paths
                    .get(&trait_key.1)
                    .filter(|summary| summary.crate_id == 0)
                    .ok_or(Error::Invalid)?;
                let identity = serde_json::to_vec(&(origin, &canonical_trait.path, declaration))
                    .map_err(|_| Error::Invalid)?;
                let qualifier = markdown::digest(&identity);
                let name = self
                    .item(trait_key)
                    .and_then(|item| item.name.as_deref())
                    .ok_or(Error::Invalid)?;
                let mut sources = chain.to_vec();
                sources.push(trait_key);
                let child = address.child(name, rd::ItemKind::Impl, Some(&qualifier[..24]))?;
                self.visit(key, child.clone(), aliases, &sources, true, depth + 1)?;
                sources.push(key);
                self.members(key, &child, aliases, &sources, &block.items, true)?;
            } else {
                for &id in &block.items {
                    self.budget.edge()?;
                    let child = Key(owner.0, id);
                    if let Some(item) = self.item(child).filter(|item| Self::visible(item, false))
                        && let Some(name) = &item.name
                    {
                        methods
                            .entry((name.clone(), kind_name(item.inner.item_kind())))
                            .or_default()
                            .push((key, child));
                    }
                }
            }
        }
        for ((name, _), entries) in methods {
            let qualified = entries.iter().copied().collect::<BTreeSet<_>>().len() > 1;
            for (implementation, child) in entries {
                let item = self.item(child).ok_or(Error::Invalid)?;
                let mut sources = chain.to_vec();
                sources.push(implementation);
                let qualifier = if qualified {
                    let Some((origin, _, _)) = self.origin(child) else {
                        self.coverage.record("unmapped_definition");
                        continue;
                    };
                    let signature =
                        syntax::declaration(item, &name, false).map_err(|_| Error::Budget)?;
                    let implementation = self.item(implementation).ok_or(Error::Invalid)?;
                    let owner =
                        syntax::declaration(implementation, "", true).map_err(|_| Error::Budget)?;
                    let identity = serde_json::to_vec(&(origin, signature, owner))
                        .map_err(|_| Error::Invalid)?;
                    Some(markdown::digest(&identity))
                } else {
                    None
                };
                self.visit(
                    child,
                    address.child(
                        &name,
                        item.inner.item_kind(),
                        qualifier.as_deref().map(|digest| &digest[..24]),
                    )?,
                    aliases,
                    &sources,
                    false,
                    depth + 1,
                )?;
            }
        }
        Ok(())
    }
}

pub(super) fn project(
    files: &mut [File],
    review: &Review,
    sources: &BTreeMap<String, SourceFile>,
    approval: &Approval,
    deadline: Instant,
    fixtures: bool,
) -> Result<(Vec<GeneratedDocument>, Coverage)> {
    let markdown::Input::RustSysrootRustdoc {
        target, release, ..
    } = &approval.input
    else {
        return Err(Error::Invalid);
    };
    let mut budget = Budget {
        deadline,
        memory: 0,
        edges: 0,
        routes: 0,
    };
    for (path, source) in sources {
        budget.charge(
            128 + path.len()
                + source.columns.capacity() * size_of::<u32>()
                + source
                    .doc_includes
                    .iter()
                    .map(|(_, path)| 64 + path.as_ref().map_or(0, String::capacity))
                    .sum::<usize>(),
        )?;
    }
    let crates = parse(files, target, &mut budget)?;
    let mut definitions = HashMap::new();
    for (number, data) in crates.iter().enumerate() {
        for (&id, summary) in &data.paths {
            budget.edge()?;
            if summary.crate_id == 0
                && summary
                    .path
                    .first()
                    .is_some_and(|name| name == CRATES[number])
                && data.index.get(&id).is_some_and(|item| {
                    item.crate_id == 0 && item.inner.item_kind() == summary.kind
                })
            {
                budget.charge(128)?;
                definitions
                    .entry((number, summary.path.as_slice(), summary.kind))
                    .and_modify(|candidate| *candidate = None)
                    .or_insert(Some(Key(number, id)));
            }
        }
    }
    let mut graph = Graph {
        crates: &crates,
        definitions,
        review,
        sources,
        approval,
        target,
        release,
        budget,
        grants: approval.validate().map_err(|_| Error::Invalid)?,
        coverage: Coverage::default(),
        nodes: BTreeMap::new(),
        required: BTreeSet::new(),
    };
    let base = "rust-sysroot/std";
    graph.visit(
        Key(2, crates[2].root),
        Address {
            name: "std".into(),
            segment: "std".into(),
            base: base.into(),
            path: format!("{base}/index.md"),
            parent: None,
        },
        &[],
        &[],
        false,
        0,
    )?;
    if (!fixtures && graph.required.len() != REQUIRED.len()) || graph.nodes.is_empty() {
        #[cfg(feature = "fixtures")]
        eprintln!("sysroot mandatory routes: {:?}", graph.required);
        return Err(Error::Coverage);
    }
    graph.coverage.required_before_grants = graph.required.len();
    graph.coverage.required_published = graph
        .nodes
        .values()
        .filter(|route| REQUIRED.contains(&route.address.name.as_str()))
        .count();
    let documents = render::documents(&mut graph)?;
    Ok((documents, graph.coverage))
}
