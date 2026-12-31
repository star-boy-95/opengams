//! Selections shared by compile-time and execution-time GDX loads.
use super::*;
use crate::{ast::LoadItem, error::quoted};
use std::collections::BTreeSet;
use std::io::{Read, Seek};
use std::path::Path;

pub fn extension(filename: &str) -> String {
    if Path::new(filename).extension().is_none() {
        format!("{filename}.gdx")
    } else {
        filename.into()
    }
}

pub fn naming(mut message: String, filename: &str) -> String {
    if !message.contains(filename.rsplit('/').next().unwrap_or(filename)) {
        message.push_str(&format!(" ({filename})"));
    }
    message
}

impl Kind {
    pub fn name(self) -> &'static str {
        match self {
            Kind::Set => "set",
            Kind::Parameter => "parameter",
            Kind::Variable => "variable",
            Kind::Equation => "equation",
            Kind::Alias => "alias",
        }
    }
}
fn checked(
    item: &LoadItem,
    mut symbol: Symbol,
    kind: Kind,
    dim: Option<usize>,
) -> FileResult<Symbol> {
    if symbol.kind != kind {
        return Err(format!(
            "{} is a {}, but the loaded {} is a {}",
            quoted(&item.target),
            kind.name(),
            quoted(&item.source),
            symbol.kind.name()
        ));
    }
    if let Some(size) = dim
        && size != symbol.domain.len()
    {
        return Err(format!(
            "{} has {size} dimension(s), but the loaded {} has {}",
            quoted(&item.target),
            quoted(&item.source),
            symbol.domain.len()
        ));
    }
    if kind == Kind::Parameter && symbol.domain.is_empty() && symbol.records.is_empty() {
        symbol.records.push((vec![], Value::Number(0.)));
    }
    Ok(symbol)
}

fn project(item: &LoadItem, kind: Kind, mut symbol: Symbol) -> FileResult<Symbol> {
    let LoadItem {
        target,
        source,
        op,
        suffix,
        ..
    } = item;
    if kind != Kind::Set {
        return Err(format!(
            "{target} {op} {source}: only a set can take the labels of a symbol"
        ));
    }
    let dim = symbol.domain.len();
    let position = if suffix.is_empty() {
        let mut wanted = symbol
            .domain
            .iter()
            .enumerate()
            .filter(|(_, name)| name.eq_ignore_ascii_case(target))
            .map(|(i, _)| i);
        if dim == 1 {
            0
        } else {
            (if op=="<="{wanted.next()}else{wanted.next_back()}).ok_or_else(||format!("{target} {op} {source}: no domain of {} is named {}; give the position, such as {source}.dim1",quoted(source),quoted(target)))?
        }
    } else {
        suffix
            .strip_prefix("dim")
            .and_then(|n| n.parse::<usize>().ok())
            .filter(|&n| (1..=dim).contains(&n))
            .ok_or_else(|| {
                format!(
                    "{source}.{suffix}: {} has {dim} dimension(s)",
                    quoted(source)
                )
            })?
            - 1
    };
    if symbol.kind != Kind::Set || dim != 1 {
        let keys: BTreeSet<_> = symbol
            .records
            .iter()
            .filter_map(|(k, _)| k.get(position).copied())
            .collect();
        symbol.records = keys
            .into_iter()
            .map(|k| (vec![k], Value::Text(String::new())))
            .collect();
    }
    symbol.kind = Kind::Set;
    symbol.domain = vec!["*".into()];
    symbol.description.clear();
    symbol.subtype.clear();
    Ok(symbol)
}

