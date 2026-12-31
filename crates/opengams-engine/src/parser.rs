//! Recursive descent for statements and precedence climbing for expressions.
//! A token stream always ends in a sentinel and every loop consumes input.
mod constant;
mod control;
mod exchange;
mod functions;
pub(crate) use exchange::load_items;
mod model_list;
mod optimization;
mod put;
mod table;
use crate::arithmetic::{self, Op};
use crate::ast::*;
use crate::context::Context;
use crate::error::{Diagnostic, Result, quoted};
use crate::lexer::{Kind, Token, lex};
use crate::source::Mode;
use crate::source::Source;
use std::collections::BTreeMap;

const STATEMENTS: &str = "set sets alias scalar scalars parameter parameters table variable variables free positive nonnegative negative nonpositive binary integer sos1 sos2 semicont semiint equation equations model models solve display option options loop if while for abort execute_unload execute_load execute_loaddc execute_loadpoint execute_loadhandle execute singleton acronym acronyms file files repeat break continue put puttl puttitle puthd putheader putclose putpage putclear putfmcl put_utility put_utilities embeddedcode";
const FUNCTIONS: &str = "sum prod smin smax ncpvupow ncpvusin sigmoid exp log log10 log2 sqrt abs sqr power sin cos tan arcsin arccos arctan min max round floor ceil trunc mod sign ord card sameas diag ifthen mapval uniform uniformint normal randtriangle centropy entropy edist errorf frac fact div div0 sinh cosh tanh signpower vcpower rpower cvpower poly arctan2 gamma loggamma binomial slexp sqexp sllog10 sqlog10 slrec sqrec gyear gmonth gday ghour gminute gsecond gmillisec gleap gdow jdate jtime beta logbeta betareg gammareg logit bool_and bool_or bool_not bool_xor bool_imp bool_eqv jobstatus jobkill jobterminate sleep handlecollect handledelete handlestatus handlesubmit readycollect rel_eq rel_ne rel_gt rel_ge rel_lt rel_le";
const NULLARY: &str = "timeelapsed timeexec timecomp timestart timeclose execerror errorlevel heapsize heapfree heaplimit jnow jstart execseed gamsrelease gamsversion jobhandle";

const DECLARATIONS: &str = "set sets alias scalar scalars parameter parameters table variable variables free positive nonnegative negative nonpositive binary integer sos1 sos2 semicont semiint equation equations model models singleton acronym acronyms file files";

fn listed(list: &str, s: &str) -> bool {
    list.split_ascii_whitespace()
        .any(|k| k.eq_ignore_ascii_case(s))
}
fn reserved(name: &str) -> bool {
    matches!(name, "eps" | "inf" | "na" | "no" | "undf" | "yes")
}

pub fn parse(source: &Source) -> Result<Program> {
    parse_after(source, None)
}

/// Parse a program that starts from the state of earlier ones.
pub(crate) fn parse_after(source: &Source, context: Option<&Context>) -> Result<Program> {
    let mut program = parse_program(source, false)?;
    if let Some(context) = context {
        program.start_from(context)?;
    }
    Ok(program)
}

/// During preprocessing a condition can occur inside an open execution
/// block. Only prior declarations can supply compile-time data. The final
/// parse still checks the entire block, including all of its statements.
pub(crate) fn prefix(source: &Source) -> Result<Program> {
    parse_program(source, true).map_err(|e| source.locate(e))
}
fn parse_program(source: &Source, partial: bool) -> Result<Program> {
    let mut p = Parser {
        functions: Default::default(),
        compile_time: None,
        source,
        tokens: lex(&source.text)?,
        pos: 0,
        nesting: 0,
        peeled: 0,
        next_batch: 0,
        statement: 0,
        trial: false,
        program: Program {
            labels: source.labels.clone(),
            acronyms: source.acronyms.clone(),
            ..Program::default()
        },
    };
    // The line-oriented declaration scanner can still be in a declaration
    // after the parser has started a new statement. Keep any extra spellings
    // separate during parsing so they cannot shadow built-in functions.
    let mut extra_names = BTreeMap::new();
    let mut alias_end = 0;
    let mut open_declaration = false;
    loop {
        p.emit_batches()?;
        if p.end() {
            break;
        }
        if p.take(";") {
            continue;
        }
        let control = partial && listed("if loop while repeat for", &p.peek().text);
        let start = p.pos;
        match p.statement() {
            Ok(stmt) => {
                if let Statement::Files(_, files) = &stmt {
                    p.file_spellings(start, files, &mut extra_names);
                }
                let mut remember = |token: &Token| {
                    let name = token.text.to_ascii_lowercase();
                    if !p.program.names.contains_key(&name) {
                        extra_names
                            .entry(name)
                            .or_insert_with(|| token.text.clone());
                    }
                };
                // Alias lists stay open through newlines and closing
                // parentheses. Scan to the first semicolon only once.
                if matches!(stmt, Statement::Alias(..)) && !p.prev().is(";") && p.pos >= alias_end {
                    alias_end = p.pos;
                    for token in p.tokens[p.pos..].iter().take_while(|t| !t.is(";")) {
                        alias_end += 1;
                        if token.kind == Kind::Name {
                            remember(token);
                        }
                    }
                }
                // A put statement in an unterminated declaration looks
                // like another name and optional /data/ to the scanner.
                let declaration = matches!(
                    stmt,
                    Statement::Declare(_)
                        | Statement::Models(_)
                        | Statement::Files(_, _)
                        | Statement::Acronyms(_, _)
                );
                let continued = open_declaration
                    && matches!(stmt, Statement::Put(_))
                    && p.tokens[start..p.pos]
                        .iter()
                        .filter(|t| t.is("/"))
                        .count()
                        .is_multiple_of(2);
                open_declaration = (declaration || continued)
                    && !p.prev().is(";")
                    && (p.prev().is("/") || p.prev().line != p.peek().line)
                    && p.keyword()
                    && !listed(DECLARATIONS, &p.peek().text);
                if open_declaration {
                    remember(p.peek());
                }
                p.program.statements.push(stmt);
            }
            Err(_) if control && p.end() => break,
            Err(e) => return Err(e),
        }
    }
    p.program.names.extend(extra_names);
    Ok(p.program)
}

struct Parser<'s> {
    functions: BTreeMap<String, String>,
    compile_time: Option<constant::Input<'s>>,
    source: &'s Source,
    tokens: Vec<Token>,
    pos: usize,
    nesting: usize,
    peeled: usize,
    next_batch: usize,
    /// Position of the statement being parsed.
    statement: usize,
    /// Looking ahead: the labels of the text do not count yet.
    trial: bool,
    program: Program,
}

