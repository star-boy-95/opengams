//! A program can start from what an earlier one left. The caller keeps the
//! symbols and hands them back with a second block, which only this module
//! reads: the definitions of the equations, the random stream and what
//! else a program can notice of the ones before. The engine keeps nothing.
use crate::arithmetic::{number, read_number};
use crate::ast::*;
use crate::error::{Diagnostic, Result};
use crate::fields::{Fields, NAMES};
use crate::model::{Model, Pair};
use crate::runtime::Runtime;
use crate::source::Mode;
use crate::store::{Parameter, Set};
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use std::collections::{BTreeMap, BTreeSet, HashMap};

/// A number as the results show it: EPS, NA, UNDF and infinities by name.
#[derive(Clone, Copy, Debug)]
pub(crate) struct Number(pub f64);
impl Serialize for Number {
    fn serialize<S: Serializer>(&self, out: S) -> std::result::Result<S::Ok, S::Error> {
        number(self.0).serialize(out)
    }
}
impl<'de> Deserialize<'de> for Number {
    fn deserialize<D: Deserializer<'de>>(input: D) -> std::result::Result<Self, D::Error> {
        let value = serde_json::Value::deserialize(input)?;
        read_number(&value)
            .map(Self)
            .ok_or_else(|| serde::de::Error::custom(format!("{value} is not a number")))
    }
}

type Records = Vec<(Vec<String>, Number)>;

#[derive(Debug, Deserialize)]
struct SetData {
    description: String,
    domain: Vec<String>,
    singleton: bool,
    unordered: bool,
    records: Vec<(Vec<String>, String)>,
}
#[derive(Debug, Deserialize)]
struct ParameterData {
    description: String,
    domain: Vec<String>,
    records: Records,
}
#[derive(Debug, Deserialize)]
struct FieldData {
    description: String,
    domain: Vec<String>,
    #[serde(rename = "type")]
    kind: String,
    defaults: [Number; 5],
    level: Records,
    marginal: Records,
    lower: Records,
    upper: Records,
    scale: Records,
}
#[derive(Debug, Deserialize)]
struct ModelData {
    description: String,
    equations: Vec<String>,
    excluded: Vec<String>,
    /// By equation: whether it is flipped, and its variables.
    pairs: BTreeMap<String, (bool, Vec<String>)>,
    options: BTreeMap<String, Number>,
    results: BTreeMap<String, Number>,
}

/// The caller's view of the state. Every list is in the order of declaration.
#[derive(Debug, Deserialize)]
pub struct Context {
    pub(crate) labels: Vec<String>,
    pub(crate) acronyms: Vec<String>,
    aliases: Vec<(String, String)>,
    sets: Vec<(String, SetData)>,
    params: Vec<(String, ParameterData)>,
    vars: Vec<(String, FieldData)>,
    eqs: Vec<(String, FieldData)>,
    models: Vec<(String, ModelData)>,
    options: BTreeMap<String, Number>,
    solvers: BTreeMap<String, String>,
    formats: BTreeMap<String, Vec<u32>>,
    /// Parameters that already have the caller's values instead of the program's.
    pub(crate) overridden: BTreeSet<String>,
    carry: Option<Carry>,
}

impl Context {
    /// Whether an earlier program ran. Otherwise the caller only gave data.
    pub(crate) fn goes_on(&self) -> bool {
        self.carry.is_some()
    }
    /// Everything that an earlier program declared.
    pub(crate) fn names(&self) -> BTreeSet<String> {
        let files = self.carry.iter().flat_map(|c| c.put.names());
        (self.sets.iter().map(|x| &x.0))
            .chain(self.params.iter().map(|x| &x.0))
            .chain(self.vars.iter().chain(&self.eqs).map(|x| &x.0))
            .chain(self.models.iter().map(|x| &x.0))
            .chain(self.aliases.iter().map(|x| &x.0))
            .chain(&self.acronyms)
            .chain(files)
            .cloned()
            .collect()
    }
}

