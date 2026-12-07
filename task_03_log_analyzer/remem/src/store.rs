//! The source memory. See ../FORMAT.md; the Python engine (lca/codeengine/pyremem.py) reads
//! and writes the same blobs, snapshots and refs, so either engine can open a store.
//!
//! - blobs/<h[0..2]>/<h>         file contents, named by SHA-256 (deduplicated across repos and commits)
//! - snapshots/<key>/<commit>.tsv  "sha \t size \t path" per file of one repo at one commit
//! - refs.tsv                    "key \t project \t ref \t commit \t role \t synced" (active snapshot per repo)
//! - index/remem-rust.idx        trigram index cache, rebuilt when refs.tsv changes

use crate::sha256;
use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

pub const MAX_FILE: u64 = 4 * 1024 * 1024;
const SKIP_DIRS: [&str; 5] = [".git", ".gradle", ".idea", "node_modules", ".svn"];
const INDEX_MAGIC: &[u8; 8] = b"REMEMIX2";

#[derive(Clone, Debug)]
pub struct RepoRef {
    pub key: String,
    pub project: String,
    pub git_ref: String,
    pub commit: String,
    pub role: String,
    pub synced: u64,
}

#[derive(Clone, Debug)]
pub struct FileEntry {
    pub alive: bool,
    pub repo: String,
    pub path: String,
    pub blob: String,
    pub size: u64,
}

pub struct Hit {
    pub repo: String,
    pub path: String,
    pub line: usize,
    pub text: String,
}

pub struct IngestReport {
    pub files: usize,
    pub bytes: u64,
    pub new_blobs: usize,
    pub skipped: usize,
}

pub struct Store {
    dir: PathBuf,
    pub refs: Vec<RepoRef>,
    pub files: Vec<FileEntry>,
    postings: HashMap<u32, Vec<u32>>,
}

pub fn valid_key(key: &str) -> bool {
    !key.is_empty() && key.len() <= 200 && key.bytes().all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
        && key != "." && key != ".."
}

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

fn lower(b: u8) -> u8 {
    b.to_ascii_lowercase()
}

/// Trigrams of ASCII-lowercased bytes, packed into u32.
fn trigrams(data: &[u8]) -> HashSet<u32> {
    let mut set = HashSet::new();
    if data.len() < 3 {
        return set;
    }
    for w in data.windows(3) {
        if w.contains(&b'\n') {
            continue; // matches never span lines
        }
        set.insert(((lower(w[0]) as u32) << 16) | ((lower(w[1]) as u32) << 8) | lower(w[2]) as u32);
    }
    set
}

fn find_sub(hay: &[u8], needle: &[u8], case: bool) -> bool {
    if needle.is_empty() {
        return true;
    }
    if needle.len() > hay.len() {
        return false;
    }
    hay.windows(needle.len()).any(|w| {
        if case {
            w == needle
        } else {
            w.iter().zip(needle).all(|(a, b)| lower(*a) == lower(*b))
        }
    })
}

fn is_text(data: &[u8]) -> bool {
    !data[..data.len().min(8000)].contains(&0)
}

fn write_atomic(path: &Path, data: &[u8]) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension("tmp");
    {
        let mut f = fs::File::create(&tmp)?;
        f.write_all(data)?;
        f.sync_all()?;
    }
    fs::rename(&tmp, path)
}

fn stamp_of(text: &str) -> String {
    sha256::hex_digest(text.as_bytes())
}

impl Store {
    pub fn open(dir: &Path) -> io::Result<Store> {
        fs::create_dir_all(dir.join("blobs"))?;
        fs::create_dir_all(dir.join("snapshots"))?;
        fs::create_dir_all(dir.join("index"))?;
        let mut st = Store { dir: dir.to_path_buf(), refs: Vec::new(), files: Vec::new(), postings: HashMap::new() };
        let refs_text = fs::read_to_string(dir.join("refs.tsv")).unwrap_or_default();
        st.refs = parse_refs(&refs_text);
        if !st.load_index(&stamp_of(&refs_text)) {
            st.rebuild()?;
            st.save_index()?;
        }
        Ok(st)
    }

