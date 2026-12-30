//! Two copies of the same expression can occupy different tape slots.
//! Collect their coefficients for the sole purpose of detecting a loss.
//! Never identify their written values or skip either operand check.
use super::{Action, Atoms, Kernel, Poly, Program};
use std::collections::{BTreeMap, HashMap};
use std::mem::{Discriminant, discriminant};

#[derive(PartialEq, Eq, Hash)]
enum Shape {
    Number(u64),
    Sum(u64, Vec<(usize, u64)>),
    Apply(Discriminant<Kernel>, u8, u64, usize, Option<usize>),
}

#[derive(Default)]
pub(super) struct Repeated(BTreeMap<usize, usize>);

impl Repeated {
    fn slot(&self, i: usize) -> usize {
        self.0.get(&i).copied().unwrap_or(i)
    }

    pub(super) fn key(&self, [a, b]: [usize; 2]) -> [usize; 2] {
        let (a, b) = (self.slot(a), self.slot(b));
        [a.min(b), a.max(b)]
    }

    pub(super) fn totals(&self, p: &Poly) -> Option<Poly> {
        let mut totals = Poly::default();
        for (&key, coefficient) in &p.terms {
            totals.add(self.key(key), coefficient.scale(1.)?)?;
        }
        Some(totals)
    }
}

impl Atoms {
    pub(super) fn repeats(&self, t: &Program, budget: &mut usize) -> Option<Option<Repeated>> {
        if self.pending.len() < 2 {
            return Some(None);
        }
        let mut first = HashMap::new();
        let mut names = Repeated::default();
        for &i in self.inputs.keys() {
            *budget = budget.checked_sub(1)?;
            let shape = match t.actions[i] {
                Action::Input => continue,
                Action::Constant(c) => Shape::Number(c.to_bits()),
                Action::Sum {
                    start,
                    end,
                    constant,
                } => {
                    *budget = budget.checked_sub(end - start)?;
                    let terms = t.terms[start..end]
                        .iter()
                        .map(|&(j, c)| (names.slot(j), c.to_bits()))
                        .collect();
                    Shape::Sum(constant.to_bits(), terms)
                }
                Action::Apply(k, a, b) => {
                    // A square can also be spelled as an explicit
                    // product or a power. Its copies can cancel.
                    let (k, b) = match k {
                        Kernel::Square | Kernel::FixedPow(2.) => (Kernel::Mul, Some(a)),
                        _ => (k, b),
                    };
                    let (flag, parameter) = match k {
                        Kernel::FixedPow(c) | Kernel::SignPow(c) => (0, c.to_bits()),
                        Kernel::Smooth(kind, s) => (kind as u8, s.to_bits()),
                        Kernel::SmoothMin(sine, mu) => (u8::from(sine), mu.to_bits()),
                        _ => (0, 0),
                    };
                    let mut a = names.slot(a);
                    let mut b = b.map(|j| names.slot(j));
                    if k == Kernel::Mul
                        && let Some(right) = &mut b
                        && a > *right
                    {
                        std::mem::swap(&mut a, right);
                    }
                    Shape::Apply(discriminant(&k), flag, parameter, a, b)
                }
            };
            let representative = *first.entry(shape).or_insert(i);
            if representative != i {
                names.0.insert(i, representative);
            }
        }
        Some((!names.0.is_empty()).then_some(names))
    }
}
