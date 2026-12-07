# remem store format and protocol (version 1)

Two engines implement this: `remem` (Rust, `src/`) and `lca/codeengine/pyremem.py` (Python).
They share the store on disk, so either can open a store the other wrote. Only the index
cache is engine-specific and is rebuilt when missing or stale.

## Store

```
<store>/blobs/<h[0:2]>/<h>          file content; h = SHA-256 hex of the bytes
<store>/snapshots/<repo>/<commit>.tsv
                                    one line per file: "<h>\t<size>\t<path>", sorted by path,
                                    path relative to the repo root with '/' separators
<store>/refs.tsv                    active snapshot per repo:
                                    "<repo>\t<project>\t<ref>\t<commit>\t<role>\t<synced unix>"
<store>/index/remem-rust.idx        Rust trigram index cache (stamp = SHA-256 of refs.tsv)
```

- `repo` and `commit` hold only `[A-Za-z0-9._-]`.
- `role` is `component` or `dependency`.
- Ingest skips `.git .gradle .idea node_modules .svn`, symlinks, files over 4 MiB, files whose
  first 8000 bytes contain NUL, and paths containing tab or newline.
- Old snapshots stay on disk as history; `gc` deletes blobs that no snapshot refers to.

## Protocol

`remem serve --store DIR`: one JSON request per line on stdin, one JSON response per line on stdout.

```
{"id": 7, "op": "search", "query": "Failed to connect", "repos": ["grp__app"], "case": false, "limit": 50}
{"id": 7, "ok": true, "result": [{"repo": "grp__app", "path": "src/A.java", "line": 20, "text": "..."}]}
{"id": 8, "ok": false, "error": "file not in memory"}
```

| op | arguments | result |
|---|---|---|
| ping | | `{engine, version}` |
| ingest_dir | `root, repo, project, ref, commit, role` | `{files, bytes, new_blobs, skipped}` |
| repos | | `[{repo, project, ref, commit, role, synced, files}]` |
| search | `query, repos?, case?, limit?=100, per_file?=20` | `[{repo, path, line, text}]` (literal substring; ASCII case folding) |
| find_file | `name, repos?, limit?=50` | `[{repo, path}]`; `name` is a file name or a path suffix |
| read | `repo, path, start?=1, end?` | `{text, start, end, total}` (1-based, clamped) |
| stats | | `{engine, repos, files, blobs, bytes, trigrams}` |
| forget | `repo` | `true` if it was there |
| gc | | number of blobs deleted |
| shutdown | | `null`, then the process exits |
