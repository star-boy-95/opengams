//! Input names may come from Windows models. Try all exact matches
//! before trying unambiguous case-insensitive matches component by component.
use crate::Options;
use crate::error::{Diagnostic, Result};
use std::io::Read;
use std::path::{Component, Path, PathBuf};

// A WASI worker has its own directory and no process ID. The counters
// and create_new still prevent reusing names inside that directory.
#[cfg(target_os = "wasi")]
fn process_id() -> u32 {
    0
}
#[cfg(not(target_os = "wasi"))]
use std::process::id as process_id;

/// A run owns its implicit scratch directory from the first expansion
/// through the last executable statement. An explicit scrdir is always
/// caller-owned. Never reuse a directory that already existed.
#[derive(Debug, Default)]
pub(crate) struct Scratch(std::cell::OnceCell<PathBuf>);

impl Scratch {
    pub fn path(&self) -> Option<&Path> {
        self.0.get().map(PathBuf::as_path)
    }

    pub(crate) fn directory(&self, root: Option<&Path>, line: usize) -> Result<PathBuf> {
        use std::fs::DirBuilder;
        use std::sync::atomic::{AtomicU64, Ordering};
        static NEXT: AtomicU64 = AtomicU64::new(0);
        if let Some(p) = self.path() {
            return Ok(p.to_path_buf());
        }
        let err = |e: std::io::Error| {
            Diagnostic::lex(line, 1, format!("Cannot create scratch directory: {e}"))
        };
        let base = root
            .map_or_else(std::env::temp_dir, PathBuf::from)
            .canonicalize()
            .map_err(err)?;
        let builder = DirBuilder::new();
        #[cfg(unix)]
        let builder = {
            use std::os::unix::fs::DirBuilderExt;
            let mut private = builder;
            private.mode(0o700);
            private
        };
        for _ in 0..128 {
            let serial = NEXT.fetch_add(1, Ordering::Relaxed);
            let dir = base.join(format!("opengams-{}-{serial}", process_id()));
            match builder.create(&dir) {
                Ok(()) => {
                    let _ = self.0.set(dir.clone());
                    return Ok(dir);
                }
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(err(e)),
            }
        }
        Err(err(std::io::ErrorKind::AlreadyExists.into()))
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        if let Some(path) = self.0.take() {
            let _ = std::fs::remove_dir_all(path);
        }
    }
}

/// Windows canonical paths use a verbatim prefix. Match that spelling
/// when comparing against canonical file names, without requiring
/// realpath from WASI hosts that only supply a preopened directory.
pub(crate) fn working_directory() -> std::io::Result<PathBuf> {
    let cwd = std::env::current_dir()?;
    #[cfg(windows)]
    let cwd = cwd.canonicalize()?;
    Ok(cwd)
}

/// Translate the model's logical work directory only after substitutions.
/// This is a name mapping, never an authorization check. Callers still
/// check the resolved target against the physical I/O root.
pub(crate) fn staged(path: PathBuf, opts: &Options) -> PathBuf {
    let (Some(original), Some(stage)) = (&opts.original_root, &opts.io_root) else {
        return path;
    };
    if !path.is_absolute() {
        return path;
    }
    #[cfg(not(windows))]
    let suffix = path.strip_prefix(original).ok();
    #[cfg(windows)]
    let suffix = windows_suffix(&path, original);
    match suffix {
        Some(relative) => stage.join(relative),
        None => path,
    }
}

