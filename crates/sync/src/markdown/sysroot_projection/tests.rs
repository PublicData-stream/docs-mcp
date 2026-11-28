use super::*;
use serde_json::{Value, json};
use std::{io::Write, time::Duration};

fn fixture(change: &str, grant: &str) -> Result<(Vec<GeneratedDocument>, Coverage)> {
    let source_paths = CRATES.map(|name| format!("library/{name}/src/lib.rs"));
    let review: Review = serde_json::from_value(json!({
        "version":1,"tag_oid":"a".repeat(40),"profile_sha256":"a".repeat(64),
        "provision_sha256":"b".repeat(64),"backtrace_commit":"c".repeat(40),
        "source_files":source_paths.iter().map(|path| json!({
            "path":path,"oid":"d".repeat(40),"mode":33188,"bytes":100
        })).collect::<Vec<_>>(),
        "backtrace_files":[],"links":[]
    }))
    .unwrap();
    let approval: Approval = serde_json::from_value(json!({
        "source_id":"11111111-1111-4111-8111-111111111111","policy_version":1,
        "input":{"kind":"rust_sysroot_rustdoc","repository_id":"11111111-1111-4111-8111-111111111112",
            "reference":"refs/tags/1.100.1","release":"1.100.1","commit_oid":"a".repeat(40),
            "target":"x86_64-unknown-linux-gnu","api_scope":"public_std"},
        "reviewer":"fixture","license_evidence":"fixture","notice":"fixture",
        "grants":[{"source_path_glob":grant,"path_glob":"rust-sysroot/**"}]
    })).unwrap();
    let mut files = Vec::new();
    for (name, path) in CRATES.into_iter().zip(&source_paths) {
        let root = json!({
            "id":0,"name":name,"crate_id":0,"visibility":"public",
            "span":{"filename":path,"begin":[1,1],"end":[1,5]},"docs":null,"links":{},"attrs":[],
            "inner":{"module":{"is_crate":true,"items":[],"is_stripped":false}}
        });
        let mut data = json!({
            "root":0,"includes_private":false,"format_version":61,
            "target":{"triple":"x86_64-unknown-linux-gnu","target_features":[]},
            "index":{"0":root},"paths":{"0":{"crate_id":0,"path":[name],"kind":"module"}},
            "external_crates":{}
        });
        if name == "alloc" {
            let mut item = root.clone();
            item["id"] = json!(23);
            item["name"] = json!("Named");
            item["docs"] = json!(
                "한글 [`Self`](Self) and [ordinary][ref].\n\n```rust\n[`Self`](Self)\n```\n\n[ref]: https://example.org"
            );
            item["links"] = json!({"Self":23});
            item["inner"] = json!({"struct":{"kind":"unit","generics":{"params":[],"where_predicates":[]},"impls":[]}});
            data["index"]["23"] = item;
            data["paths"]["23"] = json!({"crate_id":0,"path":["alloc","Named"],"kind":"struct"});
        }
        if name == "std" {
            data["paths"]["23"] = json!({"crate_id":1,"path":["alloc","Named"],"kind":"struct"});
            data["external_crates"]["1"] = json!({"name":"alloc","html_root_url":"https://doc.rust-lang.org/1.100.1/","path":"alloc.rlib"});
            for (id, alias) in [(1, "Alias"), (2, "Also"), (3, "Hidden"), (4, "Cycle")] {
                let mut import = root.clone();
                import["id"] = json!(id);
                import["name"] = Value::Null;
                import["inner"] =
                    json!({"use":{"source":"alloc::Named","name":alias,"id":23,"is_glob":false}});
                if id == 3 {
                    import["attrs"] = json!([{"other":"#[doc(hidden)]"}]);
                }
                if id == 4 {
                    import["inner"] =
                        json!({"use":{"source":"std","name":"std","id":0,"is_glob":true}});
                }
                data["index"][id.to_string()] = import;
            }
            data["index"]["0"]["inner"]["module"]["items"] = if change == "reverse" {
                json!([4, 3, 2, 1])
            } else {
                json!([1, 2, 3, 4])
            };
            match change {
                "format" => data["format_version"] = json!(62),
                "target" => data["target"]["triple"] = json!("other"),
                "unknown" => data["index"]["1"]["inner"] = json!({"new_syntax":{}}),
                "span" => data["index"]["1"]["span"]["begin"][1] = json!(200),
                _ => {}
            }
        }
        let path = std::env::temp_dir().join(format!("sysroot-json-{}", uuid::Uuid::now_v7()));
        let mut file = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .open(&path)
            .unwrap();
        std::fs::remove_file(path).unwrap();
        serde_json::to_writer(&mut file, &data).unwrap();
        if change == "trailing" {
            file.write_all(b"{}").unwrap();
        }
        if change == "budget" {
            file.write_all(&[b'['; 129]).unwrap();
        }
        file.rewind().unwrap();
        files.push(file);
    }
    let sources = source_paths
        .into_iter()
        .map(|path| {
            (
                path,
                SourceFile {
                    columns: vec![100; 10],
                    doc_includes: Vec::new(),
                },
            )
        })
        .collect();
    project(
        &mut files,
        &review,
        &sources,
        &approval,
        Instant::now() + Duration::from_secs(10),
        true,
    )
}

