//! Input names may come from Windows models. Try all exact matches
//! before trying unambiguous case-insensitive matches component by component.
use crate::Options;
use crate::error::{Diagnostic, Result};
use std::io::Read;
use std::path::{Component, Path, PathBuf};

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
            candidates.push(root.join(piece));
            candidates.push(root.join(format!("{piece}{extension}")));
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
    let path = by_case(Path::new(&filename.replace('\\', "/")))?;
    (path.is_file() && permitted(&path, opts)).then_some(path)
}

/// Materialize under an existing, canonical ancestor. Reject parent paths
/// that could escape the run root before creating any directories.
pub(crate) fn output(filename: &str, opts: &Options) -> std::io::Result<PathBuf> {
    use std::io::{Error, ErrorKind};
    let denied = || Error::from(ErrorKind::PermissionDenied);
    if !opts.allow_file_io {
        return Err(denied());
    }
    let path = std::env::current_dir()?.join(filename.replace('\\', "/"));
    let parent = path.parent().ok_or_else(denied)?;
    if let Some(root) = &opts.io_root {
        let first = parent.ancestors().find(|p| p.exists()).ok_or_else(denied)?;
        if !first.canonicalize()?.starts_with(root)
            || parent
                .strip_prefix(first)
                .map_err(|_| denied())?
                .components()
                .any(|c| !matches!(c, Component::Normal(_)))
        {
            return Err(denied());
        }
    }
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
    let tmp = path.with_file_name(format!(".opengams-{}-{id}.tmp", std::process::id()));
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
    #[test]
    fn encodings() {
        assert_eq!(super::decode(b"\xef\xbb\xbfabc".to_vec()), "abc");
        assert_eq!(super::decode(vec![0x80, 0xe9, 0x93, 0x81]), "€é“�");
    }
}