#[derive(Debug, Serialize, Deserialize)]
struct Definition {
    head: Reference,
    condition: Option<Id>,
    left: Id,
    right: Id,
    relation: String,
}
#[derive(Debug, Default, Serialize, Deserialize)]
struct SetNote {
    dim: usize,
    stated: Option<usize>,
}
#[derive(Debug, Default, Serialize, Deserialize)]
struct ParameterNote {
    given: bool,
    scalar: bool,
    inferred: bool,
}
#[derive(Debug, Default, Serialize, Deserialize)]
struct ModelNote {
    defined: bool,
    results: BTreeMap<String, Number>,
}
/// What the caller cannot see and hands back unread.
#[derive(Debug, Default, Serialize, Deserialize)]
struct Carry {
    expressions: Vec<(usize, Expr)>,
    equations: Vec<Definition>,
    sets: BTreeMap<String, SetNote>,
    params: BTreeMap<String, ParameterNote>,
    fields: BTreeMap<String, crate::fields::Note>,
    models: BTreeMap<String, ModelNote>,
    implicit: BTreeMap<String, Vec<usize>>,
    given: BTreeSet<String>,
    external: BTreeSet<String>,
    notices: BTreeSet<String>,
    passes: usize,
    errorlevel: i32,
    system: crate::runtime::SystemNote,
    put: crate::put::Note,
}

/// What the text of a later program can refer to.
#[derive(Debug, Default)]
pub struct Start {
    pub(crate) declarations: Vec<Declaration>,
    pub(crate) scalars: BTreeSet<String>,
    pub(crate) equations: Vec<Equation>,
    pub(crate) aliases: Vec<(String, String)>,
    pub(crate) files: Vec<String>,
    pub(crate) models: Vec<String>,
    pub(crate) given: BTreeSet<String>,
    pub(crate) populated: BTreeSet<String>,
    pub(crate) external: BTreeSet<String>,
}

fn broken(what: impl std::fmt::Display) -> Diagnostic {
    Diagnostic::eval(
        0,
        format!("The state of the earlier program is damaged: {what}"),
    )
}

impl Expr {
    fn children(&mut self) -> Vec<&mut Id> {
        match self {
            Expr::Number(_) | Expr::Text(_) => Vec::new(),
            Expr::Ref(Reference { args, .. }) | Expr::Call(_, args) | Expr::Tuple(args) => {
                args.iter_mut().collect()
            }
            Expr::Neg(a) | Expr::Not(a) => vec![a],
            Expr::Binary(_, a, b) => vec![a, b],
            Expr::Chain(chain) => std::iter::once(&mut chain.first)
                .chain(chain.links.iter_mut().map(|link| &mut link.right))
                .collect(),
        }
    }
}

impl Definition {
    fn roots(&mut self) -> impl Iterator<Item = &mut Id> {
        self.head
            .args
            .iter_mut()
            .chain(&mut self.condition)
            .chain([&mut self.left, &mut self.right])
    }
}

/// The definitions with the expressions they use, numbered from zero.
/// A subtree always comes before the expression that contains it.
fn definitions<'a>(
    program: &Program,
    equations: impl Iterator<Item = &'a Equation>,
) -> (Vec<(usize, Expr)>, Vec<Definition>) {
    let mut out: Vec<Definition> = equations
        .map(|e| Definition {
            head: e.head.clone(),
            condition: e.condition,
            left: e.left,
            right: e.right,
            relation: e.relation.into(),
        })
        .collect();
    let mut used = BTreeSet::new();
    let mut todo: Vec<Id> = out
        .iter_mut()
        .flat_map(|d| d.roots().map(|id| *id))
        .collect();
    while let Some(id) = todo.pop() {
        if used.insert(id) {
            todo.extend(
                program.exprs[id]
                    .expr
                    .clone()
                    .children()
                    .into_iter()
                    .map(|id| *id),
            );
        }
    }
    let place: HashMap<Id, Id> = used.iter().enumerate().map(|(n, &id)| (id, n)).collect();
    let expressions = used
        .iter()
        .map(|&id| {
            let node = &program.exprs[id];
            let mut expr = node.expr.clone();
            for child in expr.children() {
                *child = place[child];
            }
            (node.line, expr)
        })
        .collect();
    for id in out.iter_mut().flat_map(Definition::roots) {
        *id = place[id];
    }
    (expressions, out)
}

