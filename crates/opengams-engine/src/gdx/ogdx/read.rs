//! Strict schema checks before any data from a file can reach the model.
use super::{Json, json, numeric, special};
use crate::ast::{Key, Labels};
use crate::error::quoted;
use crate::gdx::{
    Dataset, EQ_TYPES, FileResult, Kind, MAX_LABELS, MAX_RECORDS, MAX_SYMBOLS, Symbol, Value,
};
use std::collections::{HashMap, HashSet};
use std::io::Read;

const GROUPS: [(&str, Kind); 4] = [
    ("sets", Kind::Set),
    ("parameters", Kind::Parameter),
    ("variables", Kind::Variable),
    ("equations", Kind::Equation),
];
const LIMIT: u64 = 128 << 20;

impl Json {
    fn check(&self, at: &str, required: &[&str], optional: &[&str]) -> FileResult<()> {
        let keys = self.object(at)?;
        if let Some(key) = required.iter().filter(|s| self.get(s).is_none()).min() {
            return Err(format!("{at} has no {}", quoted(key)));
        }
        if let Some((key, _)) = keys
            .iter()
            .filter(|(k, _)| !required.contains(&k.as_str()) && !optional.contains(&k.as_str()))
            .min_by_key(|(k, _)| k)
        {
            return Err(format!("{at} has an unknown entry {}", quoted(key)));
        }
        Ok(())
    }
    fn entry(&self, name: &str) -> &Self {
        self.get(name).unwrap_or(&Self::Null)
    }
    fn text(&self, key: &str, at: &str) -> FileResult<String> {
        self.get(key)
            .map(|j| j.string(&format!("{at}.{key}")).map(str::to_owned))
            .unwrap_or(Ok(String::new()))
    }
    fn list(&self, name: &str) -> FileResult<&[Json]> {
        self.get(name).map(|v| v.array(name)).unwrap_or(Ok(&[]))
    }
    fn labels(&self, at: &str) -> FileResult<Vec<String>> {
        self.array(at)?
            .iter()
            .map(|j| match j {
                Json::Text(text) => Ok(text.trim_end().to_ascii_lowercase()),
                Json::Number(v) if !v.contains(['.', 'e', 'E']) => {
                    Ok(if v == "-0" { "0".into() } else { v.clone() })
                }
                _ => Err(format!(
                    "{at}: {} is not a label",
                    quoted(&j.show().chars().take(80).collect::<String>())
                )),
            })
            .collect()
    }
    fn domain(&self, at: &str) -> FileResult<Vec<String>> {
        let names = self.entry("domain").labels(&format!("{at}.domain"))?;
        if let Some(bad) = names.iter().find(|k| *k != "*" && !valid(k)) {
            return Err(format!(
                "{at}.domain: {} is not the name of a set",
                quoted(bad)
            ));
        }
        Ok(names)
    }
}

fn valid(name: &str) -> bool {
    name.starts_with(|c: char| c.is_alphabetic() || c == '_')
        && name.chars().all(|c| c.is_alphanumeric() || c == '_')
}
fn list(dom: &[String]) -> String {
    format!(
        "[{}]",
        dom.iter().map(|s| quoted(s)).collect::<Vec<_>>().join(", ")
    )
}
fn tuple(labels: &Labels, key: &Key) -> String {
    let inside = labels
        .key(key)
        .into_iter()
        .map(quoted)
        .collect::<Vec<_>>()
        .join(", ");
    format!("({inside}{})", if key.len() == 1 { "," } else { "" })
}

fn intern(data: &Json, at: &str, labels: &mut Labels) -> FileResult<Key> {
    let key = data.labels(at)?;
    if labels.spelling.len().saturating_add(key.len()) > MAX_LABELS {
        return Err("too many OGDX labels".into());
    }
    Ok(key.iter().map(|s| labels.intern(s)).collect())
}

