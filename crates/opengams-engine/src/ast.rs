//! A program owns a flat arena of expressions. Reusing an expression never
//! copies its subtree and dropping an untrusted program cannot recurse.
use crate::arithmetic::Op;
use crate::error::{Diagnostic, Result};
use std::collections::{BTreeMap, HashMap};

pub type Id = usize;
pub type Label = u32;
pub type Key = Vec<Label>;

#[derive(Debug, Default, Clone)]
pub struct Labels {
    pub spelling: Vec<String>,
    pub folded: Vec<String>,
    ids: HashMap<String, Label>,
    external: std::collections::BTreeSet<Label>,
}

impl Labels {
    /// Override keys may identify records without adding new members to
    /// the program's universal set.
    pub fn detached(&mut self, text: &str) -> Label {
        if let Some(id) = self.find(text) {
            return id;
        }
        let id = self.intern(text);
        self.external.insert(id);
        id
    }
    pub fn universe(&self) -> impl Iterator<Item = Label> + '_ {
        (0..self.spelling.len() as Label).filter(|id| !self.external.contains(id))
    }
    pub fn visible(&self) -> std::borrow::Cow<'_, [String]> {
        if self.external.is_empty() {
            std::borrow::Cow::Borrowed(&self.spelling)
        } else {
            std::borrow::Cow::Owned(
                self.universe()
                    .map(|id| self.spelling[id as usize].clone())
                    .collect(),
            )
        }
    }
    pub fn intern(&mut self, text: &str) -> Label {
        let text = text.trim_end();
        let key = text.to_ascii_lowercase();
        if let Some(&id) = self.ids.get(&key) {
            return id;
        }
        let id = self.spelling.len() as Label;
        self.spelling.push(text.into());
        self.folded.push(key.clone());
        self.ids.insert(key, id);
        id
    }
    pub fn key<'a>(&'a self, key: &[Label]) -> Vec<&'a str> {
        key.iter()
            .map(|&i| self.folded[i as usize].as_str())
            .collect()
    }
    pub fn find(&self, text: &str) -> Option<Label> {
        self.ids.get(&text.trim_end().to_ascii_lowercase()).copied()
    }
}

#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct Reference {
    pub line: usize,
    pub name: String,
    pub attr: String,
    pub args: Vec<Id>,
}

impl Reference {
    /// Simple indices do not evaluate an offset expression. Computed
    /// lags can fail even in a term with a zero coefficient.
    pub(crate) fn simple_indices(&self, expressions: &Expressions) -> bool {
        self.args.iter().all(|&id| match &expressions[id].expr {
            Expr::Text(_) => true,
            Expr::Ref(r) => r.args.is_empty() && r.attr.is_empty(),
            _ => false,
        })
    }
}

/// One left-associative run of operators of the same precedence.
/// Each operand still belongs to the ordinary expression arena. Retain
/// the line of every operator so a late arithmetic error can locate it.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct Chain {
    pub first: Id,
    pub links: Vec<Link>,
}

#[derive(Debug, Clone, Copy, serde::Serialize, serde::Deserialize)]
pub struct Link {
    pub op: Op,
    pub right: Id,
    pub line: usize,
}

impl Chain {
    pub fn operands(&self) -> impl DoubleEndedIterator<Item = Id> + '_ {
        std::iter::once(self.first).chain(self.links.iter().map(|link| link.right))
    }

    pub fn logical(&self) -> bool {
        matches!(
            self.links.first().map(|s| s.op),
            Some(Op::And | Op::Or | Op::Xor | Op::Imp | Op::Eqv)
        )
    }

    pub fn product(&self) -> bool {
        matches!(self.links.first().map(|s| s.op), Some(Op::Mul | Op::Div))
    }
}

#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub enum Expr {
    Number(#[serde(with = "plain")] f64),
    Text(String),
    Ref(Reference),
    Call(String, Vec<Id>),
    Tuple(Vec<Id>),
    Neg(Id),
    Not(Id),
    Binary(Op, Id, Id),
    Chain(Chain),
}
/// JSON has no EPS, NA, UNDF and infinity of its own.
mod plain {
    use crate::context::Number;
    use serde::{Deserialize, Deserializer, Serialize, Serializer};
    pub fn serialize<S: Serializer>(x: &f64, out: S) -> Result<S::Ok, S::Error> {
        Number(*x).serialize(out)
    }
    pub fn deserialize<'de, D: Deserializer<'de>>(input: D) -> Result<f64, D::Error> {
        Number::deserialize(input).map(|x| x.0)
    }
}

#[derive(Debug)]
pub struct Node {
    pub line: usize,
    pub expr: Expr,
    height: usize,
}

#[derive(Debug, Default)]
pub struct Expressions(Vec<Node>);

impl std::ops::Index<Id> for Expressions {
    type Output = Node;
    fn index(&self, id: Id) -> &Node {
        &self.0[id]
    }
}

impl Expressions {
    pub(crate) fn nodes(&self) -> impl Iterator<Item = (Id, &Expr)> {
        self.0.iter().enumerate().map(|(id, node)| (id, &node.expr))
    }