impl Program {
    /// Make the symbols and equations of the earlier programs known.
    pub(crate) fn start_from(&mut self, context: &Context) -> Result<()> {
        let mut start = Start {
            aliases: context.aliases.clone(),
            ..Start::default()
        };
        let none = Carry::default();
        let carry = context.carry.as_ref().unwrap_or(&none);
        let mut declare = |name: &String, kind, domain: &[String]| {
            start.declarations.push(Declaration {
                line: usize::MAX,
                name: name.clone(),
                description: String::new(),
                domain: domain.to_vec(),
                implicit: carry.implicit.get(name).cloned().unwrap_or_default(),
                kind,
                subtype: String::new(),
                data: None,
            });
        };
        for (name, s) in &context.sets {
            let open = s.records.first().map_or(0, |(key, _)| key.len());
            if s.domain.is_empty() {
                declare(name, SymbolKind::Set, &vec!["*".into(); open]);
            } else {
                declare(name, SymbolKind::Set, &s.domain);
            }
        }
        for (name, p) in &context.params {
            declare(name, SymbolKind::Param, &p.domain);
        }
        for (kind, table) in [
            (SymbolKind::Var, &context.vars),
            (SymbolKind::Eq, &context.eqs),
        ] {
            for (name, f) in table {
                declare(name, kind, &f.domain);
            }
        }
        start.given.clone_from(&carry.given);
        for (name, s) in &context.sets {
            if !s.records.is_empty() {
                start.given.insert(name.clone());
                start.populated.insert(name.clone());
            }
        }
        for (name, p) in &context.params {
            let note = carry.params.get(name);
            if !p.records.is_empty() {
                start.populated.insert(name.clone());
            }
            if !p.records.is_empty() || note.is_some_and(|n| n.given) {
                start.given.insert(name.clone());
            }
            if p.domain.is_empty() && (!p.records.is_empty() || note.is_some_and(|n| n.scalar)) {
                start.scalars.insert(name.clone());
            }
        }
        for (name, f) in context.vars.iter().chain(&context.eqs) {
            start.given.insert(name.clone());
            if [&f.level, &f.marginal, &f.lower, &f.upper, &f.scale]
                .iter()
                .any(|r| !r.is_empty())
            {
                start.populated.insert(name.clone());
            }
            if f.domain.is_empty() && carry.fields.get(name).is_some_and(|n| n.scalar) {
                start.scalars.insert(name.clone());
            }
        }
        start.external.clone_from(&carry.external);
        start.models = context.models.iter().map(|(n, _)| n.clone()).collect();
        start.files = carry.put.names().cloned().collect();
        let base = self.exprs.len();
        for (n, (line, expr)) in carry.expressions.iter().enumerate() {
            let mut expr = expr.clone();
            for child in expr.children() {
                if *child >= n {
                    return Err(broken("an expression contains itself"));
                }
                *child += base;
            }
            self.exprs.add(*line, expr)?;
        }
        for d in &carry.equations {
            let name = &d.head.name;
            // The caller may have removed the equation.
            if !context.eqs.iter().any(|(eq, _)| eq == name) {
                continue;
            }
            let mut d = Definition {
                head: d.head.clone(),
                relation: d.relation.clone(),
                ..*d
            };
            for id in d.roots() {
                if *id >= carry.expressions.len() {
                    return Err(broken(format!("equation '{name}' is incomplete")));
                }
                *id += base;
            }
            let relation = ["e", "l", "g", "n"].into_iter().find(|r| *r == d.relation);
            start.equations.push(Equation {
                head: d.head,
                condition: d.condition,
                left: d.left,
                right: d.right,
                relation: relation.ok_or_else(|| broken("unknown relation"))?,
            });
        }
        self.start = start;
        Ok(())
    }
}

impl<'a> Runtime<'a> {
    fn key_of(&self, name: &str, dim: usize, key: &[String]) -> Result<Key> {
        if key.len() != dim {
            return Err(Diagnostic::eval(
                0,
                format!(
                    "A record of '{name}' has {} labels instead of {dim}",
                    key.len()
                ),
            ));
        }
        key.iter()
            .map(|label| {
                self.labels
                    .find(label)
                    .ok_or_else(|| broken(format!("label '{label}' of '{name}' is missing")))
            })
            .collect()
    }

