//! The GAMS tool `invert`: the inverse of a square matrix, as for the
//! Leontief inverse of an input-output table. It is part of the engine, so
//! it starts no program.
use super::Runtime;
use crate::error::{Diagnostic, Result, quoted};
use crate::gdx::{Dataset, Kind, Reader, Symbol, Value, exchange::extension};
use crate::source::files;
use std::collections::HashMap;

/// `invert i a inva`, with the files that hold the symbols.
#[derive(Debug, PartialEq)]
pub(super) struct Invert {
    set: String,
    matrix: String,
    inverse: String,
    input: Option<String>,
    output: Option<String>,
}

fn words(text: &str) -> Vec<String> {
    let mut words = Vec::new();
    let mut word = String::new();
    let mut quote = None;
    for c in text.chars() {
        match quote {
            Some(q) if c == q => quote = None,
            None if c == '"' || c == '\'' => quote = Some(c),
            None if c.is_whitespace() => {
                if !word.is_empty() {
                    words.push(std::mem::take(&mut word));
                }
            }
            _ => word.push(c),
        }
    }
    if !word.is_empty() {
        words.push(word);
    }
    words
}

impl Invert {
    /// The arguments of `executeTool`. None if this is another tool.
    pub(super) fn tool(command: &str) -> Option<std::result::Result<Self, String>> {
        let words = words(command);
        let name = words.first()?.to_ascii_lowercase();
        if !matches!(name.as_str(), "invert" | "linalg.invert") {
            return None;
        }
        let usage =
            || "write 'linalg.invert i a inva', with gdxIn=file and gdxOut=file if needed".into();
        let (mut names, mut input, mut output) = (Vec::new(), None, None);
        for word in words.into_iter().skip(1) {
            if let Some((option, file)) = word.split_once('=') {
                match option.trim_start_matches('-').to_ascii_lowercase().as_str() {
                    "gdxin" if !file.is_empty() => input = Some(file.to_owned()),
                    "gdxout" if !file.is_empty() => output = Some(file.to_owned()),
                    _ => return Some(Err(usage())),
                }
            } else {
                names.push(word);
            }
        }
        let Ok([set, matrix, inverse]) = <[String; 3]>::try_from(names) else {
            return Some(Err(usage()));
        };
        Some(Ok(Self {
            set,
            matrix,
            inverse,
            input,
            output,
        }))
    }

    /// The older program: `invert in.gdx i a out.gdx inva`.
    pub(super) fn program(command: &str) -> Option<Self> {
        let words = words(command);
        let [name, input, set, matrix, output, inverse] = <[String; 6]>::try_from(words).ok()?;
        let name = name.trim_start_matches('=').to_ascii_lowercase();
        matches!(name.as_str(), "invert" | "invert.exe").then_some(Self {
            set,
            matrix,
            inverse,
            input: Some(input),
            output: Some(output),
        })
    }
}

/// Gauss-Jordan elimination with row pivots, for a matrix stored by rows.
/// None if the matrix has no inverse in floating point.
fn invert(a: &[f64], n: usize) -> Option<Vec<f64>> {
    let largest = |m: &[f64]| {
        m.chunks(n)
            .map(|row| row.iter().map(|x| x.abs()).sum::<f64>())
            .fold(0., f64::max)
    };
    let width = 2 * n;
    let mut m = vec![0.; n * width];
    for i in 0..n {
        m[i * width..i * width + n].copy_from_slice(&a[i * n..(i + 1) * n]);
        m[i * width + n + i] = 1.;
    }
    for k in 0..n {
        let pivot = (k..n).max_by(|&i, &j| {
            m[i * width + k]
                .abs()
                .total_cmp(&m[j * width + k].abs())
                .then(j.cmp(&i))
        })?;
        if m[pivot * width + k] == 0. {
            return None;
        }
        if pivot != k {
            let (above, below) = m.split_at_mut(pivot * width);
            above[k * width..(k + 1) * width].swap_with_slice(&mut below[..width]);
        }
        let scale = m[k * width + k];
        let row: Vec<f64> = m[k * width..(k + 1) * width]
            .iter()
            .map(|x| x / scale)
            .collect();
        for (i, target) in m.chunks_mut(width).enumerate() {
            let factor = target[k];
            if i != k && factor != 0. {
                for (x, y) in target[k..n + k + 1].iter_mut().zip(&row[k..]) {
                    *x -= factor * y;
                }
                // Rows were exchanged, so the right half can be full.
                for (x, y) in target[n + k + 1..].iter_mut().zip(&row[n + k + 1..]) {
                    *x -= factor * y;
                }
            }
        }
        m[k * width..(k + 1) * width].copy_from_slice(&row);
    }
    let mut inverse = Vec::with_capacity(n * n);
    for row in m.chunks(width) {
        inverse.extend_from_slice(&row[n..]);
    }
    // Rounding hides that a matrix such as (0.1 0.2; 0.3 0.6) has none.
    let condition = largest(a) * largest(&inverse);
    (condition < 1e15).then_some(inverse)
}