    /// Topological order makes variable dependence a single linear pass.
    /// Conditions and the domain of a reduction do not contribute a term.
    pub(crate) fn varying(&self, variable: impl Fn(&str) -> bool) -> Vec<bool> {
        let mut flags = Vec::with_capacity(self.0.len());
        for node in &self.0 {
            let flag = match &node.expr {
                Expr::Ref(r) => r.attr.is_empty() && variable(&r.name),
                Expr::Neg(a) | Expr::Not(a) | Expr::Binary(Op::When, a, _) => flags[*a],
                Expr::Binary(_, a, b) => flags[*a] || flags[*b],
                Expr::Chain(chain) => chain.operands().any(|id| flags[id]),
                Expr::Call(name, args)
                    if matches!(name.as_str(), "sum" | "prod" | "smin" | "smax")
                        && args.len() == 2 =>
                {
                    flags[args[1]]
                }
                Expr::Call(_, args) => args.iter().any(|&a| flags[a]),
                _ => false,
            };
            flags.push(flag);
        }
        flags
    }

    /// Whether an evaluation can draw random numbers. Every call counts
    /// that is not known to be free of them.
    pub(crate) fn draws(&self, id: Id) -> bool {
        match &self[id].expr {
            Expr::Number(_) | Expr::Text(_) => false,
            Expr::Neg(a) | Expr::Not(a) => self.draws(*a),
            Expr::Binary(_, a, b) => self.draws(*a) || self.draws(*b),
            Expr::Chain(chain) => chain.operands().any(|a| self.draws(a)),
            Expr::Ref(Reference { args, .. }) | Expr::Tuple(args) => {
                args.iter().any(|&a| self.draws(a))
            }
            Expr::Call(name, args) => {
                !matches!(
                    name.as_str(),
                    "sum" | "prod" | "smin" | "smax" | "ord" | "card" | "abs" | "sameas"
                ) || args.iter().any(|&a| self.draws(a))
            }
        }
    }

    pub(crate) fn len(&self) -> usize {
        self.0.len()
    }

    /// Forget the expressions of a text that was only looked at.
    pub(crate) fn truncate(&mut self, len: usize) {
        self.0.truncate(len);
    }

    pub fn add(&mut self, line: usize, expr: Expr) -> Result<Id> {
        let height = 1 + match &expr {
            Expr::Neg(x) | Expr::Not(x) => self[*x].height,
            Expr::Binary(_, a, b) => self[*a].height.max(self[*b].height),
            Expr::Chain(chain) => chain.operands().map(|a| self[a].height).max().unwrap_or(0),
            Expr::Ref(Reference { args, .. }) | Expr::Call(_, args) | Expr::Tuple(args) => {
                args.iter().map(|&x| self[x].height).max().unwrap_or(0)
            }
            _ => 0,
        };
        if height > 192 {
            return Err(too_deep(line));
        }
        let id = self.0.len();
        self.0.push(Node { line, expr, height });
        Ok(id)
    }
}
pub const NESTING_ERROR: &str =
    "This statement is nested too deeply. Split it into several statements";

pub fn too_deep(line: usize) -> Diagnostic {
    Diagnostic::gap(line, NESTING_ERROR)
}

#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub enum SymbolKind {
    Set,
    Param,
    Var,
    Eq,
}

impl SymbolKind {
    pub fn name(self) -> &'static str {
        match self {
            Self::Set => "set",
            Self::Param => "parameter",
            Self::Var => "variable",
            Self::Eq => "equation",
        }
    }
}
#[derive(Debug)]
pub struct Record {
    pub(crate) expansion: Option<Box<crate::data::Keys>>,
    pub line: usize,
    pub key: Key,
    /// Set element text, or the field attribute on a variable or equation.
    pub text: String,
    pub value: f64,
}

#[derive(Debug)]
pub struct Declaration {
    pub line: usize,
    pub name: String,
    pub description: String,
    pub domain: Vec<String>,
    pub implicit: Vec<usize>,
    pub kind: SymbolKind,
    pub subtype: String,
    pub data: Option<Vec<Record>>,
}

#[derive(Debug)]
pub struct Equation {
    pub head: Reference,
    pub condition: Option<Id>,
    pub left: Id,
    pub right: Id,
    pub relation: &'static str,
}

#[derive(Debug)]
pub struct ModelSpec {
    pub line: usize,
    pub name: String,
    pub description: String,
    pub data: Option<Vec<ModelEntry>>,
}
#[derive(Debug)]
pub struct ModelEntry {
    pub symbol: String,
    pub negative: bool,
    /// Empty for a plain inclusion or exclusion, otherwise the variables
    /// matched to this equation in source order.
    pub variables: Vec<String>,
}
#[derive(Clone, Debug)]
pub struct Solve {
    pub line: usize,
    pub name: String,
    pub kind: String,
    pub objective: String,
    pub maximize: bool,
}

