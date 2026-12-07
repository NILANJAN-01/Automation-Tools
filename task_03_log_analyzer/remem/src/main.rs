//! remem: source-code memory server for LogAnalyzer.
//!
//!     remem serve --store DIR        JSON lines on stdin/stdout (one request, one response)
//!     remem stats --store DIR        print store statistics
//!
//! Request:  {"id": 1, "op": "search", "query": "...", ...}
//! Response: {"id": 1, "ok": true, "result": ...}  or  {"id": 1, "ok": false, "error": "..."}
//! Operations are listed in ../FORMAT.md and mirrored by lca/codeengine/pyremem.py.

mod json;
mod sha256;
mod store;

use json::Json;
use std::io::{self, BufRead, Write};
use std::path::PathBuf;
use store::Store;

const VERSION: &str = env!("CARGO_PKG_VERSION");

fn handle(st: &mut Store, req: &Json) -> Result<Json, String> {
    let op = req.str_of("op").ok_or("missing op")?;
    let repos = req.str_list("repos");
    let need = |k: &str| req.str_of(k).ok_or(format!("missing {}", k));
    match op {
        "ping" => Ok(Json::obj(vec![("engine", Json::s("rust")), ("version", Json::s(VERSION))])),
        "ingest_dir" => {
            let rep = st
                .ingest_dir(&PathBuf::from(need("root")?), need("repo")?, req.str_of("project").unwrap_or(""),
                            req.str_of("ref").unwrap_or(""), need("commit")?, req.str_of("role").unwrap_or("component"))
                .map_err(|e| e.to_string())?;
            Ok(Json::obj(vec![
                ("files", Json::n(rep.files as f64)), ("bytes", Json::n(rep.bytes as f64)),
                ("new_blobs", Json::n(rep.new_blobs as f64)), ("skipped", Json::n(rep.skipped as f64)),
            ]))
        }
        "repos" => Ok(Json::Arr(
            st.refs
                .iter()
                .map(|r| {
                    let files = st.files.iter().filter(|f| f.alive && f.repo == r.key).count();
                    Json::obj(vec![
                        ("repo", Json::s(&r.key)), ("project", Json::s(&r.project)), ("ref", Json::s(&r.git_ref)),
                        ("commit", Json::s(&r.commit)), ("role", Json::s(&r.role)),
                        ("synced", Json::n(r.synced as f64)), ("files", Json::n(files as f64)),
                    ])
                })
                .collect(),
        )),
        "search" => {
            let limit = req.num_of("limit").unwrap_or(100.0).clamp(1.0, 10000.0) as usize;
            let per_file = req.num_of("per_file").unwrap_or(20.0).clamp(1.0, 10000.0) as usize;
            let hits = st.search(need("query")?, &repos, req.bool_of("case").unwrap_or(false), limit, per_file);
            Ok(Json::Arr(
                hits.into_iter()
                    .map(|h| Json::obj(vec![("repo", Json::Str(h.repo)), ("path", Json::Str(h.path)),
                                            ("line", Json::n(h.line as f64)), ("text", Json::Str(h.text))]))
                    .collect(),
            ))
        }
        "find_file" => {
            let limit = req.num_of("limit").unwrap_or(50.0).max(1.0) as usize;
            Ok(Json::Arr(
                st.find_file(need("name")?, &repos, limit)
                    .into_iter()
                    .map(|(r, p)| Json::obj(vec![("repo", Json::Str(r)), ("path", Json::Str(p))]))
                    .collect(),
            ))
        }
        "read" => {
            let start = req.num_of("start").unwrap_or(1.0).max(1.0) as usize;
            let end = req.num_of("end").unwrap_or(1.0e9).max(1.0) as usize;
            match st.read(need("repo")?, need("path")?, start, end) {
                Some((text, s, e, total)) => Ok(Json::obj(vec![
                    ("text", Json::Str(text)), ("start", Json::n(s as f64)), ("end", Json::n(e as f64)),
                    ("total", Json::n(total as f64)),
                ])),
                None => Err("file not in memory".into()),
            }
        }
        "stats" => {
            let (repos, files, blobs, bytes, tris) = st.stats();
            Ok(Json::obj(vec![
                ("engine", Json::s("rust")), ("repos", Json::n(repos as f64)), ("files", Json::n(files as f64)),
                ("blobs", Json::n(blobs as f64)), ("bytes", Json::n(bytes as f64)), ("trigrams", Json::n(tris as f64)),
            ]))
        }
        "forget" => st.forget(need("repo")?).map(Json::Bool).map_err(|e| e.to_string()),
        "gc" => st.gc().map(|n| Json::n(n as f64)).map_err(|e| e.to_string()),
        "reload" => {
            *st = Store::open(&PathBuf::from(need("store")?)).map_err(|e| e.to_string())?;
            Ok(Json::Bool(true))
        }
        other => Err(format!("unknown op {}", other)),
    }
}

fn serve(mut st: Store) -> io::Result<()> {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = stdout.lock();
    for line in stdin.lock().lines() {
        let line = line?;
        if line.trim().is_empty() {
            continue;
        }
        let (id, resp) = match json::parse(&line) {
            Ok(req) => {
                let id = req.get("id").cloned().unwrap_or(Json::Null);
                if req.str_of("op") == Some("shutdown") {
                    writeln!(out, "{}", Json::obj(vec![("id", id), ("ok", Json::Bool(true)), ("result", Json::Null)]).dump())?;
                    out.flush()?;
                    return Ok(());
                }
                (id, handle(&mut st, &req))
            }
            Err(e) => (Json::Null, Err(format!("bad request: {}", e))),
        };
        let msg = match resp {
            Ok(v) => Json::obj(vec![("id", id), ("ok", Json::Bool(true)), ("result", v)]),
            Err(e) => Json::obj(vec![("id", id), ("ok", Json::Bool(false)), ("error", Json::Str(e))]),
        };
        writeln!(out, "{}", msg.dump())?;
        out.flush()?;
    }
    Ok(())
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let cmd = args.get(1).map(String::as_str).unwrap_or("");
    let store = args.iter().position(|a| a == "--store").and_then(|i| args.get(i + 1)).cloned();
    let store = match store {
        Some(s) => PathBuf::from(s),
        None => {
            eprintln!("usage: remem serve|stats --store DIR");
            std::process::exit(2);
        }
    };
    let st = match Store::open(&store) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("remem: cannot open {}: {}", store.display(), e);
            std::process::exit(1);
        }
    };
    let res = match cmd {
        "serve" => serve(st),
        "stats" => {
            let (r, f, b, by, t) = st.stats();
            println!("repos {} files {} blobs {} bytes {} trigrams {}", r, f, b, by, t);
            Ok(())
        }
        _ => {
            eprintln!("usage: remem serve|stats --store DIR");
            std::process::exit(2);
        }
    };
    if let Err(e) = res {
        eprintln!("remem: {}", e);
        std::process::exit(1);
    }
}
