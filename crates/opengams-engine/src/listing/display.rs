//! Display items in label entry order. Keep the sparse layout until a
//! visible row needs padding to its last populated column on this page.
use super::number;
use crate::arithmetic::{eps, read_number};
use crate::ast::{Key, Label, Labels};
use crate::runtime::Runtime;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write as _;

#[derive(Clone, Copy, Debug, PartialEq)]
enum Item {
    Text,
    Scalar,
    Data,
}
type Cell = (Key, String);

/// The displays that are written already, and what the last one was.
#[derive(Clone, Debug, Default)]
pub(crate) struct Shown {
    pub(super) count: usize,
    previous: Option<Item>,
}

fn page_width(rt: &Runtime<'_>) -> usize {
    rt.options
        .gams_args
        .iter()
        .flat_map(|args| args.iter())
        .find_map(|(name, val)| {
            if name.starts_with("--")
                || !matches!(
                    name.trim_start_matches('-').to_ascii_lowercase().as_str(),
                    "pw" | "pagewidth"
                )
            {
                return None;
            }
            val.trim()
                .parse::<f64>()
                .ok()
                .filter(|n| (72. ..=32767.).contains(n))
                .map(|n| n as usize)
        })
        .unwrap_or(32767)
}
fn label(rt: &Runtime<'_>, text: &str) -> String {
    let (symbol, attr) = text.split_once('.').unwrap_or((text, ""));
    let name = rt.program.names.get(symbol).map_or(symbol, String::as_str);
    match attr {
        "" => name.into(),
        "l" | "m" | "lo" | "up" => format!("{name}.{}", attr.to_ascii_uppercase()),
        suffix => format!("{name}.{suffix}"),
    }
}

pub(super) fn append(rt: &Runtime<'_>, shown: &mut Shown, output: &mut String) {
    let width = page_width(rt);
    if shown.previous.is_none() && !rt.displays.is_empty() {
        output.push_str("\nE x e c u t i o n\n\n\n");
    }
    let mut previous = shown.previous;
    for rec in &rt.displays[shown.count..] {
        let data = &rec["data"];
        let name = rec["label"].as_str().unwrap_or_default();
        let kind = rec["kind"].as_str().unwrap_or_default();
        let description = rec["text"].as_str().unwrap_or_default();
        let description = if description.is_empty() {
            String::new()
        } else {
            format!("  {description}")
        };
        let digits = rec["decimals"].as_u64().unwrap_or(3).min(8) as usize;
        let (now, text) = if name.is_empty() && data.is_string() {
            (Item::Text, data.as_str().unwrap_or_default().into())
        } else if let Some(value) = read_number(data) {
            let text = number(value, digits, 11, &rt.program.acronyms);
            let name = format!("{kind} {} ", label(rt, name));
            (
                Item::Scalar,
                format!("{:<31}= {text:>12}{description}", name.trim_start()),
            )
        } else {
            (
                Item::Data,
                format!("{kind} {}{description}", label(rt, name)),
            )
        };
        let follow = rec["follows"] == true
            && now != Item::Data
            && matches!(previous, Some(Item::Text | Item::Scalar));
        if follow {
            output.push_str("            ");
        } else {
            if previous == Some(Item::Data) {
                output.push_str("\n\n");
            } else if previous.is_some() && !(now == Item::Scalar && previous == Some(Item::Scalar))
            {
                output.push('\n');
            }
            let _ = write!(
                output,
                "----{:>7} ",
                rec["line"].as_u64().unwrap_or_default()
            );
        }
        output.push_str(&text);
        output.truncate(
            output
                .trim_end_matches(|c: char| c != '\n' && c.is_whitespace())
                .len(),
        );
        if !follow {
            output.push_str(&rt.location(rec["line"].as_u64().unwrap_or_default() as usize));
        }
        output.push('\n');
        if now == Item::Data {
            output.push('\n');
            let cells = Table {
                labels: &rt.labels,
                page_width: width,
                set: kind == "SET",
            };
            cells.write(rt, rec, digits, output);
        }
        previous = Some(now);
    }
    *shown = Shown {
        count: rt.displays.len(),
        previous,
    };
}