fn header(data: &Json) -> FileResult<(Vec<String>, Labels)> {
    data.check(
        "root JSON value",
        &[],
        &[
            "format",
            "version",
            "title",
            "acronyms",
            "labels",
            "sets",
            "parameters",
            "variables",
            "equations",
        ],
    )?;
    if let Some(s) = data.get("title") {
        s.string("title")?;
    }
    let version = match data.get("version") {
        None => "1",
        Some(Json::Text(s) | Json::Number(s)) => s.as_str(),
        _ => "",
    };
    if data
        .get("format")
        .is_some_and(|s| !matches!(s,Json::Text(s) if s=="ogdx"))
        || !(version == "1"
            || version
                .strip_prefix("1.")
                .is_some_and(|s| !s.is_empty() && s.bytes().all(|x| x.is_ascii_digit())))
    {
        return Err(format!(
            "format {}, version {} is not supported (only ogdx 1.x)",
            data.entry("format").show(),
            data.entry("version").show()
        ));
    }
    let mut all = HashSet::new();
    for (group, _) in GROUPS {
        if let Some(section) = data.get(group) {
            for (name, _) in section.object(&quoted(group))? {
                if !valid(name) {
                    return Err(format!(
                        "{} in '{group}' is not a symbol name",
                        quoted(name)
                    ));
                }
                if !all.insert(name.to_lowercase()) {
                    return Err(format!("symbol {} is given twice", quoted(name)));
                }
                if all.len() > MAX_SYMBOLS {
                    return Err("too many OGDX symbols".into());
                }
            }
        }
    }
    let mut seen = HashSet::new();
    let mut names = vec![];
    for value in data.list("acronyms")? {
        let name = value.string("acronyms")?.to_lowercase();
        if !valid(&name) || special(&name).is_some() || !seen.insert(name.clone()) {
            return Err("acronyms must be different names, and not those of special values".into());
        }
        names.push(name);
    }
    let mut labels = Labels::default();
    if let Some(items) = data.get("labels") {
        let keys = intern(items, "labels", &mut labels)?;
        if keys.len() != labels.spelling.len() {
            let mut count = vec![0; labels.spelling.len()];
            for id in keys {
                count[id as usize] += 1;
            }
            let n = count
                .iter()
                .enumerate()
                .rev()
                .max_by_key(|(_, n)| *n)
                .map_or(0, |(i, _)| i);
            return Err(format!(
                "labels: {} occurs twice",
                quoted(&labels.spelling[n])
            ));
        }
    }
    Ok((names, labels))
}

fn read_set(name: &str, body: &Json, labels: &mut Labels) -> FileResult<Symbol> {
    let at = format!("set '{name}'");
    body.check(
        &at,
        &["domain", "elements"],
        &["description", "texts", "singleton"],
    )?;
    let mut sym = Symbol::new(name, Kind::Set, body.domain(&at)?);
    let elements = body.entry("elements").array(&format!("{at}.elements"))?;
    if elements.len() > MAX_RECORDS {
        return Err("too many OGDX set records".into());
    }
    let texts = body
        .get("texts")
        .map(|v| v.array(&format!("{at}.texts")))
        .transpose()?;
    if let Some(t) = texts
        && t.len() != elements.len()
    {
        return Err(format!(
            "{at} has {} elements, but {} texts",
            elements.len(),
            t.len()
        ));
    }
    let mut seen = HashSet::new();
    for (i, key) in elements.iter().enumerate() {
        let here = format!("{at}.elements[{i}]");
        let key = intern(key, &here, labels)?;
        if key.len() > 20 {
            return Err(format!(
                "Set '{name}' has elements with more than 20 index positions"
            ));
        }
        if key.is_empty() {
            return Err(format!("{here} has no label"));
        }
        if let Some((first, _)) = sym.records.first()
            && key.len() != first.len()
        {
            return Err(format!(
                "{here}: {} has {} label(s), {} has {}",
                tuple(labels, &key),
                key.len(),
                tuple(labels, first),
                first.len()
            ));
        }
        if !seen.insert(key.clone()) {
            return Err(format!("{here}: {} occurs twice", tuple(labels, &key)));
        }
        let text = if let Some(texts) = texts {
            texts[i].string(&format!("{at}.texts[{i}]"))?
        } else {
            ""
        };
        sym.records.push((key, Value::Text(text.to_owned())));
    }
    match body.get("singleton") {
        None | Some(Json::Bool(false)) => (),
        Some(Json::Bool(true)) if elements.len() <= 1 => sym.subtype = "singleton".into(),
        _ => {
            return Err(format!(
                "{at}: singleton must be true or false, and true only with at most one element"
            ));
        }
    }
    sym.description = body.text("description", &at)?;
    Ok(sym)
}

