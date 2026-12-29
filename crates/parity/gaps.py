"""Group fallback requests without exposing filenames, sources or diagnostics."""

import re
from collections import Counter

# Classify only the first stopping condition. Match the fixed part of a
# diagnostic, never a case identifier. Keep unknown causes in the total.
CAUSES = (
    (
        (
            "collected equation does not certify",
            "original equation does not certify",
            "nonlinear solution violates",
            "cannot confirm original nonlinear",
        ),
        "Nonlinear feasibility or coefficient evidence",
        "Keep both checks and report a failed verification when it is conclusive",
    ),
    (
        ("cannot enclose free CNS", "cannot enclose original CNS"),
        "Square system enclosures",
        "Extend the interval checks for original and free rows",
    ),
    (
        (
            "nonlinear stationary point",
            "inconclusive restarts",
            "nearby iterate",
            "continued descent",
            "active system exceeds",
            "nonlinear feasibility tolerance",
        ),
        "Local descent or independent retry",
        "Complete the search within the existing limits",
    ),
    (
        ("unconfirmed IPOPT status", "IPOPT attempt exhausted"),
        "IPOPT termination",
        "Return the verified status and retain the last iterate",
    ),
    (
        (
            "tiny nonlinear objective",
            "secondary IPOPT objective",
            "rounded objective plateau",
        ),
        "Objective units",
        "Retry in scaled units and verify after restoring the original model",
    ),
    (
        ("unfolded equation function",),
        "Equation functions",
        "Support the existing functions in generation, differentiation and verification together",
    ),
    (
        ("non-finite equation", "invalid bounds", "invalid nonlinear bounds"),
        "Nonfinite data or invalid bounds",
        "Match the reference refusal or evaluation status",
    ),
    (
        ("This statement is nested too deeply",),
        "Parser nesting",
        "Distinguish accepted deep inputs from deliberate recursion limits",
    ),
    (
        ("unexpected read of", "unconsumed host readings"),
        "Host input replay",
        "Reconcile the order of clock and memory reads",
    ),
    (
        ("preprocessor directive $funclibin",),
        "External function directives",
        "Match declarations and refusals without loading untrusted code",
    ),
    (
        (
            "function jobstatus",
            "nested model execution",
            "asynchronous external command",
        ),
        "Host job management",
        "Implement only through an explicitly enabled host",
    ),
    (
        ("requested solver", "HiGHS rejected a call"),
        "Solver routing or unavailable backend",
        "Match supported routes and preserve explicit failures",
    ),
    (
        ("set attribute",),
        "Set attributes",
        "Complete the supported attribute semantics",
    ),
)


def cause(group, record):
    if group == "manage":
        return "Private workflow", "Investigate in the isolated replay"
    if record.get("oracle_failure") or record.get("reason", "").startswith(
        "reference "
    ):
        return (
            "Missing Python observation",
            "Measure separately before attributing a Rust gap",
        )
    why = re.sub(r"^\d+: ", "", record.get("reason", ""))
    for prefixes, label, action in CAUSES:
        if why.startswith(prefixes):
            return label, action
    return "Other engine gaps", "Review the first unsupported operation in each replay"


def count(group, records, counts):
    for record in records:
        if record["status"] == "unsupported":
            counts.setdefault(cause(group, record), Counter())[group] += 1


def note(counts):
    lines = [
        "",
        "## Fallback causes",
        "",
        "Each unsupported or unmeasured job contributes its first stopping condition",
        "once. A missing Python observation does not establish a need for fallback.",
        "A matching refusal is a completed comparison. Ordinary differences and",
        "engine failures remain separate from this list.",
        "",
    ]
    for (name, action), groups in sorted(
        counts.items(), key=lambda item: (-item[1].total(), item[0][0])
    ):
        sources = ", ".join(f"{key} {n}" for key, n in sorted(groups.items()))
        lines.append(f"- **{name}** — {groups.total()} ({sources}). {action}.")
    if not counts:
        lines.append("No unsupported or unmeasured jobs in the reported groups.")
    return "\n".join(lines) + "\n"
