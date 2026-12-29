//! Render an equation from the generated coefficients or folded postfix
//! program. The traversal and output are linear even for long sums.
use crate::algebra::Step;
use crate::arithmetic::{Op, general, repr};
use crate::generate::Row;
use std::fmt::Write as _;

pub(super) fn equation(row: &Row, variables: &[String]) -> String {
    let Some(affine) = &row.affine else {
        let text =
            expression(&row.folded, variables).unwrap_or_else(|| "<nonlinear expression>".into());
        return format!("{text} ={}= 0", row.sense);
    };
    let mut text = String::new();
    let mut terms = affine.ordered();
    for (j, a) in terms.by_ref().take(12) {
        if text.is_empty() {
            if a < 0. {
                text.push('-');
            }
        } else {
            text.push_str(if a < 0. { " - " } else { " + " });
        }
        if (a.abs() - 1.).abs() >= 1e-12 {
            text.push_str(&general(a.abs()));
            text.push('*');
        }
        text.push_str(&variables[j]);
    }
    let rest = terms.count();
    if rest != 0 {
        let _ = write!(text, " + ... ({rest} more terms)");
    }
    if text.is_empty() {
        text.push('0');
    }
    let rhs = if row.rhs.abs() < 1e-15 { 0. } else { row.rhs };
    let _ = write!(text, " ={}= {}", row.sense, general(rhs));
    text
}

#[derive(Clone, Copy)]
enum Part {
    Node(usize, bool),
    Text(&'static str),
}

fn expression(steps: &[Step], variables: &[String]) -> Option<String> {
    use Part::{Node, Text};
    // Record the indices of an operation's arguments once. Write delimiters
    // directly to a single buffer instead of copying each growing sub-tree.
    let mut inputs = Vec::with_capacity(steps.len());
    let mut values = Vec::new();
    for (i, &step) in steps.iter().enumerate() {
        let mut args = [0; 3];
        let count = match step {
            Step::Number(_) | Step::Column(_) => 0,
            Step::Absent(_) => return None,
            Step::Neg | Step::Function(_) => 1,
            Step::Binary(_) | Step::Extremum(_) => 2,
            Step::SmoothMin(_) => 3,
        };
        for j in (0..count).rev() {
            args[j] = values.pop()?;
        }
        inputs.push(args);
        values.push(i);
    }
    let [root] = values.as_slice() else {
        return None;
    };
    let mut work = vec![Node(*root, false)];
    let mut text = String::new();
    while let Some(part) = work.pop() {
        let (i, flatten) = match part {
            Text(s) => {
                text.push_str(s);
                continue;
            }
            Node(i, sum) => (i, sum),
        };
        let [a, b, c] = inputs[i];
        match steps[i] {
            Step::Number(x) => text.push_str(&repr(x)),
            Step::Column(j) => text.push_str(variables.get(j)?),
            Step::Absent(_) => return None,
            Step::Neg => {
                text.push_str("(-");
                work.extend([Text(")"), Node(a, false)]);
            }
            Step::Function(name) => {
                text.push_str(name);
                text.push('(');
                work.extend([Text(")"), Node(a, false)]);
            }
            Step::SmoothMin(sin) => {
                text.push_str(if sin { "ncpvusin(" } else { "ncpvupow(" });
                work.extend([
                    Text(")"),
                    Node(c, false),
                    Text(", "),
                    Node(b, false),
                    Text(", "),
                    Node(a, false),
                ]);
            }
            Step::Extremum(_)
            | Step::Binary(Op::SignPow | Op::Atan2 | Op::Binomial | Op::Data(_) | Op::Smooth(_)) => {
                let name = match steps[i] {
                    Step::Binary(op) => op.text(),
                    Step::Extremum(true) => "min",
                    _ => "max",
                };
                text.push_str(name);
                text.push('(');
                work.extend([Text(")"), Node(b, false), Text(", "), Node(a, false)]);
            }
            Step::Binary(op) => {
                let sum = op == Op::Add;
                if !sum || !flatten {
                    text.push('(');
                    work.push(Text(")"));
                }
                work.extend([
                    Node(b, sum),
                    Text(" "),
                    Text(op.text()),
                    Text(" "),
                    Node(a, sum),
                ]);
            }
        }
    }
    Some(text)
}