// Resolve later-declared and nested sets without recursion. Each open
// frame holds one set, so a cycle or an expanding domain is bounded.
fn dimensions(sets: &mut [Symbol], labels: &Labels) -> FileResult<HashMap<String, usize>> {
    let index = sets
        .iter()
        .enumerate()
        .map(|(i, s)| (s.name.clone(), i))
        .collect::<HashMap<_, _>>();
    let mut sizes = HashMap::from([("*".to_owned(), 1)]);
    let mut opened = HashSet::new();
    for symbol in sets.iter() {
        // Resolve the declared domain first, in the same stack order as
        // domain_dimension. A circular reference is attributed to the
        // first name revisited along the domain, including indirect cycles.
        let mut stack = symbol
            .domain
            .iter()
            .filter_map(|d| index.get(d).map(|&i| (i, 0)))
            .collect::<Vec<_>>();
        while let Some((i, next)) = stack.last_mut() {
            let s = &sets[*i];
            if sizes.contains_key(&s.name) {
                stack.pop();
                continue;
            }
            if *next == 0 && !opened.insert(*i) {
                return Err(format!("The domain of set '{}' is circular", s.name));
            }
            if let Some(name) = s.domain.iter().rev().nth(*next) {
                *next += 1;
                if let Some(&j) = index.get(name)
                    && !sizes.contains_key(name)
                {
                    stack.push((j, 0));
                }
                continue;
            }
            let width = dimension(&s.domain, &sizes)?;
            let n = s.records.first().map_or(width.max(1), |(k, _)| k.len());
            sizes.insert(s.name.clone(), n);
            stack.pop();
        }
        let width = dimension(&symbol.domain, &sizes)?;
        sizes.entry(symbol.name.clone()).or_insert_with(|| {
            symbol
                .records
                .first()
                .map_or(width.max(1), |(k, _)| k.len())
        });
    }
    for s in sets {
        let width = dimension(&s.domain, &sizes)?;
        if let Some((first, _)) = s.records.first()
            && width != 0
            && width != first.len()
        {
            return Err(format!(
                "set '{}'.elements[0]: {} does not fit the domain {}",
                s.name,
                tuple(labels, first),
                list(&s.domain)
            ));
        }
        let dim = sizes[&s.name];
        if dim != s.domain.len() {
            s.domain = vec!["*".into(); dim];
        }
    }
    Ok(sizes)
}
fn dimension(dom: &[String], sizes: &HashMap<String, usize>) -> FileResult<usize> {
    let dim = dom
        .iter()
        .map(|s| sizes.get(s).copied().unwrap_or(1))
        .sum::<usize>();
    if dim > 20 {
        return Err(format!(
            "The domain ({}) has more than 20 index positions",
            dom.join(", ")
        ));
    }
    Ok(dim)
}

fn read_numeric(
    kind: Kind,
    name: &str,
    body: &Json,
    sizes: &HashMap<String, usize>,
    labels: &mut Labels,
    names: &[String],
) -> FileResult<Symbol> {
    let at = format!("{} '{name}'", kind.name());
    let field = if kind == Kind::Parameter {
        "values"
    } else {
        "records"
    };
    let ty = match kind {
        Kind::Parameter => {
            body.check(&at, &["domain", "values"], &["description", "is_scalar"])?;
            if !matches!(body.get("is_scalar"), None | Some(Json::Bool(_))) {
                return Err(format!("{at}.is_scalar must be true or false"));
            }
            String::new()
        }
        Kind::Variable => {
            body.check(&at, &["domain", "type", "records"], &["description"])?;
            let ty = body.text("type", &at)?.trim().to_ascii_lowercase();
            if !matches!(
                ty.as_str(),
                "free" | "positive" | "negative" | "integer" | "binary"
            ) {
                return Err(format!(
                    "invalid variable type {} for '{name}'",
                    body.entry("type").show()
                ));
            }
            ty
        }
        _ => {
            body.check(&at, &["domain", "records"], &["type", "description"])?;
            match body.get("type") {
                None => String::new(),
                Some(Json::Text(s)) if s.is_empty() || EQ_TYPES.contains(&s.as_str()) => s.clone(),
                Some(val) => {
                    return Err(format!("invalid equation type {} for '{name}'", val.show()));
                }
            }
        }
    };
    let dom = body.domain(&at)?;
    let dim = dimension(&dom, sizes)?;
    let mut sym = Symbol::new(
        name,
        kind,
        if dim == dom.len() {
            dom.clone()
        } else {
            vec!["*".into(); dim]
        },
    );
    sym.description = body.text("description", &at)?;
    let place = format!("{at}.{field}");
    let rows = body.entry(field).array(&place)?;
    if rows.len() > MAX_RECORDS {
        return Err("too many OGDX records".into());
    }
    let mut seen = HashSet::new();
    for (n, row) in rows.iter().enumerate() {
        let at = format!("{place}[{n}]");
        match kind {
            Kind::Parameter => row.check(&at, &["key", "value"], &[])?,
            Kind::Variable => row.check(
                &at,
                &["key", "level", "marginal", "lower", "upper"],
                &["scale"],
            )?,
            _ => row.check(
                &at,
                &["key", "level", "marginal"],
                &["lower", "upper", "scale"],
            )?,
        }
        let key = intern(row.entry("key"), &at, labels)?;
        if dim != key.len() {
            return Err(format!(
                "{at} expects {dim} index(es) for domain {}, got {}",
                list(&dom),
                tuple(labels, &key)
            ));
        }
        if !seen.insert(key.clone()) {
            return Err(format!("{at}: key {} occurs twice", tuple(labels, &key)));
        }
        let val = if kind == Kind::Parameter {
            Value::Number(numeric(row.entry("value"), &at, names)?)
        } else {
            let lo = if matches!(ty.as_str(), "l" | "n") {
                f64::NEG_INFINITY
            } else {
                0.
            };
            let up = if matches!(ty.as_str(), "g" | "n") {
                f64::INFINITY
            } else {
                0.
            };
            let mut fields = [0., 0., lo, up, 1.];
            for (i, key) in crate::fields::NAMES.iter().enumerate() {
                if let Some(x) = row.get(key) {
                    fields[i] = numeric(x, &at, names)?;
                }
            }
            Value::Fields(fields)
        };
        sym.records.push((key, val));
    }
    sym.subtype = if kind == Kind::Equation && ty.is_empty() {
        "e".to_owned()
    } else {
        ty
    };
    Ok(sym)
}