struct Table<'a> {
    labels: &'a Labels,
    page_width: usize,
    set: bool,
}
impl<'a> Table<'a> {
    fn spelling(&self, key: &[Label]) -> Vec<&'a str> {
        key.iter()
            .map(|&id| self.labels.spelling[id as usize].as_str())
            .collect()
    }
    fn write(&self, rt: &Runtime<'_>, rec: &Value, decimals: usize, out: &mut String) {
        let default = read_number(&rec["default"]);
        let mut cells = Vec::new();
        for row in rec["data"].as_array().into_iter().flatten() {
            let (key, value) = if self.set {
                (row, "YES".to_string())
            } else {
                let Some(v) = read_number(&row[1]) else {
                    continue;
                };
                if Some(v) == default && !eps(v) {
                    continue;
                }
                (&row[0], number(v, decimals, 11, &rt.program.acronyms))
            };
            let ids = key
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|s| self.labels.find(s.as_str()?))
                .collect::<Key>();
            cells.push((ids, value));
        }
        if cells.is_empty() {
            let nothing = if let Some(v) = default.filter(|_| !self.set) {
                format!("( ALL{:>12} )", number(v, 3, 11, &[]))
            } else {
                "( EMPTY )".into()
            };
            let _ = writeln!(out, "{:54}{nothing}", "");
            return;
        }
        cells.sort_unstable_by(|a, b| a.0.cmp(&b.0));
        let dim = cells[0].0.len();
        let rows = rec["layout"][0]
            .as_u64()
            .map_or(dim.saturating_sub(1).min(2), |n| n as usize)
            .min(dim);
        let cols = rec["layout"][1]
            .as_u64()
            .map_or(usize::from(dim > 1), |n| n as usize);
        if rows == 0 {
            return self.list(&cells, 0, cols, out);
        }
        let split = dim.saturating_sub(rows.saturating_add(cols));

        let mut first = true;
        for page in cells.chunk_by(|a, b| a.0.get(..split) == b.0.get(..split)) {
            if let Some(key) = page[0].0.get(..split).filter(|p| !p.is_empty()) {
                if !first {
                    out.push('\n');
                }
                for (n, text) in self.spelling(key).into_iter().enumerate() {
                    if n != 0 {
                        out.push_str("  ");
                    }
                    let _ = write!(out, "INDEX {} = {text}", n + 1);
                }
                out.push_str("\n\n");
            }
            if cols == 0 {
                self.list(page, split, 1, out);
            } else {
                self.table(
                    page,
                    split,
                    split + rows,
                    rec["width"].as_u64().unwrap_or(10) as usize,
                    out,
                );
            }
            first = false;
        }
    }

    fn aligned(&self, keys: &[&[Label]]) -> Vec<String> {
        let mut widths = Vec::new();
        let mut labels = Vec::with_capacity(keys.len());
        for key in keys {
            let parts = self.spelling(key);
            widths.resize(widths.len().max(parts.len()), 0);
            for (s, w) in parts.iter().zip(&mut widths) {
                *w = (*w).max(s.chars().count());
            }
            labels.push(parts);
        }
        labels
            .iter()
            .map(|parts| {
                parts
                    .iter()
                    .zip(&widths)
                    .map(|(s, w)| format!("{s:<w$}"))
                    .collect::<Vec<_>>()
                    .join(".")
            })
            .collect()
    }
    fn list(&self, cells: &[Cell], skip: usize, limit: usize, out: &mut String) {
        let keys = cells
            .iter()
            .map(|(key, _)| &key[skip.min(key.len())..])
            .collect::<Vec<_>>();
        let mut entries = self.aligned(&keys);
        if !self.set {
            let width = cells
                .iter()
                .map(|(_, s)| s.chars().count())
                .max()
                .unwrap_or(0);
            for (text, (_, v)) in entries.iter_mut().zip(cells) {
                let _ = write!(text, " {v:>width$}");
            }
        }
        let fitting = ((self.page_width + 5) / (entries[0].chars().count() + 5)).max(1);
        let step = if limit == 0 {
            fitting
        } else {
            fitting.min(limit)
        };
        for line in entries.chunks(step) {
            let _ = writeln!(out, "{}", line.join(",    ").trim_end());
        }
    }
}

