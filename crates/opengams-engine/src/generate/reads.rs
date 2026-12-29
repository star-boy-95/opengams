//! Resolve parameter and field keys against this generation's store.
//! Read live field values, including any pending grid collection, at use.
//! Unsupported keys and failed membership checks go back through eval so the
//! original diagnostic, source mode and singleton handling stay in force.
use super::{Domain, Env, Expr, HashMap, Id, Key, Label, Op, Reference, Result, Runtime};
use crate::fields::{Fields, LEVEL, MARGINAL};
use crate::store::{Parameter, Set};

enum Source<'a> {
    Parameter(&'a Parameter),
    Field(&'a str, &'a Fields, usize),
}

pub(super) struct Read<'a> {
    source: Source<'a>,
    parts: Vec<Part<'a>>,
    // Storage only. Every position is filled from the current frame
    // before consulting either table.
    key: Key,
}

enum Part<'a> {
    Literal(Label),
    Index(&'a str, Option<&'a Set>),
}

impl<'a> Read<'a> {
    pub(super) fn resolve(rt: &'a Runtime<'_>, r: &'a Reference) -> Option<Self> {
        let (source, domains) = match r.attr.as_str() {
            "" => {
                let p = rt.params.get(&r.name)?;
                if rt.field(&r.name).is_some()
                    || rt.set(&r.name).is_some()
                    || r.args.is_empty() && rt.program.acronyms.contains(&r.name)
                {
                    return None;
                }
                (Source::Parameter(p), &p.domain)
            }
            "l" | "m" if !rt.put.is_file(&r.name) => {
                let f = rt.field(&r.name)?;
                let n = if r.attr == "l" { LEVEL } else { MARGINAL };
                (Source::Field(&r.name, f, n), &f.domain)
            }
            _ => return None,
        };
        if domains.len() != r.args.len()
            || r.args.len() > 20
            || rt.models.list.contains_key(&r.name)
        {
            return None;
        }
        let mut parts = Vec::with_capacity(r.args.len());
        for (&id, name) in r.args.iter().zip(domains) {
            let domain = if rt.root(name) == "*" {
                None
            } else {
                let set = rt.set(name)?;
                if set.dim != 1 {
                    return None;
                }
                Some(set)
            };
            parts.push(match &rt.program.exprs[id].expr {
                Expr::Text(text) => {
                    let label = rt.labels.find(text)?;
                    if domain.is_some_and(|s| !s.elements.contains_key(&[label][..])) {
                        return None;
                    }
                    Part::Literal(label)
                }
                Expr::Ref(index) if index.args.is_empty() && index.attr.is_empty() => {
                    Part::Index(&index.name, domain)
                }
                _ => return None,
            })
        }
        Some(Self {
            source,
            key: vec![0; parts.len()],
            parts,
        })
    }

    pub(super) fn field(&self) -> bool {
        matches!(self.source, Source::Field(..))
    }

    pub(super) fn value(&mut self, rt: &Runtime<'_>, env: &Env) -> Option<f64> {
        for (slot, part) in self.key.iter_mut().zip(&self.parts) {
            *slot = part.bound(env)?;
        }
        let key = &self.key;
        Some(match self.source {
            Source::Parameter(p) => p.get(key),
            Source::Field(name, f, n) => rt
                .pending_fields(name, f, key)
                .map_or_else(|| f.get(n, key), |pending| pending[n]),
        })
    }
}

/// For a single free index, resolve the other coordinates once. Only a
/// plain control can bypass the domain walker: a relation in the domain
/// also binds its own name, even if its condition looks identical.
pub(super) fn select<'a>(
    reads: &HashMap<Id, Read<'_>>,
    rt: &Runtime<'_>,
    env: &Env,
    control: Id,
    domain: &'a Domain,
) -> Option<Selection<'a>> {
    let [axis] = domain.axes.as_slice() else {
        return None;
    };
    let [guard] = domain.filters.as_slice() else {
        return None;
    };
    let read = reads.get(guard)?;
    let control = match rt.program.exprs[control].expr {
        Expr::Binary(Op::When, base, _) => base,
        _ => control,
    };
    let Expr::Ref(r) = &rt.program.exprs[control].expr else {
        return None;
    };
    if r.name != *axis || !r.args.is_empty() || !r.attr.is_empty() {
        return None;
    }
    let mut labels = Vec::new();
    records(read, rt, env, axis, |label, _| labels.push(label))?;
    Some(Selection { axis, labels })
}

