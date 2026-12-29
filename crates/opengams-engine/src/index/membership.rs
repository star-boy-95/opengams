//! A relation used as a filter is intersected with its controlling
//! indices. An absent pair is a false predicate, even if the pair is
//! also absent from the parent relation. Scalar reads and writes still
//! have to meet their own domain checks.
use crate::arithmetic::Op;
use crate::ast::{Expr, Id, Label, Reference};
use crate::runtime::{Env, Runtime};
use crate::store::Set;

impl Runtime<'_> {
    /// A subset index remains in scope if its parent changes during a
    /// loop. Follow declared one-dimensional domains, stopping on cycles.
    fn declared_subset<'a>(&'a self, mut index: &'a str, parent: &str) -> bool {
        let parent = self.root(parent);
        for _ in 0..=self.sets.len() {
            let root = self.root(index);
            if root == parent {
                return true;
            }
            let Some([next]) = self.sets.get(root).map(|s| s.domain.as_slice()) else {
                break;
            };
            if next == "*" || next == root {
                break;
            }
            index = next;
        }
        false
    }

    pub(super) fn controlled_membership(
        &self,
        set: &Set,
        r: &Reference,
        key: &[Label],
        env: &Env,
        filter: bool,
    ) -> bool {
        if set.domain.is_empty()
            || r.args.len() != key.len()
            || !r.simple_indices(&self.program.exprs)
        {
            return false;
        }
        let mut start = 0;
        for domain in &set.domain {
            if self.root(domain) == "*" {
                start += 1;
                continue;
            }
            let Some(parent) = self.set(domain) else {
                return false;
            };
            let end = start + parent.dim.max(1);
            let Some(args) = r.args.get(start..end) else {
                return false;
            };
            let controlled = args.iter().any(|&a| {
                matches!(&self.program.exprs[a].expr,Expr::Ref(index) if env.contains_key(&index.name)
                    && (filter && parent.dim>1 || parent.dim==1 && self.declared_subset(&index.name,domain)))
            });
            if !controlled && !parent.elements.contains_key(&key[start..end]) {
                return false;
            }
            start = end;
        }
        start == key.len()
    }

    /// A bare relation and a relation times a finite literal are safe
    /// drivers. Arithmetic that could fail or draw a random number must
    /// still be evaluated at missing records.
    pub(crate) fn tuple_factor(&self, id: Id) -> Option<Id> {
        let finite =
            |id: Id| matches!(self.program.exprs[id].expr,Expr::Number(x) if x.is_finite());
        let atom = match self.program.exprs[id].expr {
            Expr::Binary(Op::Mul | Op::When, a, b) if finite(a) => b,
            Expr::Binary(Op::Mul, a, b) if finite(b) => a,
            Expr::Ref(_) => id,
            _ => return None,
        };
        let Expr::Ref(r) = &self.program.exprs[atom].expr else {
            return None;
        };
        if r.attr.is_empty()
            && r.args.len() > 1
            && r.simple_indices(&self.program.exprs)
            && self
                .set(&r.name)?
                .domain
                .iter()
                .any(|d| self.set(d).is_some_and(|s| s.dim > 1))
        {
            return Some(atom);
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    const SETS: &str = "set i/a,b,c/,j/x,y/,ij(i,j)/a.x,b.y,c.x/,sub(ij)/a.x,c.x/;";

    #[test]
    fn tuple_subsets_intersect_the_cartesian_product() {
        let out = run(&Job {
            source: format!(
                "{SETS}
            parameter p(ij)/a.x 10,b.y 20,c.x 30/,r(i),t(i),v(i,j);
            r(i)=sum(sub(i,j),p(sub)); t(i)=sum(j$sub(i,j),p(i,j));
            v(i,j)=4; v(i,j)=2*sub(i,j);
            scalar n; n=sum((i,j),sub(i,j));"
            ),
            ..Job::default()
        });
        let p = &out["state"]["params"];
        for name in ["r", "t"] {
            assert_eq!(
                p[name]["records"],
                json!([[["a"], 10.], [["c"], 30.]]),
                "{out}"
            );
        }
        assert_eq!(p["n"]["records"], json!([[[], 2.]]), "{out}");
        assert_eq!(
            p["v"]["records"],
            json!([[["a", "x"], 2.], [["c", "x"], 2.]]),
            "{out}"
        );
    }

    #[test]
    fn changing_a_parent_keeps_both_dense_and_sparse_controls() {
        for n in [4, 21] {
            let out = run(&Job {
                source: format!(
                    "set a /i1*i{n}/, i(a)/i1*i{n}/,s(a)/i1*i{n}/;
                scalar k/0/; loop(i$s(i), a('i2')=no; k=k+1;);"
                ),
                ..Job::default()
            });
            assert_eq!(
                out["state"]["params"]["k"]["records"],
                json!([[[], n as f64]]),
                "{out}"
            );
        }
    }

    #[test]
    fn membership_does_not_weaken_scalar_and_literal_checks() {
        for action in [
            "scalar n; n=sum((i,j)$(not sub(i,j)),1);",
            "scalar n; n=sum((i,j),abs(sub(i,j)));",
            "scalar n; n=sum(i$sub('a','y'),1);",
            "sub('a','y')=yes;",
        ] {
            let out = run(&Job {
                source: format!("{SETS} {action}"),
                ..Job::default()
            });
            assert!(
                out["error"]["message"]
                    .as_str()
                    .is_some_and(|s| s.contains("Domain violation")),
                "{action}: {out}"
            );
        }
    }
}
