//! A fault in a solver library ends the whole process. So before each solve
//! the engine keeps here what the caller needs then: which solve it is, the
//! listing so far, and the text of put files that are still open. It is in
//! the folder for temporary files that the caller has given and removes.
//! What a process has written survives its end, so the files stay open and
//! need no renames, which would make short solves wait for the disk.
use crate::ast::Solve;
use crate::error::Diagnostic;
use crate::listing::Shown;
use crate::runtime::Runtime;
use crate::source::files;
use serde_json::{Value, json};
use std::fs::{File, OpenOptions};
use std::io::{Seek as _, SeekFrom, Write as _};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

/// For put files at most this part of the time, but always this much.
const SHARE: u32 = 50;
const FREE: Duration = Duration::from_millis(200);
/// Above this size, the engine keeps a listing only here.
const LISTING: u64 = 1 << 20;

/// A part of the listing.
#[derive(Debug, Default)]
struct Text {
    file: Option<File>,
    written: u64,
    /// The first bytes, which the engine no longer has.
    only_here: u64,
}

impl Text {
    /// What is here and in the engine as well.
    fn twice(&self) -> u64 {
        self.written - self.only_here
    }
}

#[derive(Debug)]
pub(crate) struct Journal {
    folder: PathBuf,
    /// The first line is the solve at work, or empty.
    note: File,
    solves: Text,
    displays: Text,
    /// What is in the files, and what of it the engine no longer has.
    shown: Shown,
    dropped: Shown,
    /// A file could not be written, so the engine drops no more.
    failed: bool,
    started: Instant,
    spent: Duration,
    /// Open put files that have been written here, and their names here.
    copies: Vec<(PathBuf, File)>,
    puts: Vec<Value>,
    /// What the note says, while there is one.
    current: Option<Value>,
}

/// One call of the system, so that no crash of another thread can cut it.
fn rewrite(file: &mut File, text: &str) -> std::io::Result<()> {
    file.seek(SeekFrom::Start(0))?;
    file.write_all(text.as_bytes())
}

impl Journal {
    /// None unless a caller can read it.
    pub(crate) fn new() -> Option<Self> {
        let folder = files::temporary_folder()?.join("running");
        let _ = std::fs::remove_dir_all(&folder);
        std::fs::create_dir(&folder).ok()?;
        let note = File::create(folder.join("solve.json")).ok()?;
        Some(Self {
            folder,
            note,
            solves: Default::default(),
            displays: Default::default(),
            shown: Default::default(),
            dropped: Default::default(),
            failed: false,
            started: Instant::now(),
            spent: Duration::ZERO,
            copies: Vec::new(),
            puts: Vec::new(),
            current: None,
        })
    }

    /// Nothing here may end a program, so an error only says that the file
    /// lacks something.
    fn add(folder: &Path, to: &mut Text, name: &str, text: &str) -> bool {
        if text.is_empty() {
            return true;
        }
        if to.file.is_none() {
            let path = folder.join(name);
            to.file = OpenOptions::new().create(true).append(true).open(path).ok();
        }
        to.written += text.len() as u64;
        (to.file.as_mut()).is_some_and(|file| file.write_all(text.as_bytes()).is_ok())
    }

    pub(crate) fn holds_listing(&self) -> bool {
        self.solves.only_here + self.displays.only_here > 0
    }

    /// Where the parts are that the engine no longer has.
    pub(crate) fn listing_files(&self) -> [Value; 2] {
        [("solves", &self.solves), ("displays", &self.displays)]
            .map(|(name, text)| json!({"file":name,"size":text.only_here}))
    }

    /// The solves and the displays after those parts.
    pub(crate) fn rest_of_listing(&self, rt: &Runtime<'_>) -> [String; 2] {
        rt.new_listing(&mut self.dropped.clone())
    }

    fn save_puts(&mut self, rt: &Runtime<'_>) -> bool {
        let limit = FREE.max(self.started.elapsed() / SHARE);
        if self.spent > limit {
            return false;
        }
        let start = Instant::now();
        self.puts.clear();
        for (path, append, text) in rt.open_puts() {
            // A note is text, so other names are lost.
            let Some(shown) = path.to_str() else {
                continue;
            };
            let known = self.copies.iter().position(|c| c.0 == path);
            let index = known.unwrap_or(self.copies.len());
            let name = format!("put{index}");
            if known.is_none() {
                let Ok(file) = File::create(self.folder.join(&name)) else {
                    continue;
                };
                self.copies.push((path.into(), file));
            }
            if rewrite(&mut self.copies[index].1, &text).is_ok() {
                self.puts
                    .push(json!({"path":shown,"append":append,"text":name,"size":text.len()}));
            }
        }
        self.spent += start.elapsed();
        true
    }