fn records(
    read: &Read<'_>,
    rt: &Runtime<'_>,
    env: &Env,
    axis: &str,
    mut take: impl FnMut(Label, f64),
) -> Option<()> {
    let Source::Parameter(source) = read.source else {
        return None;
    };
    let members = rt.set(axis)?;
    // Bound the selection buffer and stay below the dense visit limit.
    if members.dim != 1 || !(4..=100_000).contains(&members.elements.len()) {
        return None;
    }
    let mut fixed = Vec::with_capacity(read.parts.len());
    let mut slot = None;
    for part in &read.parts {
        if let Part::Index(name, parent) = *part
            && name == axis
        {
            if slot.replace(fixed.len()).is_some() {
                return None;
            }
            // Every rejected label must also be a valid lookup. A dynamic
            // subset need not still be contained in the declared parent.
            if let Some(set) = parent
                && !std::ptr::eq(set, members)
                && !members
                    .elements
                    .keys()
                    .all(|k| set.elements.contains_key(k))
            {
                return None;
            }
        } else {
            fixed.push(part.bound(env)?);
        }
    }
    let slot = slot?;
    // A literal in an otherwise fixed key may prevent the standard
    // walker from indexing this table. Avoid building a large secondary
    // index just to select a few labels.
    if slot < fixed.len() && fixed.len() <= 2 && source.values.len() > 100_000 {
        return None;
    }
    // A selected subset may have only a handful of members in a
    // large table. Stop if a range turns out wider than a dense walk.
    // On fallback both callers discard their partial, local result.
    let mut budget = members.elements.len();
    if slot == fixed.len() {
        for (key, &value) in source.values.range(fixed.clone()..) {
            let Some(tail) = key.strip_prefix(fixed.as_slice()) else {
                break;
            };
            budget = budget.checked_sub(1)?;
            let &[label] = tail else { return None };
            if crate::arithmetic::truth(value) && members.elements.contains_key(tail) {
                take(label, value);
            }
        }
    } else if let Some(scan) = source.reverse.remaining(&source.values, slot, &fixed) {
        fixed.insert(slot, 0);
        for label in scan {
            budget = budget.checked_sub(1)?;
            fixed[slot] = label;
            if members.elements.contains_key(&[label][..]) {
                let value = source.get(&fixed);
                if crate::arithmetic::truth(value) {
                    take(label, value);
                }
            }
        }
    } else {
        fixed.insert(slot, 0);
        for key in members.elements.keys() {
            let &[label] = key.as_slice() else {
                return None;
            };
            fixed[slot] = label;
            let value = source.get(&fixed);
            if crate::arithmetic::truth(value) {
                take(label, value);
            }
        }
    }
    Some(())
}

/// A row guard can test a data reference or a single-parameter sum,
/// optionally behind a dollar condition. Test the condition numerically
/// on each row, before binding any key in the guarded expression.
pub(super) struct Guard<'a> {
    gate: Option<Id>,
    value: Id,
    read: Read<'a>,
    axis: Option<&'a str>,
}

impl<'a> Guard<'a> {
    pub(super) fn resolve(rt: &'a Runtime<'_>, id: Id) -> Option<Self> {
        let expr = |i: Id| &rt.program.exprs[i].expr;
        let (value, gate) = match *expr(id) {
            Expr::Binary(Op::When, value, gate) => (value, Some(gate)),
            _ => (id, None),
        };
        let (r, axis) = match expr(value) {
            Expr::Ref(r) => (r, None),
            Expr::Call(name, args) if name == "sum" => {
                let &[domain, body] = args.as_slice() else {
                    return None;
                };
                let (Expr::Ref(index), Expr::Ref(r)) = (expr(domain), expr(body)) else {
                    return None;
                };
                if !index.args.is_empty() || !index.attr.is_empty() || !r.attr.is_empty() {
                    return None;
                }
                (r, Some(index.name.as_str()))
            }
            _ => return None,
        };
        Some(Self {
            gate,
            value,
            read: Read::resolve(rt, r)?,
            axis,
        })
    }

    pub(super) fn test(&mut self, rt: &Runtime<'_>, env: &Env) -> Result<bool> {
        use crate::arithmetic::{binary, truth};
        if let Some(id) = self.gate
            && !truth(rt.eval(id, env)?)
        {
            return Ok(false);
        }
        if let Some(axis) = self.axis {
            // Missing records add positive zero. The same ordered additions
            // as Runtime::aggregate preserve EPS, cancellation and overflow.
            let line = rt.program.exprs[self.value].line;
            let mut sum = Ok(0.);
            if !env.controls(axis)
                && records(&self.read, rt, env, axis, |_, v| {
                    if let Ok(total) = sum {
                        sum = binary(Op::Add, total, v, line);
                    }
                })
                .is_some()
            {
                return sum.map(truth);
            }
        } else if let Some(x) = self.read.value(rt, env) {
            return Ok(truth(x));
        }
        // Only retry the value. The gate may have observable effects.
        rt.eval(self.value, env).map(truth)
    }
}

pub(super) struct Selection<'a> {
    axis: &'a str,
    labels: Vec<Label>,
}