#[test]
fn aliases_and_grants_are_evaluated_before_markdown_is_rendered() {
    let (docs, coverage) = fixture("", "library/**").unwrap();
    let (reversed, other) = fixture("reverse", "library/**").unwrap();
    assert_eq!(
        serde_json::to_vec(&docs).unwrap(),
        serde_json::to_vec(&reversed).unwrap()
    );
    assert_eq!(coverage.counts, other.counts);
    assert_eq!(coverage.counts["cycles"], 1);
    assert_eq!(docs.len(), 3);
    let aliased = &docs[1];
    assert_eq!(aliased.path, "rust-sysroot/std/struct.Alias.md");
    assert_eq!(
        aliased.primary(),
        Some(("library/alloc/src/lib.rs", Some(1)))
    );
    assert_eq!(aliased.origins.len(), 2);
    assert!(
        aliased
            .markdown
            .contains("[`Self`](struct.Alias.md) and [ordinary][ref]")
    );
    assert!(aliased.markdown.contains("```rust\n[`Self`](Self)\n```"));
    assert!(aliased.markdown.contains("pub struct Alias;"));
    assert!(aliased.markdown.contains("한글"));
    assert!(
        docs[2]
            .markdown
            .contains("[Upstream documentation](struct.Alias.md)")
    );
    let (denied, _) = fixture("", "library/std/**").unwrap();
    assert_eq!(denied.len(), 1);
    assert!(!denied[0].markdown.contains("Alias"));
    let (malicious, coverage) = fixture("span", "library/**").unwrap();
    assert_eq!(malicious.len(), 2);
    assert_eq!(coverage.counts["unmapped_contributing_origin"], 1);
}

#[test]
fn invalid_schema_and_over_budget_inputs_fail() {
    for (change, expected) in [
        ("format", "sysroot_unsupported_format"),
        ("target", "builder_invalid_artifact"),
        ("unknown", "builder_invalid_artifact"),
        ("trailing", "builder_invalid_artifact"),
        ("budget", "sysroot_projection_budget"),
    ] {
        let Err(error) = fixture(change, "library/**") else {
            panic!("{change} was accepted");
        };
        assert_eq!(error.reason(), expected, "{change}");
    }
}

#[test]
fn renders_lifetimes_generic_bounds_const_parameters_and_where_clauses() {
    let item: rd::Item = serde_json::from_value(json!({
        "id":1,"name":"collect","crate_id":0,"visibility":"public","links":{},"attrs":[],
        "inner":{"function":{
            "sig":{"inputs":[["src",{"borrowed_ref":{"lifetime":"'a","is_mutable":false,
                "type":{"slice":{"generic":"T"}}}}]],
                "output":{"array":{"type":{"generic":"T"},"len":"N"}}, "is_c_variadic":false},
            "generics":{"params":[
                {"name":"'a","kind":{"lifetime":{"outlives":[]}}},
                {"name":"T","kind":{"type":{"bounds":[],"default":null,"is_synthetic":false}}},
                {"name":"N","kind":{"const":{"type":{"primitive":"usize"},"default":null}}}
            ],"where_predicates":[{"bound_predicate":{"type":{"generic":"T"},"generic_params":[],
                "bounds":[{"trait_bound":{"trait":{"path":"Copy","id":2,"args":null},
                    "generic_params":[],"modifier":"none"}},{"outlives":"'a"}]}}]},
            "header":{"is_const":true,"is_unsafe":false,"is_async":false,"abi":"Rust"},
            "has_body":true
        }}
    }))
    .unwrap();
    let declaration = syntax::declaration(&item, "collect", false).unwrap();
    assert_eq!(declaration, Some((
        "pub const fn collect<'a, T, const N: usize>(src: &'a [T]) -> [T; N] where T: Copy + 'a".into(),
        false,
    )));
}