#[derive(Debug)]
pub enum Loop {
    Domain(Id),
    While(Id),
    Repeat(Id),
    For {
        name: String,
        start: Id,
        end: Id,
        step: Option<Id>,
        down: bool,
    },
}

#[derive(Debug)]
pub enum Control {
    If {
        branches: Vec<(Id, Vec<Statement>)>,
        otherwise: Vec<Statement>,
    },
    Iterate(Loop, Vec<Statement>),
    Jump {
        conditions: Vec<Id>,
        levels: usize,
    },
    Abort {
        conditions: Vec<Id>,
        message: Option<Id>,
        items: Vec<Id>,
        normal: bool,
    },
}

#[derive(Debug, Clone, serde::Serialize)]
pub struct LoadItem {
    pub target: String,
    pub source: String,
    pub op: String,
    pub suffix: String,
    pub domain: Vec<String>,
    pub implicit: Vec<usize>,
}
impl LoadItem {
    pub fn same(name: &str) -> Self {
        Self {
            target: name.into(),
            source: name.into(),
            op: "=".into(),
            suffix: String::new(),
            domain: Vec::new(),
            implicit: Vec::new(),
        }
    }
}

#[derive(Debug)]
pub struct Exchange {
    pub line: usize,
    pub action: String,
    pub filename: String,
    pub condition: Option<Id>,
    pub items: Vec<LoadItem>,
}

#[derive(Debug)]
pub struct FileSpec {
    pub line: usize,
    pub name: String,
    pub description: String,
    pub path: String,
}
#[derive(Debug)]
pub struct Put {
    pub line: usize,
    pub action: String,
    pub conditions: Vec<Id>,
    pub groups: Vec<(String, Vec<PutItem>)>,
    pub utility: Option<Id>,
}
#[derive(Debug)]
pub enum PutItem {
    Newline,
    At(Id),
    Row(Id),
    Value {
        expr: Id,
        width: Option<Id>,
        decimals: Option<Id>,
        justify: String,
    },
}
impl PutItem {
    pub fn expressions(&self) -> [Option<Id>; 3] {
        match self {
            Self::Newline => [None; 3],
            Self::At(x) | Self::Row(x) => [Some(*x), None, None],
            Self::Value {
                expr,
                width,
                decimals,
                ..
            } => [Some(*expr), *width, *decimals],
        }
    }
}

#[derive(Debug)]
pub enum Setting {
    Number(String),
    Text(String),
    Flag,
    Format(Vec<u32>),
    Project { op: String, source: String },
    Match(Vec<Vec<String>>),
}
#[derive(Debug)]
pub enum Statement {
    Embedded(usize),
    Command {
        line: usize,
        command: String,
        check: bool,
        wait: bool,
    },
    Tool {
        line: usize,
        command: String,
        check: bool,
    },
    Put(Put),
    Files(usize, Vec<FileSpec>),
    Acronyms(usize, Vec<String>),
    Functions(usize),
    Exchange(Exchange),
    Compile(usize, usize),
    Control(usize, Control),
    Define(Equation),
    Models(Vec<ModelSpec>),
    Options(usize, Vec<(String, Setting)>),
    Solve(Solve),
    Declare(Vec<Declaration>),
    Alias(usize, Vec<Vec<String>>),
    Assign {
        target: Reference,
        condition: Option<Id>,
        value: Id,
    },
    Display {
        line: usize,
        condition: Option<Id>,
        items: Vec<Id>,
    },
}

impl Statement {
    pub fn line(&self) -> usize {
        match self {
            Self::Put(s) => s.line,
            Self::Embedded(line) => *line,
            Self::Command { line, .. } | Self::Tool { line, .. } => *line,
            Self::Functions(line)
            | Self::Acronyms(line, _)
            | Self::Files(line, _)
            | Self::Control(line, _)
            | Self::Compile(line, _)
            | Self::Options(line, _)
            | Self::Alias(line, _)
            | Self::Display { line, .. } => *line,
            Self::Define(e) => e.head.line,
            Self::Models(v) => v.first().map_or(0, |m| m.line),
            Self::Declare(v) => v.first().map_or(0, |d| d.line),
            Self::Assign { target, .. } => target.line,
            Self::Solve(s) => s.line,
            Self::Exchange(s) => s.line,
        }
    }
}

#[derive(Debug, Default)]
pub struct Program {
    /// What earlier programs of the same caller left.
    pub start: crate::context::Start,
    pub labels: Labels,
    pub acronyms: Vec<String>,
    pub names: BTreeMap<String, String>,
    pub files: std::collections::BTreeSet<String>,
    pub exprs: Expressions,
    pub statements: Vec<Statement>,
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn label_identity_is_ascii_only() {
        let mut labels = Labels::default();
        for word in ["z", "A", "a ", "Ä", "ä"] {
            labels.intern(word);
        }
        assert_eq!(labels.spelling, ["z", "A", "Ä", "ä"]);
        assert_eq!(labels.key(&[0, 1, 3]), ["z", "a", "ä"]);
    }
}