    fn blob_path(&self, h: &str) -> PathBuf {
        self.dir.join("blobs").join(&h[..2]).join(h)
    }

    fn manifest_path(&self, key: &str, commit: &str) -> PathBuf {
        self.dir.join("snapshots").join(key).join(format!("{}.tsv", commit))
    }

    pub fn read_blob(&self, h: &str) -> io::Result<Vec<u8>> {
        fs::read(self.blob_path(h))
    }

    fn read_manifest(&self, key: &str, commit: &str) -> Vec<(String, u64, String)> {
        let text = fs::read_to_string(self.manifest_path(key, commit)).unwrap_or_default();
        text.lines()
            .filter_map(|l| {
                let mut it = l.splitn(3, '\t');
                let (h, size, path) = (it.next()?, it.next()?, it.next()?);
                Some((h.to_string(), size.parse().ok()?, path.to_string()))
            })
            .collect()
    }

    fn add_file(&mut self, repo: &str, path: String, blob: String, size: u64, content: &[u8]) {
        let id = self.files.len() as u32;
        for t in trigrams(content) {
            self.postings.entry(t).or_default().push(id);
        }
        self.files.push(FileEntry { alive: true, repo: repo.to_string(), path, blob, size });
    }

    /// Rebuild the index from refs, manifests and blobs.
    pub fn rebuild(&mut self) -> io::Result<()> {
        self.files.clear();
        self.postings.clear();
        let refs = self.refs.clone();
        for r in refs {
            for (h, size, path) in self.read_manifest(&r.key, &r.commit) {
                let content = self.read_blob(&h).unwrap_or_default();
                self.add_file(&r.key, path, h, size, &content);
            }
        }
        Ok(())
    }

    fn refs_text(&self) -> String {
        let mut s = String::new();
        for r in &self.refs {
            s.push_str(&format!("{}\t{}\t{}\t{}\t{}\t{}\n", r.key, r.project, r.git_ref, r.commit, r.role, r.synced));
        }
        s
    }

    fn save_refs(&self) -> io::Result<String> {
        let text = self.refs_text();
        write_atomic(&self.dir.join("refs.tsv"), text.as_bytes())?;
        Ok(text)
    }

