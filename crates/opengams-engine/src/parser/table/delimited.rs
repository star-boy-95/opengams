//! Delimited tables use the position of a cell, independent of character
//! alignment. A missing column label is legal only for empty cells.
use super::{Parser, TableData};
use crate::ast::{Key, Labels, Record};
use crate::data::{
    Data,
    delimited::{cells, labels},
};
use crate::error::{Diagnostic, Result, quoted};

impl Parser<'_> {
    pub(super) fn delimited_table(
        &mut self,
        body: &str,
        first: usize,
        dim: usize,
        mut original: Option<&mut Labels>,
    ) -> Result<Vec<Record>> {
        let mut rows = body
            .lines()
            .enumerate()
            .filter(|(_, s)| !s.trim().is_empty())
            .map(|(n, text)| (first + n, text));
        let Some((line, text)) = rows.next() else {
            return Ok(Vec::new());
        };
        let header = cells(text, line)?;
        let Some(blank) = header.iter().position(|v| !v.is_empty()) else {
            return Err(Diagnostic::parse(
                line,
                0,
                "The first line of a comma delimited table must hold its column labels",
            ));
        };
        let mut depth = header.last().unwrap().split('.').count();
        if dim != 0 && depth >= dim {
            depth = 1;
        }
        let row_dim = if dim == 0 { blank.max(1) } else { dim - depth };
        // "i,j,c1,c2" and "dummy,c1,c2" both occur. When there are
        // no leading blanks, see whether the first row packs its labels.
        let skip = if blank > 0 {
            blank
        } else if row_dim == 1 {
            1
        } else if let Some((n, raw)) = rows.clone().next()
            && let Some(cell) = cells(raw, n)?.first()
            && labels(std::slice::from_ref(cell), row_dim).is_some()
        {
            1
        } else {
            row_dim
        };

        let mut reader = Data {
            source: self.source,
            labels: &mut self.program.labels,
            acronyms: &self.program.acronyms,
            line,
            rest: "",
        };
        let mut columns = Vec::<Option<Key>>::new();
        for cell in header.iter().skip(skip) {
            if cell.is_empty() {
                columns.push(None);
                continue;
            }
            let parts = labels(std::slice::from_ref(cell), depth).ok_or_else(|| {
                Diagnostic::parse(
                    line,
                    0,
                    format!(
                        "Expected {depth} label(s) per column in the comma delimited line {}",
                        quoted(text.trim())
                    ),
                )
            })?;
            if let Some(orig) = original.as_deref_mut() {
                for part in &parts[..depth - 1] {
                    orig.intern(part);
                }
            }
            columns.push(Some(
                parts.iter().map(|s| reader.labels.intern(s)).collect(),
            ));
        }

        let mut table = TableData::default();
        for (line, text) in rows {
            let fields = cells(text, line)?;
            if fields.is_empty() {
                continue;
            }
            reader.line = line;
            let (head, values) = fields.split_at(skip.min(fields.len()));
            let parts = labels(head, row_dim).ok_or_else(|| {
                Diagnostic::parse(
                    line,
                    0,
                    format!(
                        "Expected {row_dim} row label(s) in the comma delimited line {}",
                        quoted(text.trim())
                    ),
                )
            })?;
            if let Some(orig) = original.as_deref_mut() {
                for part in &parts {
                    orig.intern(part);
                }
            }
            let row: Key = parts.iter().map(|s| reader.labels.intern(s)).collect();
            for (pos, value) in values.iter().enumerate() {
                if value.is_empty() {
                    continue;
                }
                let Some(Some(col)) = columns.get(pos) else {
                    return Err(Diagnostic::parse(
                        line,
                        0,
                        format!(
                            "Value {} has no column label in the comma delimited line {}",
                            quoted(value),
                            quoted(text.trim())
                        ),
                    ));
                };
                let mut key = row.clone();
                key.extend(col);
                table.store(&reader, key, reader.numeric(value, false)?)?;
            }
        }
        Ok(table.records)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;

    #[test]
    fn headings_and_rows_can_use_several_cells_or_dotted_tuples() {
        for body in [
            ",,1,2\na,x,3,\nb,y,,4",
            "i,j,1,2\na,x,3\nb,y,,4",
            "dummy,1,2\na.x,3\nb.y,,4",
            ",x.1,y.2\na,3,\nb,,4",
            "\t1\t2\na.x\t3\nb.y\t\t4",
        ] {
            let v = run(&Job {
                source: format!("table t(*,*,*)\n$onDelim\n{body}\n$offDelim\n;"),
                ..Job::default()
            });
            assert_eq!(
                v["state"]["params"]["t"]["records"],
                json!([[["a", "x", "1"], 3.], [["b", "y", "2"], 4.]]),
                "{body}: {v}"
            );
        }
        let v = run(&Job {
            source: "$onDelim\ntable t(*,*)\n,v1.0,empty\n\"x, y\",\"3.5\";".into(),
            ..Job::default()
        });
        assert_eq!(
            v["state"]["labels"],
            json!(["v1.0", "empty", "x, y"]),
            "{v}"
        );
        assert_eq!(
            v["state"]["params"]["t"]["records"],
            json!([[["x, y", "v1.0"], 3.5]])
        );
    }

    #[test]
    fn missing_columns_and_duplicates_report_the_row_with_the_value() {
        for (raw, expected) in [
            (",x,,y\na,1,2", "has no column label"),
            (",x\na,1,2", "has no column label"),
            (",x,x\na,1,2", "two values for 'a.x'"),
            (",x\n\"a,1", "unexpected end of data"),
        ] {
            let v = run(&Job {
                source: format!("table p(*,*)\n$onDelim\n{raw}\n$offDelim\n;"),
                ..Job::default()
            });
            assert_eq!(v["error"]["line"], 4, "{v}");
            assert!(
                v["error"]["message"].as_str().unwrap().contains(expected),
                "{v}"
            );
        }
        let v = run(&Job {
            source: "table p(*,*)\n   x\na  1\n$onDelim\nb,2;".into(),
            ..Job::default()
        });
        assert_eq!(v["error"]["line"], 1, "{v}");
        assert!(
            v["error"]["message"]
                .as_str()
                .unwrap()
                .contains("as a whole")
        );
    }

    #[test]
    fn attribute_headers_do_not_enter_the_universe() {
        let v = run(&Job {
            source: "$onDelim\nvariable table v(*)\n,l,up\nr,1,2;".into(),
            ..Job::default()
        });
        assert_eq!(v["state"]["labels"], json!(["r"]), "{v}");
        assert_eq!(v["state"]["vars"]["v"]["upper"], json!([[["r"], 2.]]));
    }
}
