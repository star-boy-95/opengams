//! Compare resolved table reads and ordinary expression evaluation in model generation.
use super::*;
use crate::index::reads::records;
use crate::{Job, Options, Output, algebra, parser, run, source};

#[test]
fn resolved_keys_and_fallbacks_emit_the_same_instructions() {
    let job = Job {
        source: "set i /a,b,c,d,e/, s(i) /a,c/; alias(i,j);
            parameter p(i,i) /a.a 2, a.c 3, b.a eps, c.a -4/;
            scalar w /2/; variables z,x(i); equation e;
            x.l('b')=2; x.l('d')=1;
            e.. z=e=sum((j,s), (p(j,s) + p('a',s)*w + p(j-1,s) + p(j-w,s))*sqr(x(j)))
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
        assert_eq!(b.reads.len(), 9);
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