pub(crate) fn decode(input: impl Read) -> FileResult<Dataset> {
    let mut text = String::new();
    input
        .take(LIMIT + 1)
        .read_to_string(&mut text)
        .map_err(|why| format!("invalid JSON: {why}"))?;
    if text.len() as u64 > LIMIT {
        return Err("OGDX file exceeds 128 MiB".into());
    }
    let data = json::parse(&text)?;
    let (acronyms, mut labels) = header(&data)?;
    let mut symbols = Vec::new();
    if let Some(section) = data.get("sets") {
        for (name, body) in section.object("sets")? {
            symbols.push(read_set(&name.to_lowercase(), body, &mut labels)?);
        }
    }
    let sizes = dimensions(&mut symbols, &labels)?;
    for (group, kind) in GROUPS.into_iter().skip(1) {
        if let Some(section) = data.get(group) {
            for (name, body) in section.object(group)? {
                symbols.push(read_numeric(
                    kind,
                    &name.to_lowercase(),
                    body,
                    &sizes,
                    &mut labels,
                    &acronyms,
                )?);
            }
        }
    }
    Ok(Dataset {
        symbols,
        labels: labels.spelling,
        acronyms,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn inferred_widths_and_old_files() {
        let data=decode(br#"{"sets":{"ij":{"domain":[],"elements":[["A",2]]}},"equations":{"e":{"domain":["ij"],"records":[{"key":["a",2],"level":1,"marginal":0}]}}}"#.as_slice()).unwrap();
        assert_eq!(data.labels, ["a", "2"]);
        assert_eq!(data.symbols[1].domain, ["*", "*"]);
        assert_eq!(data.symbols[1].subtype, "e");
    }
    #[test]
    fn check_the_whole_file_before_selection() {
        for (text, why) in [
            (
                r#"{"sets":{"a":{"domain":["b"],"elements":[]},"b":{"domain":["a"],"elements":[]}}}"#,
                "circular",
            ),
            (
                r#"{"variables":{"x":{"domain":[],"type":"integer"}}}"#,
                "has no 'records'",
            ),
            (
                r#"{"sets":{"s":{"domain":[],"elements":[["a"],["A "]]}}}"#,
                "occurs twice",
            ),
            (
                r#"{"parameters":{"p":{"domain":[],"values":[{"key":[],"value":true}]}}}"#,
                "non-numeric",
            ),
            (r#"{"sets":{"I":{},"i":{}}}"#, "symbol 'i' is given twice"),
        ] {
            assert!(decode(text.as_bytes()).unwrap_err().contains(why));
        }
    }
}
