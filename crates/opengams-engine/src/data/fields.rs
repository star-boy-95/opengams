//! Attribute suffixes belong to the declaration syntax, never to the
//! universe of labels. Parse one entry in a temporary label arena and
//! transfer just its indices, in the order they were written.
use super::{Data, Inner, Keys, MAX_PRODUCT};
use crate::ast::{Label, Labels, Record, SymbolKind};
use crate::error::{Diagnostic, Result, quoted};
use crate::source::Mode;
use std::collections::BTreeSet;

impl Keys {
    fn visit(&mut self, f: &mut impl FnMut(&mut Label)) {
        match self {
            Self::Set(_) => (),
            Self::Literal(keys) => keys.iter_mut().flatten().for_each(f),
            Self::Group(group) => group.iter_mut().for_each(|g| g.visit(f)),
            Self::Join { left, right, .. } => {
                left.visit(f);
                right.visit(f);
            }
        }
    }
}

pub(crate) fn attribute(
    kind: SymbolKind,
    labels: &Labels,
    key: &[Label],
    line: usize,
) -> Result<String> {
    let attr = key
        .last()
        .map(|&x| labels.folded[x as usize].as_str())
        .unwrap_or_default();
    if matches!(attr, "l" | "m" | "lo" | "up" | "scale")
        || kind == SymbolKind::Var && matches!(attr, "fx" | "prior")
    {
        Ok(attr.to_owned())
    } else {
        let more = if kind == SymbolKind::Var {
            ", fx, prior"
        } else {
            ""
        };
        let shown = quoted(&labels.key(key).join("."));
        Err(Diagnostic::parse(
            line,
            0,
            format!(
                "Expected an attribute (l, m, lo, up{more} or scale) at the end of {shown}: the data of a {} are the values of its attributes, for example up 5, or a.up 5 for the element a",
                kind.name()
            ),
        ))
    }
}

impl Data<'_> {
    pub(super) fn fields(&mut self, kind: SymbolKind, dim: usize) -> Result<Vec<Record>> {
        let mut records = Vec::new();
        let mut seen = BTreeSet::new();
        loop {
            self.skip(|c| c.is_whitespace() || c == ',');
            if self.rest.is_empty() {
                return Ok(records);
            }
            let line = self.line;
            let mut labels = Labels::default();
            let mut entry = Data {
                source: self.source,
                labels: &mut labels,
                acronyms: &[],
                rest: self.rest,
                line,
            };
            let choices = entry.expression(dim + 1, 0, Inner::Number)?;
            let outer = entry.outer(&choices, line)?;
            let mut rows = vec![];
            let mut count = records.len();
            for row in choices.rows() {
                let value = entry.value(&row, outer, kind)?;
                let mut terms = row.keys;
                // A literal may list multiple attributes, as in a.(lo,l).
                // Set references need the suffix removed before expansion.
                let mut attrs = Vec::new();
                match &mut terms {
                    Keys::Literal(keys) => {
                        for key in keys {
                            attrs.push(attribute(kind, entry.labels, key, line)?);
                            key.pop();
                        }
                    }
                    Keys::Join {
                        right, pair: false, ..
                    } if matches!(**right, Keys::Literal(_)) => {
                        if let Keys::Literal(keys) = &mut **right {
                            for key in keys {
                                attrs.push(attribute(kind, entry.labels, key, line)?);
                                key.pop();
                            }
                        }
                        if attrs.len() != 1 {
                            return Err(Diagnostic::gap(
                                line,
                                "multiple attributes after a set reference",
                            ));
                        }
                    }
                    _ => return Err(Diagnostic::gap(line, "a data attribute supplied by a set")),
                }
                count += attrs.len();
                if count > MAX_PRODUCT {
                    return Err(Diagnostic::gap(line, "too many data records"));
                }
                rows.push((terms, attrs, value));
            }
            self.advance(self.rest.len() - entry.rest.len());

            // Preserve the label order in the source across all alternatives,
            // even when a Cartesian product visits them in another order.
            let mut ids = vec![None; labels.spelling.len()];
            for (terms, _, _) in &mut rows {
                terms.visit(&mut |id| ids[*id as usize] = Some(0));
            }
            for (id, text) in ids.iter_mut().zip(labels.spelling) {
                if id.is_some() {
                    *id = Some(self.labels.intern(&text));
                }
            }
            for (mut terms, mut attrs, value) in rows {
                terms.visit(&mut |id| *id = ids[*id as usize].unwrap_or_default());
                if let Keys::Literal(keys) = terms {
                    let multiple = self.source.modes(line).has(Mode::Multi);
                    for (key, text) in keys.into_iter().zip(attrs) {
                        if !seen.insert((key.clone(), text.clone())) && !multiple {
                            let mut parts = self.labels.key(&key);
                            parts.push(&text);
                            return Err(Diagnostic::parse(
                                line,
                                0,
                                format!(
                                    "Label {} appears more than once in the data of one statement. Remove one of them",
                                    quoted(&parts.join("."))
                                ),
                            ));
                        }
                        records.push(Record {
                            line,
                            key,
                            text,
                            value,
                            expansion: None,
                        });
                    }
                } else if let Some(text) = attrs.pop() {
                    records.push(Record {
                        line,
                        key: vec![],
                        text,
                        value,
                        expansion: Some(Box::new(terms)),
                    });
                }
            }
        }
    }
}
