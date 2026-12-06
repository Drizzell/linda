//! Writing objects as the render stream libnvdaVbuf builds NVDA's buffer from, by the rules of
//! nvdaHelper/vbufBackends/gecko_ia2/gecko_ia2.cpp fillVBuf, which NVDA uses for Firefox on Windows.
//!
//! The stream is UTF-16 code units:
//!   C<docHandle>,<ID>,<flags>,<n>;  opens a control field, followed by n pairs of name and value;
//!                                   flags 1 is isBlock, 2 isHidden
//!   T<text><n>;                     a text field in the open control field, followed by n pairs
//!   E                               closes the open control field
//!   S<docHandle>,<ID>;              in an update: the next field replaces the one with this identifier
//!   R<docHandle>,<ID>;              in an update: the field with this identifier, kept as it is
//! where a string is <length in units>:<units>.

use std::borrow::Cow;
use std::collections::{HashMap, HashSet};
use std::fmt::Write as _;

use crate::tables::*;
use crate::walk::{Obj, has, iface_bit};

const EMBEDDED_OBJECT: char = '\u{fffc}';
const EMPTY_TEXT: &str = " ";
/// Fields nested deeper than this are written flat, one after another inside the field at this
/// depth, in the order they come. Each level of nesting is a level of recursion here, on the
/// engine's thread, and in the buffer's storage on NVDA's threads, so a page nested deeper would
/// overflow a stack and take the whole reader down. No page nests a thousand levels for its
/// reader's sake.
pub const MAX_DEPTH: usize = 1000;

/// What an object's ancestors decide about how it is rendered.
#[derive(Debug, Clone, Copy, Default)]
pub struct Ctx {
    /// The table being rendered, until a cell of it is reached.
    pub table_id: Option<i32>,
    pub in_link: bool,
    pub ignore_unlabelled_graphics: bool,
    /// An ancestor reads its name as content, so nothing under it is kept on a re-render.
    pub no_reuse: bool,
}

/// Parses a path's tail: `None` if empty or `"root"` (no field), `Some(Some(id))` if numeric,
/// `Some(None)` if non-numeric and requiring [`crate::named`].
fn parse_numeric_id(path: &str) -> Option<Option<i32>> {
    let tail = path.rsplit('/').next()?;
    if let Ok(n) = tail.parse::<u32>() {
        return Some(Some(n as i32));
    }
    (!tail.is_empty() && tail != "root").then_some(None)
}

pub(crate) fn is_named_path(path: &str) -> bool {
    matches!(parse_numeric_id(path), Some(None))
}

/// The number at the end of the object path, cast to signed 32 bits as virtualBuffers.atspi does:
/// the ATK bridge counts up from 1 and never reuses one, Qt counts from 2^31. A path ending in
/// anything else but an application's root is given a number by [`crate::named`]; the root is
/// given no field.
#[cfg(test)]
pub fn id_of(path: &str) -> Option<i32> {
    match parse_numeric_id(path)? {
        Some(n) => Some(n),
        None => Some(crate::named::id(path)),
    }
}

/// Doc-scoped variant of [`id_of`], attaching any allocated non-numeric ID to `doc_id` for
/// automatic eviction when the document closes or updates.
pub(crate) fn id_of_for_doc(doc_id: u64, path: &str) -> Option<i32> {
    match parse_numeric_id(path)? {
        Some(n) => Some(n),
        None => Some(crate::named::id_for_doc(doc_id, path)),
    }
}

/// Gecko fills the second unit of each astral character with U+FEFF, so that its text has as many
/// characters as UTF-16 units; dropping the filler lines its offsets up with the buffer's again.
fn strip_filler(text: &str) -> Cow<'_, str> {
    if !text.contains('\u{feff}') {
        return Cow::Borrowed(text);
    }
    let mut out = String::with_capacity(text.len());
    let mut last_astral = false;
    for c in text.chars() {
        if c == '\u{feff}' && last_astral {
            last_astral = false;
            continue;
        }
        last_astral = c as u32 > 0xffff;
        out.push(c);
    }
    Cow::Owned(out)
}

/// utils.cpp getNameForURL: the last part of an address's path without its extension, with its
/// query and fragment, at most 30 characters.
pub fn name_for_url(url: &str) -> String {
    let url: Vec<char> = url.chars().collect();
    if url.is_empty() {
        return String::new();
    }
    let find = |c: char| url.iter().position(|x| *x == c);
    let rfind = |c: char, before: usize| url[..before.min(url.len())].iter().rposition(|x| *x == c);
    let colon = find(':');
    if let Some(cp) = colon
        && url[cp..].iter().take(3).collect::<String>() != "://"
    {
        let lower: String = url.iter().take(11).collect::<String>().to_lowercase();
        if lower == "data:image/" {
            return String::new();
        }
        return url[cp + 1..].iter().collect();
    }
    let query = rfind('?', url.len());
    let anchor = rfind('#', url.len());
    let mut strip_extension = true;
    let path_end_excl = query.or(anchor).unwrap_or(url.len());
    let mut end: Option<usize> = path_end_excl.checked_sub(1);
    if let Some(e) = end
        && url[e] == '/'
    {
        end = e.checked_sub(1);
        strip_extension = false;
    }
    let mut start = 0;
    if let Some(e) = end {
        match rfind('/', e + 1) {
            None => start = 0,
            Some(s) => {
                start = s + 1;
                if strip_extension && colon.is_some_and(|cp| start == cp + 3) {
                    strip_extension = false;
                }
            }
        }
        if strip_extension
            && let Some(dot) = rfind('.', e + 1)
            && dot > start
        {
            end = Some(dot - 1);
        }
    }
    let mut name: String = match end {
        Some(e) if e + 1 >= start => url[start..=e].iter().collect(),
        _ => String::new(),
    };
    if let Some(q) = query {
        let stop = anchor.filter(|a| *a > q).unwrap_or(url.len());
        name.push(' ');
        name.extend(&url[q + 1..stop]);
    }
    if let Some(a) = anchor {
        name.push(' ');
        name.extend(&url[a + 1..]);
    }
    if name.chars().count() > 30 {
        name = name.chars().take(30).collect::<String>() + "\u{2026}";
    }
    name
}

/// What rendering decided about each field written, for the next update to go by.
pub struct Mark {
    pub path: String,
    pub child_reuse: bool,
    pub escalate: bool,
    pub child_ctx: Ctx,
}

pub struct Renderer<'a> {
    objs: &'a HashMap<String, Obj>,
    doc_handle: i32,
    doc_id: Option<u64>,
    root: &'a str,
    /// Stop at the first object not yet fetched in full, for the top of a document still being
    /// walked.
    prefix_only: bool,
    /// Children written as R.
    reuse: &'a HashSet<String>,
    pub out: Vec<u16>,
    /// Non-numeric IDs assigned or referenced while rendering this document.
    pub named_ids: HashSet<i32>,
    seen: HashSet<&'a str>,
    pub stopped: bool,
    pub nodes: usize,
    pub marks: Vec<Mark>,
    /// Units of text written so far, and how many of them are neither space nor private use, for
    /// utils.cpp nodeHasUsefulContent.
    units: usize,
    useful_units: usize,
    /// The language of the object being written, from it or its nearest ancestor that has one,
    /// which each text field carries as gecko_ia2.cpp gives it from IA2 locale.
    language: Option<&'a str>,
    /// Objects below MAX_DEPTH waiting to be written flat, with their context and language.
    deferred: Vec<(&'a str, Ctx, Option<&'a str>)>,
    flattening: bool,
    /// Reusable non-reentrant scratch buffer for a single control field's attribute pairs.
    attr_buf: Vec<u16>,
    /// Reusable scratch buffer for rare table header cell lists.
    header_buf: String,
}

const _: () = {
    let mut i = 0;
    while i < NVDA_STATES.len() {
        assert!(NVDA_STATES[i].1.is_power_of_two());
        i += 1;
    }
    assert!(STATE_UNAVAILABLE.is_power_of_two());
    assert!(STATE_INVISIBLE.is_power_of_two());
    assert!(STATE_OFFSCREEN.is_power_of_two());
    assert!(STATE_COLLAPSED.is_power_of_two());
    assert!(STATE_LINKED.is_power_of_two());
    assert!(STATE_HALFCHECKED.is_power_of_two());
    assert!(STATE_INDETERMINATE.is_power_of_two());
    assert!(STATE_FOCUSABLE.is_power_of_two());
    assert!(STATE_READONLY.is_power_of_two());
    assert!(STATE_EDITABLE.is_power_of_two());
    assert!(STATE_CHECKED.is_power_of_two());
    assert!(STATE_PRESSED.is_power_of_two());
    assert!(STATE_CHECKABLE.is_power_of_two());
};

