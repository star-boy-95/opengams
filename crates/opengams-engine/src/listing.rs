//! Optional text listings. Layout is independent of the structured records
//! returned to API clients. A listing never changes numeric or solve state.
mod display;
mod expression;
pub(crate) mod solve;
use crate::arithmetic::{eps, is_na};
use crate::runtime::Runtime;
use serde_json::{Value, json};
use std::fmt::Write as _;

const RULE: &str = "==============================================================================";

fn number(value: f64, digits: usize, width: usize, acronyms: &[String]) -> String {
    if is_na(value) {
        return "NA".into();
    }
    if value.is_nan() {
        return "UNDF".into();
    }
    if value.is_infinite() {
        return if value > 0. { "+INF" } else { "-INF" }.into();
    }
    if eps(value) {
        return "EPS".into();
    }
    if value >= 1e301
        && let Some(s) =
            acronyms.get(((value / 1e301).round_ties_even() as usize).saturating_sub(1))
    {
        return s.clone();
    }
    if value == 0. || (10f64.powi(-(digits as i32))..1e11).contains(&value.abs()) {
        let text = format!("{value:.digits$}");
        if text.len() <= width {
            return text;
        }
    }
    for precision in (0..=width.saturating_sub(5)).rev() {
        let text = format!("{value:.precision$E}");
        let Some((mantissa, exponent)) = text.split_once('E') else {
            return text;
        };
        let sign = if exponent.starts_with('-') { "" } else { "+" };
        let shown = format!("{mantissa}E{sign}{exponent}");
        if shown.len() <= width || precision == 0 {
            return shown;
        }
    }
    value.to_string()
}

/// How much of a listing the caller has already.
#[derive(Clone, Debug, Default)]
pub(crate) struct Shown {
    header: bool,
    pub(crate) messages: usize,
    solves: usize,
    pub(crate) displays: display::Shown,
}

impl Shown {
    /// The engine has emptied its text of the solves.
    pub(crate) fn solves_dropped(&mut self) {
        self.header = true;
        self.solves = 0;
    }

    /// The engine has emptied its list of displays, all of which are shown.
    pub(crate) fn displays_dropped(&mut self) {
        self.displays.count = 0;
    }
}

impl Runtime<'_> {
    fn location(&self, line: usize) -> String {
        match self.source.origin(line) {
            Some((file, original, included)) if included || original != line => {
                let path = std::path::Path::new(file.unwrap_or("<source>"));
                let shown = if path.is_absolute() {
                    path.file_name().unwrap_or_default()
                } else {
                    path.as_os_str()
                };
                format!(" [{}:{original}]", shown.to_string_lossy())
            }
            _ => String::new(),
        }
    }

    /// The listing with this `end`: one text, or in parts if the first ones
    /// are in files already.
    pub(crate) fn whole_listing(&self, end: &str) -> Value {
        let Some(journal) = self.journal.as_ref().filter(|j| j.holds_listing()) else {
            let [solves, displays] = self.new_listing(&mut Shown::default());
            return Value::String(solves + &displays + end);
        };
        let [solves, displays] = journal.rest_of_listing(self);
        let [earlier, shown] = journal.listing_files();
        json!([earlier, solves, shown, displays + end])
    }

    /// What has come to the solves and to the displays, which follow them.
    pub(crate) fn new_listing(&self, shown: &mut Shown) -> [String; 2] {
        let mut output = String::new();
        if !shown.header {
            shown.header = true;
            let _ = writeln!(
                output,
                "{RULE}\nOpenGAMS 0.8.0   Open-Source General Algebraic Modeling System"
            );
            if !self.source.title.is_empty() {
                let _ = writeln!(output, "Title: {}", self.source.title);
            }
            let _ = writeln!(output, "{RULE}");
        }
        for line in self.log.lines[shown.messages..]
            .iter()
            .flat_map(|msg| msg.lines())
        {
            if line.starts_with("gdxxrw: warning:") {
                let _ = writeln!(output, "{line}");
            }
        }
        shown.messages = self.log.lines.len();
        output.push_str(&self.solve_listings[shown.solves..]);
        shown.solves = self.solve_listings.len();
        let mut displays = String::new();
        display::append(self, &mut shown.displays, &mut displays);
        [output, displays]
    }

    /// A name as the program declares it.
    pub(crate) fn spelled<'a>(&'a self, name: &'a str) -> &'a str {
        self.program.names.get(name).map_or(name, String::as_str)
    }
}

pub(crate) fn diagnostic(error: &crate::error::Diagnostic) -> String {
    if error.kind == "SolverError" {
        return error.message.clone();
    }
    let mut text = error.kind.to_owned();
    if error.line != 0 {
        text.push_str(" (");
        if let Some(name) = error.file.as_deref().filter(|s| !s.is_empty()) {
            let _ = write!(text, "{name}, ");
        }
        let _ = write!(text, "line {}", error.line);
        if error.col != 0 && matches!(error.kind, "LexError" | "ParseError") {
            let _ = write!(text, ", col {}", error.col);
        }
        text.push(')');
    }
    let _ = write!(text, ": {}", error.message);
    for (name, line) in error.chain.iter().rev() {
        let _ = write!(
            text,
            "\n    included from {}, line {line}",
            name.as_deref().unwrap_or("<source>")
        );
    }
    text
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn an_error_names_each_including_file_on_a_line_of_its_own() {
        let mut error = crate::error::Diagnostic::eval(2, "Division by zero");
        error.file = Some("e.inc".into());
        error.chain = vec![(Some("job.gms".into()), 6)];
        assert_eq!(
            diagnostic(&error),
            "EvaluationError (e.inc, line 2): Division by zero\n    included from job.gms, line 6"
        );
    }
    #[test]
    fn small_numbers_and_special_values_preserve_their_meaning() {
        for (x, s) in [
            (0., "0.000"),
            (-0., "EPS"),
            (f64::INFINITY, "+INF"),
            (crate::arithmetic::NA, "NA"),
            (0.00001, "1.000000E-5"),
            (-1e-21, "-1.0000E-21"),
            (1e301, "red"),
        ] {
            assert_eq!(number(x, 3, 11, &["red".to_owned()]), s);
        }
    }
}

