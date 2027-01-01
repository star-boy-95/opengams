//! Structured display records, also used for items following an abort message.
use super::{Env, Runtime};
use crate::arithmetic::number;
use crate::ast::{Expr, Id, Reference};
use crate::error::{Diagnostic, Result};
use crate::fields::{Fields, LOWER, UPPER};
use crate::store::{first_records, record};
use serde_json::{Value, json};

pub(super) fn message(line: usize, text: &str) -> Value {
    json!({"line":line,"label":"","kind":"","dim":0,"text":"","data":text,"default":0.0,
        "decimals":3,"layout":[],"width":10,"follows":false})
}

impl Runtime<'_> {
    pub(super) fn display_items(&mut self, line: usize, items: &[Id], env: &Env) -> Result<()> {
        for (n, &id) in items.iter().enumerate() {
            self.finish_set_reads(line)?;
            let item = &self.program.exprs[id].expr;
            let (mut shown, name) = match item {
                Expr::Text(s) => (message(line, s), ""),
                Expr::Ref(r) if let Some(text) = self.text_value(r, env, 0)? => {
                    (message(line, &text), "")
                }
                Expr::Ref(r) if r.args.is_empty() => {
                    self.expand_fields(&r.name, line)?;
                    (self.display_symbol(line, r)?, r.name.as_str())
                }
                _ => {
                    let mut shown = message(line, "");
                    shown["label"] = json!("expr");
                    shown["data"] = number(self.number(id, env)?);
                    (shown, "expr")
                }
            };
            let format = self
                .formats
                .get(self.root(name))
                .map(Vec::as_slice)
                .unwrap_or_default();
            let decimals = format
                .first()
                .copied()
                .unwrap_or_else(|| self.settings.get("decimals").copied().unwrap_or(3.) as u32);
            shown["decimals"] = json!(decimals);
            shown["layout"] = json!(format.get(1..).unwrap_or_default());
            shown["width"] = json!(self.settings.get("dispwidth").copied().unwrap_or(10.) as u32);
            shown["follows"] = json!(n > 0);
            self.keep_display(shown);
        }
        Ok(())
    }

    /// The program has run the statement. Only some callers want the record.
    pub(super) fn keep_display(&mut self, shown: Value) {
        if self.options.keep_solves || self.options.listing {
            self.displays.push(shown);
        }
    }

    fn display_symbol(&self, line: usize, r: &Reference) -> Result<Value> {
        let limit = self.options.display_limit.unwrap_or(usize::MAX);
        let mut count = 0;
        let name = &r.name;
        let mut label = name.clone();
        if !r.attr.is_empty() {
            label.push('.');
            label.push_str(&r.attr);
        }
        let mut dim = 0;
        let mut default = number(0.0);
        let (kind, data) = if let Some(f) = self.field(name) {
            dim = self.dimension(&f.domain);
            let kind = if f.equation { "EQUATION" } else { "VARIABLE" };
            let (data, base) = self.display_field(r, f, line, &mut count)?;
            default = base;
            (kind, data)
        } else if let Some(p) = self.params.get(name) {
            dim = self.dimension(&p.domain);
            let data = if dim == 0 {
                number(p.get(&[]))
            } else {
                count = p.values.len();
                Value::Array(first_records(&self.labels, &p.values, limit))
            };
            ("PARAMETER", data)
        } else if !r.attr.is_empty() && self.models.list.contains_key(name) {
            ("MODEL", number(self.model_value(r)?))
        } else if !r.attr.is_empty() && self.put.is_file(name) {
            (
                "FILE",
                number(self.put.get(name, line)?.get(&r.attr, line)?),
            )
        } else if let Some(s) = self.sets.get(self.root(name)) {
            dim = s.dim;
            count = s.elements.len();
            (
                "SET",
                json!(
                    s.elements
                        .keys()
                        .take(limit)
                        .map(|k| self.labels.key(k))
                        .collect::<Vec<_>>()
                ),
            )
        } else {
            return Err(Diagnostic::eval(
                line,
                format!("Unknown symbol '{name}' in display statement"),
            ));
        };
        let text = self.symbol_text(name).unwrap_or_default();
        let mut shown =
            json!({"line":line,"label":label,"kind":kind,"dim":dim,"text":text,"default":default});
        shown["data"] = data;
        if count > limit {
            shown["total_rows"] = json!(count);
        }
        Ok(shown)
    }

    /// Return the sparse table and the value of an unassigned record. A
    /// scalar with a value always uses a zero display default.
    fn display_field(
        &self,
        r: &Reference,
        f: &Fields,
        line: usize,
        count: &mut usize,
    ) -> Result<(Value, Value)> {
        let limit = self.options.display_limit.unwrap_or(usize::MAX);
        let attr = if r.attr.is_empty() { "l" } else { &r.attr };
        let scalar = f.domain.is_empty();
        let (lo, up) = if f.equation {
            let lo = if matches!(f.kind.as_str(), "l" | "n") {
                f64::NEG_INFINITY
            } else {
                0.
            };
            let up = if matches!(f.kind.as_str(), "g" | "n") {
                f64::INFINITY
            } else {
                0.
            };
            (lo, up)
        } else {
            (f.base[LOWER], f.base[UPPER])
        };
        if attr == "fx" && !f.equation {
            // Fixed records require an explicit entry in *both* tables,
            // even if an implicit bound happens to have the same value.
            let mut rows = Vec::new();
            for (k, &lower) in &f.values[LOWER] {
                if f.values[UPPER].get(k) == Some(&lower) {
                    if scalar {
                        return Ok((number(lower), number(0.)));
                    }
                    *count += 1;
                    if *count <= limit {
                        rows.push(record(&self.labels, k, lower));
                    }
                }
            }
            return Ok((Value::Array(rows), Value::Null));
        }
        if matches!(attr, "range" | "slack" | "slacklo" | "slackup" | "infeas") {
            if scalar {
                return Ok((number(f.derived(attr, &[], line)?), number(0.)));
            }
            let default = Fields::derive(attr, 0., lo, up, line)?;
            let mut rows = Vec::new();
            for key in f.keys() {
                let x = f.derived(attr, key, line)?;
                if default != 0. || x != 0. {
                    *count += 1;
                    if *count <= limit {
                        rows.push(record(&self.labels, key, x));
                    }
                }
            }
            return Ok((Value::Array(rows), number(default)));
        }
        let Some(n) = f.which(&r.name, attr, line)? else {
            return Err(Diagnostic::eval(
                line,
                format!("Unknown attribute '.{attr}' on '{}'", r.name),
            ));
        };
        if scalar {
            let x = match n {
                LOWER => f.bounds(&[]).0,
                UPPER => f.bounds(&[]).1,
                _ => f.get(n, &[]),
            };
            return Ok((number(x), number(0.)));
        }
        let default = match n {
            LOWER => lo,
            UPPER => up,
            _ => f.base[n],
        };
        *count = f.values[n].len();
        Ok((
            Value::Array(first_records(&self.labels, &f.values[n], limit)),
            number(default),
        ))
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};
    fn show(source: &str) -> Value {
        let v = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        assert!(v["state"].is_object(), "{v}");
        v["state"]["displays"].clone()
    }

    #[test]
    fn derived_fields_use_all_sparse_keys_and_type_defaults() {
        let d = show(
            "Set i /B,A,C,D/; positive variable X(i) cost;
            x.fx('a')=0; x.fx('b')=2; x.m('c')=4; x.l('d')=-1;
            display x, x.range, x.infeas, x.fx, x.slack, x.slackup;",
        );
        assert_eq!(d[0]["label"], "x");
        assert_eq!(d[0]["text"], "cost");
        assert_eq!(d[1]["default"], "INF");
        assert_eq!(
            d[1]["data"],
            json!([[["b"], 0.0], [["a"], 0.0], [["c"], "INF"], [["d"], "INF"]])
        );
        assert_eq!(d[2]["data"], json!([[["d"], 1.0]]));
        assert_eq!(d[3]["default"], Value::Null);
        assert_eq!(d[3]["data"], json!([[["b"], 2.0]]));
        assert_eq!(d[4]["data"], json!([]));
        assert_eq!(d[5]["default"], "INF");
    }

    #[test]
    fn scalar_bounds_and_fixed_records() {
        let d = show(
            "binary variable b; b.lo=-3; b.up=2;
            variable x; display b.lo,b.up,b.range,b.fx; x.fx=eps;display x.fx;",
        );
        assert_eq!(d[0]["data"], 0.0);
        assert_eq!(d[1]["data"], 1.0);
        assert_eq!(d[2]["data"], 1.0);
        assert_eq!(d[3]["data"], json!([]));
        assert_eq!(d[3]["default"], Value::Null);
        assert_eq!(d[4]["data"], "EPS");
        assert_eq!(d[4]["default"], 0.0);
    }

    #[test]
    fn explanatory_text_and_display_settings() {
        let d = show(
            "Set i colour /Red 'first',Blue/; alias(i,k); option i:2:0:1;
           file f /out.txt/; f.nd=6; display k,k.ts,f.nd;
           loop(k,display k.tl,k.te;); option decimals=1,dispwidth=12; abort.noError 'end',i;",
        );
        assert_eq!(d[0]["layout"], json!([0, 1]));
        assert_eq!(d[1]["data"], "colour");
        assert_eq!(d[2]["kind"], "FILE");
        assert_eq!(d[2]["data"], 6.);
        assert_eq!(d[3]["data"], "Red");
        assert_eq!(d[4]["data"], "first");
        assert_eq!(d[6]["data"], "");
        assert_eq!(d[7]["width"], 10);
        assert_eq!(d[8]["width"], 12);
        assert_eq!(d[8]["decimals"], 2);
        assert_eq!(d[8]["follows"], false);
    }
}