    fn numbers(&self, name: &str, dim: usize, records: &Records) -> Result<BTreeMap<Key, f64>> {
        records
            .iter()
            .map(|(key, x)| Ok((self.key_of(name, dim, key)?, x.0)))
            .collect()
    }

    /// Enter the state that the earlier programs left.
    pub(crate) fn resume(&mut self, context: &Context) -> Result<()> {
        let none = Carry::default();
        let carry = context.carry.as_ref().unwrap_or(&none);
        for (name, data) in &context.sets {
            let note = carry.sets.get(name);
            let mut set = Set {
                description: data.description.clone(),
                domain: data.domain.clone(),
                singleton: data.singleton,
                unordered: data.unordered,
                stated_dim: note.and_then(|n| n.stated),
                ..Set::default()
            };
            set.dim = match (data.records.first(), note) {
                (Some((key, _)), _) => key.len(),
                (None, Some(note)) => note.dim,
                (None, None) => self.dimension(&data.domain).max(1),
            };
            for (key, text) in &data.records {
                set.elements
                    .insert(self.key_of(name, set.dim, key)?, text.clone());
            }
            self.sets.insert(name.clone(), set);
        }
        for (name, root) in &context.aliases {
            self.aliases.insert(name.clone(), root.clone());
        }
        for (name, data) in &context.params {
            let note = carry.params.get(name);
            let mut p = Parameter {
                description: data.description.clone(),
                domain: data.domain.clone(),
                ..Parameter::default()
            };
            p.replace(self.numbers(name, self.dimension(&data.domain), &data.records)?);
            p.given = !p.values.is_empty() || note.is_some_and(|n| n.given);
            p.scalar =
                data.domain.is_empty() && note.map_or_else(|| !p.values.is_empty(), |n| n.scalar);
            p.inferred = note.is_some_and(|n| n.inferred);
            self.params.insert(name.clone(), p);
        }
        for (equation, table) in [(false, &context.vars), (true, &context.eqs)] {
            for (name, data) in table {
                let dim = self.dimension(&data.domain);
                let mut values: [BTreeMap<Key, f64>; NAMES.len()] = Default::default();
                let records = [
                    &data.level,
                    &data.marginal,
                    &data.lower,
                    &data.upper,
                    &data.scale,
                ];
                for (out, records) in values.iter_mut().zip(records) {
                    *out = self.numbers(name, dim, records)?;
                }
                let key = |key: &[String]| self.key_of(name, dim, key);
                let mut fields = Fields::resume(
                    equation,
                    &data.kind,
                    data.defaults.map(|x| x.0),
                    values,
                    carry.fields.get(name),
                    &key,
                )?;
                fields.description.clone_from(&data.description);
                fields.domain.clone_from(&data.domain);
                let table = if equation {
                    &mut self.eqs
                } else {
                    &mut self.vars
                };
                table.insert(name.clone(), fields);
            }
        }
        for (name, data) in &context.models {
            let note = carry.models.get(name);
            let plain = |map: &BTreeMap<String, Number>| -> BTreeMap<String, f64> {
                map.iter().map(|(k, x)| (k.clone(), x.0)).collect()
            };
            let mut results = plain(&data.results);
            results.extend(note.map(|n| plain(&n.results)).unwrap_or_default());
            self.models.list.insert(
                name.clone(),
                Model {
                    description: data.description.clone(),
                    equations: data.equations.clone(),
                    excluded: data.excluded.clone(),
                    pairs: data
                        .pairs
                        .iter()
                        .map(|(eq, (flipped, variables))| {
                            let pair = Pair {
                                flipped: *flipped,
                                variables: variables.clone(),
                            };
                            (eq.clone(), pair)
                        })
                        .collect(),
                    options: plain(&data.options),
                    results,
                    defined: note.is_none_or(|n| n.defined),
                },
            );
        }
        self.models.order = context.eqs.iter().map(|(name, _)| name.clone()).collect();
        for e in &self.program.start.equations {
            self.models.definitions.insert(e.head.name.clone(), e);
        }
        self.settings
            .extend(context.options.iter().map(|(k, x)| (k.clone(), x.0)));
        self.solver_names.clone_from(&context.solvers);
        self.formats.clone_from(&context.formats);
        for (name, positions) in &carry.implicit {
            self.implicit.insert(name.clone(), positions.clone());
        }
        self.notices.extend(carry.notices.iter().cloned());
        self.passes = carry.passes;
        self.errorlevel.set(carry.errorlevel);
        self.system.resume(&carry.system)?;
        self.put.resume(&carry.put)
    }