#[cfg(test)]
mod rendering {
    use crate::{Job, Options, run};
    use serde_json::Value;

    fn listing(source: &str) -> String {
        let job = Job {
            source: source.into(),
            options: Options {
                listing: true,
                filename: Some("main.gms".into()),
                ..Default::default()
            },
        };
        let result = run(&job);
        result["listing"]
            .as_str()
            .unwrap_or_else(|| panic!("{result}"))
            .into()
    }

    #[test]
    fn a_solver_problem_is_listed_by_its_message_alone() {
        let text = listing(
            "variables x, z; equation e; e.. z =e= x; x.up = 1; model m /all/;
             option lp=nosuch; solve m using lp maximizing z;",
        );
        assert!(!text.contains("SolverError"), "{text}");
        assert!(text.starts_with("**** "), "{text}");
    }

    #[cfg(feature = "native")]
    #[test]
    fn a_host_gets_the_final_message_in_the_listing_and_the_report() {
        let source =
            "variables x,z; binary variable b; equation e; e.. z =g= x + b; x.lo=1; model m /all/;
             option mip=bnb; solve m using mip min z; option mip=scipy; solve m using mip min z;";
        for output in [crate::Output::Summary, crate::Output::Detailed] {
            let out = run(&Job {
                source: source.into(),
                options: Options {
                    output,
                    listing: true,
                    ..Default::default()
                },
            });
            let shown = out["listing"].as_str().unwrap_or_default();
            for (n, text) in [
                "Optimal solution found",
                "HighsModelStatus.kOptimal (with the settings of SciPy)",
            ]
            .iter()
            .enumerate()
            {
                assert!(
                    shown.contains(&format!(" SOLVER MESSAGE            {text}\n")),
                    "{shown}"
                );
                let solve = &out["solves"][n];
                let report = solve.get("report").unwrap_or(solve);
                assert_eq!(report["message"], *text);
            }
            assert!(shown.contains("SOLVER  HIGHS  ") && !shown.contains("SCIPY"));
        }
    }

    #[test]
    fn listing_is_opt_in_and_reports_the_error_location() {
        assert_eq!(
            listing("scalar a;\na=1/0;"),
            "**** EvaluationError (main.gms, line 2): Division by zero\n"
        );
        assert!(run(&Job::default()).get("listing").is_none());
        let shown = listing("$title Annual\nscalar a /1/;display 'Count',a;");
        assert!(shown.contains("Title: Annual\n"));
        assert!(
            shown.ends_with(
                "----      2 Count\n            PARAMETER a                    =        1.000\n"
            ),
            "{shown}"
        );
    }

    #[test]
    fn special_text_and_scalars_stay_distinct() {
        let text = listing("scalar a /eps/; display 'EPS',a; set i /b,aa/;display i;");
        assert!(
            text.contains("----      1 EPS\n            PARAMETER a"),
            "{text}"
        );
        assert!(text.contains("=          EPS\n"), "{text}");
        assert!(text.ends_with("b ,    aa\n"), "{text}");
    }

    #[test]
    fn pages_and_long_table_headings_preserve_sparse_values() {
        let shown = listing(
            "set i /A,B/, j /r1,r2/, k /longheading1,longheading2/; parameter v(i,j,k);v(i,j,k)=ord(i)+ord(j)*ord(k);option v:3:1:1; display v;",
        );
        assert!(shown.contains("INDEX 1 = A\n\n"), "{shown}");
        assert!(shown.contains("longheadi~"), "{shown}");
        assert!(shown.contains("r2       4.000       6.000"), "{shown}");
    }

    #[cfg(feature = "native")]
    #[test]
    fn listed_solve_values_are_captured_before_later_assignments() {
        let job=Job{
            source:"variables X,z;equation f; f.. z=e=2*x-5; x.lo=2; model md/all/; option lp=simplex; solve md using lp min z; X.l=99;display x.l;".into(),
            options:Options{listing:true,solve_times:Some(vec![[0.,0.25]]),..Default::default()}
        };
        let mut result = run(&job);
        let Value::String(listing) = result["listing"].take() else {
            panic!("{result}");
        };
        assert!(listing.contains("  f..  z - 2*X =e= -5 ;"), "{listing}");
        assert!(
            listing.contains("**** OBJECTIVE VALUE   -1.0000"),
            "{listing}"
        );
        assert!(listing.contains("     0.2500 s"), "{listing}");
        assert!(
            listing.contains("2.000        2.000         +INF"),
            "{listing}"
        );
        assert!(listing.ends_with("99.000\n"), "{listing}");
    }
}
