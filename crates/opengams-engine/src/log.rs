//! What a program says to its user, in the order of the statements.
use serde::Serialize;
use std::io::Write;
use std::rc::Rc;

/// The host's way to show a line while the program runs.
pub trait Listener: std::fmt::Debug {
    fn say(&self, text: &str, warning: bool);
}

/// The host's way to take the record of a solve as soon as it exists. The
/// engine keeps those that it does not take, until the end of the program.
pub trait Recorder: std::fmt::Debug {
    fn solved(&self, record: &serde_json::Value) -> bool;
}

/// The host's way to follow a long program. Each call reports a solve whose
/// results are in place. The host cannot change them, and a later statement
/// can still end the program without a result.
pub trait Progress: std::fmt::Debug {
    fn solved(&self, summary: &serde_json::Value);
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

    #[derive(Debug, Default)]
    struct Taker(RefCell<Vec<String>>);
    impl Recorder for Taker {
        fn solved(&self, record: &serde_json::Value) -> bool {
            assert!(record["problem"]["rows"].is_array());
            self.0.borrow_mut().push(record["objective"].to_string());
            true
        }
    }

    #[test]
    fn the_reply_has_only_the_solves_that_nobody_took() {
        let taker = Rc::new(Taker::default());
        let source = "variable x; equation e; scalar k /0/; e.. x =g= k; model m /e/;
            while(k < 3, k = k + 1; solve m using lp min x);";
        let solve = |output, keep_solves, recorder: Option<Rc<dyn Recorder>>| {
            run(&Job {
                source: source.into(),
                options: Options {
                    output,
                    keep_solves,
                    recorder,
                    listing: true,
                    ..Default::default()
                },
            })
        };
        let kept = solve(Output::Detailed, true, None);
        assert_eq!(kept["solves"].as_array().unwrap().len(), 3);
        for out in [
            solve(Output::Detailed, true, Some(taker.clone())),
            solve(Output::Detailed, false, Some(taker.clone())),
            solve(Output::Summary, false, None),
        ] {
            assert_eq!(out["solves"], serde_json::json!([]));
            let listing = out["listing"].as_str().unwrap();
            assert!(listing.contains("SOLVE #3 M"), "{listing}");
        }
        // Without a listener, the messages stay in the reply.
        let out = solve(Output::Detailed, true, Some(taker.clone()));
        assert!(out["messages"].is_array(), "{out}");
        assert!(out["origins"]["2"].is_array(), "{out}");
        assert_eq!(taker.0.borrow()[..3], ["1.0", "2.0", "3.0"]);
    }

    #[derive(Debug, Default)]
    struct Follower(RefCell<Vec<serde_json::Value>>);
    impl Progress for Follower {
        fn solved(&self, summary: &serde_json::Value) {
            self.0.borrow_mut().push(summary.clone());
        }
    }

    #[test]
    fn progress_hears_each_solve_before_the_program_ends() {
        let follower = Rc::new(Follower::default());
        let out = run(&Job {
            source: "variable x; equation e; scalar k /0/; e.. x =g= k; model m /e/;
                while(k < 2, k = k + 1; solve m using lp min x);
                positive variable y; equation f; f.. y =l= -1; model n /f/;
                solve n using lp max y; abort 'stop';"
                .into(),
            options: Options {
                progress: Some(follower.clone()),
                ..Default::default()
            },
        });
        assert_eq!(out["error"]["message"], "Aborted: stop", "{out}");
        let heard = follower.0.borrow();
        assert_eq!(heard.len(), 3, "{heard:?}");
        assert_eq!(heard[1]["objective"], 2.0);
        assert_eq!(heard[1]["max_infeasibility"], 0.0);
        assert_eq!(
            (&heard[1]["rows"], &heard[1]["cols"]),
            (&1.into(), &1.into())
        );
        assert_eq!(heard[2]["model_status"], out["solves"][2]["model_status"]);
        assert_ne!(heard[2]["model_status"], 1, "{heard:?}");
    }

    #[test]
    fn displays_that_nobody_wants_are_not_kept() {
        let source = "scalar a /2/; display a; display 'text', a; abort 'stop', a;";
        for (listing, kept) in [(false, 0), (true, 4)] {
            let out = run(&Job {
                source: source.into(),
                options: Options {
                    output: Output::Summary,
                    keep_solves: false,
                    listing,
                    ..Default::default()
                },
            });
            assert_eq!(out["error"]["message"], "Aborted: stop (a)", "{out}");
            assert_eq!(out["displays"].as_array().unwrap().len(), kept, "{out}");
        }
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