impl Table<'_> {
    /// Split the headings into page-width blocks. Store only rows with at
    /// least one non-default cell in a block, including internal blanks.
    fn table(&self, cells: &[Cell], skip: usize, end: usize, width: usize, out: &mut String) {
        fn cols(key: &[Label], end: usize) -> &[Label] {
            &key[end.min(key.len())..]
        }
        fn row(key: &[Label], skip: usize, end: usize) -> &[Label] {
            &key[skip.min(key.len())..end.min(key.len())]
        }
        let columns = cells
            .iter()
            .map(|(key, _)| cols(key, end))
            .collect::<BTreeSet<_>>();
        let places = columns
            .iter()
            .copied()
            .enumerate()
            .map(|(n, k)| (k, n))
            .collect::<BTreeMap<_, _>>();
        let groups = cells
            .chunk_by(|a, b| row(&a.0, skip, end) == row(&b.0, skip, end))
            .collect::<Vec<_>>();
        let names = self.aligned(
            &groups
                .iter()
                .map(|group| row(&group[0].0, skip, end))
                .collect::<Vec<_>>(),
        );
        let margin = names[0].chars().count();
        let pitch = (width + 2).max(
            1 + cells
                .iter()
                .map(|(_, v)| v.chars().count())
                .max()
                .unwrap_or(0),
        );
        let step = (self.page_width.saturating_sub(margin) / pitch).max(1);
        let mut blocks = vec![BTreeMap::<usize, String>::new(); columns.len().div_ceil(step)];
        for (i, group) in groups.iter().enumerate() {
            let mut next = 0;
            for (key, value) in *group {
                let col = places[cols(key, end)];
                let line = blocks[col / step].entry(i).or_insert_with(|| {
                    next = 0;
                    names[i].clone()
                });
                let pos = col % step;
                let spaces = pos.saturating_sub(next) * pitch;
                let _ = write!(line, "{:spaces$}{value:>pitch$}", "");
                next = pos + 1;
            }
        }
        let mut headings = columns
            .into_iter()
            .map(|k| self.spelling(k))
            .collect::<Vec<_>>();
        let joined = headings.iter().map(|h| h.join(".")).collect::<Vec<_>>();
        if joined.iter().all(|h| h.chars().count() <= width) {
            headings = joined.iter().map(|s| vec![s.as_str()]).collect();
        }
        for (i, (block, header)) in blocks.into_iter().zip(headings.chunks(step)).enumerate() {
            if i != 0 {
                out.push('\n');
            }
            for n in 0..header[0].len() {
                let mark = if i != 0 && n == 0 { "   +" } else { "" };
                let _ = write!(out, "{mark:<margin$}");
                for labels in header {
                    let text = labels.get(n).copied().unwrap_or_default();
                    if text.chars().count() > width {
                        let cut = text
                            .chars()
                            .take(width.saturating_sub(1))
                            .chain(['~'])
                            .collect::<String>();
                        let _ = write!(out, "{cut:>pitch$}");
                    } else {
                        let _ = write!(out, "{text:>pitch$}");
                    }
                }
                out.truncate(out.trim_end_matches(' ').len());
                out.push('\n');
            }
            out.push('\n');
            for line in block.into_values() {
                out.push_str(&line);
                out.push('\n');
            }
        }
    }
}