impl Parser<'_> {
    fn pending_batch(&self) -> bool {
        self.source
            .batches
            .get(self.next_batch)
            .is_some_and(|batch| self.end() || batch.line < self.peek().line)
    }

    fn emit_batches(&mut self) -> Result<()> {
        while self.pending_batch() {
            let id = self.next_batch;
            let batch = &self.source.batches[id];
            if batch.base != self.program.labels.spelling.len() {
                return Err(Diagnostic::gap(
                    batch.line,
                    "data directive in an unfinished declaration",
                ));
            }
            for label in &batch.labels {
                self.program.labels.intern(label);
            }
            self.program
                .statements
                .push(Statement::Compile(batch.line, id));
            self.next_batch += 1;
        }
        Ok(())
    }

    fn peek(&self) -> &Token {
        &self.tokens[self.pos]
    }
    fn prev(&self) -> &Token {
        &self.tokens[self.pos.saturating_sub(1)]
    }
    fn end(&self) -> bool {
        self.peek().kind == Kind::End
    }
    fn at(&self, text: &str) -> bool {
        self.peek().is(text)
    }
    fn next(&mut self) -> Token {
        let token = self.peek().clone();
        if token.kind != Kind::End {
            self.pos += 1;
        }
        token
    }
    fn take(&mut self, text: &str) -> bool {
        if self.at(text) {
            self.pos += 1;
            true
        } else {
            false
        }
    }
    fn expect(&mut self, text: &str) -> Result<()> {
        if self.take(text) {
            Ok(())
        } else {
            Err(self.peek().expected(&quoted(text)))
        }
    }
    fn name(&mut self) -> Result<Token> {
        if self.peek().kind == Kind::Name {
            Ok(self.next())
        } else {
            Err(self.peek().expected("a name"))
        }
    }
    /// The name after a dot, which belongs to the same line.
    fn suffix(&mut self) -> Result<Token> {
        let (dot, next) = (self.prev(), self.peek());
        if next.line == dot.line && next.kind != Kind::End {
            return self.name();
        }
        let rest = &self.source.text[dot.end..];
        let blanks = rest.find('\n').unwrap_or(rest.len());
        Err(Diagnostic::parse(
            dot.line,
            dot.col + 1 + rest[..blanks].chars().count(),
            "expected a name but found the end of the line",
        ))
    }
    fn keyword(&self) -> bool {
        let word = self.peek();
        // The last three may be names of the program. With a text they are
        // names only after a comma or with data. The two for GDX files have
        // a comma after the name of the file.
        word.kind == Kind::Name
            && (listed(STATEMENTS, &word.text)
                || !self.prev().is(",")
                    && listed("executetool execute_unloaddi execute_unloadidx", &word.text)
                    && self.tokens.get(self.pos + 1).is_some_and(|next| {
                        let after = &self.tokens[self.pos + 2];
                        next.kind == Kind::Text
                            && !after.is("/")
                            && !(after.is(",") && word.is("executetool"))
                            || next.is(".") && after.is("checkerrorlevel")
                    }))
    }
    /// Refuse a complete assignment or equation definition where a list
    /// goes on: it would be lost. In a list of declarations, a name with its
    /// text may look like an assignment.
    fn refuse_statement(&mut self, start: usize, in_list: bool) -> Result<()> {
        let end = std::mem::replace(&mut self.pos, start);
        let size = self.program.exprs.len();
        self.trial = true;
        let parsed = self.assignment_or_definition();
        self.trial = false;
        let complete = parsed.is_ok_and(|stmt| {
            let meant = !in_list || !matches!(&stmt, Statement::Assign { target, condition, .. } if self.is_text(target, *condition));
            meant
                && (self.prev().is(";")
                    || self.end()
                    || self.peek().line != self.prev().line
                    || self.at(")")
                    || self.keyword()
                    || matches!(self.peek().kind, Kind::Name)
                        && listed("else elseif until", &self.peek().text))
        });
        self.program.exprs.truncate(size);
        self.pos = end;
        if complete {
            let first = &self.tokens[start];
            return Err(first.error(format!("missing ';' before {}", quoted(&first.text))));
        }
        Ok(())
    }

    /// Such as "x (USD) = cost" for a variable x, or "price $2010 = 100".
    fn is_text(&self, target: &Reference, condition: Option<Id>) -> bool {
        let exprs = &self.program.exprs;
        let without_value = |name: &str| {
            self.program.statements.iter().any(|s| {
                matches!(s, Statement::Declare(items) if items.iter().any(|d| {
                    d.name == name && matches!(d.kind, SymbolKind::Var | SymbolKind::Eq)
                }))
            })
        };
        target.attr.is_empty() && without_value(&target.name)
            || condition.is_some_and(|id| matches!(exprs[id].expr, Expr::Number(_)))
            || target.args.iter().any(|&id| {
                let base = match exprs[id].expr {
                    Expr::Binary(Op::Add | Op::Sub | Op::Lag | Op::Lead, base, _) => base,
                    _ => id,
                };
                matches!(&exprs[base].expr, Expr::Ref(r) if !self.symbol(&r.name))
            })
    }

    /// Whether this program or an earlier one declares the name.
    fn symbol(&self, name: &str) -> bool {
        self.program.names.contains_key(name) || self.source.earlier.contains(name)
    }

    fn declare_name(&mut self) -> Result<String> {
        let known = |t: &Token| {
            self.program
                .names
                .contains_key(&t.text.to_ascii_lowercase())
        };
        // The first name and one after a comma cannot start a statement.
        if known(self.peek())
            && !self.prev().is(",")
            && !self.tokens[self.statement..self.pos]
                .iter()
                .all(|t| t.kind == Kind::Name && listed(DECLARATIONS, &t.text))
        {
            self.refuse_statement(self.pos, true)?;
        }
        let t = self.name()?;
        let name = t.text.to_ascii_lowercase();
        if reserved(&name) {
            return Err(t.error(format!("{} is a reserved word in GAMS and stands for a value, so it cannot name a symbol. Choose another name",quoted(&t.text))));
        }
        if name.len() > 63
            || !name.as_bytes().first().is_some_and(u8::is_ascii_alphabetic)
            || !name.is_ascii()
        {
            return Err(t.error(format!("{} is not a valid name: a letter from a to z comes first, then letters, digits or underscores, 63 characters at most",quoted(&t.text.chars().take(70).collect::<String>()))));
        }
        self.program.names.entry(name.clone()).or_insert(t.text);
        Ok(name)
    }
    fn statement(&mut self) -> Result<Statement> {
        self.statement = self.pos;
        let token = self.peek();
        let line = token.line;
        if token.kind != Kind::Name {
            return Err(token.error(format!(
                "Unexpected {} at start of statement",
                token.describe()
            )));
        }
        match token.text.to_ascii_lowercase().as_str() {
            "endif" | "endloop" | "endwhile" | "endfor"
                if self.source.modes(line).has(Mode::End) =>
            {
                Err(token.error(format!(
                    "Unexpected {} without matching opening block",
                    token.describe()
                )))
            }
            "else" | "elseif" if self.source.modes(line).has(Mode::End) => {
                Err(token.error(format!(
                    "Unexpected {} without matching 'if' block",
                    token.describe()
                )))
            }
            "loop" | "if" | "while" | "repeat" | "for" | "abort" | "break" | "continue" => {
                self.control()
            }
            "file" | "files" if !self.tokens.get(self.pos + 1).is_some_and(|t| t.is(".")) => {
                self.file_declaration()
            }
            "put" | "puttl" | "puttitle" | "puthd" | "putheader" | "putclose" | "putpage"
            | "putclear" | "putfmcl" | "put_utility" | "put_utilities" => self.put(),
            "acronym" | "acronyms" => {
                let kw = self.next();
                let mut names = Vec::new();
                while !self.at(";") && !self.end() && (names.is_empty() || !self.keyword()) {
                    if self.take(",") {
                        continue;
                    }
                    let name = self.declare_name()?;
                    if !self.program.acronyms.contains(&name) {
                        self.program.acronyms.push(name.clone());
                    }
                    names.push(name);
                    self.description()?;
                }
                self.take(";");
                if names.is_empty() {
                    return Err(kw.empty_declaration());
                }
                Ok(Statement::Acronyms(kw.line, names))
            }
            // These are also ordinary identifiers, including at the
            // start of an assignment or within a list of declarations.
            "function" | "functions"
                if self
                    .tokens
                    .get(self.pos + 1)
                    .is_some_and(|t| t.kind == Kind::Name) =>
            {
                self.function_declarations()
            }
            "model" | "models" => self.model(),
            "solve" => self.solve(),
            "option" | "options" => self.options(),
            "table" => self.table(SymbolKind::Param, ""),
            "set" | "sets" if self.tokens.get(self.pos + 1).is_some_and(|t| t.is("table")) => {
                self.next();
                self.table(SymbolKind::Set, "")
            }
            // A parameter may itself be named "table". A table
            // declaration has a separate name and an index list.
            "parameter" | "parameters"
                if matches!(&self.tokens[self.pos + 1..], [table, name, open, ..]
                    if table.is("table") && name.kind == Kind::Name && open.is("(")) =>
            {
                self.next();
                self.table(SymbolKind::Param, "")
            }
            "set" | "sets" => self.declarations(SymbolKind::Set, ""),
            "singleton" => {
                self.next();
                if !(self.at("set") || self.at("sets")) {
                    return Err(self.peek().error(format!(
                        "Expected 'Set(s)' after 'singleton', got {}",
                        self.peek().describe()
                    )));
                }
                self.declarations(SymbolKind::Set, "singleton")
            }
            "alias" => {
                self.next();
                let mut groups = Vec::new();
                while groups.is_empty() || self.at("(") {
                    self.expect("(")?;
                    let mut group = Vec::new();
                    loop {
                        group.push(if self.take("*") {
                            "*".into()
                        } else {
                            self.declare_name()?
                        });
                        if !self.take(",") {
                            break;
                        }
                    }
                    self.expect(")")?;
                    groups.push(group);
                    self.take(",");
                }
                self.take(";");
                Ok(Statement::Alias(line, groups))
            }
            "variable" | "variables" => self.declarations(SymbolKind::Var, ""),
            "equation" | "equations" => self.declarations(SymbolKind::Eq, "e"),
            kind @ ("positive" | "negative" | "binary" | "integer" | "free" | "nonnegative"
            | "nonpositive" | "sos1" | "sos2" | "semicont" | "semiint") => {
                let subtype = match kind {
                    "nonnegative" => "positive",
                    "nonpositive" => "negative",
                    x => x,
                };
                let prefix = self.next();
                if !self.at("variable") && !self.at("variables") {
                    return Err(self.peek().error(format!(
                        "Expected 'Variable(s)' after {}",
                        quoted(&prefix.text)
                    )));
                }
                if matches!(kind, "sos1" | "sos2" | "semicont" | "semiint") {
                    let instead = match kind {
                        "sos1" => {
                            "Use one binary variable b(i) for each x(i), with x(i) =l= x.up(i)*b(i) and sum(i, b(i)) =l= 1"
                        }
                        "sos2" => {
                            "Use one binary variable for each pair of neighbours, of which at most one is 1, and let x(i) be positive only if a pair with i is chosen"
                        }
                        _ => {
                            "Use a binary variable b with x =l= up*b and x =g= lo*b, where lo and up are the limits of x when it is not 0"
                        }
                    };
                    return Err(Diagnostic::new(
                        "NotSupportedError",
                        line,
                        0,
                        format!("{} variables are not supported. {instead}", prefix.text),
                    ));
                }
                self.declarations(SymbolKind::Var, subtype)
            }
            "scalar" | "scalars" => self.declarations(SymbolKind::Param, "scalar"),
            "parameter" | "parameters" => self.declarations(SymbolKind::Param, ""),
            "embeddedcode" if self.source.blocks.contains_key(&line) => {
                self.next();
                self.take(";");
                Ok(Statement::Embedded(line))
            }
            "execute" | "executetool"
                if token.is("execute")
                    || self.tokens.get(self.pos + 1).is_some_and(|t| {
                        t.kind == Kind::Text
                            || t.is(".")
                                && self
                                    .tokens
                                    .get(self.pos + 2)
                                    .is_some_and(|a| a.is("async") || a.is("checkerrorlevel"))
                    }) =>
            {
                let keyword = self.next();
                let tool = keyword.is("executetool");
                let mut check = false;
                let mut wait = true;
                if self.peek().line == line && self.take(".") {
                    let attr = self.suffix()?;
                    match attr.text.to_ascii_lowercase().as_str() {
                        "checkerrorlevel" => check = true,
                        "async" if !tool => wait = false,
                        _ => {
                            return Err(attr.error(format!(
                                "Unsupported statement {}.{}",
                                keyword.text, attr.text
                            )));
                        }
                    }
                }
                if self.peek().kind != Kind::Text {
                    return Err(self.peek().expected("a string"));
                }
                let command = self.next().text;
                self.take(";");
                if tool {
                    return Ok(Statement::Tool {
                        line,
                        command,
                        check,
                    });
                }
                Ok(Statement::Command {
                    line,
                    command,
                    check,
                    wait,
                })
            }
            "execute_unloaddi" | "execute_unloadidx" if self.keyword() => Err(Diagnostic::gap(
                line,
                format!(
                    "{}. Use execute_unload, and list the sets of the domains too",
                    token.text
                ),
            )),
            "execute_load" | "execute_unload" | "execute_loaddc" | "execute_loadpoint"
            | "execute_loadhandle" => self.exchange(),
            "display" => {
                self.next();
                let condition = self.conjunction()?;
                let mut items = Vec::new();
                while !self.end() && !self.at(";") {
                    items.push(self.expr(0, 0)?);
                    if self.take(",") {
                        continue;
                    }
                    let next = self.peek();
                    if self.keyword() || !matches!(next.kind, Kind::Name | Kind::Text) {
                        break;
                    }
                    if next.line != self.prev().line {
                        if self.starts_assignment() {
                            break;
                        }
                    } else if next.kind != Kind::Name
                        || listed(
                            "else elseif endif endloop endfor endwhile until",
                            &next.text,
                        )
                        || !self
                            .tokens
                            .get(self.pos + 1)
                            .is_some_and(|t| t.line == next.line && (t.is(",") || t.is(";")))
                    {
                        // On one line only an unambiguous trailing
                        // bare name can follow without a comma.
                        break;
                    }
                }
                self.take(";");
                Ok(Statement::Display {
                    line,
                    condition,
                    items,
                })
            }
            kw if kw != "file" && listed(STATEMENTS, kw) => {
                Err(Diagnostic::gap(line, format!("{kw} statement")))
            }
            _ => self.assignment_or_definition(),
        }
    }

    fn assignment_or_definition(&mut self) -> Result<Statement> {
        let name = self.name()?;
        let target = self.reference(name, 0)?;
        let condition = self.condition()?;
        if let Some(first) = condition
            && self.at("$")
        {
            // Equation heads may be guarded several times. An
            // assignment accepts only a single dollar condition.
            let extra = self.peek().clone();
            let joined = self.join_conditions(first)?;
            if !self.take("..") {
                return Err(extra.expected("'='"));
            }
            return self.definition(target, Some(joined));
        }
        if self.take("..") {
            return self.definition(target, condition);
        }
        self.expect("=")?;
        let value = self.expr(0, 0)?;
        self.take(";");
        Ok(Statement::Assign {
            target,
            condition,
            value,
        })
    }

    // A new physical line can introduce the next display item or a
    // separate assignment. Operators inside indices belong to the item.
    fn starts_assignment(&self) -> bool {
        let line = self.peek().line;
        let mut depth = 0usize;
        for t in &self.tokens[self.pos..] {
            if t.line != line || depth == 0 && (t.is(",") || t.is(";")) {
                break;
            }
            if t.is("(") {
                depth += 1;
            } else if t.is(")") {
                depth = depth.saturating_sub(1);
            } else if depth == 0 && (t.is("=") || t.is("..") || t.is("$")) {
                return true;
            }
        }
        false
    }

    fn description(&mut self) -> Result<String> {
        self.description_text(true)
    }
    fn description_text(&mut self, stop_at_slash: bool) -> Result<String> {
        if self.peek().line != self.prev().line {
            return Ok(String::new());
        }
        if self.peek().kind == Kind::Text {
            return Ok(self.next().text);
        }
        let dots = self.at("..")
            && !self.tokens[self.pos + 1].is(".")
            && !self.tokens[self.pos + 1].is("..");
        if self.at("=") || dots {
            return Err(self.peek().error(format!(
                "explanatory text cannot start with {}; is a ';' missing before this statement?",
                self.peek().describe()
            )));
        }
        let start = self.pos;
        let line = self.peek().line;
        while !self.end()
            && self.peek().line == line
            && !(self.at(",") || self.at(";") || stop_at_slash && self.at("/"))
        {
            self.pos += 1;
        }
        Ok(self.tokens[start..self.pos]
            .iter()
            .map(|t| t.text.as_str())
            .collect::<Vec<_>>()
            .join(" "))
    }
    fn domain(&mut self) -> Result<(Vec<String>, Vec<usize>)> {
        let mut domain = Vec::new();
        let mut implicit = Vec::new();
        if self.prev().line == self.peek().line && self.take("(") && !self.take(")") {
            let at = self.prev().clone();
            loop {
                if self.at(")") {
                    return Err(self
                        .peek()
                        .error("A set name is missing after ',' in the domain"));
                }
                let name = if self.take("*") {
                    if self.at("<") {
                        return Err(self
                            .prev()
                            .error("Cannot implicitly define the universal set '*<'"));
                    }
                    "*".to_owned()
                } else {
                    self.name()?.text.to_ascii_lowercase()
                };
                if self.take("<") {
                    implicit.push(domain.len());
                }
                domain.push(name);
                if self.take(")") {
                    break;
                }
                if !self.take(",") {
                    return Err(self.peek().error(format!(
                        "Expected ',' or ')' in domain, got {}",
                        quoted(&self.peek().text)
                    )));
                }
            }
            if domain.len() > 20 {
                return Err(at.error(format!(
                    "{} indices in one domain, but GAMS allows 20",
                    domain.len()
                )));
            }
        }
        Ok((domain, implicit))
    }
    fn prior_dim(&self, name: &str, pending: &[Declaration]) -> usize {
        pending
            .iter()
            .rev()
            .chain(self.program.statements.iter().rev().flat_map(|s| {
                if let Statement::Declare(items) = s {
                    items.as_slice()
                } else {
                    &[]
                }
            }))
            .filter(|d| d.name == name)
            .find_map(|d| {
                if d.domain.is_empty() {
                    d.data.as_ref()?.first().map(|r| r.key.len())
                } else {
                    Some(d.domain.len())
                }
            })
            .unwrap_or(0)
    }
    fn declarations(&mut self, kind: SymbolKind, subtype: &str) -> Result<Statement> {
        let start = self.pos;
        let keyword = self.next();
        if matches!(kind, SymbolKind::Var | SymbolKind::Eq) && self.at("table") {
            return self.table(kind, subtype);
        }
        let mut items = Vec::new();
        while !self.end() && !self.at(";") && (items.is_empty() || !self.keyword()) {
            if self.take(",") {
                continue;
            }
            // A load between two entries of the same declaration must
            // supply its labels and domains before the next data list.
            if !items.is_empty() && self.pending_batch() {
                self.program
                    .statements
                    .push(Statement::Declare(std::mem::take(&mut items)));
                self.emit_batches()?;
            }
            let line = self.peek().line;
            let name = self.declare_name()?;
            let (domain, implicit) = if subtype == "scalar" {
                Default::default()
            } else {
                self.domain()?
            };
            for &n in &implicit {
                self.program
                    .names
                    .entry(domain[n].clone())
                    .or_insert_with(|| domain[n].clone());
            }
            let description = self.description()?;
            let data = if self.take("/") {
                let start = self.prev().clone();
                let mut depth = 0usize;
                while !self.end() {
                    let tok = self.peek();
                    if depth == 0 && tok.is("/") {
                        break;
                    }
                    if kind != SymbolKind::Set && tok.kind == Kind::Op {
                        match &self.source.text[tok.start..tok.end] {
                            "[" | "{" if tok.is("(") => depth += 1,
                            "]" | "}" if tok.is(")") => depth = depth.saturating_sub(1),
                            _ => {}
                        }
                    }
                    self.pos += 1;
                }
                if self.end() {
                    return Err(start.error("Unterminated '/' data block"));
                }
                let raw = &self.source.text[start.end..self.peek().start];
                let scalar = subtype == "scalar"
                    || kind == SymbolKind::Param
                        && domain.is_empty()
                        && crate::data::scalar_data(raw);
                let normalized;
                let mut dim = domain.len();
                let delimited = !scalar
                    && (start.line..=self.peek().line)
                        .any(|n| self.source.modes(n).has(Mode::Delim));
                let raw = if delimited {
                    if matches!(kind, SymbolKind::Var | SymbolKind::Eq) {
                        return Err(Diagnostic::parse(
                            line,
                            0,
                            format!(
                                "Comma delimited data ($onDelim) are not supported for {}s",
                                kind.name()
                            ),
                        ));
                    }
                    if dim == 0 {
                        dim = self.prior_dim(&name, &items);
                    }
                    normalized = crate::data::delimited::list(
                        self.source,
                        raw,
                        start.line,
                        dim,
                        kind == SymbolKind::Set,
                    )?;
                    &normalized
                } else {
                    raw
                };
                let entries = crate::data::Data {
                    source: self.source,
                    labels: &mut self.program.labels,
                    acronyms: &self.program.acronyms,
                    rest: raw,
                    line: start.line,
                }
                .parse(kind, dim, scalar)?;
                self.expect("/")?;
                Some(entries)
            } else {
                None
            };
            items.push(Declaration {
                line,
                name,
                kind,
                subtype: subtype.into(),
                description,
                domain,
                implicit,
                data,
            });
        }
        if items.is_empty() {
            if kind == SymbolKind::Var {
                let at = if subtype.is_empty() {
                    &keyword
                } else {
                    &self.tokens[start - 1]
                };
                return Err(at.error("Empty Variable declaration: a name is missing"));
            }
            return Err(keyword.empty_declaration());
        }
        self.take(";");
        if matches!(
            keyword.text.to_ascii_lowercase().as_str(),
            "parameter" | "parameters"
        ) && items[0].name == "table"
        {
            self.scan_table_spelling(start, &items);
        }
        Ok(Statement::Declare(items))
    }

    fn condition(&mut self) -> Result<Option<Id>> {
        if self.take("$") {
            self.guard(0).map(Some)
        } else {
            Ok(None)
        }
    }
    /// What follows a dollar sign. A sign needs parentheses there.
    fn guard(&mut self, depth: usize) -> Result<Id> {
        let next = self.peek();
        if next.is("-") || next.is("+") {
            return Err(next.error(format!("Unexpected {} in expression", quoted(&next.text))));
        }
        self.expr(10, depth)
    }
    fn conjunction(&mut self) -> Result<Option<Id>> {
        self.condition()?
            .map(|c| self.join_conditions(c))
            .transpose()
    }
    fn join_conditions(&mut self, mut left: Id) -> Result<Id> {
        let line = self.program.exprs[left].line;
        while let Some(right) = self.condition()? {
            left = self
                .program
                .exprs
                .add(line, Expr::Binary(Op::And, left, right))?;
        }
        Ok(left)
    }
    // Every operator is left associative, including power. Unary signs bind
    // less tightly than power, except on the right hand side of a power.
    fn expr(&mut self, min: u8, depth: usize) -> Result<Id> {
        // The native stack and the reference parser have separate
        // budgets. Leave room for statement and function frames near
        // the reference limit, which depends on the invoking host.
        if depth >= 96 || self.peeled * 10 + depth * 12 >= 9_800 {
            return Err(too_deep(self.peek().line));
        }
        let line = self.peek().line;
        let mut left = if self.take("-") || self.take("+") {
            let negative = self.prev().is("-");
            let x = self.expr(min.max(7), depth + 1)?;
            if negative {
                self.program.exprs.add(line, Expr::Neg(x))?
            } else {
                x
            }
        } else if min <= 3 && self.take("not") {
            // An operand of a comparison or of arithmetic takes "not"
            // only in parentheses. Without them it is a name there.
            let x = self.expr(3, depth + 1)?;
            self.program.exprs.add(line, Expr::Not(x))?
        } else {
            // The recursive call in args, an aggregate or a subscript
            // counts the next level. Entering a primary adds none.
            self.primary(depth)?
        };
        loop {
            let tok = self.peek();
            let Some((op, prec)) = self.infix() else {
                break;
            };
            if prec < min
                || self.compile_time.is_some() && op == Op::When && tok.start != self.prev().end
            {
                break;
            }
            let line = tok.line;
            self.pos += 1;
            let right = if op == Op::When {
                self.guard(depth + 1)?
            } else {
                self.expr(prec + 1, depth + 1)?
            };
            let link = Link { op, right, line };
            left = self.infix_run(left, link, prec, depth)?;
        }
        Ok(left)
    }

    /// Keep short expressions in the binary form used by sparse pattern
    /// matching. A long run is one node whose links execute left to right.
    fn infix_run(&mut self, left: Id, first: Link, prec: u8, depth: usize) -> Result<Id> {
        let Link { op, right, line } = first;
        if !matches!(prec, 1 | 2 | 5 | 6 | 8) {
            return self.program.exprs.add(line, Expr::Binary(op, left, right));
        }
        let mut links = Vec::new();
        while let Some((op, level)) = self.infix() {
            if level != prec {
                break;
            }
            let line = self.peek().line;
            self.pos += 1;
            let right = self.expr(prec + 1, depth + 1)?;
            links.push(Link { op, right, line });
        }
        if links.len() < 32 {
            return std::iter::once(first)
                .chain(links)
                .try_fold(left, |base, next| {
                    self.program
                        .exprs
                        .add(next.line, Expr::Binary(next.op, base, next.right))
                });
        }
        let end = links.last().map_or(line, |link| link.line);
        links.insert(0, first);
        self.program
            .exprs
            .add(end, Expr::Chain(Chain { first: left, links }))
    }

    fn operator(&self) -> Option<(Op, u8)> {
        let tok = self.peek();
        if !matches!(tok.kind, Kind::Name | Kind::Op) {
            return None;
        }
        Op::parse(&tok.text.to_ascii_lowercase())
    }

    /// A circular lag has a meaning in subscripts only.
    fn infix(&self) -> Option<(Op, u8)> {
        self.operator()
            .filter(|(op, _)| !matches!(op, Op::Lag | Op::Lead))
    }

    fn args(&mut self, depth: usize) -> Result<Vec<Id>> {
        let mut args = Vec::new();
        if !self.take(")") {
            loop {
                args.push(self.expr(0, depth + 1)?);
                if !self.take(",") {
                    break;
                }
            }
            self.close()?;
        }
        Ok(args)
    }
    /// One expression and the closing parenthesis.
    fn enclosed(&mut self, depth: usize) -> Result<Id> {
        let inner = self.expr(0, depth + 1)?;
        self.close()?;
        Ok(inner)
    }
    fn close(&mut self) -> Result<()> {
        if let Some(input) = self.compile_time
            && !self.at(")")
        {
            return Err(input.fail(self.peek().line, "missing ')'"));
        }
        self.expect(")")
    }
    /// Peel a sequence of redundant parentheses as one group. Only the
    /// innermost pair may contain operators, commas or other parentheses.
    /// A sibling operand after one of the closers requires normal parsing.
    fn group(&mut self, line: usize, depth: usize) -> Result<Id> {
        let tokens = &self.tokens[self.pos..];
        let extra = tokens.iter().take_while(|t| t.is("(")).count();
        if extra == 0 {
            return self.enclosed(depth);
        }
        // The reference has a 10,000-frame parser budget and uses at
        // least ten frames per parenthesized expression. Even when the
        // groups can be peeled in a loop, reject excessive nesting.
        if extra >= 999 {
            return Err(Diagnostic::parse(line, 0, crate::ast::NESTING_ERROR));
        }
        let mut open = extra + 1;
        let mut peel = extra;
        for token in &tokens[extra..] {
            if token.is(")") {
                open -= 1;
                if open == 0 {
                    self.pos += peel;
                    self.peeled += peel;
                    let inner = self.enclosed(depth);
                    self.peeled -= peel;
                    let inner = inner?;
                    for _ in 0..peel {
                        self.expect(")")?;
                    }
                    return Ok(inner);
                }
            } else {
                // In ((a)+(b)) the inner closers do not belong to
                // the same pair. Only peel levels above every operand.
                peel = peel.min(open - 1);
                if peel == 0 || token.is(";") {
                    break;
                }
                if token.is("(") {
                    open += 1;
                }
            }
        }
        self.enclosed(depth)
    }

    fn primary(&mut self, depth: usize) -> Result<Id> {
        let token = self.next();
        let line = token.line;
        let expr = match token.kind {
            // Directives read binary64 constants. The model's tighter
            // numeric-literal range applies only when text is expanded
            // into model data, not while computing the substitution.
            Kind::Number if let Some(input @ constant::Input::Directive(_)) = self.compile_time => {
                let value = token
                    .text
                    .parse::<f64>()
                    .map_err(|_| input.operand_error(&token))?;
                if !value.is_finite() {
                    return Err(input.fail(line, "overflow"));
                }
                Expr::Number(value)
            }
            Kind::Number => {
                Expr::Number(arithmetic::constant(&token.text, line, self.source, false)?)
            }
            Kind::Text => Expr::Text(token.text),
            Kind::Name => {
                let name = token.text.to_ascii_lowercase();
                let declared = self.symbol(&name);
                if reserved(&name) {
                    if name == "undf"
                        && self.compile_time.is_none()
                        && !self.source.modes(line).has(Mode::Undf)
                    {
                        return self
                            .program
                            .exprs
                            .add(line, Expr::Call("$undf".into(), Vec::new()));
                    }
                    Expr::Number(arithmetic::literal(
                        &name,
                        line,
                        self.source.modes(line),
                        false,
                    )?)
                } else if !declared
                    && self.at("(")
                    && let Some(alias) = self.functions.get(&name).cloned()
                {
                    self.pos += 1;
                    Expr::Call(alias, self.args(depth)?)
                } else if !declared && name == "pi" {
                    Expr::Number(std::f64::consts::PI)
                } else if !declared
                    && self.compile_time.is_none()
                    && matches!(name.as_str(), "sum" | "prod" | "smin" | "smax")
                    && self.at("(")
                {
                    if self.has_domain_separator() {
                        self.pos += 1;
                        let domain = self.indexed_domain(depth + 1)?;
                        self.expect(",")?;
                        let body = self.expr(0, depth + 1)?;
                        self.expect(")")?;
                        Expr::Call(name, vec![domain, body])
                    } else {
                        Expr::Ref(self.reference(token, depth)?)
                    }
                } else if !declared
                    && (listed(NULLARY, &name)
                        || self.at("(")
                            && (self.compile_time.is_some() || listed(FUNCTIONS, &name)))
                {
                    let args = if self.take("(") {
                        self.args(depth)?
                    } else {
                        vec![]
                    };
                    Expr::Call(name, args)
                } else {
                    Expr::Ref(self.reference(token, depth)?)
                }
            }
            Kind::Op if token.is("(") => return self.group(line, depth),
            _ => {
                if let Some(input) = self.compile_time {
                    return Err(input.operand_error(&token));
                }
                return Err(token.error(format!("Unexpected {} in expression", token.describe())));
            }
        };
        self.program.exprs.add(line, expr)
    }
    fn reference(&mut self, token: Token, depth: usize) -> Result<Reference> {
        let name = token.text.to_ascii_lowercase();
        let mut attr = if self.at(".") && self.peek().line == token.line {
            self.pos += 1;
            self.suffix()?.text.to_ascii_lowercase()
        } else {
            String::new()
        };
        let args = if matches!(attr.as_str(), "ts" | "tl") {
            Vec::new()
        } else {
            // An unknown name with parentheses reads as a function, whose
            // arguments are no labels.
            let symbol = !attr.is_empty() || self.symbol(&name);
            self.index_arguments(depth, symbol)?
        };
        if attr.is_empty() && self.peek().line == self.prev().line && self.take(".") {
            attr = self.suffix()?.text.to_ascii_lowercase();
        }
        Ok(Reference {
            line: token.line,
            name,
            attr,
            args,
        })
    }

    fn index_arguments(&mut self, depth: usize, register_labels: bool) -> Result<Vec<Id>> {
        let mut args = Vec::new();
        // Unlike a function call, a parenthesized index list cannot be empty.
        if self.peek().line == self.prev().line && self.take("(") {
            loop {
                let t = self.peek();
                if matches!(t.kind, Kind::Text | Kind::Number) {
                    let t = self.next();
                    let text = t.text.trim_end();
                    if register_labels && !self.trial {
                        self.program.labels.intern(text);
                    }
                    args.push(
                        self.program
                            .exprs
                            .add(t.line, Expr::Text(text.to_ascii_lowercase()))?,
                    );
                } else if t.kind == Kind::Name {
                    let start = self.pos;
                    let token = self.next();
                    if depth >= 96 {
                        return Err(too_deep(token.line));
                    }
                    let mut arg = Expr::Ref(Reference {
                        line: token.line,
                        name: token.text.to_ascii_lowercase(),
                        attr: String::new(),
                        args: self.index_arguments(depth + 1, register_labels)?,
                    });
                    // A subscript can have one lag or lead. Only the
                    // parenthesized amount can contain additive terms.
                    if self.peek().line == self.prev().line
                        && let Some((op, 5)) = self.operator()
                    {
                        let line = self.next().line;
                        let amount = self.expr(6, depth + 1)?;
                        if self.at("+") || self.at("-") {
                            let ident = &self.tokens[start];
                            return Err(ident.error(format!(
                                "A lag or lead of several terms needs parentheses: {}{}(...)",
                                ident.text,
                                op.text()
                            )));
                        }
                        let base = self.program.exprs.add(token.line, arg)?;
                        arg = Expr::Binary(op, base, amount);
                        args.push(self.program.exprs.add(line, arg)?);
                    } else {
                        args.push(self.program.exprs.add(token.line, arg)?);
                    }
                } else {
                    return Err(t.error(format!("Invalid index argument: {}", t.describe())));
                }
                if !self.take(",") {
                    break;
                }
            }
            self.expect(")")?;
        }
        Ok(args)
    }
}