#[cfg(windows)]
fn windows_suffix(path: &Path, original: &Path) -> Option<PathBuf> {
    // The primary filename can have a verbatim prefix after canonicalize.
    // Normalize separators first, including those appended by %system.fp%.
    fn ordinary(path: &Path) -> Option<PathBuf> {
        let name = path.to_str()?.replace('/', r"\");
        if let Some(share) = name.strip_prefix(r"\\?\UNC\") {
            return Some(PathBuf::from(format!(r"\\{share}")));
        }
        Some(PathBuf::from(name.strip_prefix(r"\\?\").unwrap_or(&name)))
    }
    let path = ordinary(path)?;
    let mut parts = path.components();
    for expected in ordinary(original)?.components() {
        let actual = parts.next()?;
        if actual != expected
            && actual.as_os_str().to_str()?.to_lowercase()
                != expected.as_os_str().to_str()?.to_lowercase()
        {
            return None;
        }
    }
    Some(parts.as_path().to_owned())
}

pub(crate) fn permitted(path: &Path, opts: &Options) -> bool {
    opts.allow_file_io
        && opts
            .io_root
            .as_ref()
            .is_none_or(|root| path.canonicalize().is_ok_and(|p| p.starts_with(root)))
}

pub(crate) fn by_case(path: &Path) -> Option<PathBuf> {
    let mut at = PathBuf::new();
    for piece in path.components() {
        if !matches!(piece, Component::Normal(_)) || at.join(piece.as_os_str()).exists() {
            at.push(piece.as_os_str());
            continue;
        }
        let name = piece.as_os_str().to_str()?.to_lowercase();
        let base = if at.as_os_str().is_empty() {
            Path::new(".")
        } else {
            at.as_path()
        };
        let mut elements = std::fs::read_dir(base)
            .ok()?
            .filter_map(|s| s.ok())
            .filter(|s| {
                s.file_name()
                    .to_str()
                    .is_some_and(|s| s.to_lowercase() == name)
            });
        let found = elements.next()?;
        if elements.next().is_some() {
            return None;
        }
        at.push(found.file_name());
    }
    Some(at)
}

pub(super) fn find(
    name: &str,
    parent: &Path,
    library: Option<&str>,
    opts: &Options,
    directory: bool,
) -> Option<PathBuf> {
    find_with_extension(name, parent, library, opts, directory, ".gms")
}

pub(super) fn find_with_extension(
    name: &str,
    parent: &Path,
    library: Option<&str>,
    opts: &Options,
    directory: bool,
    extension: &str,
) -> Option<PathBuf> {
    if name.is_empty() || !opts.allow_file_io {
        return None;
    }
    let cwd = std::env::current_dir().ok()?;
    let mut roots = vec![cwd.clone()];
    if let Some(lib) = library {
        roots[0].push(lib);
    } else if let Some(dir) = parent.parent()
        && dir != cwd
    {
        roots.push(cwd.join(dir));
    }
    let mut names = vec![name.to_owned()];
    if name.contains('\\') {
        names.push(name.replace('\\', "/"));
    }
    let mut candidates = Vec::new();
    for root in roots {
        for piece in &names {
            candidates.push(staged(root.join(piece), opts));
            candidates.push(staged(root.join(format!("{piece}{extension}")), opts));
        }
    }
    for folded in [false, true] {
        for candidate in &candidates {
            let path = if folded {
                let Some(p) = by_case(candidate) else {
                    continue;
                };
                p
            } else {
                candidate.clone()
            };
            let ok = if directory {
                path.is_dir()
            } else {
                path.is_file()
            };
            if ok && permitted(&path, opts) {
                // WASI preview 1 has no realpath. The preopened directory
                // confines access, and permitted already checked any explicit root.
                #[cfg(target_os = "wasi")]
                return Some(path);
                #[cfg(not(target_os = "wasi"))]
                return path.canonicalize().ok();
            }
        }
    }
    None
}

fn decode(data: Vec<u8>) -> String {
    match String::from_utf8(data) {
        Ok(mut text) => {
            if text.starts_with('\u{feff}') {
                text.drain(..3);
            }
            text
        }
        Err(e) => {
            const CP1252: &[char; 32] = &[
                '€', '�', '‚', 'ƒ', '„', '…', '†', '‡', 'ˆ', '‰', 'Š', '‹', 'Œ', '�', 'Ž', '�',
                '�', '‘', '’', '“', '”', '•', '–', '—', '˜', '™', 'š', '›', 'œ', '�', 'ž', 'Ÿ',
            ];
            e.into_bytes()
                .into_iter()
                .map(|b| {
                    if (128..160).contains(&b) {
                        CP1252[usize::from(b - 128)]
                    } else {
                        char::from(b)
                    }
                })
                .collect()
        }
    }
}
pub(super) fn read(path: &Path, line: usize, remaining: &mut usize) -> Result<String> {
    let mut bytes = Vec::new();
    std::fs::File::open(path)
        .and_then(|f| f.take(*remaining as u64 + 1).read_to_end(&mut bytes))
        .map_err(|e| Diagnostic::lex(line, 1, format!("Cannot read {}: {e}", path.display())))?;
    *remaining = remaining
        .checked_sub(bytes.len())
        .ok_or_else(|| Diagnostic::gap(line, "include size limit"))?;
    Ok(decode(bytes))
}

/// Only follow existing input paths under the requested run root.
pub(crate) fn input(filename: &str, opts: &Options) -> Option<PathBuf> {
    let path = by_case(&staged(PathBuf::from(filename.replace('\\', "/")), opts))?;
    (path.is_file() && permitted(&path, opts)).then_some(path)
}

/// Normalize before resolving symlinks, as abspath followed by realpath
/// would do. In particular, link/../file stays in the original directory.
pub(crate) fn absolute(base: &Path, name: &str) -> PathBuf {
    let mut result = PathBuf::new();
    for piece in base.join(name.replace('\\', "/")).components() {
        match piece {
            Component::CurDir => {}
            Component::ParentDir => {
                result.pop();
            }
            _ => result.push(piece.as_os_str()),
        }
    }
    result
}

/// Resolve the existing part of a normalized absolute path without
/// creating anything. A dangling symlink is not a missing path component.
pub(crate) fn resolve_target(path: &Path) -> Option<PathBuf> {
    let mut first = path;
    while let Err(e) = first.symlink_metadata() {
        if e.kind() != std::io::ErrorKind::NotFound {
            return None;
        }
        first = first.parent()?;
    }
    // WASI preview 1 lacks realpath. Only accept normalized paths with
    // no links in any existing component of the preopened directory.
    #[cfg(target_os = "wasi")]
    let real = {
        for part in first.ancestors() {
            if part.symlink_metadata().ok()?.is_symlink() {
                return None;
            }
        }
        first.to_path_buf()
    };
    #[cfg(not(target_os = "wasi"))]
    let real = first.canonicalize().ok()?;
    let suffix = path.strip_prefix(first).ok()?;
    if suffix.as_os_str().is_empty() {
        Some(real)
    } else {
        Some(real.join(suffix))
    }
}

/// A GDX writer replaces a directory entry by rename. Require both the
/// selected directory and any existing link target to be allowed. Keep
/// the final name so a successful rename replaces that entry.
pub(crate) fn checked_destination(path: &Path, allowed: impl Fn(&Path) -> bool) -> Option<PathBuf> {
    let parent = resolve_target(path.parent()?)?;
    if !allowed(&parent) || !allowed(&resolve_target(path)?) {
        return None;
    }
    Some(parent.join(path.file_name()?))
}

/// Runtime execute_unload permits parent paths in unrestricted jobs.
/// For a confined job check the destination before creating directories.
pub(crate) fn output(filename: &str, opts: &Options) -> std::io::Result<PathBuf> {
    use std::io::{Error, ErrorKind};
    let denied = || Error::from(ErrorKind::PermissionDenied);
    if !opts.allow_file_io {
        return Err(denied());
    }
    let path = staged(absolute(&working_directory()?, filename), opts);
    let path = if let Some(root) = &opts.io_root {
        checked_destination(&path, |real| real.starts_with(root)).ok_or_else(denied)?
    } else {
        path
    };
    let parent = path.parent().ok_or_else(denied)?;
    std::fs::create_dir_all(parent)?;
    if !permitted(parent, opts) {
        return Err(denied());
    }
    Ok(path)
}

pub(crate) fn atomic_write(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    use std::io::Write;
    use std::sync::atomic::{AtomicU64, Ordering};
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let id = COUNTER.fetch_add(1, Ordering::Relaxed);
    let tmp = path.with_file_name(format!(".opengams-{}-{id}.tmp", process_id()));
    let mut file = std::fs::File::create_new(&tmp)?;
    let result = file.write_all(bytes).and_then(|_| {
        drop(file);
        std::fs::rename(&tmp, path)
    });
    if result.is_err() {
        let _ = std::fs::remove_file(&tmp);
    }
    result
}

#[cfg(test)]
mod tests {
    use crate::Options;
    #[cfg(windows)]
    use std::path::Path;

    #[test]
    fn encodings() {
        assert_eq!(super::decode(b"\xef\xbb\xbfabc".to_vec()), "abc");
        assert_eq!(super::decode(vec![0x80, 0xe9, 0x93, 0x81]), "€é“�");
    }

    #[test]
    fn staged_paths_match_whole_components_only() {
        let base = std::env::temp_dir();
        let original = base.join("model");
        let copy = base.join("copy");
        let opts = Options {
            original_root: Some(original.clone()),
            io_root: Some(copy.clone()),
            ..Options::default()
        };
        assert_eq!(
            super::staged(original.join("new.gdx"), &opts),
            copy.join("new.gdx")
        );
        let sibling = base.join("model-other/new.gdx");
        assert_eq!(super::staged(sibling.clone(), &opts), sibling);
        #[cfg(windows)]
        for name in [r"C:\Model\file", "c:/model/file", r"\\?\C:\MODEL\file"] {
            assert_eq!(
                super::windows_suffix(Path::new(name), Path::new(r"C:\model")).as_deref(),
                Some(Path::new("file"))
            );
        }
    }

    #[test]
    fn expanded_absolute_names_use_the_copy_and_stay_confined() {
        let dir = std::env::temp_dir().join(format!("og-staged-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let dir = dir.canonicalize().unwrap();
        let (original, copy) = (dir.join("model"), dir.join("copy"));
        for d in [&original, &copy] {
            std::fs::create_dir(d).unwrap();
        }
        std::fs::write(copy.join("part.inc"), "s = 3;").unwrap();
        let run = |source: &str| {
            crate::run(&crate::Job {
                source: format!("$set root {}\n{source}", original.display()),
                options: Options {
                    original_root: Some(original.clone()),
                    io_root: Some(copy.clone()),
                    ..Options::default()
                },
            })
        };
        let out = run("scalar s;\n$include '%root%/part.inc'\nexecute_unload '%root%/s.gdx', s;");
        assert!(out.get("error").is_none(), "{out}");
        assert!(copy.join("s.gdx").is_file());
        assert_eq!(std::fs::read_dir(&original).unwrap().count(), 0);
        let out = run("scalar s /1/; execute_unload '%root%/../s.gdx', s;");
        assert!(out.get("error").is_some(), "{out}");
        assert!(!dir.join("s.gdx").exists());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