    /// The part of the state that the snapshot lacks.
    pub(crate) fn carry(&self) -> serde_json::Value {
        let (expressions, equations) =
            definitions(self.program, self.models.definitions.values().copied());
        let mut external = self.program.start.external.clone();
        for stmt in &self.program.statements {
            if let Statement::Declare(items) = stmt {
                external.extend(
                    items
                        .iter()
                        .filter(|d| self.source.modes(d.line).has(Mode::ExternalInput))
                        .map(|d| d.name.clone()),
                );
            }
        }
        let carry = Carry {
            expressions,
            equations,
            sets: self
                .sets
                .iter()
                .map(|(name, s)| {
                    let note = SetNote {
                        dim: s.dim,
                        stated: s.stated_dim,
                    };
                    (name.clone(), note)
                })
                .collect(),
            params: self
                .params
                .iter()
                .map(|(name, p)| {
                    let note = ParameterNote {
                        given: p.given,
                        scalar: p.scalar,
                        inferred: p.inferred,
                    };
                    (name.clone(), note)
                })
                .collect(),
            fields: self
                .vars
                .iter()
                .chain(self.eqs.iter())
                .map(|(name, f)| (name.clone(), f.note(&self.labels)))
                .collect(),
            models: self
                .models
                .list
                .iter()
                .map(|(name, m)| {
                    let hidden = m.results.iter().filter(|(k, _)| Model::hidden(k));
                    let note = ModelNote {
                        defined: m.defined,
                        results: hidden.map(|(k, &x)| (k.clone(), Number(x))).collect(),
                    };
                    (name.clone(), note)
                })
                .collect(),
            implicit: self
                .implicit
                .iter()
                .map(|(name, positions)| (name.clone(), positions.clone()))
                .collect(),
            given: self.given.clone(),
            external,
            notices: self.notices.iter().cloned().collect(),
            passes: self.passes,
            errorlevel: self.errorlevel.get(),
            system: self.system.note(),
            put: self.put.note(),
        };
        serde_json::json!(carry)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, Output, run};
    use serde_json::{Map, Value, json};

    /// What a caller hands back after a run.
    fn context(out: &Value) -> Value {
        let state = &out["state"];
        let listed = |table: &str| -> Value {
            let names = state["order"][table].as_array().unwrap().iter();
            names
                .map(|name| {
                    let mut item = state[table][name.as_str().unwrap()].clone();
                    if table == "models" {
                        item["pairs"] = json!({});
                    }
                    json!([name, item])
                })
                .collect()
        };
        let mut all: Map<String, Value> = ["aliases", "sets", "params", "vars", "eqs", "models"]
            .into_iter()
            .map(|table| (table.into(), listed(table)))
            .collect();
        for name in ["labels", "acronyms", "options", "solvers", "formats"] {
            all.insert(name.into(), state[name].clone());
        }
        all.insert("overridden".into(), json!([]));
        all.insert("carry".into(), out["carry"].clone());
        Value::Object(all)
    }

    fn after(source: &str, start: Option<Value>) -> Value {
        run(&Job {
            source: source.into(),
            options: Options {
                output: Output::Detailed,
                context: start.map(|c| serde_json::from_value(c).unwrap()),
                ..Options::default()
            },
        })
    }

    #[test]
    fn a_failed_model_statement_declares_none_of_its_models() {
        let first = after(
            "variable z; equations e, f; e.. z =e= 1; f.. z =g= 0; model m /e/;",
            None,
        );
        let out = after("models n /f/, m /f/;", Some(context(&first)));
        assert!(out["error"].is_object(), "{out}");
        let models = out["state"]["models"].as_object().unwrap();
        assert_eq!(models.keys().collect::<Vec<_>>(), ["m"]);
        assert_eq!(models["m"]["equations"], json!(["e"]));
    }

