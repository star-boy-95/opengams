//! Small tests and steps that several walks share.
use crate::ast::Label;
use crate::index::Domain;
use crate::runtime::{Env, Runtime};

// Bypassing the lookup must not suppress a domain violation. A subset
// need not have the same declaration name as its parent. In that case
// test actual membership once when building the plan.
pub(crate) fn compatible(rt: &Runtime<'_>, arg: &str, domain: &str, env: &Env) -> bool {
    if rt.root(domain) == "*" || rt.root(arg) == rt.root(domain) {
        return true;
    }
    let Some(parent) = rt.set(domain) else {
        return false;
    };
    if parent.dim != 1 {
        return false;
    }
    if let Some(key) = env.get(arg) {
        return parent.contains(key);
    }
    rt.set(arg).is_some_and(|s| s.within(parent))
}

impl Domain {
    /// The size of the Cartesian product.
    pub(crate) fn visits(&self, rt: &Runtime<'_>) -> usize {
        self.axes.iter().fold(1, |count: usize, axis| {
            count.saturating_mul(rt.set(axis).map_or(0, |s| s.elements.len()))
        })
    }
    pub(crate) fn bind_tuple(
        &self,
        rt: &Runtime<'_>,
        pos: usize,
        tuple: &[Label],
        frame: &mut Env,
    ) -> bool {
        for (axis, &x) in self.axes[pos..].iter().zip(tuple) {
            if !rt.set(axis).is_some_and(|s| s.contains(&[x])) {
                return false;
            }
            let Some(slot) = frame.get_mut(axis) else {
                return false;
            };
            slot.clear();
            slot.push(x);
        }
        true
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn disjoint_filters_keep_axis_order_and_support_nested_subsets() {
        let src = "set i/i1*i100/,a(i)/i2,i4/, t(i)/i3/,link(i,i)/i4.i3,i2.i4,i1.i5/;alias(i,j,k);parameter p(i,i,i);p(link(a(i),j),t(k))=ord(i)+ord(j)+ord(k);scalar n; n=sum((i,sameas(i,j)),1);";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["params"]["p"]["records"],
            json!([[["i2", "i4", "i3"], 9.], [["i4", "i3", "i3"], 10.]]),
            "{out}"
        );
        assert_eq!(out["state"]["params"]["n"]["records"], json!([[[], 100.]]));
    }
    #[test]
    fn a_sparse_product_can_exceed_the_dense_limit() {
        let src = "set i /i1*i200/,arc(i,i,i) /i1.i1.i3,i2.i4.i1/,t(i)/i1/;alias(i,j,k,l);scalar n;n=sum((arc(i,j,k),t(l)),ord(i));";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["params"]["n"]["records"],
            json!([[[], 3.]]),
            "{out}"
        );
    }
    #[test]
    fn invalid_membership_is_not_masked_by_a_later_filter() {
        let src = "set i/i1*i10/,t(i)/i3/,bad(t)/i3/,a(i)/i8/;alias(i,j);scalar n;n=sum((bad(i),a(j)),1);";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert!(
            out["error"]["message"]
                .as_str()
                .is_some_and(|e| e.contains("Domain violation")),
            "{out}"
        );
    }
}
