//! Numeric constants expanded between percent signs before parsing.
//! Model and solver statuses are one-based; control options are zero-based.
use crate::error::{Diagnostic, Result};

pub(super) fn expand(family: &str, key: &str, original: &str, line: usize) -> Result<String> {
    let (first, names) = match family {
        "modelstat" => (
            1,
            "optimal locallyoptimal unbounded infeasible locallyinfeasible \
            intermediateinfeasible feasiblesolution integersolution intermediatenoninteger \
            integerinfeasible licensingproblem errorunknown errornosolution nosolutionreturned \
            solvedunique solved solvedsingular unboundednosolution infeasiblenosolution",
        ),
        "solvestat" => (
            1,
            "normalcompletion iterationinterrupt resourceinterrupt terminatedbysolver \
            evaluationinterrupt capabilityproblems licensingproblems userinterrupt setupfailure \
            solverfailure internalsolverfailure solveprocessingskipped systemfailure",
        ),
        "handlestatus" => (0, "unknown running ready failure"),
        "solprint" if matches!(key, "summary" | "report" | "quiet") => (0, "summary report quiet"),
        "solprint" => (0, "off on silent"),
        "solveopt" => (0, "replace merge clear"),
        "solvelink" if key == "threads" => return Ok("6".into()),
        "solvelink" => (
            0,
            "chainscript callscript callmodule asyncgrid asyncsimulate loadlibrary \
            asyncthreads threadssimulate",
        ),
        _ => return Ok(format!("%{original}%")),
    };
    names
        .split_ascii_whitespace()
        .position(|name| name == key)
        .map(|index| (index + first).to_string())
        .ok_or_else(|| Diagnostic::lex(line, 1, format!("Unknown constant %{original}%")))
}

#[cfg(test)]
mod tests {
    use crate::{Job, source::preprocess};

    #[test]
    fn statuses_and_aliases() {
        let p = preprocess(&Job{
            source:"%modelSTAT.locallyOptimal% %solvestat.NormalCompletion% %handleStatus.unknown% %SolPrint.quiet% %solveOpt.clear% %solveLink.threads% %solveLink.asyncThreads% %sOmE.Unknown%".into(),
            ..Job::default()
        }).unwrap();
        assert_eq!(p.text, "2 1 0 2 2 6 6 %sOmE.Unknown%");
        let e = preprocess(&Job {
            source: "scalar x;\nx=%modelStat.Fine%;".into(),
            ..Job::default()
        })
        .unwrap_err();
        assert_eq!(e.line, 2);
        assert_eq!(e.kind, "LexError");
        assert_eq!(e.message, "Unknown constant %modelStat.Fine%");
    }
}