fn fmt_u64_u16(mut v: u64, buf: &mut [u16; 20]) -> &[u16] {
    if v == 0 {
        buf[19] = b'0' as u16;
        return &buf[19..];
    }
    let mut i = buf.len();
    while v != 0 {
        i -= 1;
        buf[i] = b'0' as u16 + (v % 10) as u16;
        v /= 10;
    }
    &buf[i..]
}

fn push_u64(out: &mut Vec<u16>, v: u64) {
    let mut buf = [0u16; 20];
    out.extend_from_slice(fmt_u64_u16(v, &mut buf));
}

fn push_usize(out: &mut Vec<u16>, v: usize) {
    push_u64(out, v as u64);
}

fn push_i32(out: &mut Vec<u16>, v: i32) {
    if v < 0 {
        out.push(b'-' as u16);
    }
    push_u64(out, u64::from(v.unsigned_abs()));
}

pub(crate) fn push_replace_prefix(out: &mut Vec<u16>, doc_handle: i32, id: i32) {
    out.push(b'S' as u16);
    push_i32(out, doc_handle);
    out.push(b',' as u16);
    push_i32(out, id);
    out.push(b';' as u16);
}

fn push_string(out: &mut Vec<u16>, s: &str) {
    if s.is_ascii() && !s.as_bytes().contains(&0) {
        push_usize(out, s.len());
        out.push(b':' as u16);
        out.reserve(s.len());
        out.extend(s.bytes().map(u16::from));
        return;
    }
    let len: usize = s
        .chars()
        .filter(|&c| c != '\0')
        .map(char::len_utf16)
        .sum();
    push_usize(out, len);
    out.push(b':' as u16);
    out.reserve(len);
    out.extend(s.encode_utf16().filter(|&u| u != 0));
}

fn push_pair(buf: &mut Vec<u16>, count: &mut usize, k: &str, v: &str) {
    push_string(buf, k);
    push_string(buf, v);
    *count += 1;
}

fn push_pair_u32(buf: &mut Vec<u16>, count: &mut usize, k: &str, v: u32) {
    push_string(buf, k);
    let mut digits = [0u16; 20];
    let s = fmt_u64_u16(u64::from(v), &mut digits);
    push_usize(buf, s.len());
    buf.push(b':' as u16);
    buf.extend_from_slice(s);
    *count += 1;
}

fn push_pair_i32(buf: &mut Vec<u16>, count: &mut usize, k: &str, v: i32) {
    push_string(buf, k);
    let mut digits = [0u16; 20];
    let s = fmt_u64_u16(u64::from(v.unsigned_abs()), &mut digits);
    let neg = v < 0;
    push_usize(buf, s.len() + usize::from(neg));
    buf.push(b':' as u16);
    if neg {
        buf.push(b'-' as u16);
    }
    buf.extend_from_slice(s);
    *count += 1;
}

fn push_state_pair(buf: &mut Vec<u16>, count: &mut usize, state_bit: u64) {
    const PREFIX: [u16; 6] = [
        b's' as u16,
        b't' as u16,
        b'a' as u16,
        b't' as u16,
        b'e' as u16,
        b'_' as u16,
    ];
    let mut digits = [0u16; 20];
    let s = fmt_u64_u16(state_bit, &mut digits);
    push_usize(buf, PREFIX.len() + s.len());
    buf.push(b':' as u16);
    buf.extend_from_slice(&PREFIX);
    buf.extend_from_slice(s);
    buf.extend_from_slice(&[b'1' as u16, b':' as u16, b'1' as u16]);
    *count += 1;
}

fn nvda_states(raw: [u32; 2], role: u32) -> u64 {
    let mut s = 0u64;
    for &(b, v) in &NVDA_STATES {
        if has(raw, b) {
            s |= v;
        }
    }
    if !has(raw, ATSPI_SENSITIVE) && !has(raw, ATSPI_ENABLED) && role != ROLE_ICON {
        s |= STATE_UNAVAILABLE;
    }
    if !has(raw, ATSPI_VISIBLE) {
        s |= STATE_INVISIBLE;
    }
    if has(raw, ATSPI_EXPANDABLE) && !has(raw, ATSPI_EXPANDED) {
        s |= STATE_COLLAPSED;
    }
    if has(raw, ATSPI_INDETERMINATE) {
        if role == ROLE_CHECKBOX || role == ROLE_CHECKMENUITEM {
            s |= STATE_HALFCHECKED;
        } else {
            s |= STATE_INDETERMINATE;
        }
    }
    if role == ROLE_LINK {
        s |= STATE_LINKED;
    }
    if role != ROLE_LIST && role != ROLE_LISTITEM && s & STATE_READONLY != 0 {
        s &= !STATE_EDITABLE;
    }
    if s & STATE_HALFCHECKED != 0 {
        s &= !STATE_CHECKED;
    }
    s
}

/// Object attributes NVDA reads from the buffer, copied as they are.
const COPIED_ATTRIBUTES: [&str; 14] = [
    "level",
    "xml-roles",
    "tag",
    "display",
    "explicit-name",
    "posinset",
    "setsize",
    "placeholder-text",
    "roledescription",
    "current",
    "haspopup",
    "autocomplete",
    "sort",
    "valuetext",
];

fn format_value(v: f64) -> String {
    if v.fract() == 0.0 && v.abs() < 1e15 {
        format!("{}", v as i64)
    } else {
        format!("{v}")
    }
}

/// What an object says in a few words, for one that another names as its error message: its own
/// text without embedded objects, or its name.
fn summary(objs: &HashMap<String, Obj>, path: &str) -> Option<String> {
    let o = objs.get(path)?;
    let text: String = o
        .text
        .as_deref()
        .unwrap_or("")
        .chars()
        .filter(|c| *c != EMBEDDED_OBJECT)
        .collect();
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if !text.is_empty() {
        return Some(text);
    }
    Some(o.name.trim().to_owned()).filter(|n| !n.is_empty())
}

impl<'a> Renderer<'a> {
    pub fn new(
        objs: &'a HashMap<String, Obj>,
        doc_handle: i32,
        root: &'a str,
        prefix_only: bool,
        reuse: &'a HashSet<String>,
    ) -> Self {
        Renderer {
            objs,
            doc_handle,
            doc_id: None,
            root,
            prefix_only,
            reuse,
            out: Vec::with_capacity(1 << 16),
            named_ids: HashSet::new(),
            seen: HashSet::new(),
            stopped: false,
            nodes: 0,
            marks: Vec::new(),
            units: 0,
            useful_units: 0,
            language: None,
            deferred: Vec::new(),
            flattening: false,
            attr_buf: Vec::with_capacity(256),
            header_buf: String::new(),
        }
    }

    pub(crate) fn for_doc(mut self, doc_id: u64) -> Self {
        self.doc_id = Some(doc_id);
        self
    }

    fn resolve_id(&mut self, path: &str) -> Option<i32> {
        match parse_numeric_id(path)? {
            Some(n) => Some(n),
            None => Some(if let Some(doc_id) = self.doc_id {
                let id = crate::named::id_for_doc(doc_id, path);
                self.named_ids.insert(id);
                id
            } else {
                crate::named::id(path)
            }),
        }
    }

