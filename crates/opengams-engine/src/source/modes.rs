//! Each source line carries the directive state at that line. Resolve
//! spellings during preprocessing so tuple evaluation only tests a bit.

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Mode {
    CheckErrorLevel,
    Delim,
    Digit,
    Dollar,
    DotL,
    DotScale,
    EcImplicitLoad,
    Embedded,
    Empty,
    End,
    EolCom,
    Eps,
    EpsToZero,
    ExternalInput,
    ExternalOutput,
    Filtered,
    Global,
    IdcProtect,
    ImplicitAssign,
    Include,
    Inline,
    Listing,
    Local,
    Log,
    Macro,
    Margin,
    Multi,
    MultiR,
    Order,
    Recurse,
    StrictSingleton,
    SuffixAlgebraVars,
    SuffixDlVars,
    SymList,
    SymXref,
    Troll,
    UelList,
    UelXref,
    Undf,
    Uni,
    Upper,
    Verbatim,
    Warning,
}

impl Mode {
    pub(super) fn parse(text: &str) -> Option<Self> {
        Some(match text {
            "checkerrorlevel" => Self::CheckErrorLevel,
            "delim" => Self::Delim,
            "digit" => Self::Digit,
            "dollar" => Self::Dollar,
            "dotl" => Self::DotL,
            "dotscale" => Self::DotScale,
            "ecimplicitload" => Self::EcImplicitLoad,
            "embedded" => Self::Embedded,
            "empty" => Self::Empty,
            "end" => Self::End,
            "eolcom" => Self::EolCom,
            "eps" => Self::Eps,
            "epstozero" => Self::EpsToZero,
            "externalinput" => Self::ExternalInput,
            "externaloutput" => Self::ExternalOutput,
            "filtered" => Self::Filtered,
            "global" => Self::Global,
            "idcprotect" => Self::IdcProtect,
            "implicitassign" => Self::ImplicitAssign,
            "include" => Self::Include,
            "inline" => Self::Inline,
            "listing" => Self::Listing,
            "local" => Self::Local,
            "log" => Self::Log,
            "macro" => Self::Macro,
            "margin" => Self::Margin,
            "multi" => Self::Multi,
            "multir" => Self::MultiR,
            "order" => Self::Order,
            "recurse" => Self::Recurse,
            "strictsingleton" => Self::StrictSingleton,
            "suffixalgebravars" => Self::SuffixAlgebraVars,
            "suffixdlvars" => Self::SuffixDlVars,
            "symlist" => Self::SymList,
            "symxref" => Self::SymXref,
            "troll" => Self::Troll,
            "uellist" => Self::UelList,
            "uelxref" => Self::UelXref,
            "undf" => Self::Undf,
            "uni" => Self::Uni,
            "upper" => Self::Upper,
            "verbatim" => Self::Verbatim,
            "warning" => Self::Warning,
            _ => return None,
        })
    }

    const fn mask(self) -> u64 {
        1 << (self as u8)
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Modes(u64);

impl Modes {
    /// Query a directive by its lowercase spelling.
    pub fn enabled(self, name: &str) -> bool {
        Mode::parse(name).is_some_and(|flag| self.has(flag))
    }

    pub(crate) fn has(self, flag: Mode) -> bool {
        self.0 & flag.mask() != 0
    }

    pub(super) fn switch(&mut self, flag: Mode, on: bool) {
        if on {
            self.0 |= flag.mask();
        } else {
            self.0 &= !flag.mask();
        }
    }
}

impl Default for Modes {
    fn default() -> Self {
        const ENABLED: u64 = Mode::EcImplicitLoad.mask()
            | Mode::Empty.mask()
            | Mode::Filtered.mask()
            | Mode::IdcProtect.mask()
            | Mode::Include.mask()
            | Mode::Listing.mask()
            | Mode::Local.mask()
            | Mode::Log.mask()
            | Mode::Macro.mask()
            | Mode::Order.mask()
            | Mode::StrictSingleton.mask()
            | Mode::SuffixAlgebraVars.mask()
            | Mode::SymList.mask();
        Self(ENABLED)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn line_modes_are_independent() {
        let mut a = Modes::default();
        assert!(!a.has(Mode::Uni));
        assert!(a.has(Mode::StrictSingleton));
        let before = a;
        a.switch(Mode::parse("uni").unwrap(), true);
        a.switch(Mode::StrictSingleton, false);
        assert!(a.has(Mode::Uni));
        assert!(!a.has(Mode::StrictSingleton));
        assert!(!before.has(Mode::Uni));
        assert!(before.has(Mode::StrictSingleton));
        assert!(Mode::parse("anything").is_none());
    }
}