/// Parse an expression at a directive. The prefix supplies declaration data
/// only. Executable assignments and solver calls must never run here.
pub(super) fn compile_value(
    text: &str,
    line: usize,
    source: &Source,
    condition: bool,
) -> Result<(f64, usize)> {
    let tokens = constant::tokens(text, line)?;
    let needs_symbols = tokens.iter().any(|tok| {
        tok.kind == Kind::Name
            && !listed(FUNCTIONS, &tok.text)
            && !listed(NULLARY, &tok.text)
            && !reserved(&tok.text.to_lowercase())
            && Op::parse(&tok.text.to_lowercase()).is_none()
    });
    let program = if !needs_symbols {
        Program::default()
    } else {
        prefix(source)?
    };
    let mut parser = Parser {
        functions: Default::default(),
        compile_time: Some(constant::Input::Directive(text)),
        source,
        tokens,
        pos: 0,
        nesting: 0,
        peeled: 0,
        next_batch: 0,
        statement: 0,
        trial: false,
        program,
    };
    let id = parser.expr(0, 0)?;
    let end = if parser.end() {
        text.len()
    } else {
        parser.peek().start
    };
    let options = crate::Options::default();
    let mut rt = crate::runtime::Runtime::new(&parser.program, source, &options);
    rt.install_declarations()?;
    let value = constant::evaluate(&parser, id, line, Some(&rt), condition)?;
    Ok((value, end))
}