    fn both(first: &str, second: &str) -> [Value; 2] {
        let one = after(first, None);
        let lines = "\n".repeat(first.lines().count());
        let two = after(&format!("{lines}{second}"), Some(context(&one)));
        [two, after(&format!("{first}\n{second}"), None)]
    }

    #[test]
    fn two_programs_end_like_one() {
        for (first, second) in [
            (
                "set i /b,a/; alias(i,j); parameter d(i) /a 1, b 2/; positive variable x(i); variable z;
                 equation o, c(i); o.. z =e= sum(i, d(i)*x(i)) + 0*sum(j, power(x(j),1)); c(i)$(d(i)>0).. x(i) =g= d(i);
                 model m /all/; scalar r; r = uniform(0,1) + normal(0,1);",
                "set k /c/; d('b') = 5; solve m using lp min z; r = r + normal(0,1) + uniform(0,1); display d;",
            ),
            (
                "scalar a /inf/, b /eps/; parameter p; variable x; x.up = 4; x.scale = 2; option decimals = 6;
                 execseed = 12; option p:1:0:1;",
                "scalar c; c = a + b; p('u','v') = c; x.lo = -x.up; p('u','w') = uniform(0,1); display p, c;",
            ),
            (
                "set i; parameter q(i<) /a 1, b 2/; variable x(i); x.lo('a') = -1; x.up('b') = 7;",
                "$onmulti\nparameter q /c 3/; x.l(i) = x.up(i); set s(i); s(i) = q(i) > 1; scalar n; n = card(s);",
            ),
        ] {
            let [two, one] = both(first, second);
            assert!(two.get("error").is_none(), "{two}");
            for table in ["labels", "sets", "params", "vars", "eqs", "models", "options", "order"] {
                assert_eq!(two["state"][table], one["state"][table], "{table} of {second}");
            }
            assert_eq!(two["solves"].as_array().map(Vec::len), one["solves"].as_array().map(Vec::len));
            assert_eq!(two["carry"]["system"], one["carry"]["system"]);
            assert_eq!(two["carry"]["equations"].as_array().map(Vec::len), one["carry"]["equations"].as_array().map(Vec::len));
        }
    }

    #[test]
    fn a_later_program_meets_the_rules_for_earlier_symbols() {
        let first =
            "set i /a/; parameter p(i); variable x; equation e, f; e.. x =e= 1; model m /e/;";
        for (second, message) in [
            (
                "p('b') = 1;",
                "Domain violation for 'p': 'b' is not a member of set 'i'",
            ),
            (
                "e.. x =e= 2;",
                "Equation 'e' is already defined (use $onMultiR to replace it)",
            ),
            (
                "scalar i;",
                "'i' is already declared as set, so it cannot be declared as parameter",
            ),
            (
                "model m /all/;",
                "Model 'm' is already defined (use $onMultiR to replace it)",
            ),
        ] {
            let [two, one] = both(first, second);
            let said = |out: &Value| {
                out["error"]["message"]
                    .as_str()
                    .unwrap_or_default()
                    .to_owned()
            };
            assert!(said(&two).starts_with(message), "{two}");
            assert_eq!(said(&two).split(" (").next(), said(&one).split(" (").next());
        }
        let [two, _] = both(
            first,
            "$onMultiR\ne.. x =e= 2;\nmodel m /e/; solve m using cns;",
        );
        assert_eq!(
            two["state"]["vars"]["x"]["level"],
            json!([[[], 2.]]),
            "{two}"
        );
    }

    #[test]
    fn a_damaged_block_is_an_error() {
        let one = after("variable x; equation e; e.. x =e= 1;", None);
        for (place, value) in [
            ("/carry/equations/0/left", json!(99)),
            ("/carry/equations/0/relation", json!("?")),
            ("/carry/expressions/1/1", json!({"Neg": 1})),
            ("/carry/system/random/1/words", json!([1])),
        ] {
            let mut start = context(&one);
            *start.pointer_mut(place).unwrap() = value;
            assert_eq!(
                after("", Some(start))["error"]["kind"],
                "EvaluationError",
                "{place}"
            );
        }
    }
}