    fn before(&mut self, rt: &Runtime<'_>, s: &Solve, solver: &str, background: bool) {
        if rt.options.listing {
            let [solves, displays] = rt.new_listing(&mut self.shown);
            self.failed |= !Self::add(&self.folder, &mut self.solves, "solves", &solves)
                | !Self::add(&self.folder, &mut self.displays, "displays", &displays);
        }
        let complete = self.save_puts(rt);
        let lost: Vec<_> = rt
            .open_put_paths()
            .map(Path::to_string_lossy)
            .filter(|p| !self.puts.iter().any(|q| q["path"] == **p))
            .collect();
        let mut place = rt.source.locate(Diagnostic::eval(s.line, ""));
        if place.file.is_none() {
            place.file.clone_from(&rt.options.filename);
        }
        self.current = Some(json!({
            "model": rt.spelled(&s.name), "type": s.kind, "number": rt.solved + 1,
            "line": place.line, "file": place.file, "background": background,
            "instead": other(&s.kind, solver), "puts": self.puts, "lost": lost,
            "complete": complete && !background,
        }));
        self.write_note();
    }

    fn write_note(&mut self) {
        let note = self.current.as_ref().map(Value::to_string);
        let _ = rewrite(&mut self.note, &(note.unwrap_or_default() + "\n"));
    }

    /// The program has written a put file. A copy from before must not replace it.
    pub(crate) fn closed(&mut self, path: &Path) {
        self.puts.retain(|p| p["path"] != *path.to_string_lossy());
        if let Some(note) = &mut self.current {
            note["puts"] = json!(self.puts);
            self.write_note();
        }
    }

    fn after(&mut self) {
        self.current = None;
        self.write_note();
    }
}

/// The process can go on with another program.
impl Drop for Journal {
    fn drop(&mut self) {
        self.after();
    }
}

/// A solver that does without the libraries of the usual choice.
fn other(kind: &str, solver: &str) -> Option<&'static str> {
    let name = match kind {
        "lp" | "rmip" => "simplex",
        "mip" => "bnb",
        "nlp" | "dnlp" | "qcp" | "rminlp" | "rmiqcp" => "auglag",
        "mcp" | "cns" => "mcp",
        _ => return None,
    };
    (!solver.eq_ignore_ascii_case(name)).then_some(name)
}

impl Runtime<'_> {
    /// Call before a solve starts. With others in the background nobody can
    /// tell later which one has failed.
    pub(crate) fn note_solve(&mut self, s: &Solve, solver: Option<&str>, background: bool) {
        let background = background || self.grid.borrow().workers() > 0;
        let mut journal = self.journal.take();
        if let Some(journal) = &mut journal {
            journal.before(self, s, solver.unwrap_or_default(), background);
            let [solves, displays] = [&journal.solves, &journal.displays].map(Text::twice);
            let displays = if self.options.keep_solves {
                0
            } else {
                displays
            };
            if solves + displays > LISTING && !journal.failed {
                self.drop_listing(journal);
            }
        }
        self.journal = journal;
    }

    /// The journal has the text up to here.
    fn drop_listing(&mut self, journal: &mut Journal) {
        self.solve_listings.clear();
        journal.solves.only_here = journal.solves.written;
        journal.dropped.messages = journal.shown.messages;
        journal.shown.solves_dropped();
        journal.dropped.solves_dropped();
        // Other callers want the displays themselves.
        if !self.options.keep_solves {
            self.displays.clear();
            journal.displays.only_here = journal.displays.written;
            journal.shown.displays_dropped();
            journal.dropped.displays = journal.shown.displays.clone();
        }
    }

    /// Call after a solve that the program has waited for.
    pub(crate) fn note_end(&mut self) {
        if let Some(journal) = &mut self.journal
            && self.grid.borrow().workers() == 0
        {
            journal.after();
        }
    }
}

#[cfg(all(test, not(target_family = "wasm")))]
mod tests {
    #[test]
    fn another_solver_is_named_only_if_it_is_another() {
        assert_eq!(super::other("mip", "highs"), Some("bnb"));
        assert_eq!(super::other("mip", "BNB"), None);
        assert_eq!(super::other("minlp", ""), None);
    }
}
