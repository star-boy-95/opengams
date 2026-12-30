//! What a program says to its user, in the order of the statements.
use serde::Serialize;
use std::io::Write;
use std::rc::Rc;

/// The host's way to show a line while the program runs.
pub trait Listener: std::fmt::Debug {
    fn say(&self, text: &str, warning: bool);
}

#[derive(Debug, Default, Serialize)]
#[serde(transparent)]
pub(crate) struct Log {
    pub lines: Vec<String>,
    #[serde(skip)]
    pub listener: Option<Rc<dyn Listener>>,
}

impl Log {
    pub fn push(&mut self, text: String) {
        self.keep(text, false);
    }

    /// Say it, and keep it for the caller.
    pub fn keep(&mut self, text: String, warning: bool) {
        if let Some(listener) = &self.listener {
            listener.say(&text, warning);
        }
        self.lines.push(text);
    }

    /// A warning that is not part of the program's own log.
    pub fn warn(&self, text: &str) {
        match &self.listener {
            Some(listener) => listener.say(text, true),
            None => {
                let _ = writeln!(std::io::stderr().lock(), "{text}");
            }
        }
    }
}

impl Extend<String> for Log {
    fn extend<T: IntoIterator<Item = String>>(&mut self, texts: T) {
        texts.into_iter().for_each(|text| self.push(text));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, Options, Output, run};
    use std::cell::RefCell;

    #[derive(Debug, Default)]
    struct Heard(RefCell<Vec<String>>);
    impl Listener for Heard {
        fn say(&self, text: &str, warning: bool) {
            let mark = if warning { "! " } else { "" };
            self.0.borrow_mut().push(format!("{mark}{text}"));
        }
    }

    #[test]
    fn a_listener_hears_every_message_once_and_in_order() {
        let heard = Rc::new(Heard::default());
        let source =
            "$log one\nset i /1/;\n$log two\nfile f; put_utility f 'log' / 'three'; abort 'x';";
        let out = run(&Job {
            source: source.into(),
            options: Options {
                output: Output::Summary,
                listener: Some(heard.clone()),
                ..Default::default()
            },
        });
        assert_eq!(out["error"]["message"], "Aborted: x", "{out}");
        assert!(out.get("messages").is_none());
        assert_eq!(*heard.0.borrow(), ["one", "two", "three"]);
    }

    #[test]
    fn warnings_reach_the_listener() {
        let heard = Rc::new(Heard::default());
        let source = "$ifThen a==b\n$else\n$else\n$endIf\n$onDigit\nscalar a /1e-275/, b; b = 1e-276 * 1e276;\n\
            executeTool 'win32.ShellExecute x';\n\
            variable x; equation e; e.. x =g= 1; model m /e/; option lp = cplex; solve m using lp min x;";
        let out = run(&Job {
            source: source.into(),
            options: Options {
                output: Output::Detailed,
                listener: Some(heard.clone()),
                ..Default::default()
            },
        });
        let tool = "executeTool: the GAMS tool 'win32.ShellExecute' is not available in OpenGAMS and was left out";
        let notice = out["solves"][0]["report"]["message"].as_str().unwrap();
        let notice = notice.rsplit_once("; ").unwrap().0;
        assert!(notice.starts_with("Requested solver 'cplex' is not available; using '"));
        assert_eq!(
            *heard.0.borrow(),
            [
                "! line 3: $else after $else is never used",
                "! line 6: very small exponent in '1e-275' (GAMS warning 595)",
                "! line 6: very small exponent in '1e-276' (GAMS warning 595)",
                &format!("! {tool}"),
                &format!("! {notice}"),
            ]
        );
        assert_eq!(out["state"]["log"], serde_json::json!([tool]));
    }
}