// Constant expressions in slash data cannot reference runtime symbols.
pub fn constant(text: &str, line: usize, source: &Source) -> Result<f64> {
    let s = text.trim().to_ascii_lowercase();
    if !(s.starts_with('[') && s.ends_with(']') || s.starts_with('{') && s.ends_with('}')) {
        return Err(Diagnostic::parse(
            line,
            0,
            format!("Invalid numeric literal {}", quoted(text)),
        ));
    }
    let inner = s[1..s.len() - 1]
        .replace(['[', '{'], "(")
        .replace([']', '}'], ")");
    if matches!(inner.trim(), "eps" | "na" | "undf") {
        return arithmetic::literal(inner.trim(), line, source.modes(line), true);
    }
    let tokens = constant::tokens(&inner, line)?;
    let input = constant::Input::Data {
        raw: &s,
        body: &inner,
    };
    let mut parser = Parser {
        functions: Default::default(),
        compile_time: Some(input),
        source,
        tokens,
        pos: 0,
        nesting: 0,
        peeled: 0,
        next_batch: 0,
        statement: 0,
        trial: false,
        program: Program::default(),
    };
    let id = parser.expr(0, 0)?;
    if !parser.end() {
        return Err(input.fail(
            line,
            format!("unexpected {}", quoted(&inner[parser.peek().start..])),
        ));
    }
    constant::evaluate(&parser, id, line, None, false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, source::preprocess};

    #[test]
    fn a_statement_after_a_missing_semicolon_is_not_lost() {
        let declared =
            "set i/a,b/; scalar s/1/; parameter p(i)/a 1/; variables x(i),z; equation e; e..z=e=1;";
        for (text, name) in [
            ("abort$(s > 50) 'big', s\ns = 7;", "s"),
            ("scalar t /2/\ns = 7;", "s"),
            ("parameter r(i)\np(i)$(ord(i) = 1) = 4;", "p"),
            ("positive variable y\nx.up(i) = 5;", "x"),
            ("model m /all/\nm.optcr = 0.1;", "m"),
            ("table t(i,i)\n  a b\na 1 2\ns = 4;", "s"),
        ] {
            let out = crate::run(&Job {
                source: format!("{declared} {text}"),
                ..Default::default()
            });
            assert_eq!(
                out["error"]["message"],
                format!("missing ';' before '{name}'"),
                "{text}: {out}"
            );
        }
        // Text that only looks like a statement stays a description.
        for text in [
            "scalar t cost $2010 = 100 /3/;",
            "parameter r(i) p (USD) = cost;",
            "scalar t /2/, u 'text' /5/;",
            "abort$(s > 50) 'big', s;",
        ] {
            let out = crate::run(&Job {
                source: format!("{declared} {text}"),
                ..Default::default()
            });
            assert!(out["error"].is_null(), "{text}: {out}");
        }
    }

    #[test]
    fn refused_syntax_is_refused_where_it_is_never_executed() {
        for (text, message) in [
            ("loop(i,, s = 1);", ""),
            ("if(s > 0, s = 5;,);", ""),
            (
                "repeat(s = s+1; until s > 3;);",
                "expected ')' but found ';'",
            ),
            ("p(i)$0 = p(i '+' 1);", ""),
            ("p(i)$0 = p(i$1);", ""),
            ("p(i)$0 = p(i*2);", ""),
            ("p(i)$0 = p(i.local);", "expected ')' but found '.'"),
            ("s$0 = (3,1);", "expected ')' but found ','"),
            ("s$0 = s ++ 1;", ""),
            ("s$-s = 1;", "Unexpected '-' in expression"),
            ("s = 4*not s;", "expected '=' but found ';'"),
            ("s = 0 < not s;", "expected '=' but found ';'"),
            (
                "s = x.\nl;",
                "expected a name but found the end of the line",
            ),
            (
                "display x.",
                "expected a name but found the end of the line",
            ),
        ] {
            let out = crate::run(&Job {
                source: format!("set i/a,b/; scalar s/1/; parameter p(i)/a 1/; variable x; {text}"),
                ..Default::default()
            });
            assert_eq!(out["error"]["kind"], "ParseError", "{text}: {out}");
            if !message.is_empty() {
                assert_eq!(out["error"]["message"], message, "{text}: {out}");
            }
        }
    }

    #[test]
    fn numbers_in_data_expressions_are_no_labels() {
        let out = crate::run(&Job {
            source: "set i/a/; scalar s; if(0, s = 4*(not 8.5););".into(),
            ..Default::default()
        });
        assert_eq!(out["state"]["labels"], serde_json::json!(["a"]), "{out}");
    }

    #[test]
    fn long_runs_keep_left_associativity_and_precedence() {
        let out = crate::run(&Job {
            source: format!(
                "scalar r,p,q; r=10{}; p=8{}; q=1$(0{} or 1);",
                " - 3 + 2 * 1".repeat(3000),
                " / 4 * 4".repeat(3000),
                " and 1".repeat(3000),
            ),
            ..Default::default()
        });
        let scalars = &out["state"]["params"];
        assert_eq!(scalars["r"]["records"][0][1], -2990., "{out}");
        assert_eq!(scalars["p"]["records"][0][1], 8.);
        assert_eq!(scalars["q"]["records"][0][1], 1.);
    }

    #[test]
    fn a_late_error_uses_the_operator_line_and_domain_guards_still_short_circuit() {
        let conditions = " and 1".repeat(2048);
        let out = crate::run(&Job {
            source: format!(
                "scalar p; p$(0{conditions} and 1/0)=1;\np=2{}\n / 0\n * 1;",
                " * 1".repeat(2048)
            ),
            ..Default::default()
        });
        assert_eq!(out["error"]["line"], 3, "{out}");
        assert_eq!(out["error"]["kind"], "EvaluationError");
        let eager = crate::run(&Job {
            source: format!("scalar p; p=0{conditions} and 1/0;"),
            ..Default::default()
        });
        assert_eq!(eager["error"]["line"], 1, "{eager}");
    }

    #[test]
    fn long_symbolic_sums_keep_the_first_column_and_sign_of_each_term() {
        let out = crate::run(&Job {
            source: format!(
                "variable x,y,z; equations cost,fx,fy; cost..z=e=1{};
                fx..x=e=3; fy..y=e=5; model m/all/; option lp=simplex;
                solve m using lp min z;",
                " + 2*y - x".repeat(2000)
            ),
            ..Default::default()
        });
        let solve = &out["solves"][0];
        assert_eq!(
            solve["columns"],
            serde_json::json!([["z", []], ["y", []], ["x", []]]),
            "{out}"
        );
        assert_eq!(
            solve["primal"],
            serde_json::json!([14001., 5., 3.]),
            "{out}"
        );
    }

    #[test]
    fn missing_terminator_preserves_scanner_spellings_only() {
        let src = preprocess(&Job {
            source: "scalar p /1/\n Display p; model m/all/\nIf(1,p=4); set i/a/\nparameter y(i);"
                .into(),
            ..Default::default()
        })
        .unwrap();
        let program = parse(&src).unwrap();
        assert_eq!(program.names["display"], "Display");
        assert_eq!(program.names["if"], "If");
        assert!(!program.names.contains_key("parameter"));
        assert_eq!(program.statements.len(), 6);
    }
    #[test]
    fn alias_scanner_keeps_identifiers_until_the_first_semicolon() {
        let src = preprocess(&Job {
            source: "Set I /a,b/; Alias(i,j)\nALIAS(j,k)\nScalars n, q;
                Alias(i,m)\nn=Sum(i,1); q=sum(k,2); Display q;"
                .into(),
            ..Default::default()
        })
        .unwrap();
        let program = parse(&src).unwrap();
        assert_eq!(program.names["i"], "I");
        assert_eq!(program.names["alias"], "ALIAS");
        assert_eq!(program.names["scalars"], "Scalars");
        assert_eq!(program.names["sum"], "Sum");
        assert!(!program.names.contains_key("display"));
        for stmt in &program.statements[5..7] {
            let Statement::Assign { value, .. } = stmt else {
                panic!()
            };
            assert!(matches!(&program.exprs[*value].expr, Expr::Call(name, _) if name == "sum"));
        }
    }

    #[test]
    fn put_statements_continue_only_an_open_declaration() {
        for (terminator, data, put, close) in [
            ("", "/ 'first' /", true, true),
            (";", "/ 'first' /", false, false),
            ("", "'first' /", true, false),
        ] {
            let src = preprocess(&Job {
                source: format!(
                    "File f /out.txt/{terminator}
                    PUT f {data}
                    PutClose f; display 'done';"
                ),
                ..Default::default()
            })
            .unwrap();
            let program = parse(&src).unwrap();
            assert_eq!(program.names.contains_key("put"), put);
            assert_eq!(program.names.contains_key("putclose"), close);
            assert!(!program.names.contains_key("display"));
            if close {
                assert_eq!(program.names["put"], "PUT");
                assert_eq!(program.names["putclose"], "PutClose");
            }
        }
    }

    #[test]
    fn statements_and_precedence() {
        let src = preprocess(&Job {
            source: "Scalar X A value /3/; x=-2**3**2; display x;".into(),
            ..Job::default()
        })
        .unwrap();
        let program = parse(&src).unwrap();
        assert_eq!(program.statements.len(), 3);
        assert_eq!(program.names["x"], "X");
        let Statement::Assign { value, .. } = program.statements[1] else {
            panic!()
        };
        let Expr::Neg(base) = program.exprs[value].expr else {
            panic!()
        };
        let Expr::Binary(Op::Pow, a, _) = program.exprs[base].expr else {
            panic!()
        };
        assert!(matches!(program.exprs[a].expr, Expr::Binary(Op::Pow, _, _)));
    }
    #[test]
    fn index_lags_have_one_multiplicative_amount() {
        for op in ["+", "-", "++", "--"] {
            for amount in ["1+1", "(1+1)", "2*j"] {
                let src = preprocess(&Job {
                    source: format!("parameter p(i); p(I{op}{amount})=2;"),
                    ..Default::default()
                })
                .unwrap();
                let result = parse(&src);
                if amount == "1+1" {
                    let err = result.unwrap_err();
                    assert_eq!((err.line, err.col), (1, 19));
                    assert_eq!(
                        err.message,
                        format!("A lag or lead of several terms needs parentheses: I{op}(...)")
                    );
                } else {
                    result.unwrap();
                }
            }
        }
    }

    #[test]
    fn empty_declarations_use_the_start_of_the_keyword() {
        for (input, name) in [
            ("Model", "Model"),
            ("Positive Variables", "Variable"),
            ("File", "File"),
            ("Acronym", "Acronym"),
        ] {
            for tail in [";", ""] {
                let src = preprocess(&Job {
                    source: format!("scalar n;\n  {input}{tail}"),
                    ..Default::default()
                })
                .unwrap();
                let err = parse(&src).unwrap_err();
                assert_eq!((err.line, err.col), (2, 3));
                assert_eq!(
                    err.message,
                    format!("Empty {name} declaration: a name is missing")
                );
            }
        }
    }

    #[test]
    fn limits_untrusted_nesting() {
        let out = crate::run(&Job {
            source: format!("scalar p;\np={}1{};", "(".repeat(50000), ")".repeat(50000)),
            ..Job::default()
        });
        assert_eq!(out["error"]["kind"], "ParseError");
        assert_eq!(out["error"]["line"], 2);
        assert_eq!(out["error"]["col"], 0);
    }

    #[test]
    fn nested_groups_track_the_total_across_separate_runs() {
        let out = crate::run(&Job {
            source: format!(
                "scalar p; p={0}2*{0}1{1}{1};",
                "(".repeat(600),
                ")".repeat(600)
            ),
            ..Job::default()
        });
        assert_eq!(out["unsupported"]["line"], 1, "{out}");
    }

    #[test]
    fn nested_calls_and_groups_preserve_the_enclosing_expression() {
        let out = crate::run(&Job {
            source: format!(
                "scalar r,p; r={}((3+4)*2-15){};p=({}-2{} + 1)*4;",
                "(".repeat(700),
                ")".repeat(700),
                "abs(".repeat(80),
                ")".repeat(80)
            ),
            ..Job::default()
        });
        let scalars = &out["state"]["params"];
        assert_eq!(scalars["r"]["records"][0][1], -1., "{out}");
        assert_eq!(scalars["p"]["records"][0][1], 12., "{out}");
    }

    #[test]
    fn typed_declarations_preserve_the_prefix_spelling() {
        for name in ["sOs1", "SOS2", "SemiCont", "SemiInt"] {
            let v = crate::run(&Job {
                source: format!("{name} variable x;"),
                ..Default::default()
            });
            assert_eq!(v["error"]["kind"], "NotSupportedError", "{v}");
            let message = v["error"]["message"].as_str().unwrap();
            let start = format!("{name} variables are not supported. Use ");
            assert!(message.starts_with(&start), "{message}");
        }
        let v = crate::run(&Job {
            source: "Positive x;".into(),
            ..Default::default()
        });
        assert_eq!(v["error"]["col"], 10, "{v}");
        assert_eq!(
            v["error"]["message"],
            "Expected 'Variable(s)' after 'Positive'"
        );
    }

    #[test]
    fn display_can_omit_a_comma_before_a_bare_name() {
        let out = crate::run(&Job {
            source: "scalars a /1/, b /2/, c /3/; display a b, c\na; display a b\n=1; a=5;".into(),
            ..Default::default()
        });
        let display = out["state"]["displays"]
            .as_array()
            .unwrap_or_else(|| panic!("{out}"));
        assert_eq!(display.len(), 5);
        assert_eq!(display[1]["label"], "b");
    }

    #[test]
    fn display_can_continue_across_lines_and_end_before_an_assignment() {
        let v = crate::run(&Job {
            source: "scalars a /1/, b /2/; display a\nb\n'comment'; display a\nb = 3;".into(),
            ..Default::default()
        });
        assert_eq!(v["state"]["params"]["b"]["records"][0][1], 3., "{v}");
    }
}
