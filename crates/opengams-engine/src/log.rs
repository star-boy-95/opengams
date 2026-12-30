//! What a program says to its user, in the order of the statements.
use serde::Serialize;
use std::rc::Rc;

/// The host's way to show a line while the program runs.
pub trait Listener: std::fmt::Debug {
    fn say(&self, text: &str);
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
        if let Some(listener) = &self.listener {
            listener.say(&text);
        }
        self.lines.push(text);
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
        fn say(&self, text: &str) {
            self.0.borrow_mut().push(text.into());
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
}