    /// The language path's text is in when its own object does not say: its nearest ancestor's.
    fn language_for(&self, path: &str) -> Option<&'a str> {
        let mut p = self.objs.get(path).and_then(|o| o.parent.as_deref());
        // A chain of parents longer than there are objects goes round a loop, which the engine walks
        // the document again for.
        let mut hops = 0;
        while let Some(here) = p {
            hops += 1;
            if hops > self.objs.len() {
                break;
            }
            let o = self.objs.get(here)?;
            if let Some(l) = o.locale.as_deref().and_then(crate::chromium::page_language) {
                return Some(l);
            }
            p = o.parent.as_deref();
        }
        None
    }

    /// The context path's own children were rendered with: from its nearest rendered ancestor.
    pub fn ctx_for(&self, path: &str) -> Ctx {
        let mut p = self.objs.get(path).and_then(|o| o.parent.as_deref());
        // Bounded as in language_for.
        let mut hops = 0;
        while let Some(here) = p {
            hops += 1;
            if hops > self.objs.len() {
                break;
            }
            let Some(o) = self.objs.get(here) else { break };
            if o.rendered {
                return o.child_ctx;
            }
            p = o.parent.as_deref();
        }
        Ctx::default()
    }

    /// How many fields hold path's in the buffer, as far as the last render left them.
    fn depth_of(&self, path: &str) -> usize {
        let mut depth = 0;
        let mut p = self.objs.get(path).and_then(|o| o.parent.as_deref());
        // Bounded as in language_for.
        let mut hops = 0;
        while let Some(here) = p {
            hops += 1;
            if hops > self.objs.len() {
                break;
            }
            let Some(o) = self.objs.get(here) else { break };
            if o.rendered {
                depth += 1;
            }
            p = o.parent.as_deref();
        }
        depth.min(MAX_DEPTH)
    }

    /// Writes path's field, and everything in it.
    pub fn render(&mut self, path: &str, ctx: Ctx) {
        self.language = self.language_for(path);
        self.node(path, ctx, true, 0);
    }

    /// Writes an S, then path's field.
    pub fn replace(&mut self, path: &str) {
        let Some(id) = self.resolve_id(path) else {
            return;
        };
        push_replace_prefix(&mut self.out, self.doc_handle, id);
        let ctx = self.ctx_for(path);
        self.language = self.language_for(path);
        let depth = self.depth_of(path);
        self.node(path, ctx, true, depth);
    }

    /// Writes a child at depth. Below MAX_DEPTH the child waits until the field above it closes, and
    /// is then written after it, so that nothing nests, and nothing recurses, deeper than one level
    /// below MAX_DEPTH.
    fn child(&mut self, path: &'a str, ctx: Ctx, depth: usize) {
        if depth > MAX_DEPTH + 1 {
            self.deferred.push((path, ctx, self.language));
            return;
        }
        self.node(path, ctx, false, depth);
        if depth == MAX_DEPTH + 1 && !self.flattening {
            self.flattening = true;
            let outer_language = self.language;
            let mut stack: Vec<_> = self.deferred.drain(..).rev().collect();
            while let Some((path, ctx, language)) = stack.pop() {
                self.language = language;
                self.node(path, ctx, false, depth);
                stack.extend(self.deferred.drain(..).rev());
            }
            self.language = outer_language;
            self.flattening = false;
        }
    }

    fn text(&mut self, s: &str) {
        if s.is_empty() || self.stopped {
            return;
        }
        self.out.push(b'T' as u16);
        push_string(&mut self.out, s);
        if let Some(language) = self.language {
            self.out.extend_from_slice(&[b'1' as u16, b';' as u16]);
            push_string(&mut self.out, "language");
            push_string(&mut self.out, language);
        } else {
            self.out.extend_from_slice(&[b'0' as u16, b';' as u16]);
        }
        let n = s.encode_utf16().count();
        self.units += n;
        self.useful_units += s
            .chars()
            .filter(|c| !c.is_whitespace() && !('\u{e000}'..='\u{f8ff}').contains(c))
            .count();
    }

    fn node(&mut self, path: &str, ctx: Ctx, is_start: bool, depth: usize) {
        if self.stopped {
            return;
        }
        // A kept field brings its nesting with it, which a field written flat must not have.
        if !is_start && depth <= MAX_DEPTH && self.reuse.contains(path) {
            if let Some(id) = self.resolve_id(path) {
                self.out.push(b'R' as u16);
                push_i32(&mut self.out, self.doc_handle);
                self.out.push(b',' as u16);
                push_i32(&mut self.out, id);
                self.out.push(b';' as u16);
                // Kept content counts as useful: it was rendered from something.
                self.units += 4;
                self.useful_units += 1;
            }
            return;
        }
        let objs = self.objs;
        let Some((key, o)) = objs.get_key_value(path) else {
            return;
        };
        if o.gone {
            // The application said it was gone as it was walked: there is nothing of it to show.
            return;
        }
        if self.prefix_only && !o.complete() {
            self.stopped = true;
            return;
        }
        if !self.seen.insert(key.as_str()) {
            return;
        }
        let Some(id) = self.resolve_id(path) else {
            for c in &o.children {
                self.child(c.as_str(), ctx, depth + 1);
            }
            return;
        };
        self.nodes += 1;
        let outer_language = self.language;
        if let Some(l) = o.locale.as_deref().and_then(crate::chromium::page_language) {
            self.language = Some(l);
        }
        let raw_name = ROLE_NAMES.get(o.role as usize).copied().unwrap_or("");
        let raw = o.states;
        let tag = o.attr("tag");
        let ifaces = o.interfaces;
        let full_text: Cow<'a, str> = if ifaces & iface_bit("org.a11y.atspi.Text") != 0 {
            strip_filler(o.text.as_deref().unwrap_or(""))
        } else {
            Cow::Borrowed("")
        };
        let mut role = NVDA_ROLES
            .get(o.role as usize)
            .copied()
            .unwrap_or(ROLE_UNKNOWN);
        let mut name: &str = o.name.as_str();
        let mut text: &str = &full_text;
        let xml_first = o
            .attr("xml-roles")
            .and_then(|s| s.split(' ').next())
            .unwrap_or("");
        if raw_name == "embedded" && xml_first == "application" {
            // Both Gecko and Chromium expose ARIA role="application" as ATK_ROLE_EMBEDDED with
            // xml-roles="application". Storing ROLE_APPLICATION lets VBuf boundary searches find it.
            role = ROLE_APPLICATION;
        } else if raw_name == "static" && tag == Some("img") {
            // An image whose picture did not load: Firefox gives its alt text as text.
            role = ROLE_GRAPHIC;
            if name.is_empty() {
                name = full_text.trim();
            }
            text = "";
        } else if raw_name == "static"
            && (tag.is_some() || !o.children.is_empty())
            && !has(raw, ATSPI_EDITABLE)
        {
            // Inline HTML elements (span, abbr, b, code, ...) have ATK_ROLE_STATIC in Gecko where
            // IAccessible2 gives them IA2_ROLE_TEXT_FRAME: their children and text are content
            // rather than replaced by an explicit name such as a title attribute.
            role = ROLE_TEXTFRAME;
        } else if raw_name == "text" || raw_name == "static" {
            role = if has(raw, ATSPI_EDITABLE) {
                ROLE_EDITABLETEXT
            } else {
                ROLE_STATICTEXT
            };
        }
        let states = nvda_states(raw, role);
        let is_root = path == self.root;
        let is_editable = has(raw, ATSPI_EDITABLE) && role != ROLE_DOCUMENT;
        let in_link = ctx.in_link || role == ROLE_LINK;
        let embedded_app = !is_root
            && (raw_name == "embedded" || raw_name == "application" || raw_name == "dialog");
        let unavailable = states & STATE_UNAVAILABLE != 0;
        let never_interactive =
            !is_editable && (is_root || role == ROLE_DOCUMENT || role == ROLE_INTERNALFRAME);
        let mut interactive = !never_interactive
            && (is_editable
                || in_link
                || states & STATE_FOCUSABLE != 0
                || unavailable
                || embedded_app);
        let name_explicit = o.attr("explicit-name") == Some("true");
        let img_map = role == ROLE_GRAPHIC && !o.children.is_empty();
        let name_is_content = embedded_app
            || matches!(
                role,
                ROLE_LINK
                    | ROLE_BUTTON
                    | ROLE_TOGGLEBUTTON
                    | ROLE_MENUITEM
                    | ROLE_HEADING
                    | ROLE_TAB
                    | ROLE_MENUBUTTON
            )
            || (role == ROLE_GRAPHIC && !img_map)
            || (role == ROLE_STATICTEXT && !is_editable)
            || ((role == ROLE_CHECKBOX || role == ROLE_RADIOBUTTON) && !o.label_visible);
        let label_visible = name_explicit
            && !name.is_empty()
            && (!name_is_content || role == ROLE_TABLE)
            && o.label_visible;

        let is_block = if has(raw, ATSPI_MULTI_LINE) {
            true
        } else if let Some(d) = o.attr("display") {
            !matches!(d, "inline" | "inline-block" | "inline-flex")
        } else {
            // A page of Atril's or Evince's document view, whose text is the page's: each page begins
            // a line of its own.
            matches!(
                role,
                ROLE_TABLE
                    | ROLE_TABLECELL
                    | ROLE_SECTION
                    | ROLE_DOCUMENT
                    | ROLE_INTERNALFRAME
                    | ROLE_UNKNOWN
                    | ROLE_SEPARATOR
                    | ROLE_PAGE
            )
        };

        let mut n_attrs = 0usize;
        self.attr_buf.clear();
        push_pair_u32(&mut self.attr_buf, &mut n_attrs, "role", role);
        push_pair(&mut self.attr_buf, &mut n_attrs, "atspi::role", raw_name);
        let mut m = states;
        while m != 0 {
            let bit = m.isolate_lowest_one();
            m &= m - 1;
            push_state_pair(&mut self.attr_buf, &mut n_attrs, bit);
        }
        if !o.attributes.is_empty() {
            for attr_key in COPIED_ATTRIBUTES {
                if let Some(v) = o.attr(attr_key) {
                    push_pair(&mut self.attr_buf, &mut n_attrs, attr_key, v);
                }
            }
        }
        if !name.is_empty() && !name_is_content {
            push_pair(&mut self.attr_buf, &mut n_attrs, "name", name);
        }
        if !o.description.is_empty() {
            push_pair(&mut self.attr_buf, &mut n_attrs, "description", &o.description);
        }
        if name_explicit && !name_is_content && role != ROLE_TABLE && !label_visible {
            push_pair(&mut self.attr_buf, &mut n_attrs, "alwaysReportName", "true");
        }
        if o.action.as_deref() == Some("click") {
            push_pair(&mut self.attr_buf, &mut n_attrs, "atspi::action_click", "1");
        }
        if o.has_details {
            push_pair(&mut self.attr_buf, &mut n_attrs, "hasDetails", "true");
        }
        if let Some(message) = o.error_targets.iter().find_map(|t| summary(objs, t)) {
            push_pair(&mut self.attr_buf, &mut n_attrs, "errorMessage", &message);
        }

        let mut child_ctx = ctx;
        child_ctx.in_link = in_link;
        child_ctx.no_reuse = ctx.no_reuse || name_is_content;
        let mut table_summary: Option<&str> = None;
        let in_table = ctx.table_id.is_some();
        if let Some([row, column, row_span, column_span]) = o.cell {
            push_pair_i32(
                &mut self.attr_buf,
                &mut n_attrs,
                "table-rownumber",
                row.saturating_add(1),
            );
            push_pair_i32(
                &mut self.attr_buf,
                &mut n_attrs,
                "table-columnnumber",
                column.saturating_add(1),
            );
            if column_span > 1 {
                push_pair_i32(
                    &mut self.attr_buf,
                    &mut n_attrs,
                    "table-columnsspanned",
                    column_span,
                );
            }
            if row_span > 1 {
                push_pair_i32(
                    &mut self.attr_buf,
                    &mut n_attrs,
                    "table-rowsspanned",
                    row_span,
                );
            }
            for (hdr_key, headers) in [
                ("table-columnheadercells", &o.column_headers),
                ("table-rowheadercells", &o.row_headers),
            ] {
                if headers.is_empty() {
                    continue;
                }
                self.header_buf.clear();
                for h in headers {
                    if let Some(hid) = self.resolve_id(h) {
                        let _ = write!(&mut self.header_buf, "{},{};", self.doc_handle, hid);
                    }
                }
                if !self.header_buf.is_empty() {
                    push_pair(&mut self.attr_buf, &mut n_attrs, hdr_key, &self.header_buf);
                }
            }
            push_pair_i32(
                &mut self.attr_buf,
                &mut n_attrs,
                "table-id",
                ctx.table_id.unwrap_or(0),
            );
            child_ctx.table_id = None;
        } else if let (Some((rows, columns)), false) = (o.table, in_table) {
            if o.attr("layout-guess") == Some("true") {
                push_pair(&mut self.attr_buf, &mut n_attrs, "table-layout", "1");
            }
            push_pair_i32(&mut self.attr_buf, &mut n_attrs, "table-id", id);
            push_pair_i32(&mut self.attr_buf, &mut n_attrs, "table-rowcount", rows);
            push_pair_i32(&mut self.attr_buf, &mut n_attrs, "table-columncount", columns);
            if rows > 0 || columns > 0 {
                child_ctx.table_id = Some(id);
            }
            if !o.description.is_empty() {
                table_summary = Some(o.description.as_str());
            } else if !name.is_empty() && !label_visible {
                table_summary = Some(name);
            }
        }
        if !o.attributes.is_empty() {
            for (attr, attr_key) in [
                ("rowindex", "table-rownumber-presentational"),
                ("colindex", "table-columnnumber-presentational"),
                ("rowcount", "table-rowcount-presentational"),
                ("colcount", "table-columncount-presentational"),
            ] {
                if let Some(v) = o.attr(attr) {
                    push_pair(&mut self.attr_buf, &mut n_attrs, attr_key, v);
                }
            }
        }

        self.out.push(b'C' as u16);
        push_i32(&mut self.out, self.doc_handle);
        self.out.push(b',' as u16);
        push_i32(&mut self.out, id);
        self.out.push(b',' as u16);
        let flags_at = self.out.len();
        self.out.push(if is_block { b'1' as u16 } else { b'0' as u16 });
        self.out.push(b',' as u16);
        push_usize(&mut self.out, n_attrs);
        self.out.push(b';' as u16);
        self.out.extend_from_slice(&self.attr_buf);

        let start_units = self.units;
        let start_useful = self.useful_units;
        let content_at = self.out.len();
        if let Some(summary_text) = table_summary {
            self.text(summary_text);
        }

        let render_selected_only = (raw_name == "list box" && states & STATE_READONLY == 0)
            || raw_name == "tree"
            || raw_name == "tree table";
        let text_unneeded_space = !text.is_empty()
            && !is_editable
            && text
                .chars()
                .all(|c| c != '\n' && c != EMBEDDED_OBJECT && c.is_whitespace());
        let render_children = !(text_unneeded_space
            || (role == ROLE_COMBOBOX && !is_editable)
            || render_selected_only
            || embedded_app
            || (name_is_content && name_explicit));
        if interactive && !child_ctx.ignore_unlabelled_graphics {
            child_ctx.ignore_unlabelled_graphics = !name.is_empty();
        }
        let mut selected_child: Option<&'a str> = None;
        if render_children && !text.is_empty() {
            if !text.contains(EMBEDDED_OBJECT) {
                self.text(text);
            } else {
                let embedded_count = text.matches(EMBEDDED_OBJECT).count();
                let raw_children = &o.children;
                let use_raw = raw_children.len() <= embedded_count;
                let filtered;
                let embedded: &[&'a String] = if use_raw {
                    &[]
                } else {
                    filtered = crate::chromium::embedded_children(o, objs, embedded_count);
                    &filtered
                };
                let mut parts = text.split(EMBEDDED_OBJECT);
                if let Some(first) = parts.next() {
                    self.text(first);
                }
                for (index, part) in parts.enumerate() {
                    if self.stopped {
                        break;
                    }
                    let child = if use_raw {
                        raw_children.get(index).map(String::as_str)
                    } else {
                        embedded.get(index).map(|s| s.as_str())
                    };
                    if let Some(child) = child {
                        self.child(child, child_ctx, depth + 1);
                    }
                    if self.stopped {
                        break;
                    }
                    self.text(part);
                }
            }
        } else if render_children && text.is_empty() && !o.children.is_empty() {
            for child in &o.children {
                self.child(child.as_str(), child_ctx, depth + 1);
            }
        } else if render_selected_only {
            let selected = o
                .children
                .iter()
                .find(|c| objs.get(*c).is_some_and(|k| has(k.states, ATSPI_SELECTED)))
                .or(o.children.first());
            if let Some(c) = selected {
                selected_child = Some(c.as_str());
                self.child(c.as_str(), child_ctx, depth + 1);
            }
        } else if role == ROLE_COMBOBOX {
            if let Some(v) = self.combo_value(o) {
                self.text(v);
            }
        } else if role == ROLE_GRAPHIC {
            if !name.is_empty() {
                self.text(name);
            } else if ctx.ignore_unlabelled_graphics {
                interactive = false;
            } else if interactive {
                let link_uri = if in_link { self.link_uri(path) } else { None };
                if let Some(uri) = link_uri {
                    self.text(&name_for_url(uri));
                } else if let Some(src) = o.attr("src") {
                    self.text(&name_for_url(src));
                }
            }
        } else if role == ROLE_PROGRESSBAR && has(raw, ATSPI_INDETERMINATE) {
            self.text(EMPTY_TEXT);
        } else if !name_is_content {
            if let Some(v) = o.attr("valuetext") {
                self.text(v);
            } else if let Some(v) = o.value {
                self.text(&format_value(v));
            }
        }

        let length = self.units - start_units;
        let useful = length > 3 || self.useful_units > start_useful;
        if !is_editable
            && (name_is_content || role == ROLE_SECTION || role == ROLE_TEXTFRAME)
            && !useful
        {
            // fillVBuf puts this text before the field's other content, so that a link holding only
            // empty blocks is read on one line with its name.
            let at = self.out.len();
            if !name.is_empty() {
                self.text(name);
            } else if role == ROLE_LINK
                && let Some(uri) = o.link_uri.as_deref()
            {
                self.text(&name_for_url(uri));
            }
            let added = self.out.len() - at;
            if added > 0 && at > content_at {
                self.out[content_at..].rotate_right(added);
            }
        }
        if matches!(
            role,
            ROLE_TABLECELL | ROLE_TABLEROWHEADER | ROLE_TABLECOLUMNHEADER | ROLE_UNKNOWN
        ) && self.units == start_units
        {
            self.text(EMPTY_TEXT);
            self.out[flags_at] = b'0' as u16;
        }
        if (interactive || role == ROLE_SEPARATOR || !name.is_empty() || !o.description.is_empty())
            && self.units == start_units
        {
            self.text(EMPTY_TEXT);
        }
        self.out.push(b'E' as u16);

        let is_row_group =
            in_table && o.cell.is_none() && o.table.is_none() && role != ROLE_TABLEROW;
        // A field written flat holds none of what is below it, so a change there is written again
        // from the field that holds them all, and that field's children are never kept.
        self.marks.push(Mark {
            path: path.to_owned(),
            child_reuse: !child_ctx.no_reuse
                && !(in_table && o.cell.is_none())
                && child_ctx.table_id.is_none()
                && depth < MAX_DEPTH,
            escalate: is_row_group || depth > MAX_DEPTH,
            child_ctx,
        });
        if let Some(c) = selected_child
            && let Some(m) = self.marks.iter_mut().rev().find(|m| m.path == c)
        {
            m.escalate = true;
        }
        self.language = outer_language;
    }

    fn link_uri(&self, path: &str) -> Option<&'a str> {
        let mut p = self.objs.get(path)?.parent.as_deref();
        for _ in 0..4 {
            let here = p?;
            let o = self.objs.get(here)?;
            if ROLE_NAMES.get(o.role as usize).copied() == Some("link") {
                return o.link_uri.as_deref().filter(|u| !u.is_empty());
            }
            p = o.parent.as_deref();
        }
        None
    }

    /// The name of the item selected in a combo box's popup.
    fn combo_value(&self, o: &Obj) -> Option<&'a str> {
        for c in &o.children {
            let Some(popup) = self.objs.get(c) else {
                continue;
            };
            for item in &popup.children {
                if let Some(i) = self.objs.get(item)
                    && has(i.states, ATSPI_SELECTED)
                {
                    return Some(i.name.as_str());
                }
            }
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_for_urls_follow_utils_cpp() {
        assert_eq!(name_for_url("file:///tmp/pages/second.html"), "second");
        assert_eq!(name_for_url("https://example.com/"), "example.com");
        assert_eq!(
            name_for_url("https://example.com/a/b/picture.png?x=1#top"),
            "picture x=1 top"
        );
        assert_eq!(
            name_for_url("mailto:someone@example.com"),
            "someone@example.com"
        );
        assert_eq!(name_for_url("data:image/png;base64,AAAA"), "");
        assert_eq!(name_for_url("picture.png"), "picture");
    }

    const TEXT: u32 = 1 << 13;
    const VISIBLE_ENABLED: [u32; 2] = [(1 << 30) | (1 << 8) | (1 << 24), 0];

    fn obj(role: u32, parent: Option<&str>, text: Option<&str>, children: &[&str]) -> Obj {
        Obj {
            parent: parent.map(str::to_owned),
            children: children.iter().map(|c| (*c).to_owned()).collect(),
            role,
            states: VISIBLE_ENABLED,
            interfaces: if text.is_some() { TEXT } else { 0 },
            text: text.map(str::to_owned),
            ..Obj::default()
        }
    }

    fn page() -> HashMap<String, Obj> {
        let mut objs = HashMap::new();
        objs.insert(
            "/a/1".into(),
            obj(95, None, Some("\u{fffc}\u{fffc}"), &["/a/2", "/a/4"]),
        );
        objs.insert(
            "/a/2".into(),
            obj(73, Some("/a/1"), Some("Hi \u{fffc}"), &["/a/3"]),
        );
        let mut link = obj(88, Some("/a/2"), Some("there"), &[]);
        link.name = "there".into();
        objs.insert("/a/3".into(), link);
        objs.insert("/a/4".into(), obj(56, Some("/a/1"), Some(""), &[]));
        objs
    }

    fn decoded(out: &[u16]) -> String {
        String::from_utf16(out).unwrap()
    }

    #[test]
    fn a_document_is_written_in_order_with_its_fields() {
        let objs = page();
        let none = HashSet::new();
        let mut r = Renderer::new(&objs, 7, "/a/1", false, &none);
        r.render("/a/1", Ctx::default());
        let s = decoded(&r.out);
        assert!(s.starts_with("C7,1,"), "{s}");
        let hi = s.find("T3:Hi 0;").expect("the paragraph's text");
        let link = s.find("C7,3,").expect("the link's field");
        let there = s.find("T5:there0;").expect("the link's text");
        assert!(hi < link && link < there, "{s}");
        // An empty cell reads as a space and is not a block of its own.
        assert!(s.contains("C7,4,0,"), "{s}");
        assert!(s.ends_with("T1: 0;EE"), "{s}");
        assert_eq!(r.nodes, 4);
        assert_eq!(r.marks.len(), 4);
    }

    #[test]
    fn an_update_replaces_a_field_and_keeps_the_children_it_is_told_to() {
        let mut objs = page();
        for o in objs.values_mut() {
            o.rendered = true;
        }
        let keep: HashSet<String> = ["/a/3".to_owned()].into();
        let mut r = Renderer::new(&objs, 7, "/a/1", false, &keep);
        r.replace("/a/2");
        let s = decoded(&r.out);
        assert!(s.starts_with("S7,2;C7,2,"), "{s}");
        assert!(s.contains("T3:Hi 0;R7,3;E"), "{s}");
        assert!(!s.contains("there"), "{s}");
        objs.get_mut("/a/3").unwrap().states = [0, 0];
        let none = HashSet::new();
        let mut r = Renderer::new(&objs, 7, "/a/1", true, &none);
        r.render("/a/1", Ctx::default());
        // The top of a document still being walked stops at the first object not complete.
        assert_eq!(decoded(&r.out), "");
    }

    #[test]
    fn a_link_with_nothing_in_it_is_named_before_its_empty_blocks() {
        let mut objs = HashMap::new();
        objs.insert("/a/1".into(), obj(95, None, Some("\u{fffc}"), &["/a/2"]));
        let mut link = obj(
            88,
            Some("/a/1"),
            Some("\u{fffc}\u{fffc}"),
            &["/a/3", "/a/4"],
        );
        link.link_uri = Some("https://example.com/explore".into());
        objs.insert("/a/2".into(), link);
        let mut block = obj(85, Some("/a/2"), Some(""), &[]);
        block.attributes.push(("display".into(), "block".into()));
        objs.insert("/a/3".into(), block.clone());
        objs.insert("/a/4".into(), block);
        let none = HashSet::new();
        let mut r = Renderer::new(&objs, 7, "/a/1", false, &none);
        r.render("/a/1", Ctx::default());
        let s = decoded(&r.out);
        let name = s
            .find("T7:explore")
            .expect("the link's name from its address");
        let first_block = s.find("C7,3,").expect("the first empty block");
        assert!(name < first_block, "{s}");
    }

    #[test]
    fn text_carries_the_language_of_its_object_or_its_ancestor() {
        let mut objs = page();
        objs.get_mut("/a/1").unwrap().locale = Some("pl".into());
        objs.get_mut("/a/3").unwrap().locale = Some("en".into());
        let none = HashSet::new();
        let mut r = Renderer::new(&objs, 7, "/a/1", false, &none);
        r.render("/a/1", Ctx::default());
        let s = decoded(&r.out);
        assert!(s.contains("T3:Hi 1;8:language2:pl"), "{s}");
        assert!(s.contains("T5:there1;8:language2:en"), "{s}");
        assert!(s.ends_with("T1: 1;8:language2:plEE"), "{s}");
        let mut objs = page();
        objs.get_mut("/a/1").unwrap().locale = Some("pl".into());
        for o in objs.values_mut() {
            o.rendered = true;
        }
        let mut r = Renderer::new(&objs, 7, "/a/1", false, &none);
        r.replace("/a/3");
        let s = decoded(&r.out);
        // A replaced object's text has its ancestors' language too.
        assert!(s.contains("T5:there1;8:language2:pl"), "{s}");
    }

    #[test]
    fn a_field_says_it_is_clickable_has_details_and_its_error_message() {
        let mut objs = page();
        let p = objs.get_mut("/a/2").unwrap();
        p.action = Some("click".into());
        p.has_details = true;
        p.error_targets = vec!["/a/3".into()];
        let none = HashSet::new();
        let mut r = Renderer::new(&objs, 7, "/a/1", false, &none);
        r.render("/a/1", Ctx::default());
        let s = decoded(&r.out);
        assert!(s.contains("19:atspi::action_click1:1"), "{s}");
        assert!(s.contains("10:hasDetails4:true"), "{s}");
        assert!(s.contains("12:errorMessage5:there"), "{s}");
    }

    /// The identifiers of the fields in a stream, the text in order, and how deep fields nest.
    fn shape(out: &[u16]) -> (Vec<i64>, String, usize) {
        let mut at = 0;
        let number = |at: &mut usize| {
            let start = *at;
            while out[*at] != b',' as u16 && out[*at] != b';' as u16 && out[*at] != b':' as u16 {
                *at += 1;
            }
            let n: i64 = String::from_utf16(&out[start..*at])
                .unwrap()
                .parse()
                .unwrap();
            *at += 1;
            n
        };
        let string = |at: &mut usize| {
            let n = number(at) as usize;
            *at += n;
            String::from_utf16(&out[*at - n..*at]).unwrap()
        };
        let (mut ids, mut text, mut depth, mut deepest) = (Vec::new(), String::new(), 0, 0);
        while at < out.len() {
            let op = out[at];
            at += 1;
            if op == b'C' as u16 || op == b'T' as u16 {
                if op == b'C' as u16 {
                    let _handle: i64 = number(&mut at);
                    ids.push(number(&mut at));
                    let _flags: i64 = number(&mut at);
                    depth += 1;
                    deepest = deepest.max(depth);
                } else {
                    text += &string(&mut at);
                }
                let pairs = number(&mut at);
                for _ in 0..pairs * 2 {
                    string(&mut at);
                }
            } else if op == b'E' as u16 {
                depth -= 1;
            } else {
                assert!(op == b'S' as u16 || op == b'R' as u16, "op {op}");
                number(&mut at);
                ids.push(-number(&mut at));
            }
        }
        assert_eq!(depth, 0, "every field is closed");
        (ids, text, deepest)
    }

    /// A document of sections nested n deep, each saying its level, with the paths in order.
    fn nested(n: usize) -> (HashMap<String, Obj>, Vec<String>) {
        let paths: Vec<String> = (1..=n).map(|i| format!("/a/{i}")).collect();
        let mut objs = HashMap::new();
        for (i, path) in paths.iter().enumerate() {
            let parent = i.checked_sub(1).map(|p| paths[p].as_str());
            let text = format!("{i} \u{fffc}");
            let children: Vec<&str> = paths.get(i + 1).map(String::as_str).into_iter().collect();
            objs.insert(path.clone(), obj(85, parent, Some(&text), &children));
        }
        (objs, paths)
    }

    /// Deeper than the engine's stack could recurse, in a release build or a debug one.
    const DEEP: usize = 50_000;

    /// Runs f on a thread with the engine thread's stack, where the engine renders.
    fn on_engine_stack<T: Send + 'static>(f: impl FnOnce() -> T + Send + 'static) -> T {
        std::thread::Builder::new()
            .stack_size(crate::ENGINE_STACK)
            .spawn(f)
            .unwrap()
            .join()
            .unwrap()
    }

    #[test]
    fn a_document_nested_past_the_limit_is_written_flat_below_it_in_order() {
        let n = DEEP;
        let (ids, text, deepest, marks) = on_engine_stack(move || {
            let (objs, _) = nested(n);
            let none = HashSet::new();
            let mut r = Renderer::new(&objs, 7, "/a/1", false, &none);
            r.render("/a/1", Ctx::default());
            let (ids, text, deepest) = shape(&r.out);
            let marks: HashMap<String, (bool, bool)> = r
                .marks
                .into_iter()
                .map(|m| (m.path, (m.child_reuse, m.escalate)))
                .collect();
            (ids, text, deepest, marks)
        });
        // The document's field counts as one deep.
        assert_eq!(deepest, MAX_DEPTH + 2);
        assert_eq!(ids, (1..=n as i64).collect::<Vec<_>>());
        let expected: String = (0..n).map(|i| format!("{i} ")).collect();
        assert_eq!(text, expected);
        let mark = |i: usize| marks[&format!("/a/{i}")];
        // A change below the field at the limit, /a/{MAX_DEPTH + 1}, writes that field again
        // whole, and none of the fields in it are kept.
        assert_eq!(mark(MAX_DEPTH), (true, false));
        assert_eq!(mark(MAX_DEPTH + 1), (false, false));
        assert_eq!(mark(MAX_DEPTH + 2), (false, true));
        assert_eq!(mark(n), (false, true));
    }

    #[test]
    fn an_update_deep_in_a_document_is_written_flat_below_the_limit() {
        let n = DEEP;
        let (ids, deepest) = on_engine_stack(move || {
            let (mut objs, paths) = nested(n);
            for o in objs.values_mut() {
                o.rendered = true;
            }
            let none = HashSet::new();
            let mut r = Renderer::new(&objs, 7, "/a/1", false, &none);
            r.replace(&paths[MAX_DEPTH - 2]);
            let (ids, _, deepest) = shape(&r.out);
            (ids, deepest)
        });
        assert_eq!(ids[0], -(MAX_DEPTH as i64 - 1));
        assert_eq!(
            ids[1..],
            (MAX_DEPTH as i64 - 1..=n as i64).collect::<Vec<_>>()
        );
        // The replaced field is MAX_DEPTH - 2 deep already.
        assert_eq!(deepest, 4);
    }

    #[test]
    fn a_static_inline_element_with_explicit_name_still_renders_its_children_and_text() {
        let mut objs = HashMap::new();
        objs.insert(
            "/a/1".into(),
            obj(95, None, Some("\u{fffc}\u{fffc}\u{fffc}"), &["/a/2", "/a/4", "/a/5"]),
        );
        // <span title="span title"><a href="...">Info</a></span> in Gecko: role 116 ("static").
        let mut span_link = obj(116, Some("/a/1"), Some("\u{fffc}"), &["/a/3"]);
        span_link.name = "span title".into();
        span_link.attributes.push(("tag".into(), "span".into()));
        span_link.attributes.push(("display".into(), "inline".into()));
        span_link.attributes.push(("explicit-name".into(), "true".into()));
        objs.insert("/a/2".into(), span_link);

        let mut link = obj(88, Some("/a/2"), Some("Info"), &[]);
        link.name = "Info".into();
        link.attributes.push(("tag".into(), "a".into()));
        objs.insert("/a/3".into(), link);

        // <span title="plain title">Plain text</span>
        let mut span_text = obj(116, Some("/a/1"), Some("Plain text"), &[]);
        span_text.name = "plain title".into();
        span_text.attributes.push(("tag".into(), "span".into()));
        span_text.attributes.push(("explicit-name".into(), "true".into()));
        objs.insert("/a/4".into(), span_text);

        // <span title="empty title"></span> falls back to its explicit name.
        let mut span_empty = obj(116, Some("/a/1"), Some(""), &[]);
        span_empty.name = "empty title".into();
        span_empty.attributes.push(("tag".into(), "span".into()));
        span_empty.attributes.push(("explicit-name".into(), "true".into()));
        objs.insert("/a/5".into(), span_empty);

        let none = HashSet::new();
        let mut r = Renderer::new(&objs, 7, "/a/1", false, &none);
        r.render("/a/1", Ctx::default());
        let s = decoded(&r.out);
        assert!(s.contains("C7,3,"), "link child must be rendered: {s}");
        assert!(s.contains("T4:Info0;"), "link text must be rendered: {s}");
        assert!(!s.contains("T10:span title0;"), "span title must not replace child link: {s}");
        assert!(s.contains("T10:Plain text0;"), "span text must be rendered: {s}");
        assert!(s.contains("T11:empty title0;"), "empty span must fall back to name: {s}");
    }

    #[test]
    fn aria_application_is_opaque_inside_document_and_renders_children_as_root() {
        let role_id = |name: &str| {
            ROLE_NAMES
                .iter()
                .position(|r| *r == name)
                .unwrap_or_else(|| panic!("missing role {name}")) as u32
        };
        let mut objs = HashMap::new();
        objs.insert(
            "/a/1".into(),
            obj(role_id("document web"), None, Some("\u{fffc}"), &["/a/2"]),
        );
        let mut app = obj(
            role_id("embedded"),
            Some("/a/1"),
            Some("\u{fffc}\u{fffc}"),
            &["/a/3", "/a/4"],
        );
        app.name = "Workbench".into();
        app.attributes.push(("tag".into(), "div".into()));
        app.attributes
            .push(("xml-roles".into(), "application".into()));
        app.attributes.push(("explicit-name".into(), "true".into()));
        objs.insert("/a/2".into(), app);

        let mut btn = obj(role_id("button"), Some("/a/2"), Some("App Button"), &[]);
        btn.name = "App Button".into();
        btn.attributes.push(("tag".into(), "button".into()));
        objs.insert("/a/3".into(), btn);

        let mut dlg = obj(role_id("dialog"), Some("/a/2"), Some("\u{fffc}"), &["/a/5"]);
        dlg.name = "App Dialog".into();
        dlg.attributes.push(("tag".into(), "div".into()));
        dlg.attributes.push(("xml-roles".into(), "dialog".into()));
        objs.insert("/a/4".into(), dlg);

        let mut dlg_btn = obj(role_id("button"), Some("/a/4"), Some("OK"), &[]);
        dlg_btn.name = "OK".into();
        objs.insert("/a/5".into(), dlg_btn);

        let none = HashSet::new();
        let role_app_str = ROLE_APPLICATION.to_string();
        let role_app_field = format!("4:role{}:{}", role_app_str.len(), role_app_str);

        // Inside the outer document, role="application" has ROLE_APPLICATION and hides its children.
        let mut doc_r = Renderer::new(&objs, 7, "/a/1", false, &none);
        doc_r.render("/a/1", Ctx::default());
        let doc_s = decoded(&doc_r.out);
        assert!(doc_s.contains(&role_app_field), "{doc_s}");
        assert!(doc_s.contains("T9:Workbench0;"), "{doc_s}");
        assert!(
            !doc_s.contains("C7,3,"),
            "application children stay hidden in document: {doc_s}"
        );
        assert!(!doc_s.contains("App Button"), "{doc_s}");

        // Rooted at role="application" itself, its children render while a nested dialog stays opaque.
        let mut app_r = Renderer::new(&objs, 7, "/a/2", false, &none);
        app_r.render("/a/2", Ctx::default());
        let app_s = decoded(&app_r.out);
        assert!(app_s.contains(&role_app_field), "{app_s}");
        assert!(
            app_s.contains("C7,3,"),
            "root application must render children: {app_s}"
        );
        assert!(app_s.contains("T10:App Button0;"), "{app_s}");
        assert!(
            app_s.contains("C7,4,"),
            "nested dialog placeholder must render: {app_s}"
        );
        assert!(app_s.contains("T10:App Dialog0;"), "{app_s}");
        assert!(
            !app_s.contains("C7,5,"),
            "nested dialog children must stay hidden: {app_s}"
        );
    }

    #[test]
    fn ids_are_the_path_number_as_signed() {
        let _guard = crate::lock_recover(&crate::GLOBAL_FFI_TEST_LOCK);
        assert_eq!(id_of("/org/a11y/atspi/accessible/42"), Some(42));
        assert_eq!(
            id_of("/org/a11y/atspi/accessible/2147483648"),
            Some(i32::MIN)
        );
        assert_eq!(id_of("/org/a11y/atspi/accessible/root"), None);
        let webkit = "/org/a11y/atspi/accessible/c557039c_e1fa_427b_88ec_9655898d108f";
        let id = id_of(webkit).unwrap();
        assert_eq!(id_of(webkit), Some(id));
        assert_eq!(crate::named::path(id).as_deref(), Some(webkit));
    }

    #[test]
    fn render_kitchen_sink_bit_for_bit_golden_and_integer_edge_cases() {
        let _guard = crate::lock_recover(&crate::GLOBAL_FFI_TEST_LOCK);

        // 1. Zero-alloc integer formatters match Rust's Display across every edge case including i32::MIN.
        for v in [0i32, 1, -1, 42, -42, i32::MAX, i32::MIN] {
            let mut out = Vec::new();
            push_i32(&mut out, v);
            assert_eq!(decoded(&out), v.to_string(), "push_i32({v})");
            let mut pair = Vec::new();
            let mut n = 0;
            push_pair_i32(&mut pair, &mut n, "k", v);
            let s = v.to_string();
            assert_eq!(decoded(&pair), format!("1:k{}:{s}", s.len()));
            assert_eq!(n, 1);
        }
        for v in [0u64, 1, 10, u32::MAX as u64, 1u64 << 52, u64::MAX] {
            let mut out = Vec::new();
            push_u64(&mut out, v);
            assert_eq!(decoded(&out), v.to_string(), "push_u64({v})");
        }
        for v in [0usize, 1, 9, 10, 999_999] {
            let mut out = Vec::new();
            push_usize(&mut out, v);
            assert_eq!(decoded(&out), v.to_string(), "push_usize({v})");
        }
        // push_string strips NUL code units accurately for ASCII and multi-byte/astral UTF-16.
        for (input, expected_text, expected_u16_len) in [
            ("", "", 0),
            ("abc", "abc", 3),
            ("a\0b", "ab", 2),
            ("\0", "", 0),
            ("zażółć\0😀", "zażółć😀", 8),
        ] {
            let mut out = Vec::new();
            push_string(&mut out, input);
            assert_eq!(
                decoded(&out),
                format!("{expected_u16_len}:{expected_text}"),
                "push_string({input:?})"
            );
        }
        // strip_filler borrows when no U+FEFF and drops only post-astral U+FEFF fillers.
        assert!(matches!(strip_filler("plain"), Cow::Borrowed("plain")));
        assert_eq!(strip_filler("😀\u{feff}ok\u{feff}!"), "😀ok\u{feff}!");

        // 2. nvda_states transforms: READONLY strips EDITABLE on non-list, keeps on list;
        //    HALFCHECKED strips CHECKED on checkbox.
        let ro_editable = [1 << ATSPI_EDITABLE | (1 << ATSPI_VISIBLE) | (1 << ATSPI_ENABLED), 1 << (43 - 32)];
        assert_eq!(nvda_states(ro_editable, ROLE_EDITABLETEXT) & STATE_EDITABLE, 0);
        assert_ne!(nvda_states(ro_editable, ROLE_LIST) & STATE_EDITABLE, 0);
        let half_checked = [(1 << 4) | (1 << ATSPI_VISIBLE) | (1 << ATSPI_ENABLED), 1 << (ATSPI_INDETERMINATE - 32)];
        let cb_states = nvda_states(half_checked, ROLE_CHECKBOX);
        assert_ne!(cb_states & STATE_HALFCHECKED, 0);
        assert_eq!(cb_states & STATE_CHECKED, 0);

        // 3. Kitchen-sink document exercising negative handle, i32::MIN Qt ID, UUID doc-scoped ID,
        //    unsorted COPIED_ATTRIBUTES, NUL text, astral+filler, Chromium text leaves, table+cell+headers,
        //    empty link rotate_right, empty cell flags_at, and inherited language.
        let role_id = |name: &str| ROLE_NAMES.iter().position(|r| *r == name).unwrap() as u32;
        let mut objs = HashMap::new();
        let uuid_path = "/org/a11y/webkit/kitchen_sink_uuid";
        let qt_min_path = "/a/2147483648";

        let mut doc = obj(
            role_id("document web"),
            None,
            Some("\u{fffc}\u{fffc}\u{fffc}\u{fffc}"),
            &[qt_min_path, uuid_path, "/a/10", "/a/20"],
        );
        doc.locale = Some("pl".into());
        objs.insert("/a/1".into(), doc);

        // Qt i32::MIN paragraph with unsorted COPIED_ATTRIBUTES, NUL, Polish UTF-8, astral+filler,
        // and Chromium static text leaf skipped around an embedded link.
        let mut p = obj(
            role_id("paragraph"),
            Some("/a/1"),
            Some("a\0b 😀\u{feff}\u{fffc}zażółć"),
            &["/a/2", "/a/3", "/a/4"],
        );
        p.attributes = vec![
            ("valuetext".into(), "vt".into()),
            ("level".into(), "2".into()),
            ("tag".into(), "p".into()),
            ("sort".into(), "ascending".into()),
            ("display".into(), "block".into()),
        ];
        objs.insert(qt_min_path.into(), p);
        objs.insert("/a/2".into(), obj(role_id("static"), Some(qt_min_path), Some("a"), &[]));
        let mut inner_link = obj(role_id("link"), Some(qt_min_path), Some("go"), &[]);
        inner_link.name = "go".into();
        objs.insert("/a/3".into(), inner_link);
        objs.insert("/a/4".into(), obj(role_id("static"), Some(qt_min_path), Some("z"), &[]));

        // Doc-scoped UUID empty link holding an empty block -> exercises rotate_right + named_ids.
        let mut ulink = obj(role_id("link"), Some("/a/1"), Some("\u{fffc}"), &["/a/5"]);
        ulink.link_uri = Some("https://example.com/docs/intro.html".into());
        objs.insert(uuid_path.into(), ulink);
        let mut empty_blk = obj(role_id("section"), Some(uuid_path), Some(""), &[]);
        empty_blk.attributes.push(("display".into(), "block".into()));
        objs.insert("/a/5".into(), empty_blk);

        // Table with header cell and empty cell -> exercises header_buf, presentational attrs, flags_at.
        let mut tbl = obj(role_id("table"), Some("/a/1"), None, &["/a/11", "/a/12"]);
        tbl.table = Some((1, 2));
        tbl.attributes.push(("layout-guess".into(), "true".into()));
        objs.insert("/a/10".into(), tbl);

        let mut hdr = obj(role_id("column header"), Some("/a/10"), Some("Col"), &[]);
        hdr.cell = Some([0, 0, 1, 2]);
        hdr.attributes.push(("colindex".into(), "1".into()));
        objs.insert("/a/11".into(), hdr);

        let mut empty_cell = obj(role_id("table cell"), Some("/a/10"), Some(""), &[]);
        empty_cell.cell = Some([0, 1, 1, 1]);
        empty_cell.column_headers = vec!["/a/11".into()];
        objs.insert("/a/12".into(), empty_cell);

        // Standalone U+FEFF (not preceded by astral) preserved intact.
        objs.insert(
            "/a/20".into(),
            obj(role_id("paragraph"), Some("/a/1"), Some("\u{feff}solo"), &[]),
        );

        let none = HashSet::new();
        let doc_id = 900_001;
        let mut r = Renderer::new(&objs, -7, "/a/1", false, &none).for_doc(doc_id);
        r.render("/a/1", Ctx::default());
        let s = decoded(&r.out);
        let uuid_id = crate::named::id_for_doc(doc_id, uuid_path);
        assert!(r.named_ids.contains(&uuid_id));
        assert!(s.starts_with("C-7,1,1,"), "{s}");
        assert!(s.contains("C-7,-2147483648,1,"), "Qt i32::MIN ID must format cleanly: {s}");
        // Unsorted attributes must emit in exact COPIED_ATTRIBUTES order: level -> tag -> display -> sort -> valuetext.
        let p_pos = s.find("C-7,-2147483648,1,").unwrap();
        let p_slice = &s[p_pos..];
        let i_level = p_slice.find("5:level1:2").unwrap();
        let i_tag = p_slice.find("3:tag1:p").unwrap();
        let i_disp = p_slice.find("7:display5:block").unwrap();
        let i_sort = p_slice.find("4:sort9:ascending").unwrap();
        let i_vt = p_slice.find("9:valuetext2:vt").unwrap();
        assert!(i_level < i_tag && i_tag < i_disp && i_disp < i_sort && i_sort < i_vt, "{p_slice}");
        // NUL stripped in push_string, astral filler dropped, Polish UTF-8 kept, inherited language pl.
        assert!(s.contains("T5:ab 😀1;8:language2:pl"), "{s}");
        assert!(s.contains("T6:zażółć1;8:language2:pl"), "{s}");
        assert!(s.contains("T5:\u{feff}solo1;8:language2:pl"), "{s}");
        // Empty UUID link name prepended before empty block via rotate_right.
        let link_prefix = format!("C-7,{uuid_id},");
        let l_pos = s.find(&link_prefix).unwrap();
        let intro_pos = s.find("T5:intro1;8:language2:pl").unwrap();
        let blk_pos = s.find("C-7,5,").unwrap();
        assert!(l_pos < intro_pos && intro_pos < blk_pos, "{s}");
        // Table header list + empty cell flags_at flipped to 0.
        assert!(s.contains("23:table-columnheadercells6:-7,11;"), "{s}");
        assert!(s.contains("33:table-columnnumber-presentational1:1"), "{s}");
        assert!(s.contains("C-7,12,0,"), "empty cell block flag must be cleared: {s}");
        // Balanced stream check via shape().
        let (ids, _, _) = shape(&r.out);
        assert_eq!(ids.len(), r.nodes);

        // prefix_only stops mid-embedded-object text when a child is incomplete without emitting trailing text.
        let mut p_objs = HashMap::new();
        let mut root_p = obj(role_id("document web"), None, Some("pre\u{fffc}post"), &["/a/2"]);
        root_p.done = u32::MAX;
        root_p.queued = u32::MAX;
        p_objs.insert("/a/1".into(), root_p);
        // Incomplete child (done == 0): triggers self.stopped inside embedded split loop.
        p_objs.insert("/a/2".into(), obj(role_id("paragraph"), Some("/a/1"), Some("x"), &[]));
        let mut rp = Renderer::new(&p_objs, 7, "/a/1", true, &none);
        rp.render("/a/1", Ctx::default());
        assert!(rp.stopped);
        let sp = decoded(&rp.out);
        assert!(sp.contains("T3:pre0;"), "{sp}");
        assert!(!sp.contains("post"), "trailing text after stopped embedded child must not render: {sp}");

        crate::named::release_doc(doc_id);
        assert_eq!(crate::named::path(uuid_id), None);
    }

    #[test]
    fn render_large_10k_document_with_language_completes_cleanly() {
        let count = 10_000usize;
        let role_id = |name: &str| ROLE_NAMES.iter().position(|r| *r == name).unwrap() as u32;
        let mut objs = HashMap::with_capacity(count);
        let child_paths: Vec<String> = (2..=count).map(|i| format!("/a/{i}")).collect();
        let mut doc = obj(
            role_id("document web"),
            None,
            None,
            &child_paths.iter().map(String::as_str).collect::<Vec<_>>(),
        );
        doc.locale = Some("en".into());
        objs.insert("/a/1".into(), doc);
        let link_role = role_id("link");
        let para_role = role_id("paragraph");
        for (idx, p) in child_paths.into_iter().enumerate() {
            let mut o = if idx % 5 == 0 {
                let mut l = obj(link_role, Some("/a/1"), Some("link text"), &[]);
                l.name = "link text".into();
                l.attributes.push(("tag".into(), "a".into()));
                l
            } else {
                let mut pr = obj(para_role, Some("/a/1"), Some("paragraph text"), &[]);
                pr.attributes.push(("tag".into(), "p".into()));
                pr
            };
            o.attributes.push(("display".into(), "block".into()));
            objs.insert(p, o);
        }

        let none = HashSet::new();
        let mut r = Renderer::new(&objs, 7, "/a/1", false, &none);
        r.render("/a/1", Ctx::default());
        assert_eq!(r.nodes, count);
        let (ids, _, deepest) = shape(&r.out);
        assert_eq!(ids.len(), count);
        assert_eq!(deepest, 2);
    }
}