impl Runtime<'_> {
    pub(super) fn invert(&mut self, call: &Invert, line: usize) -> Result<()> {
        let fail = |why: String| Diagnostic::eval(line, format!("invert: {why}"));
        if !self.options.allow_file_io && (call.input.is_some() || call.output.is_some()) {
            return Err(fail(
                "files are disabled in restricted/Studio mode".to_owned(),
            ));
        }
        if self.check_only {
            return Ok(());
        }
        let (labels, a) = self.square(call).map_err(fail)?;
        let n = labels.len();
        let inverse = invert(&a, n).ok_or_else(|| {
            fail(format!(
                "the matrix {} has no inverse that can be computed reliably. Either its rows depend on each other, or its numbers differ too much in size, which other units can change",
                quoted(&call.matrix)
            ))
        })?;
        let cells = || {
            inverse
                .iter()
                .enumerate()
                .filter(|(_, x)| **x != 0.)
                .map(|(at, &x)| ([at / n, at % n], x))
        };
        if let Some(name) = &call.output {
            let mut symbol = Symbol::new(
                call.inverse.clone(),
                Kind::Parameter,
                vec!["*".into(), "*".into()],
            );
            symbol.records = cells()
                .map(|([i, j], x)| (vec![i as u32, j as u32], Value::Number(x)))
                .collect();
            let dataset = Dataset {
                labels,
                symbols: vec![symbol],
                acronyms: Vec::new(),
            };
            let bytes = self.encode_gdx(&dataset).map_err(fail)?;
            let file = extension(name);
            return files::output(&file, self.options)
                .and_then(|path| {
                    self.options
                        .undo
                        .write(&path, &bytes, crate::source::undo::Mode::Replace)
                })
                .map_err(|why| fail(format!("cannot write GDX file {file}: {why}")));
        }
        let name = call.inverse.to_ascii_lowercase();
        let keys: Vec<_> = labels.iter().map(|s| self.labels.find(s)).collect();
        let Some(p) = self.params.get(&name) else {
            return Err(fail(format!(
                "{} is no parameter of the program",
                quoted(&call.inverse)
            )));
        };
        let plain = p.domain.len() == 2 && self.dimension(&p.domain) == 2;
        if !(plain || p.domain.is_empty() && !p.scalar) {
            return Err(fail(format!(
                "{} needs two dimensions",
                quoted(&call.inverse)
            )));
        }
        for (key, label) in keys.iter().zip(&labels) {
            let inside = |domain: &String| {
                key.is_some_and(|k| {
                    self.set(domain)
                        .is_some_and(|s| s.elements.contains_key(&vec![k][..]))
                })
            };
            if !p.domain.iter().all(inside) {
                return Err(fail(format!(
                    "{} is not in the domain of {}",
                    quoted(label),
                    quoted(&call.inverse)
                )));
            }
        }
        let p = self.params.get_mut(&name).expect("found above");
        p.clear();
        p.given = true;
        for ([i, j], x) in cells() {
            if let (Some(i), Some(j)) = (keys[i], keys[j]) {
                p.set(vec![i, j], x);
            }
        }
        Ok(())
    }

    /// The labels of the set and the matrix by rows.
    fn square(&self, call: &Invert) -> std::result::Result<(Vec<String>, Vec<f64>), String> {
        let not = |name: &str, what: &str| format!("{} is no {what}", quoted(name));
        let mut labels = Vec::new();
        let mut at = HashMap::new();
        let mut cells = Vec::new();
        if let Some(name) = &call.input {
            let file = extension(name);
            let path = files::input(&file, self.options)
                .ok_or_else(|| format!("File not found: {name}"))?;
            let input =
                std::fs::File::open(path).map_err(|why| format!("Cannot read {file}: {why}"))?;
            let mut reader = Reader::open(input, &file)?;
            let mut load = |name: &str, kind, dim| {
                let item = crate::ast::LoadItem::same(name);
                reader
                    .select(&item, kind, Some(dim), &[])
                    .map_err(|why| format!("{file}: {why}"))
            };
            let set = load(&call.set, Kind::Set, 1)?;
            let matrix = load(&call.matrix, Kind::Parameter, 2)?;
            for (key, _) in set.records {
                at.insert(key[0], labels.len());
                labels.push(reader.labels[key[0] as usize].clone());
            }
            for (key, value) in matrix.records {
                if let Value::Number(x) = value {
                    cells.push((key, x));
                }
            }
        } else {
            let set = self
                .set(&call.set.to_ascii_lowercase())
                .filter(|s| s.dim.max(1) == 1)
                .ok_or_else(|| not(&call.set, "set with one dimension"))?;
            for key in set.elements.keys() {
                at.insert(key[0], labels.len());
                labels.push(self.labels.spelling[key[0] as usize].clone());
            }
            let matrix = self
                .params
                .get(&call.matrix.to_ascii_lowercase())
                .filter(|p| p.values.keys().all(|k| k.len() == 2))
                .filter(|p| p.domain.is_empty() || self.dimension(&p.domain) == 2)
                .ok_or_else(|| not(&call.matrix, "parameter with two dimensions"))?;
            cells.extend(matrix.values.iter().map(|(k, &x)| (k.clone(), x)));
        }
        let n = labels.len();
        if n == 0 {
            return Err(format!("the set {} is empty", quoted(&call.set)));
        }
        if n > 5000 {
            return Err(format!(
                "the set {} has {n} elements, and at most 5000 are supported",
                quoted(&call.set)
            ));
        }
        let mut a = vec![0.; n * n];
        for (key, x) in cells {
            let (Some(i), Some(j)) = (at.get(&key[0]), at.get(&key[1])) else {
                return Err(format!(
                    "{} has a value outside the set {}",
                    quoted(&call.matrix),
                    quoted(&call.set)
                ));
            };
            if !x.is_finite() {
                return Err(format!(
                    "{}({},{}) is no number",
                    call.matrix, labels[*i], labels[*j]
                ));
            }
            a[i * n + j] = x;
        }
        Ok((labels, a))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_product_is_the_identity() {
        let mut seed = 7u64;
        for n in [1, 2, 3, 8, 40] {
            let mut a: Vec<f64> = (0..n * n)
                .map(|_| {
                    seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
                    (seed >> 40) as f64 / 1e7 - 0.8
                })
                .collect();
            // Without an exchange of rows the first pivot is 0.
            if n > 1 {
                a[0] = 0.;
            }
            let b = invert(&a, n).unwrap();
            for i in 0..n {
                for j in 0..n {
                    let x: f64 = (0..n).map(|k| a[i * n + k] * b[k * n + j]).sum();
                    assert!(
                        (x - f64::from(u8::from(i == j))).abs() < 1e-10,
                        "{n} {i} {j} {x}"
                    );
                }
            }
        }
        assert_eq!(invert(&[0.; 4], 2), None);
        assert_eq!(invert(&[0.1, 0.2, 0.3, 0.6], 2), None);
    }

    #[test]
    fn both_forms_of_the_command() {
        let old = Invert::program("=invert \"my in.gdx\" i a out.gdx inva").unwrap();
        let new = Invert::tool("linalg.Invert i a inva -gdxIn='my in.gdx' gdxout=out.gdx");
        assert_eq!(new, Some(Ok(old)));
        assert_eq!(Invert::program("invert.py a b c d e"), None);
        assert_eq!(Invert::tool("csvread i a inva"), None);
        assert!(Invert::tool("invert i a").unwrap().is_err());
    }
}