    pub fn ingest_dir(&mut self, root: &Path, key: &str, project: &str, git_ref: &str, commit: &str, role: &str)
        -> io::Result<IngestReport> {
        if !valid_key(key) || !valid_key(commit) {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "key and commit may hold only letters, digits, '.', '_' and '-'"));
        }
        if !root.is_dir() {
            return Err(io::Error::new(io::ErrorKind::NotFound, format!("not a folder: {}", root.display())));
        }
        let mut rep = IngestReport { files: 0, bytes: 0, new_blobs: 0, skipped: 0 };
        let mut manifest: Vec<(String, u64, String)> = Vec::new();
        let mut contents: Vec<Vec<u8>> = Vec::new();
        let mut stack = vec![root.to_path_buf()];
        while let Some(d) = stack.pop() {
            let mut entries: Vec<_> = fs::read_dir(&d)?.filter_map(|e| e.ok()).collect();
            entries.sort_by_key(|e| e.file_name());
            for e in entries {
                let ft = e.file_type()?;
                let name = e.file_name().to_string_lossy().to_string();
                if ft.is_symlink() {
                    rep.skipped += 1;
                    continue;
                }
                if ft.is_dir() {
                    if !SKIP_DIRS.contains(&name.as_str()) {
                        stack.push(e.path());
                    }
                    continue;
                }
                let meta = e.metadata()?;
                let rel = e.path().strip_prefix(root).unwrap().to_string_lossy().replace('\\', "/");
                if meta.len() > MAX_FILE || rel.contains('\t') || rel.contains('\n') {
                    rep.skipped += 1;
                    continue;
                }
                let mut data = Vec::new();
                fs::File::open(e.path())?.read_to_end(&mut data)?;
                if !is_text(&data) {
                    rep.skipped += 1;
                    continue;
                }
                let h = sha256::hex_digest(&data);
                let bp = self.blob_path(&h);
                if !bp.exists() {
                    write_atomic(&bp, &data)?;
                    rep.new_blobs += 1;
                }
                rep.files += 1;
                rep.bytes += data.len() as u64;
                manifest.push((h, data.len() as u64, rel));
                contents.push(data);
            }
        }
        // Sort by path, keeping each file's content with it.
        let mut order: Vec<usize> = (0..manifest.len()).collect();
        order.sort_by(|a, b| manifest[*a].2.cmp(&manifest[*b].2));
        let mut text = String::new();
        for &i in &order {
            let (h, size, path) = &manifest[i];
            text.push_str(&format!("{}\t{}\t{}\n", h, size, path));
        }
        write_atomic(&self.manifest_path(key, commit), text.as_bytes())?;

        // Replace the repo's active snapshot.
        for f in self.files.iter_mut().filter(|f| f.repo == key) {
            f.alive = false;
        }
        self.refs.retain(|r| r.key != key);
        self.refs.push(RepoRef {
            key: key.into(), project: project.into(), git_ref: git_ref.into(), commit: commit.into(),
            role: role.into(), synced: now(),
        });
        self.refs.sort_by(|a, b| a.key.cmp(&b.key));
        for &i in &order {
            let (h, size, path) = manifest[i].clone();
            let content = std::mem::take(&mut contents[i]);
            self.add_file(key, path, h, size, &content);
        }
        self.compact_if_needed()?;
        self.save_refs()?;
        self.save_index()?;
        Ok(rep)
    }

    fn compact_if_needed(&mut self) -> io::Result<()> {
        let dead = self.files.iter().filter(|f| !f.alive).count();
        if dead > 0 && dead * 2 > self.files.len() {
            self.rebuild()?;
        }
        Ok(())
    }

    pub fn forget(&mut self, key: &str) -> io::Result<bool> {
        let before = self.refs.len();
        self.refs.retain(|r| r.key != key);
        if self.refs.len() == before {
            return Ok(false);
        }
        for f in self.files.iter_mut().filter(|f| f.repo == key) {
            f.alive = false;
        }
        self.compact_if_needed()?;
        self.save_refs()?;
        self.save_index()?;
        Ok(true)
    }

    /// Delete blobs no snapshot (active or old) refers to.
    pub fn gc(&self) -> io::Result<usize> {
        let mut keep = HashSet::new();
        let snaps = self.dir.join("snapshots");
        for repo in fs::read_dir(&snaps)?.filter_map(|e| e.ok()) {
            for m in fs::read_dir(repo.path())?.filter_map(|e| e.ok()) {
                let text = fs::read_to_string(m.path()).unwrap_or_default();
                for l in text.lines() {
                    if let Some(h) = l.split('\t').next() {
                        keep.insert(h.to_string());
                    }
                }
            }
        }
        let mut removed = 0;
        for sub in fs::read_dir(self.dir.join("blobs"))?.filter_map(|e| e.ok()) {
            if !sub.path().is_dir() {
                continue;
            }
            for b in fs::read_dir(sub.path())?.filter_map(|e| e.ok()) {
                let name = b.file_name().to_string_lossy().to_string();
                if !keep.contains(&name) {
                    fs::remove_file(b.path())?;
                    removed += 1;
                }
            }
        }
        Ok(removed)
    }

    fn repo_allowed(repos: &Option<Vec<String>>, key: &str) -> bool {
        match repos {
            Some(list) if !list.is_empty() => list.iter().any(|r| r == key),
            _ => true,
        }
    }

    pub fn search(&self, query: &str, repos: &Option<Vec<String>>, case: bool, limit: usize, per_file: usize) -> Vec<Hit> {
        let q = query.as_bytes();
        let mut out = Vec::new();
        if q.is_empty() {
            return out;
        }
        let candidates: Vec<u32> = {
            let tris = trigrams(q);
            if tris.is_empty() {
                (0..self.files.len() as u32).collect()
            } else {
                let mut lists: Vec<&Vec<u32>> = Vec::new();
                for t in &tris {
                    match self.postings.get(t) {
                        Some(l) => lists.push(l),
                        None => return out,
                    }
                }
                lists.sort_by_key(|l| l.len());
                let mut cur: Vec<u32> = lists[0].clone();
                for l in &lists[1..] {
                    let set: HashSet<u32> = l.iter().copied().collect();
                    cur.retain(|x| set.contains(x));
                    if cur.is_empty() {
                        return out;
                    }
                }
                cur
            }
        };
        for id in candidates {
            let f = &self.files[id as usize];
            if !f.alive || !Self::repo_allowed(repos, &f.repo) {
                continue;
            }
            let data = match self.read_blob(&f.blob) {
                Ok(d) => d,
                Err(_) => continue,
            };
            let mut in_file = 0;
            for (n, line) in data.split(|b| *b == b'\n').enumerate() {
                if find_sub(line, q, case) {
                    let text: String = String::from_utf8_lossy(line).trim_end_matches('\r').chars().take(300).collect();
                    out.push(Hit { repo: f.repo.clone(), path: f.path.clone(), line: n + 1, text });
                    in_file += 1;
                    if out.len() >= limit {
                        return out;
                    }
                    if in_file >= per_file {
                        break;
                    }
                }
            }
        }
        out
    }

    pub fn find_file(&self, name: &str, repos: &Option<Vec<String>>, limit: usize) -> Vec<(String, String)> {
        let name = name.trim_start_matches('/');
        let suffix = format!("/{}", name);
        self.files
            .iter()
            .filter(|f| f.alive && Self::repo_allowed(repos, &f.repo) && (f.path == name || f.path.ends_with(&suffix)))
            .take(limit)
            .map(|f| (f.repo.clone(), f.path.clone()))
            .collect()
    }

    /// Lines start..=end (1-based, clamped). Returns (text, start, end, total).
    pub fn read(&self, repo: &str, path: &str, start: usize, end: usize) -> Option<(String, usize, usize, usize)> {
        let f = self.files.iter().find(|f| f.alive && f.repo == repo && f.path == path)?;
        let data = self.read_blob(&f.blob).ok()?;
        let text = String::from_utf8_lossy(&data);
        let lines: Vec<&str> = text.split('\n').collect();
        let total = if text.ends_with('\n') { lines.len() - 1 } else { lines.len() };
        let s = start.max(1).min(total.max(1));
        let e = end.max(s).min(total.max(1));
        let body = if total == 0 { String::new() } else { lines[s - 1..e].iter().map(|l| l.trim_end_matches('\r')).collect::<Vec<_>>().join("\n") };
        Some((body, s, e, total))
    }

    pub fn stats(&self) -> (usize, usize, usize, u64, usize) {
        let alive: Vec<&FileEntry> = self.files.iter().filter(|f| f.alive).collect();
        let blobs: HashSet<&str> = alive.iter().map(|f| f.blob.as_str()).collect();
        let bytes = alive.iter().map(|f| f.size).sum();
        (self.refs.len(), alive.len(), blobs.len(), bytes, self.postings.len())
    }

    // --- index cache --------------------------------------------------------------------

    fn index_path(&self) -> PathBuf {
        self.dir.join("index").join("remem-rust.idx")
    }

    pub fn save_index(&self) -> io::Result<()> {
        let stamp = stamp_of(&self.refs_text());
        let mut b: Vec<u8> = Vec::new();
        b.extend_from_slice(INDEX_MAGIC);
        put_str(&mut b, &stamp);
        b.extend_from_slice(&(self.files.len() as u32).to_le_bytes());
        for f in &self.files {
            b.push(f.alive as u8);
            put_str(&mut b, &f.repo);
            put_str(&mut b, &f.path);
            put_str(&mut b, &f.blob);
            b.extend_from_slice(&f.size.to_le_bytes());
        }
        let mut keys: Vec<&u32> = self.postings.keys().collect();
        keys.sort();
        b.extend_from_slice(&(keys.len() as u32).to_le_bytes());
        for k in keys {
            let ids = &self.postings[k];
            b.extend_from_slice(&k.to_le_bytes());
            b.extend_from_slice(&(ids.len() as u32).to_le_bytes());
            for id in ids {
                b.extend_from_slice(&id.to_le_bytes());
            }
        }
        write_atomic(&self.index_path(), &b)
    }

    fn load_index(&mut self, stamp: &str) -> bool {
        let data = match fs::read(self.index_path()) {
            Ok(d) => d,
            Err(_) => return false,
        };
        let mut r = Reader { b: &data, i: 0 };
        let ok = (|| -> Option<()> {
            if r.take(8)? != INDEX_MAGIC {
                return None;
            }
            if r.string()? != stamp {
                return None;
            }
            let n = r.u32()? as usize;
            let mut files = Vec::with_capacity(n);
            for _ in 0..n {
                let alive = r.take(1)?[0] == 1;
                let repo = r.string()?;
                let path = r.string()?;
                let blob = r.string()?;
                let size = u64::from_le_bytes(r.take(8)?.try_into().ok()?);
                files.push(FileEntry { alive, repo, path, blob, size });
            }
            let nt = r.u32()? as usize;
            let mut postings = HashMap::with_capacity(nt);
            for _ in 0..nt {
                let k = r.u32()?;
                let c = r.u32()? as usize;
                let mut ids = Vec::with_capacity(c);
                for _ in 0..c {
                    ids.push(r.u32()?);
                }
                postings.insert(k, ids);
            }
            self.files = files;
            self.postings = postings;
            Some(())
        })();
        ok.is_some()
    }
}

