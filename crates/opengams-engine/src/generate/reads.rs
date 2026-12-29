//! Resolve parameter references against this generation's immutable store.
//! Unsupported keys and failed membership checks go back through eval so the
//! original diagnostic, source mode and singleton handling stay in force.
use super::{Env, Expr, Label, Reference, Runtime};
use crate::store::{Parameter, Set};

pub(super) struct Read<'a> {
    source: &'a Parameter,
    parts: Vec<Part<'a>>,
}

enum Part<'a> {
    Literal(Label),
    Index(&'a str, Option<&'a Set>),
}

impl<'a> Read<'a> {
    pub(super) fn resolve(rt: &'a Runtime<'_>, r: &'a Reference) -> Option<Self> {
        let source = rt.params.get(&r.name)?;
        if !r.attr.is_empty()
            || source.domain.len() != r.args.len()
            || r.args.len() > 20
            || rt.models.list.contains_key(&r.name)
            || rt.field(&r.name).is_some()
            || rt.set(&r.name).is_some()
            || r.args.is_empty() && rt.program.acronyms.contains(&r.name)
        {
            return None;
        }
        let mut parts = Vec::with_capacity(r.args.len());
        for (&id, name) in r.args.iter().zip(&source.domain) {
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
        Some(Self { source, parts })
    }

    pub(super) fn value(&self, env: &Env) -> Option<f64> {
        let mut key = [0; 20];
        for (slot, part) in key.iter_mut().zip(&self.parts) {
            *slot = match *part {
                Part::Literal(label) => label,
                Part::Index(name, domain) => {
                    let &[label] = env.get(name)?.as_slice() else {
                        return None;
                    };
                    if domain.is_some_and(|s| !s.elements.contains_key(&[label][..])) {
                        return None;
                    }
                    label
                }
            };
        }
        Some(self.source.get(&key[..self.parts.len()]))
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
            source: "set i /a,b,c/, s(i) /a,c/; alias(i,j);
                parameter p(i,i) /a.a 2, a.c 3, b.a eps, c.a -4/;
                scalar w /2/; variables z,x(i); equation e;
                e.. z=e=sum((j,s), (p(j,s) + p('a',s)*w + p(j-1,s))*sqr(x(j)));
                model m/all/;"
                .into(),
            ..Job::default()
        };
        let src = source::preprocess(&job).unwrap();
        let program = parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        let e = rt.models.definitions["e"];
        let evaluate = |resolve| {
            let mut b = Builder {
                varying: program.exprs.varying(|name| rt.vars.contains_key(name)),
                ..Builder::default()
            };
            if resolve {
                b.prepare(&rt, e).unwrap();
                assert_eq!(b.reads.len(), 3);
            }
            let mut ops = Vec::new();
            b.expr(&rt, e.right, &Env::new(), &mut ops).unwrap();
            let (_, folded) = algebra::fold_sums(&ops, e.head.line, &b.sums).unwrap();
            let keys = b.p.cols.into_iter().map(|c| c.key).collect::<Vec<_>>();
            (ops, folded, b.sums, keys, b.instructions)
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
}