impl<R: Read + Seek> Reader<R> {
    pub fn select(
        &mut self,
        item: &LoadItem,
        kind: Kind,
        dim: Option<usize>,
        acronyms: &[String],
    ) -> FileResult<Symbol> {
        let LoadItem {
            target,
            source,
            op,
            suffix,
            ..
        } = item;
        let mut key = source.as_str();
        let mut hops = 0;
        while key != "*" {
            let spec = self
                .symbol(key)
                .ok_or_else(|| format!("Symbol {} is not in the file", quoted(source)))?;
            if let Some(name) = &spec.alias_of {
                hops += 1;
                if hops > self.symbols.len() {
                    return Err("circular alias in GDX file".into());
                }
                key = name;
            } else {
                break;
            }
        }
        if key == "*" {
            let mut symbol = Symbol::new(target, Kind::Set, vec!["*".into()]);
            symbol.records = (0..self.labels.len() as u32)
                .map(|k| (vec![k], Value::Text(String::new())))
                .collect();
            return checked(item, symbol, kind, dim);
        }
        let name = key.to_owned();
        let mut symbol = self.load(&name, acronyms)?;
        if suffix.starts_with("dim") || op == "<" || op == "<=" {
            return checked(item, project(item, kind, symbol)?, kind, dim);
        }
        if !suffix.is_empty() {
            let index = match suffix.as_str() {
                "l" => Some(0),
                "m" => Some(1),
                "lo" => Some(2),
                "up" => Some(3),
                "scale" | "prior" => Some(4),
                _ => None,
            };
            let Some(at) = index.filter(|_| matches!(symbol.kind, Kind::Variable | Kind::Equation))
            else {
                return Err(format!(
                    "{source}.{suffix} is not a field of a variable or equation"
                ));
            };
            if suffix == "prior" && !matches!(symbol.subtype.as_str(), "binary" | "integer") {
                return Err(format!(
                    "{source}.prior: only binary and integer variables have a branching priority"
                ));
            }
            if suffix == "scale" && matches!(symbol.subtype.as_str(), "binary" | "integer") {
                return Err(format!(
                    "{source}.scale: a binary or integer variable has no scale factor. Use .prior for its branching priority"
                ));
            }
            if kind != Kind::Parameter {
                return Err(format!(
                    "{source}.{suffix} can only be loaded into a parameter, not {target}"
                ));
            }
            symbol.kind = Kind::Parameter;
            symbol.records.retain_mut(|(_, v)| {
                if let Value::Fields(data) = v
                    && data[at].to_bits() != 0
                {
                    *v = Value::Number(data[at]);
                    true
                } else {
                    false
                }
            });
        } else if kind == Kind::Set && symbol.kind == Kind::Parameter && !symbol.domain.is_empty() {
            symbol.kind = Kind::Set;
            symbol.records.retain_mut(|(_, v)| {
                if matches!(v,Value::Number(x) if x.to_bits()!=0) {
                    *v = Value::Text(String::new());
                    true
                } else {
                    false
                }
            });
        }
        checked(item, symbol, kind, dim)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;
    #[test]
    fn projections_and_types() {
        let mut var = Symbol::new("x", Kind::Variable, vec!["i".into(), "i".into()]);
        var.records
            .push((vec![0, 1], Value::Fields([0., -0., 0., 1., 1.])));
        let dataset = Dataset {
            labels: vec!["A".into(), "B".into()],
            symbols: vec![var],
            ..Default::default()
        };
        let mut file = Reader::new(Cursor::new(encode(&dataset, false).unwrap())).unwrap();
        let mut item = LoadItem::same("i");
        item.source = "x".into();
        item.op = "<=".into();
        assert_eq!(
            file.select(&item, Kind::Set, Some(1), &[]).unwrap().records[0].0,
            [0]
        );
        item.op = "<".into();
        assert_eq!(
            file.select(&item, Kind::Set, Some(1), &[]).unwrap().records[0].0,
            [1]
        );
        item.op = "=".into();
        item.suffix = "l".into();
        assert!(
            file.select(&item, Kind::Parameter, None, &[])
                .unwrap()
                .records
                .is_empty()
        );
        item.suffix = "m".into();
        assert_eq!(
            file.select(&item, Kind::Parameter, None, &[])
                .unwrap()
                .records
                .len(),
            1
        );
    }
}
