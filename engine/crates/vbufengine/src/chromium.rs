//! What Chromium, and every Electron program with it, exposes differently from Firefox.
//!
//! Chromium gives each run of text an accessible of its own, a static text leaf, as a child of the
//! element whose text holds it; that element's text then holds the run's characters themselves, and
//! an embedded object character only for each of its other children. Firefox exposes no text leaves,
//! so there the n-th embedded object character is simply the n-th child.

use std::collections::HashMap;

use crate::tables::ROLE_NAMES;
use crate::walk::Obj;

/// Whether a document attribute holds the document's address: Firefox's DocURL, Chromium's URI.
pub fn is_doc_url(key: &str) -> bool {
    key == "DocURL" || key == "URI"
}

/// The language an object's Locale names, when it is one a page gave as a language tag. Chromium
/// answers every object's Locale with its own process's locale as POSIX writes it, C.UTF-8 or
/// pl_PL.UTF-8, whatever language the page marks, which says nothing of the text's language.
pub fn page_language(locale: &str) -> Option<&str> {
    let posix = matches!(locale, "C" | "POSIX") || locale.contains(['.', '_', '@']);
    (!locale.is_empty() && !posix).then_some(locale)
}

/// The children that an object's embedded object characters stand for, in order, given how many of
/// those characters its text has.
pub fn embedded_children<'a>(
    o: &'a Obj,
    objs: &HashMap<String, Obj>,
    embedded: usize,
) -> Vec<&'a String> {
    // A child the application said was gone as it was walked, as one removed between the parent's
    // children and its text were read, stands for no character of the text.
    let alive: Vec<&String> = o
        .children
        .iter()
        .filter(|c| !objs.get(*c).is_some_and(|k| k.gone))
        .collect();
    if alive.len() <= embedded {
        return alive;
    }
    alive
        .into_iter()
        .filter(|c| !objs.get(*c).is_some_and(is_text_leaf))
        .collect()
}

/// A run of text, a line break or a list marker, whose characters are in its parent's text, as
/// Chromium's static objects without children are. Firefox's are images whose picture did not load,
/// which stand for an embedded object character.
pub(crate) fn is_text_leaf(o: &Obj) -> bool {
    ROLE_NAMES.get(o.role as usize).copied() == Some("static")
        && o.children.is_empty()
        && o.attr("tag") != Some("img")
}

/// Whether an object may be a text leaf, as far as what a GetTree gives of it tells, without its
/// role: a run of text or a line break has no children and, being no element, no tag. Firefox gives
/// every element's object its tag, and an object taken for a leaf wrongly costs only a call for its
/// parent's text.
pub(crate) fn may_be_text_leaf(o: &Obj) -> bool {
    o.children.is_empty() && o.attr("tag").is_none()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn obj(role: &str, tag: Option<&str>, children: &[&str]) -> Obj {
        let role = ROLE_NAMES.iter().position(|r| *r == role).unwrap() as u32;
        Obj {
            role,
            children: children.iter().map(|c| c.to_string()).collect(),
            attributes: tag
                .map(|t| vec![("tag".to_owned(), t.to_owned())])
                .unwrap_or_default(),
            ..Default::default()
        }
    }

    #[test]
    fn a_process_locale_is_no_page_language() {
        assert_eq!(page_language("pl"), Some("pl"));
        assert_eq!(page_language("en-GB"), Some("en-GB"));
        for locale in [
            "",
            "C",
            "POSIX",
            "C.UTF-8",
            "pl_PL.UTF-8",
            "en_US",
            "sr_RS@latin",
        ] {
            assert_eq!(page_language(locale), None, "{locale}");
        }
    }

    #[test]
    fn text_leaves_are_skipped_only_when_children_outnumber_embedded_characters() {
        let mut objs = HashMap::new();
        objs.insert("/a/2".to_owned(), obj("static", None, &[]));
        objs.insert("/a/3".to_owned(), obj("link", Some("a"), &["/a/4"]));
        objs.insert("/a/4".to_owned(), obj("static", None, &[]));
        objs.insert("/a/5".to_owned(), obj("static", None, &[]));
        objs.insert("/a/6".to_owned(), obj("static", Some("img"), &[]));
        objs.insert("/a/7".to_owned(), obj("static", Some("::marker"), &[]));
        // "Read <link> or <image>.", as Chromium gives it.
        let paragraph = obj("paragraph", Some("p"), &["/a/2", "/a/3", "/a/5", "/a/6"]);
        assert_eq!(
            embedded_children(&paragraph, &objs, 2),
            vec!["/a/3", "/a/6"]
        );
        // A list item's marker and link.
        let item = obj("list item", Some("li"), &["/a/7", "/a/3"]);
        assert_eq!(embedded_children(&item, &objs, 1), vec!["/a/3"]);
        // As Firefox gives it, with no text leaves.
        let paragraph = obj("paragraph", Some("p"), &["/a/3", "/a/6"]);
        assert_eq!(
            embedded_children(&paragraph, &objs, 2),
            vec!["/a/3", "/a/6"]
        );
    }

    #[test]
    fn a_child_gone_as_it_was_walked_stands_for_no_character() {
        let mut objs = HashMap::new();
        objs.insert("/a/3".to_owned(), obj("link", Some("a"), &[]));
        objs.insert(
            "/a/8".to_owned(),
            Obj {
                gone: true,
                ..Obj::default()
            },
        );
        objs.insert("/a/6".to_owned(), obj("static", Some("img"), &[]));
        // Firefox's paragraph, whose child /a/8 went between its children and its text being read.
        let paragraph = obj("paragraph", Some("p"), &["/a/3", "/a/8", "/a/6"]);
        assert_eq!(
            embedded_children(&paragraph, &objs, 2),
            vec!["/a/3", "/a/6"]
        );
    }
}