impl Selection<'_> {
    pub(super) fn walk(self, env: &Env, visit: &mut dyn FnMut(&Env) -> Result<()>) -> Result<()> {
        if self.labels.is_empty() {
            return Ok(());
        }
        let mut scope = env.clone();
        scope.bind(self.axis, Vec::with_capacity(1), false);
        for label in self.labels {
            if let Some(slot) = scope.get_mut(self.axis) {
                slot.clear();
                slot.push(label);
            }
            visit(&scope)?;
        }
        Ok(())
    }
}

impl Part<'_> {
    fn bound(&self, env: &Env) -> Option<Label> {
        match *self {
            Part::Literal(label) => Some(label),
            Part::Index(name, domain) => {
                let &[label] = env.get(name)?.as_slice() else {
                    return None;
                };
                if domain.is_some_and(|s| !s.elements.contains_key(&[label][..])) {
                    return None;
                }
                Some(label)
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::generate::Builder;
    use crate::{Job, Options, Output, algebra, parser, run, source};

    #[test]
    fn resolved_keys_and_fallbacks_emit_the_same_instructions() {
        let job = Job {
            source: "set i /a,b,c,d,e/, s(i) /a,c/; alias(i,j);
                parameter p(i,i) /a.a 2, a.c 3, b.a eps, c.a -4/;
                scalar w /2/; variables z,x(i); equation e;
                x.l('b')=2; x.l('d')=1;
                e.. z=e=sum((j,s), (p(j,s) + p('a',s)*w + p(j-1,s))*sqr(x(j)))
                    + sum(j$p(j,'a'),w*x(j)) + sum(j$x.l(j),x.l(j)*x(j));
                model m/all/;"
                .into(),
            ..Job::default()
        };
        let src = source::preprocess(&job).unwrap();
        let program = parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        let e = rt.models.definitions["e"];
        let evaluate = |resolve: bool| {
            let mut b = Builder {
                varying: program.exprs.varying(|name| rt.vars.contains_key(name)),
                ..Builder::default()
            };
            // Both paths use the equation's symbolic join order. Disable
            // only the prepared reads when testing the ordinary evaluator.
            b.prepare(&rt, e).unwrap();
            assert_eq!(b.reads.len(), 7);
            if !resolve {
                b.reads.clear();
            }
            let mut ops = Vec::new();
            b.expr(&rt, e.right, &Env::new(), &mut ops).unwrap();
            let (_, folded) = algebra::fold_marked(&ops, e.head.line, &b.reductions, 0).unwrap();
            let keys = b.p.cols.into_iter().map(|c| c.key).collect::<Vec<_>>();
            (ops, folded, b.reductions, keys, b.instructions)
        };
        assert_eq!(evaluate(true), evaluate(false));
    }

    #[test]
    fn reread_values_and_validate_literals_in_each_solve() {
        let out = run(&Job {
            source: "set i /a,b/, s(i) /a,b/; parameter p(s) /a 1,b 2/;
                variables z,x(i); equations e(i),o;
                e(s)..x(s)=e=p('a')+p(s); o..z=e=1; model m/all/;
                solve m using lp min z; p('a')=3; solve m using lp min z;
                s('a')=no; solve m using lp min z;"
                .into(),
            options: Options {
                check_only: true,
                output: Output::Detailed,
                ..Default::default()
            },
        });
        assert_eq!(out["solves"][0]["problem"]["rows"][0]["rhs"], 2., "{out}");
        assert_eq!(out["solves"][1]["problem"]["rows"][0]["rhs"], 6.);
        assert_eq!(out["error"]["line"], 3);
        assert_eq!(
            out["error"]["message"],
            "Domain violation for 'p': 'a' is not a member of set 's'"
        );
    }

    #[test]
    fn field_guards_read_levels_and_marginals_again_on_each_solve() {
        let v = run(&Job {
            source: "set i /n1*n5/; alias(i,j); variables z,x(i,i),y(i,i); equation e;
                x.l('n3','n1')=3; x.l('n1','n4')=2; x.m('n1','n4')=-4;
                e.. z=e=sum((i,j)$x.l(i,j), (x.l(i,j)+x.m(i,j))*y(i,j));
                model m/all/; solve m using lp min z;
                x.l('n3','n1')=0; x.l('n1','n3')=5; x.m('n1','n4')=-2;
                solve m using lp min z;"
                .into(),
            options: Options {
                check_only: true,
                output: Output::Detailed,
                ..Default::default()
            },
        });
        let keys = |k: usize| {
            v["solves"][k]["columns"]
                .as_array()
                .unwrap()
                .iter()
                .skip(1)
                .map(|pair| pair[1].clone())
                .collect::<Vec<_>>()
        };
        assert_eq!(
            keys(0),
            [
                serde_json::json!(["n1", "n4"]),
                serde_json::json!(["n3", "n1"])
            ],
            "{v}"
        );
        assert_eq!(keys(1), [serde_json::json!(["n1", "n3"])], "{v}");
    }

    #[test]
    fn one_free_slot_keeps_control_order_eps_and_updated_membership() {
        let v = run(&Job {
            source: "set i /n1*n9/, s(i) /n1*n6/;
                parameter a(*,i) /q.n6 -2, q.n2 eps, q.n4 1, q.n7 8/,
                  b(i,*) /n4.q 1, n6.q -2, n7.q 8, n2.q eps/,
                  c(*,i,*,*) /q.n7.r.u 8, q.n6.r.u -2, q.n4.r.u 1, q.n2.r.u eps/;
                variables z,x(i),y(i),w(i); equations e;
                e.. z=e=sum(s$a('q',s),sqr(x(s))) + sum(s$b(s,'q'),sqr(y(s)))
                       + sum(s$c('q',s,'r','u'),sqr(w(s)));
                model m/all/; solve m using nlp min z;
                s('n2')=no; s('n7')=yes; b('n4','q')=0; solve m using nlp min z;"
                .into(),
            options: Options {
                check_only: true,
                ..Default::default()
            },
        });
        let keys = |k: usize| {
            v["solves"][k]["columns"]
                .as_array()
                .unwrap()
                .iter()
                .skip(1)
                .map(|pair| {
                    format!(
                        "{}:{}",
                        pair[0].as_str().unwrap(),
                        pair[1][0].as_str().unwrap()
                    )
                })
                .collect::<Vec<_>>()
        };
        assert_eq!(
            keys(0),
            [
                "x:n2", "x:n4", "x:n6", "y:n2", "y:n4", "y:n6", "w:n2", "w:n4", "w:n6"
            ]
        );
        assert_eq!(
            keys(1),
            [
                "x:n4", "x:n6", "x:n7", "y:n6", "y:n7", "w:n4", "w:n6", "w:n7"
            ]
        );
    }

    #[test]
    fn a_wide_range_abandons_partial_results_on_a_small_subset() {
        let job = Job {
            source: "set i /n1*n20/, s(i) /n1,n4,n9,n11/;
                parameter a(*,i), b(i,*); a('q',i)=1; b(i,'q')=1;
                variables z,x(i); equation e;
                e.. z=e=sum(s$a('q',s),x(s))+sum(s$b(s,'q'),x(s));
                model m/all/;"
                .into(),
            ..Default::default()
        };
        let src = source::preprocess(&job).unwrap();
        let program = parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        let eq = rt.models.definitions["e"];
        let mut b = Builder {
            varying: program.exprs.varying(|name| rt.vars.contains_key(name)),
            ..Default::default()
        };
        b.prepare(&rt, eq).unwrap();
        assert_eq!(b.reads.len(), 2);
        for read in b.reads.values() {
            assert!(records(read, &rt, &Env::new(), "s", |_, _| {}).is_none());
        }
        let mut ops = Vec::new();
        b.expr(&rt, eq.right, &Env::new(), &mut ops).unwrap();
        assert_eq!(b.p.cols.len(), 4);
        assert_eq!(b.reductions.len(), 6);
    }

    #[test]
    fn a_missing_guard_record_does_not_hide_an_invalid_index() {
        let v = run(&Job {
            source: "set i /n1*n10/, s(i) /n1*n10/, t(s) /n1*n10/; parameter p(s) /n8 1/;
                variables z,x(i); equation e; e.. z=e=sum(t$p(t),x(t));
                model m/all/; solve m using lp min z; s('n2')=no; solve m using lp min z;"
                .into(),
            options: Options {
                check_only: true,
                ..Default::default()
            },
        });
        assert_eq!(v["solves"].as_array().map(Vec::len), Some(1), "{v}");
        assert_eq!(
            v["error"]["message"], "Domain violation for 'p': 'n2' is not a member of set 's'",
            "{v}"
        );
    }

    #[test]
    fn an_earlier_error_or_a_deferred_predicate_still_runs() {
        for (guard, expected) in [
            ("p(i) and 1/(ord(i)-2)", None),
            ("1/(ord(i)-2) and p(i)", Some("Division by zero")),
            ("p(i) and 1/(ord(i)-3)", Some("Division by zero")),
        ] {
            let v = run(&Job {
                source: format!(
                    "set i /n1*n10/; parameter p(i) /n3 1,n6 2/;
                    variables x(i),z; equation e; e.. z=e=sum(i$({guard}),x(i));
                    model m/all/; solve m using lp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Default::default()
                },
            });
            assert_eq!(v["error"]["message"].as_str(), expected, "{v}");
            if expected.is_none() {
                assert_eq!(
                    v["solves"][0]["columns"].as_array().map(Vec::len),
                    Some(3),
                    "{v}"
                );
            }
        }
    }
}