fn put_str(b: &mut Vec<u8>, s: &str) {
    b.extend_from_slice(&(s.len() as u32).to_le_bytes());
    b.extend_from_slice(s.as_bytes());
}

struct Reader<'a> {
    b: &'a [u8],
    i: usize,
}

impl<'a> Reader<'a> {
    fn take(&mut self, n: usize) -> Option<&'a [u8]> {
        if self.i + n > self.b.len() {
            return None;
        }
        let s = &self.b[self.i..self.i + n];
        self.i += n;
        Some(s)
    }
    fn u32(&mut self) -> Option<u32> {
        Some(u32::from_le_bytes(self.take(4)?.try_into().ok()?))
    }
    fn string(&mut self) -> Option<String> {
        let n = self.u32()? as usize;
        String::from_utf8(self.take(n)?.to_vec()).ok()
    }
}

pub fn parse_refs(text: &str) -> Vec<RepoRef> {
    text.lines()
        .filter_map(|l| {
            let p: Vec<&str> = l.split('\t').collect();
            if p.len() < 6 || !valid_key(p[0]) {
                return None;
            }
            Some(RepoRef {
                key: p[0].into(), project: p[1].into(), git_ref: p[2].into(), commit: p[3].into(),
                role: p[4].into(), synced: p[5].parse().unwrap_or(0),
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ingest_search_read_reopen() {
        let base = std::env::temp_dir().join(format!("remem-test-{}", now()));
        let src = base.join("src");
        fs::create_dir_all(src.join("a/b")).unwrap();
        fs::write(src.join("a/b/Foo.java"), "class Foo {\n  void f() { Log.e(TAG, \"Failed to connect\"); }\n}\n").unwrap();
        fs::write(src.join("bin.dat"), [0u8, 1, 2]).unwrap();
        let store_dir = base.join("store");
        {
            let mut st = Store::open(&store_dir).unwrap();
            let rep = st.ingest_dir(&src, "grp__app", "grp/app", "main", "abc123", "component").unwrap();
            assert_eq!((rep.files, rep.skipped), (1, 1));
            let hits = st.search("failed TO connect", &None, false, 10, 5);
            assert_eq!(hits.len(), 1);
            assert_eq!((hits[0].path.as_str(), hits[0].line), ("a/b/Foo.java", 2));
            assert!(st.search("failed TO connect", &None, true, 10, 5).is_empty());
        }
        let st = Store::open(&store_dir).unwrap(); // index loaded from cache
        assert_eq!(st.find_file("b/Foo.java", &None, 5).len(), 1);
        let (text, s, e, total) = st.read("grp__app", "a/b/Foo.java", 2, 2).unwrap();
        assert!(text.contains("Failed to connect"));
        assert_eq!((s, e, total), (2, 2, 3));
        fs::remove_dir_all(&base).ok();
    }
}
