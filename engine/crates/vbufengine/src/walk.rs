//! Fetching a document, or parts of one, from its application: every object's data, a fixed number
//! of calls in flight, the object nearest the top of the document first, so that the top of a large
//! page is complete long before its end.

use std::cell::RefCell;
use std::cmp::Reverse;
use std::collections::{BinaryHeap, HashMap, HashSet, VecDeque};
use std::rc::Rc;
use std::time::{Duration, Instant};

use futures_util::future::LocalBoxFuture;
use futures_util::stream::{FuturesUnordered, StreamExt};
use mirror::client::{Client, is_gone, is_timeout};
use mirror::consts::{
    IFACE_ACCESSIBLE, IFACE_COLLECTION, IFACE_PROPERTIES, IFACE_TEXT, interface_bits,
};
use mirror::decode;
use zbus::{Message, ObjectPath, Variant};

use crate::tables::*;

/// Calls in flight: four already keep Firefox's main thread busy, and more only make every other
/// client wait longer behind them.
pub const WINDOW: usize = 4;

const IFACE_TABLE: &str = "org.a11y.atspi.Table";
const IFACE_TABLE_CELL: &str = "org.a11y.atspi.TableCell";
const IFACE_VALUE: &str = "org.a11y.atspi.Value";
const IFACE_HYPERLINK: &str = "org.a11y.atspi.Hyperlink";
const IFACE_ACTION: &str = "org.a11y.atspi.Action";
const RELATION_LABELLED_BY: u32 = 2;
const RELATION_DETAILS: u32 = 19;
const RELATION_ERROR_MESSAGE: u32 = 21;
const ATSPI_FOCUSABLE: u32 = 11;
const STATE_INVALID_ENTRY: u32 = 36;
/// Roles whose objects are plainly clickable, as controlTypes.clickableRoles has them, or that are
/// never: their actions are not asked for.
const NOT_CLICKABLE_ROLES: [&str; 16] = [
    "link",
    "push button",
    "button",
    "check box",
    "radio button",
    "toggle button",
    "menu item",
    "check menu item",
    "radio menu item",
    "page tab",
    "slider",
    "document web",
    "entry",
    "password text",
    "combo box",
    "internal frame",
];

pub fn iface_bit(name: &str) -> u32 {
    interface_bits([name])
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Field {
    Children,
    Role,
    States,
    Name,
    Description,
    Interfaces,
    Attributes,
    Text,
    TableRows,
    TableColumns,
    CellSpan,
    ColumnHeaders,
    RowHeaders,
    Value,
    Relations,
    LinkUri,
    /// The language the object's text is in, which a page gives with lang.
    Locale,
    /// How many actions it has, for one that may be clickable without its role saying so.
    Actions,
    /// The name of its first action, which GetActions gives only translated.
    ActionName,
    /// How many objects a subtree holds, up to SUBTREE_LIMIT, by Collection.GetMatches, which stops
    /// counting there; a smaller one is then fetched whole with Tree.
    Size,
    /// A whole subtree in one Collection.GetTree: structure, names, descriptions, attributes and
    /// the interfaces its properties show, leaving roles, states and text to ask for each object.
    Tree,
}

/// Objects below which a subtree comes in one GetTree. A GetTree holds Firefox's main thread for
/// the whole subtree, about 20 microseconds an object and twice that the first time, so a bigger
/// one would keep every other client waiting.
const SUBTREE_LIMIT: u32 = 200;
/// Collection's canonical order.
pub(crate) const SORT_CANONICAL: u32 = 1;

/// New children of one parent from which a GetTree on the parent replaces one on each.
const PARENT_TREE_CHILDREN: usize = 16;

/// What a subtree's GetTree carries for each object. An interface's property is there only for an
/// object that has the interface.
const TREE_PROPERTIES: [&str; 12] = [
    "Name",
    "Description",
    "Parent",
    "ChildCount",
    "Attributes",
    "Text.CharacterCount",
    "Table.NRows",
    "Table.NColumns",
    "Value.CurrentValue",
    "TableCell.Position",
    "Locale",
    "Action.NActions",
];

/// The match rule `(aiia{ss}iaiiasib)` matching everything; the bridge parses it for GetTree and
/// does not apply it.
pub(crate) type MatchAll = (
    &'static [i32],
    i32,
    HashMap<&'static str, &'static str>,
    i32,
    &'static [i32],
    i32,
    &'static [&'static str],
    i32,
    bool,
);

const MATCH_ALL_STATES: [i32; 2] = [0, 0];
const MATCH_ALL_ROLES: [i32; 5] = [0; 5];

pub(crate) fn match_all() -> MatchAll {
    (
        &MATCH_ALL_STATES,
        1,
        HashMap::new(),
        1,
        &MATCH_ALL_ROLES,
        1,
        &[],
        1,
        false,
    )
}

const BASE: [Field; 7] = [
    Field::Children,
    Field::Role,
    Field::States,
    Field::Name,
    Field::Description,
    Field::Interfaces,
    Field::Attributes,
];

fn bit(f: Field) -> u32 {
    1 << f as u32
}

fn base_bits() -> u32 {
    BASE.iter().fold(0, |a, f| a | bit(*f))
}

/// Document-order position key: an object's child index at each ancestor up to the walk's start.
/// Niche-optimized (`Option<Rc<[u32]>>`, 16 bytes) so `Default` allocates 0 bytes and `Clone`
/// performs an O(1) non-atomic reference-count increment.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Key(Option<Rc<[u32]>>);

impl Key {
    fn as_slice(&self) -> &[u32] {
        self.0.as_deref().unwrap_or(&[])
    }

    fn from_slice(s: &[u32]) -> Self {
        if s.is_empty() {
            Self(None)
        } else {
            Self(Some(Rc::from(s)))
        }
    }
}

impl Ord for Key {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        self.as_slice().cmp(other.as_slice())
    }
}

impl PartialOrd for Key {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

/// What the renderer and the watcher know of one object.
#[derive(Debug, Clone, Default)]
pub struct Obj {
    pub parent: Option<String>,
    pub children: Vec<String>,
    pub role: u32,
    pub states: [u32; 2],
    pub name: String,
    pub description: String,
    pub interfaces: u32,
    pub attributes: Vec<(String, String)>,
    pub text: Option<String>,
    /// Rows and columns, for a table.
    pub table: Option<(i32, i32)>,
    /// Row, column, row span and column span, for a cell.
    pub cell: Option<[i32; 4]>,
    pub column_headers: Vec<String>,
    pub row_headers: Vec<String>,
    pub value: Option<f64>,
    /// Whether a label elsewhere in the document names this object; asked only where it matters.
    pub label_visible: bool,
    pub link_uri: Option<String>,
    /// Its language, asked only of an object with text of its own; empty when it has none.
    pub locale: Option<String>,
    /// How many actions it has and its first action's name, asked only where clickable is not
    /// plain from its role.
    pub n_actions: Option<i32>,
    pub action: Option<String>,
    /// The objects whose text says what is wrong with it, for a field marked invalid.
    pub error_targets: Vec<String>,
    /// Whether another object holds details about it, for one the page gave aria-details.
    pub has_details: bool,
    /// Where it comes in the document: its index in each ancestor up to the walk's start.
    pub key: Key,
    /// Fields asked for, and fields answered or given up.
    pub queued: u32,
    pub done: u32,
    pub gone: bool,
    /// Set by the renderer: the object is a field in the buffer.
    pub rendered: bool,
    /// Set by the renderer: its children may be kept as they are when it is rendered again.
    pub child_reuse: bool,
    /// Set by the renderer: a change to it is a change to its parent.
    pub escalate: bool,
    /// Set by the renderer: what its children were rendered with.
    pub child_ctx: crate::render::Ctx,
    /// The interfaces are what a GetTree's properties showed, which leaves out some.
    pub partial_interfaces: bool,
    /// Its data is to come from a GetTree, its own or its parent's.
    pub awaiting_tree: bool,
}

impl Obj {
    pub fn attr(&self, k: &str) -> Option<&str> {
        self.attributes
            .iter()
            .find(|(a, _)| a == k)
            .map(|(_, v)| v.as_str())
    }

    pub fn complete(&self) -> bool {
        self.queued & !self.done == 0 && self.done & base_bits() == base_bits()
    }

    fn known(&self, f: Field) -> bool {
        self.done & bit(f) != 0
    }
}

pub fn has(states: [u32; 2], b: u32) -> bool {
    b < 64 && states[(b / 32) as usize] & (1 << (b % 32)) != 0
}

/// Roles whose name is always what they read as, so a label elsewhere does not change how they
/// are rendered.
fn name_is_content_by_role(role: u32) -> bool {
    let nvda = NVDA_ROLES
        .get(role as usize)
        .copied()
        .unwrap_or(ROLE_UNKNOWN);
    matches!(
        nvda,
        ROLE_LINK
            | ROLE_BUTTON
            | ROLE_TOGGLEBUTTON
            | ROLE_MENUITEM
            | ROLE_GRAPHIC
            | ROLE_HEADING
            | ROLE_TAB
            | ROLE_MENUBUTTON
            | ROLE_STATICTEXT
    )
}

fn role_name(role: u32) -> &'static str {
    ROLE_NAMES.get(role as usize).copied().unwrap_or("")
}

/// The document as rendered, which a walk of part of it consults: where an object sits, and whether
/// a child can be kept as it is.
pub struct Outer {
    pub objs: Rc<RefCell<HashMap<String, Obj>>>,
    /// Changed objects and every ancestor of one.
    pub dirty: HashSet<String>,
    /// Whether children the buffer holds may be kept rather than walked again.
    pub reuse: bool,
}

type Reply = (u64, zbus::Result<Message>, Duration);

pub struct Walk {
    client: Rc<Client>,
    pub objs: HashMap<String, Obj>,
    outer: Option<Outer>,
    heap: BinaryHeap<Reverse<(Key, Field, Rc<str>)>>,
    /// Calls that walk a whole subtree in Firefox, one at a time, so that another client's call
    /// never waits behind more than one of them.
    heavy: BinaryHeap<Reverse<(Key, Field, Rc<str>)>>,
    heavy_inflight: Option<u64>,
    /// Timed-out calls waiting to be asked once more after all normal work has finished.
    retries: VecDeque<(Rc<str>, Field)>,
    normal_inflight: usize,
    inflight: FuturesUnordered<LocalBoxFuture<'static, Reply>>,
    pending: HashMap<u64, (Rc<str>, Field, bool)>,
    retried: HashSet<(Rc<str>, Field)>,
    /// Walk-scoped path intern table so scheduling queues and RPC futures share `Rc<str>` handles
    /// without repeated `String` allocations; freed completely when the `Walk` drops.
    paths: HashSet<Rc<str>>,
    /// Reusable scratch buffer for building single-allocation child `Key`s.
    key_buf: Vec<u32>,
    next_id: u64,
    max_objects: usize,
    deadline: Instant,
    /// Objects every field of which has come back.
    pub complete: usize,
    pub calls: u64,
    pub errors: u64,
    pub timeouts: u64,
    pub truncated: bool,
    pub foreign: usize,
    /// Children kept as they are, which the buffer already holds.
    pub reused: HashSet<String>,
    /// Starting points that no longer exist in the application.
    pub gone: Vec<String>,
    pub first_link: Option<String>,
    /// The longest any one call took, and the call.
    pub slowest: (Duration, Option<Field>, String),
    /// Time spent waiting with the window full.
    started: Instant,
    starts: HashSet<String>,
    /// Fetch small subtrees whole rather than object by object.
    subtrees: bool,
}

impl Walk {
    pub fn new(
        client: Rc<Client>,
        outer: Option<Outer>,
        max_objects: usize,
        max_time: Duration,
    ) -> Self {
        Walk {
            client,
            objs: HashMap::new(),
            outer,
            heap: BinaryHeap::new(),
            heavy: BinaryHeap::new(),
            heavy_inflight: None,
            retries: VecDeque::new(),
            normal_inflight: 0,
            inflight: FuturesUnordered::new(),
            pending: HashMap::with_capacity(WINDOW * 2),
            retried: HashSet::new(),
            paths: HashSet::new(),
            key_buf: Vec::new(),
            next_id: 0,
            max_objects,
            deadline: Instant::now() + max_time,
            complete: 0,
            calls: 0,
            errors: 0,
            timeouts: 0,
            truncated: false,
            foreign: 0,
            reused: HashSet::new(),
            gone: Vec::new(),
            first_link: None,
            slowest: (Duration::ZERO, None, String::new()),
            started: Instant::now(),
            starts: HashSet::new(),
            subtrees: false,
        }
    }

    /// Fetches each subtree under SUBTREE_LIMIT objects with one GetTree, after one GetMatches to
    /// count it, and asks only role, states and text of each object in it.
    pub fn by_subtrees(mut self) -> Self {
        self.subtrees = true;
        self
    }

    fn intern_path(&mut self, path: &str) -> Rc<str> {
        if let Some(existing) = self.paths.get(path) {
            return existing.clone();
        }
        let rc: Rc<str> = Rc::from(path);
        self.paths.insert(rc.clone());
        rc
    }

    fn child_key(&mut self, parent: &Key, idx: u32) -> Key {
        self.key_buf.clear();
        self.key_buf.extend_from_slice(parent.as_slice());
        self.key_buf.push(idx);
        Key::from_slice(&self.key_buf)
    }

    /// Fetches path and everything under it, as one more starting point of this walk.
    pub fn start(&mut self, path: &str, key: Vec<u32>) {
        self.starts.insert(path.to_owned());
        self.admit(path, None, Key::from_slice(&key));
    }

    fn admit(&mut self, path: &str, parent: Option<String>, key: Key) {
        let o = self.objs.entry(path.to_owned()).or_default();
        o.parent = parent;
        o.key = key;
        self.queue_fields(path, &BASE);
    }

    fn queue_fields(&mut self, path: &str, fields: &[Field]) {
        let Some(o) = self.objs.get_mut(path) else {
            return;
        };
        let mut to_push = [Field::Children; 16];
        let mut n = 0usize;
        for &f in fields {
            let b = bit(f);
            if o.queued & b == 0 {
                o.queued |= b;
                if n < to_push.len() {
                    to_push[n] = f;
                    n += 1;
                }
            }
        }
        if n == 0 {
            return;
        }
        let key = o.key.clone();
        let interned = self.intern_path(path);
        for &f in &to_push[..n] {
            let entry = Reverse((key.clone(), f, interned.clone()));
            if matches!(f, Field::Size | Field::Tree) {
                self.heavy.push(entry);
            } else {
                self.heap.push(entry);
            }
        }
    }

    fn queue(&mut self, path: &str, f: Field) {
        self.queue_fields(path, &[f]);
    }

    pub fn seconds(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn idle(&self) -> bool {
        self.heap.is_empty()
            && self.heavy.is_empty()
            && self.retries.is_empty()
            && self.inflight.is_empty()
    }

    /// Sends calls up to the window and takes in one reply. False once nothing is left to do, or
    /// the walk ran out of time.
    pub async fn step(&mut self) -> bool {
        if Instant::now() >= self.deadline {
            if !self.idle() {
                self.truncated = true;
            }
            self.heap.clear();
            self.heavy.clear();
            self.retries.clear();
            self.heavy_inflight = None;
            self.normal_inflight = 0;
            self.inflight = FuturesUnordered::new();
            self.pending.clear();
            return false;
        }
        while self.inflight.len() < WINDOW {
            let heavy_next = self.heavy_inflight.is_none()
                && self
                    .heavy
                    .peek()
                    .is_some_and(|h| self.heap.peek().is_none_or(|l| h.0.0 <= l.0.0));
            let (path, f, is_retry) = if heavy_next {
                let Some(Reverse((_, f, path))) = self.heavy.pop() else {
                    break;
                };
                (path, f, false)
            } else if let Some(Reverse((_, f, path))) = self.heap.pop() {
                (path, f, false)
            } else if self.heavy.is_empty() && self.normal_inflight == 0 {
                let Some((path, f)) = self.retries.pop_front() else {
                    break;
                };
                (path, f, true)
            } else {
                break;
            };
            let id = self.next_id;
            if heavy_next {
                self.heavy_inflight = Some(id);
            }
            if !is_retry {
                self.normal_inflight += 1;
            }
            self.next_id += 1;
            self.calls += 1;
            self.inflight
                .push(issue(self.client.clone(), id, path.clone(), f));
            self.pending.insert(id, (path, f, is_retry));
        }
        let Some((id, r, took)) = self.inflight.next().await else {
            return false;
        };
        if self.heavy_inflight == Some(id) {
            self.heavy_inflight = None;
        }
        if let Some((path, f, is_retry)) = self.pending.remove(&id) {
            if !is_retry {
                self.normal_inflight -= 1;
            }
            if took > self.slowest.0 {
                self.slowest = (took, Some(f), path.to_string());
            }
            self.reply(path, f, r);
        }
        !self.idle()
    }

    fn reply(&mut self, path: Rc<str>, f: Field, r: zbus::Result<Message>) {
        if f == Field::Size {
            let small = r
                .ok()
                .and_then(|m| decode::children(&m).ok())
                .is_some_and(|found| (found.len() as u32) < SUBTREE_LIMIT);
            if small {
                if let Some(o) = self.objs.get_mut(&*path) {
                    o.awaiting_tree = true;
                }
                self.queue(&path, Field::Tree);
            } else {
                self.queue_fields(&path, &BASE);
            }
            self.finish(&path, f);
            return;
        }
        if f == Field::Tree {
            self.tree(&path, r.as_ref().ok());
            self.finish(&path, f);
            return;
        }
        let msg = match r {
            Ok(m) => m,
            Err(e) => {
                self.errors += 1;
                if is_timeout(&e) {
                    self.timeouts += 1;
                    if self.retried.insert((path.clone(), f)) {
                        // Asked again at the back of the queue, once. Leave o.queued set so
                        // followups() cannot re-queue a duplicate into self.heap while it waits.
                        self.retries.push_back((path, f));
                        return;
                    }
                }
                if is_gone(&e) {
                    if let Some(o) = self.objs.get_mut(&*path) {
                        o.gone = true;
                    }
                    if self.starts.contains(&*path) && !self.gone.iter().any(|g| g == &*path) {
                        self.gone.push(path.to_string());
                    }
                }
                self.finish(&path, f);
                return;
            }
        };
        if f == Field::Children {
            self.children(&path, &msg);
        } else if let Some(o) = self.objs.get_mut(&*path) {
            let _ = decode_into(o, f, &msg);
        }
        self.finish(&path, f);
        self.followups(&path);
    }

    fn finish(&mut self, path: &str, f: Field) {
        let Some(o) = self.objs.get_mut(path) else {
            return;
        };
        let was = o.complete();
        o.done |= bit(f);
        if !was && o.complete() {
            self.complete += 1;
        }
    }

    fn children(&mut self, path: &str, msg: &Message) {
        let Ok(kids) = decode::children(msg) else {
            return;
        };
        let mut own = Vec::with_capacity(kids.len());
        let mut here = (kids.len() > 1).then(|| HashSet::with_capacity(kids.len()));
        for k in kids {
            if k.is_null() {
                continue;
            }
            if k.bus != self.client.app_bus {
                self.foreign += 1;
                continue;
            }
            // An object seen twice is a cycle or a duplicate; it is taken in once.
            if self.objs.contains_key(&k.path)
                || here.as_mut().is_some_and(|h| !h.insert(k.path.clone()))
            {
                continue;
            }
            own.push(k.path);
        }
        if self.objs.len() + own.len() > self.max_objects {
            self.truncated = true;
            return;
        }
        let key = self
            .objs
            .get(path)
            .map(|o| o.key.clone())
            .unwrap_or_default();
        let new: HashSet<&String> = if self.outer.is_some() {
            own.iter().filter(|c| self.is_new(c)).collect()
        } else {
            HashSet::new()
        };
        // Many new children come cheaper in one GetTree on their parent, which Firefox answers in a
        // fraction of the time it takes to answer one for each.
        let through_parent = new.len() >= PARENT_TREE_CHILDREN && new.len() * 2 >= own.len();
        for (i, c) in own.iter().enumerate() {
            let k = self.child_key(&key, i as u32);
            if new.contains(c) {
                self.admit_tree(c, Some(path.to_owned()), k, !through_parent);
            } else if self.subtrees && self.outer.is_none() {
                let o = self.objs.entry(c.clone()).or_default();
                o.parent = Some(path.to_owned());
                o.key = k;
                self.queue(c, Field::Size);
            } else if self.reusable(c, path) {
                self.reused.insert(c.clone());
            } else {
                self.admit(c, Some(path.to_owned()), k);
            }
        }
        if through_parent {
            self.queue(path, Field::Tree);
        }
        if let Some(o) = self.objs.get_mut(path) {
            o.children = own;
        }
    }

    /// An object the document did not hold before a change, in a walk of the changed parts: its
    /// whole subtree is new, and comes cheapest in one GetTree.
    fn is_new(&self, path: &str) -> bool {
        self.outer
            .as_ref()
            .is_some_and(|o| !o.objs.borrow().contains_key(path))
    }

    fn admit_tree(&mut self, path: &str, parent: Option<String>, key: Key, own_call: bool) {
        let o = self.objs.entry(path.to_owned()).or_default();
        o.parent = parent;
        o.key = key;
        o.awaiting_tree = true;
        if own_call {
            self.queue(path, Field::Tree);
        }
    }

    /// Takes in a subtree from its GetTree: the objects waiting for it, and everything new under
    /// them. Without an answer, they are asked for object by object.
    fn tree(&mut self, path: &str, msg: Option<&Message>) {
        let entries = msg.and_then(|m| tree_entries(m, &self.client.app_bus).ok());
        let Some(entries) = entries.filter(|e| e.first().is_some_and(|f| f.path == path)) else {
            let mut waiting: Vec<String> = Vec::new();
            if let Some(o) = self.objs.get(path) {
                if o.awaiting_tree {
                    waiting.push(path.to_owned());
                }
                waiting.extend(
                    o.children
                        .iter()
                        .filter(|c| self.objs.get(*c).is_some_and(|k| k.awaiting_tree))
                        .cloned(),
                );
            }
            for w in waiting {
                if let Some(o) = self.objs.get_mut(&w) {
                    o.awaiting_tree = false;
                }
                self.queue_fields(&w, &BASE);
            }
            return;
        };
        let given = bit(Field::Children)
            | bit(Field::Name)
            | bit(Field::Description)
            | bit(Field::Interfaces)
            | bit(Field::Attributes)
            | bit(Field::TableRows)
            | bit(Field::TableColumns);
        let reserve = entries
            .len()
            .min(self.max_objects.saturating_sub(self.objs.len()));
        self.objs.reserve(reserve);
        let mut counts: HashMap<String, usize> = HashMap::with_capacity(entries.len() / 2);
        let mut taken: Vec<String> = Vec::with_capacity(entries.len());
        let mut filled: HashSet<String> = HashSet::with_capacity(entries.len());
        let mut all_embedded: Vec<(String, i32)> = Vec::new();
        for e in entries {
            let (parent, key) = if let Some(o) = self.objs.get(&e.path) {
                if !o.awaiting_tree {
                    continue;
                }
                (o.parent.clone(), o.key.clone())
            } else {
                let Some(p) = e.parent.filter(|p| filled.contains(p)) else {
                    continue;
                };
                if self.objs.len() >= self.max_objects {
                    self.truncated = true;
                    continue;
                }
                let Some(parent_key) = self.objs.get(&p).map(|po| po.key.clone()) else {
                    continue;
                };
                let idx = if let Some(n) = counts.get_mut(&p) {
                    let cur = *n;
                    *n += 1;
                    cur
                } else {
                    counts.insert(p.clone(), 1);
                    0
                };
                let key = self.child_key(&parent_key, idx as u32);
                if let Some(po) = self.objs.get_mut(&p) {
                    po.children.push(e.path.clone());
                }
                (Some(p), key)
            };
            let o = self.objs.entry(e.path.clone()).or_default();
            o.parent = parent;
            o.key = key;
            o.awaiting_tree = false;
            filled.insert(e.path.clone());
            o.name = e.name;
            o.description = e.description;
            o.attributes = e.attributes;
            o.interfaces = iface_bit(IFACE_ACCESSIBLE);
            o.partial_interfaces = true;
            if let Some(chars) = e.characters {
                o.interfaces |= iface_bit(IFACE_TEXT);
                if chars == 0 {
                    o.text = Some(String::new());
                    o.queued |= bit(Field::Text);
                    o.done |= bit(Field::Text);
                } else if chars > 0
                    && Some(chars) == e.child_count
                    && o.name.encode_utf16().count() != chars as usize
                {
                    // Text that is all embedded objects, one for each child, once its children show
                    // none is a run of text, below. Not when the name is as long as the text: Chromium
                    // gives a link whose letters are each in a span of their own a text leaf per
                    // letter, so its text is those letters, not embedded objects.
                    all_embedded.push((e.path.clone(), chars));
                } else if chars >= 0
                    && e.child_count == Some(0)
                    && o.attr("explicit-name") != Some("true")
                    && o.name.encode_utf16().count() == chars as usize
                {
                    // A leaf named from its own text, such as a link or a heading, reads as its name.
                    o.text = Some(o.name.clone());
                    o.queued |= bit(Field::Text);
                    o.done |= bit(Field::Text);
                }
            }
            if let (Some(r), Some(c)) = (e.rows, e.columns) {
                o.interfaces |= iface_bit(IFACE_TABLE);
                o.table = Some((r, c));
            }
            if let Some(v) = e.value {
                o.interfaces |= iface_bit(IFACE_VALUE);
                o.value = Some(v);
                o.queued |= bit(Field::Value);
                o.done |= bit(Field::Value);
            }
            if e.cell {
                o.interfaces |= iface_bit(IFACE_TABLE_CELL);
            }
            if let Some(locale) = e.locale {
                o.locale = Some(locale);
                o.queued |= bit(Field::Locale);
                o.done |= bit(Field::Locale);
            }
            if let Some(n) = e.actions {
                o.interfaces |= iface_bit(IFACE_ACTION);
                o.n_actions = Some(n);
                o.queued |= bit(Field::Actions);
                o.done |= bit(Field::Actions);
            }
            o.queued |= given;
            o.done |= given;
            taken.push(e.path);
        }
        // Chromium puts a text leaf's characters in its parent's text, not an embedded object for
        // it: an empty line of a Slate editor, as Discord's message box is, holds U+FEFF and a line
        // break, two characters and two text leaves. Taken for embedded objects, its leaves were
        // rendered as fields, each an edit field of its own inside the editor. Such text is asked for.
        for (path, chars) in all_embedded {
            let has_text_leaf = self.objs.get(&path).is_some_and(|o| {
                o.children.iter().any(|c| {
                    self.objs
                        .get(c)
                        .is_some_and(crate::chromium::may_be_text_leaf)
                })
            });
            if has_text_leaf {
                continue;
            }
            if let Some(o) = self.objs.get_mut(&path) {
                o.text = Some("\u{fffc}".repeat(chars as usize));
                o.queued |= bit(Field::Text);
                o.done |= bit(Field::Text);
            }
        }
        for p in taken {
            self.queue_fields(&p, &[Field::Role, Field::States]);
        }
    }

    fn reusable(&self, child: &str, parent: &str) -> bool {
        let Some(outer) = &self.outer else {
            return false;
        };
        if !outer.reuse || outer.dirty.contains(child) {
            return false;
        }
        let objs = outer.objs.borrow();
        let (Some(c), Some(p)) = (objs.get(child), objs.get(parent)) else {
            return false;
        };
        // A child whose changes are filed under its parent, as a selected item of a list that shows
        // only that one or a table's row group, is never itself among the changed: kept, it would keep
        // states and children that changed.
        p.rendered
            && p.child_reuse
            && c.rendered
            && !c.escalate
            && c.parent.as_deref() == Some(parent)
    }

    fn parent_of(&self, path: &str) -> Option<String> {
        if let Some(o) = self.objs.get(path)
            && o.parent.is_some()
        {
            return o.parent.clone();
        }
        self.outer.as_ref()?.objs.borrow().get(path)?.parent.clone()
    }

    fn role_of(&self, path: &str) -> Option<u32> {
        if let Some(o) = self.objs.get(path) {
            return o.known(Field::Role).then_some(o.role);
        }
        self.outer.as_ref()?.objs.borrow().get(path).map(|o| o.role)
    }

    /// Queues the calls an answer has shown to be needed.
    fn followups(&mut self, path: &str) {
        let Some(o) = self.objs.get(path) else { return };
        let mut more = [Field::Children; 16];
        let mut n = 0usize;
        let mut mask = o.queued;
        let mut push = |f: Field| {
            let b = bit(f);
            if mask & b == 0 && n < more.len() {
                mask |= b;
                more[n] = f;
                n += 1;
            }
        };
        if o.known(Field::Interfaces) {
            let i = o.interfaces;
            if i & iface_bit(IFACE_TEXT) != 0 {
                push(Field::Text);
            }
            if o.queued & bit(Field::Locale) == 0
                && o.text
                    .as_deref()
                    .is_some_and(|t| t.chars().any(|c| c != '\u{fffc}' && !c.is_whitespace()))
            {
                push(Field::Locale);
            }
            if i & iface_bit(IFACE_ACTION) != 0
                && o.known(Field::Role)
                && !NOT_CLICKABLE_ROLES.contains(&role_name(o.role))
            {
                push(Field::Actions);
                if o.n_actions.is_some_and(|n| n > 0) {
                    push(Field::ActionName);
                }
            }
            if i & iface_bit(IFACE_TABLE) != 0 {
                push(Field::TableRows);
                push(Field::TableColumns);
            }
            let rn = role_name(o.role);
            let cell_role =
                o.known(Field::Role) && matches!(rn, "table cell" | "column header" | "row header");
            if i & iface_bit(IFACE_TABLE_CELL) != 0 || (o.partial_interfaces && cell_role) {
                push(Field::CellSpan);
                push(Field::ColumnHeaders);
                push(Field::RowHeaders);
            }
            let value_role = o.known(Field::Role)
                && matches!(
                    rn,
                    "slider" | "spin button" | "progress bar" | "level bar" | "scroll bar" | "dial"
                );
            if (i & iface_bit(IFACE_VALUE) != 0 || (o.partial_interfaces && value_role))
                && o.known(Field::Attributes)
                && o.attr("valuetext").is_none()
            {
                push(Field::Value);
            }
        }
        if (o.known(Field::States) && has(o.states, STATE_INVALID_ENTRY))
            || (o.known(Field::Attributes) && o.attr("details-from").is_some())
        {
            push(Field::Relations);
        }
        if o.known(Field::Attributes)
            && o.known(Field::Role)
            && o.attr("explicit-name") == Some("true")
        {
            let nvda = NVDA_ROLES
                .get(o.role as usize)
                .copied()
                .unwrap_or(ROLE_UNKNOWN);
            if !name_is_content_by_role(o.role)
                || nvda == ROLE_CHECKBOX
                || role_name(o.role) == "radio button"
            {
                push(Field::Relations);
            }
        }
        let mut first_link_candidate = false;
        let mut link = None;
        if o.known(Field::Role) {
            let rn = role_name(o.role);
            if rn == "link"
                && self.first_link.is_none()
                && o.known(Field::States)
                && has(o.states, ATSPI_FOCUSABLE)
                && o.known(Field::Interfaces)
                && (o.partial_interfaces || o.interfaces & iface_bit(IFACE_ACTION) != 0)
            {
                first_link_candidate = true;
            }
            if o.known(Field::Name) {
                if rn == "image" && o.name.is_empty() {
                    link = self.link_ancestor(path);
                }
                // Firefox names a link from what it holds, so a link without a name holds nothing worth
                // reading: an image with empty alt text, which Firefox leaves out, or empty containers.
                // fillVBuf reads such a link by its address.
                if rn == "link" && o.name.is_empty() {
                    push(Field::LinkUri);
                }
            }
        }
        if first_link_candidate {
            self.first_link = Some(path.to_owned());
        }
        if n > 0 {
            self.queue_fields(path, &more[..n]);
        }
        if let Some(l) = link
            && self.objs.contains_key(&l)
        {
            self.queue(&l, Field::LinkUri);
        }
    }

    /// The nearest link above an unlabelled image, whose address names it.
    fn link_ancestor(&self, path: &str) -> Option<String> {
        let mut p = self.parent_of(path);
        for _ in 0..4 {
            let here = p?;
            if self.role_of(&here).is_some_and(|r| role_name(r) == "link") {
                return Some(here);
            }
            p = self.parent_of(&here);
        }
        None
    }
}

fn issue(client: Rc<Client>, id: u64, path: Rc<str>, f: Field) -> LocalBoxFuture<'static, Reply> {
    Box::pin(async move {
        let t = Instant::now();
        let p = &*path;
        let r = match f {
            Field::Children => client.call(p, IFACE_ACCESSIBLE, "GetChildren", &()).await,
            Field::Role => client.call(p, IFACE_ACCESSIBLE, "GetRole", &()).await,
            Field::States => client.call(p, IFACE_ACCESSIBLE, "GetState", &()).await,
            Field::Name => {
                client
                    .call(p, IFACE_PROPERTIES, "Get", &(IFACE_ACCESSIBLE, "Name"))
                    .await
            }
            Field::Description => {
                client
                    .call(
                        p,
                        IFACE_PROPERTIES,
                        "Get",
                        &(IFACE_ACCESSIBLE, "Description"),
                    )
                    .await
            }
            Field::Interfaces => client.call(p, IFACE_ACCESSIBLE, "GetInterfaces", &()).await,
            Field::Attributes => client.call(p, IFACE_ACCESSIBLE, "GetAttributes", &()).await,
            Field::Text => client.call(p, IFACE_TEXT, "GetText", &(0i32, -1i32)).await,
            Field::TableRows => {
                client
                    .call(p, IFACE_PROPERTIES, "Get", &(IFACE_TABLE, "NRows"))
                    .await
            }
            Field::TableColumns => {
                client
                    .call(p, IFACE_PROPERTIES, "Get", &(IFACE_TABLE, "NColumns"))
                    .await
            }
            Field::CellSpan => {
                client
                    .call(p, IFACE_TABLE_CELL, "GetRowColumnSpan", &())
                    .await
            }
            Field::ColumnHeaders => {
                client
                    .call(p, IFACE_TABLE_CELL, "GetColumnHeaderCells", &())
                    .await
            }
            Field::RowHeaders => {
                client
                    .call(p, IFACE_TABLE_CELL, "GetRowHeaderCells", &())
                    .await
            }
            Field::Value => {
                client
                    .call(p, IFACE_PROPERTIES, "Get", &(IFACE_VALUE, "CurrentValue"))
                    .await
            }
            Field::Relations => {
                client
                    .call(p, IFACE_ACCESSIBLE, "GetRelationSet", &())
                    .await
            }
            Field::LinkUri => client.call(p, IFACE_HYPERLINK, "GetURI", &(0i32,)).await,
            Field::Locale => {
                client
                    .call(p, IFACE_PROPERTIES, "Get", &(IFACE_ACCESSIBLE, "Locale"))
                    .await
            }
            Field::Actions => {
                client
                    .call(p, IFACE_PROPERTIES, "Get", &(IFACE_ACTION, "NActions"))
                    .await
            }
            Field::ActionName => client.call(p, IFACE_ACTION, "GetName", &(0i32,)).await,
            Field::Size => {
                client
                    .call(
                        p,
                        IFACE_COLLECTION,
                        "GetMatches",
                        &(match_all(), SORT_CANONICAL, SUBTREE_LIMIT as i32, true),
                    )
                    .await
            }
            Field::Tree => {
                client
                    .call(
                        p,
                        IFACE_COLLECTION,
                        "GetTree",
                        &(match_all(), &TREE_PROPERTIES[..]),
                    )
                    .await
            }
        };
        (id, r, t.elapsed())
    })
}

fn variant_number(v: &Variant<'_>) -> Option<f64> {
    match v {
        Variant::I32(i) => Some(*i as f64),
        Variant::U32(u) => Some(*u as f64),
        Variant::I64(i) => Some(*i as f64),
        Variant::U64(u) => Some(*u as f64),
        Variant::I16(i) => Some(*i as f64),
        Variant::U16(u) => Some(*u as f64),
        Variant::U8(u) => Some(*u as f64),
        Variant::F64(d) => Some(*d),
        Variant::Variant(inner) => variant_number(inner),
        _ => None,
    }
}

fn number_property(msg: &Message) -> zbus::Result<f64> {
    let body = msg.body();
    let v: Variant<'_> = body.deserialize()?;
    variant_number(&v).ok_or(zbus::Error::IncorrectType)
}

fn row_column_span(msg: &Message) -> zbus::Result<[i32; 4]> {
    let body = msg.body();
    if body.signature().to_string().starts_with('b') {
        let (_, r, c, rs, cs): (bool, i32, i32, i32, i32) = body.deserialize()?;
        return Ok([r, c, rs, cs]);
    }
    let (r, c, rs, cs): (i32, i32, i32, i32) = body.deserialize()?;
    Ok([r, c, rs, cs])
}

fn relations(o: &mut Obj, msg: &Message) -> zbus::Result<()> {
    let body = msg.body();
    let set: Vec<(u32, Vec<(&str, ObjectPath<'_>)>)> = body.deserialize()?;
    let has_kind = |kind: u32| set.iter().any(|(k, t)| *k == kind && !t.is_empty());
    o.label_visible = has_kind(RELATION_LABELLED_BY);
    o.error_targets = set
        .iter()
        .filter(|(k, _)| *k == RELATION_ERROR_MESSAGE)
        .flat_map(|(_, t)| t.iter().map(|(_, p)| p.as_str().to_owned()))
        .collect();
    o.has_details = has_kind(RELATION_DETAILS);
    Ok(())
}

fn decode_into(o: &mut Obj, f: Field, msg: &Message) -> zbus::Result<()> {
    match f {
        Field::Children => {}
        Field::Role => o.role = decode::role(msg)?,
        Field::States => o.states = decode::states(msg)?,
        Field::Name => o.name = decode::string_property(msg)?,
        Field::Description => o.description = decode::string_property(msg)?,
        Field::Interfaces => o.interfaces = decode::interfaces(msg)?,
        Field::Attributes => o.attributes = decode::attributes(msg)?,
        Field::Text => o.text = Some(decode::string(msg)?),
        Field::TableRows => {
            let n = number_property(msg)? as i32;
            o.table = Some((n, o.table.map_or(0, |t| t.1)));
        }
        Field::TableColumns => {
            let n = number_property(msg)? as i32;
            o.table = Some((o.table.map_or(0, |t| t.0), n));
        }
        Field::CellSpan => o.cell = Some(row_column_span(msg)?),
        Field::ColumnHeaders => {
            o.column_headers = decode::children(msg)?.into_iter().map(|r| r.path).collect()
        }
        Field::RowHeaders => {
            o.row_headers = decode::children(msg)?.into_iter().map(|r| r.path).collect()
        }
        Field::Value => o.value = Some(number_property(msg)?),
        Field::Relations => relations(o, msg)?,
        Field::LinkUri => o.link_uri = Some(decode::string(msg)?),
        Field::Locale => o.locale = Some(decode::string_property(msg)?),
        Field::Actions => o.n_actions = Some(number_property(msg)? as i32),
        Field::ActionName => o.action = Some(decode::string(msg)?),
        Field::Size | Field::Tree => {}
    }
    Ok(())
}

/// One object of a GetTree reply.
struct Entry {
    path: String,
    parent: Option<String>,
    name: String,
    description: String,
    child_count: Option<i32>,
    attributes: Vec<(String, String)>,
    characters: Option<i32>,
    rows: Option<i32>,
    columns: Option<i32>,
    value: Option<f64>,
    cell: bool,
    locale: Option<String>,
    actions: Option<i32>,
}

fn variant_str<'v>(v: &'v Variant<'_>) -> Option<&'v str> {
    match v {
        Variant::Str(s) => Some(s.as_str()),
        Variant::Variant(inner) => variant_str(inner),
        _ => None,
    }
}

fn variant_parent(v: &Variant<'_>) -> Option<(String, String)> {
    match v {
        Variant::Structure(s) => match s.fields() {
            [Variant::Str(bus), Variant::ObjectPath(p)] => {
                Some((bus.as_str().to_owned(), p.as_str().to_owned()))
            }
            _ => None,
        },
        Variant::Variant(inner) => variant_parent(inner),
        _ => None,
    }
}

fn variant_attributes(v: &Variant<'_>) -> Option<Vec<(String, String)>> {
    match v {
        Variant::Dict(d) => {
            let mut out = Vec::new();
            for (k, val) in d.iter() {
                out.push((variant_str(k)?.to_owned(), variant_str(val)?.to_owned()));
            }
            out.sort();
            Some(out)
        }
        Variant::Variant(inner) => variant_attributes(inner),
        _ => None,
    }
}

type RawEntry<'a> = ((&'a str, ObjectPath<'a>), HashMap<&'a str, Variant<'a>>);

/// The entries of a GetTree reply that belong to the application, in its order: each parent before
/// its children, and children in order.
fn tree_entries(msg: &Message, app: &str) -> zbus::Result<Vec<Entry>> {
    let body = msg.body();
    let raw: Vec<RawEntry<'_>> = body.deserialize()?;
    let mut out = Vec::with_capacity(raw.len());
    for ((bus, path), props) in &raw {
        if *bus != app {
            continue;
        }
        let number = |k: &str| props.get(k).and_then(variant_number).map(|n| n as i32);
        out.push(Entry {
            path: path.as_str().to_owned(),
            parent: props
                .get("Parent")
                .and_then(variant_parent)
                .filter(|(b, _)| b == app)
                .map(|(_, p)| p),
            name: props
                .get("Name")
                .and_then(variant_str)
                .unwrap_or("")
                .to_owned(),
            description: props
                .get("Description")
                .and_then(variant_str)
                .unwrap_or("")
                .to_owned(),
            child_count: number("ChildCount"),
            attributes: props
                .get("Attributes")
                .and_then(variant_attributes)
                .unwrap_or_default(),
            characters: number("Text.CharacterCount"),
            rows: number("Table.NRows"),
            columns: number("Table.NColumns"),
            value: props.get("Value.CurrentValue").and_then(variant_number),
            cell: props.contains_key("TableCell.Position"),
            locale: props.get("Locale").and_then(variant_str).map(str::to_owned),
            actions: number("Action.NActions"),
        });
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use std::future::poll_fn;
    use std::io::ErrorKind;
    use std::os::unix::net::UnixStream;
    use std::sync::{Arc, Mutex};
    use std::task::Poll;

    use zbus::message::Type;
    use zbus::{Guid, MessageStream};

    use super::*;

    const APP_BUS: &str = ":1.walktest";
    const ROLE_DOCUMENT_WEB: u32 = 95;
    const ROLE_PARAGRAPH: u32 = 73;

    enum Action {
        Reply(Message),
        Delay(Duration, Message),
        Drop,
    }

    fn ok_reply<B: zbus::export::serde::Serialize + zbus::DynamicType>(
        call: &Message,
        body: &B,
    ) -> Message {
        Message::method_return(&call.header()).build(body).unwrap()
    }

    fn err_unknown(call: &Message) -> Message {
        Message::error(&call.header(), "org.freedesktop.DBus.Error.UnknownMethod")
            .build(&("not implemented",))
            .unwrap()
    }

    fn timeout_err() -> zbus::Error {
        zbus::Error::from(std::io::Error::new(ErrorKind::TimedOut, "timed out"))
    }

    struct P2pHarness {
        client: Rc<Client>,
        server: Option<std::thread::JoinHandle<()>>,
    }

    impl Drop for P2pHarness {
        fn drop(&mut self) {
            // Closing client connection triggers EOF on the server's MessageStream.
            let conn = self.client.conn.clone();
            let _ = zbus::block_on(conn.close());
            if let Some(h) = self.server.take() {
                let _ = h.join();
            }
        }
    }

    fn start_p2p(
        method_timeout: Duration,
        handler: impl Fn(&Message) -> Action + Send + 'static,
    ) -> P2pHarness {
        let (client_sock, server_sock) = UnixStream::pair().unwrap();
        let server = std::thread::spawn(move || {
            zbus::block_on(async move {
                let Ok(conn) = zbus::connection::Builder::unix_stream(server_sock)
                    .server(Guid::generate())
                    .p2p()
                    .build()
                    .await
                else {
                    return;
                };
                let mut stream = MessageStream::from(&conn);
                let mut delayed: FuturesUnordered<LocalBoxFuture<'static, ()>> =
                    FuturesUnordered::new();
                loop {
                    enum Event {
                        Msg(Option<zbus::Result<Message>>),
                        DelayedDone,
                    }
                    let ev = poll_fn(|cx| {
                        if let Poll::Ready(Some(())) = delayed.poll_next_unpin(cx) {
                            return Poll::Ready(Event::DelayedDone);
                        }
                        if let Poll::Ready(item) = stream.poll_next_unpin(cx) {
                            return Poll::Ready(Event::Msg(item));
                        }
                        Poll::Pending
                    })
                    .await;
                    match ev {
                        Event::DelayedDone => {}
                        Event::Msg(Some(Ok(call))) => {
                            if call.message_type() != Type::MethodCall {
                                continue;
                            }
                            match handler(&call) {
                                Action::Reply(msg) => {
                                    let _ = conn.send(&msg).await;
                                }
                                Action::Delay(dur, msg) => {
                                    let c = conn.clone();
                                    delayed.push(Box::pin(async move {
                                        if let Ok(s) = mirror::time::sleep(dur) {
                                            s.await;
                                        }
                                        let _ = c.send(&msg).await;
                                    }));
                                }
                                Action::Drop => {}
                            }
                        }
                        Event::Msg(_) => break,
                    }
                }
            });
        });

        let client_conn = zbus::block_on(async move {
            zbus::connection::Builder::unix_stream(client_sock)
                .p2p()
                .method_timeout(method_timeout)
                .build()
                .await
                .unwrap()
        });
        P2pHarness {
            client: Rc::new(Client::p2p(client_conn, APP_BUS)),
            server: Some(server),
        }
    }

    fn default_field_reply(call: &Message, children: &[&str]) -> Message {
        let header = call.header();
        let member = header.member().map(|m| m.as_str()).unwrap_or("");
        match member {
            "GetChildren" => {
                let kids: Vec<(&str, ObjectPath<'_>)> = children
                    .iter()
                    .map(|p| (APP_BUS, ObjectPath::try_from(*p).unwrap()))
                    .collect();
                ok_reply(call, &kids)
            }
            "GetRole" => ok_reply(call, &ROLE_PARAGRAPH),
            "GetState" => ok_reply(call, &vec![0u32, 0]),
            "GetInterfaces" => ok_reply(call, &vec!["org.a11y.atspi.Accessible"]),
            "GetAttributes" => ok_reply(call, &HashMap::<&str, &str>::new()),
            "Get" => {
                let (_, prop): (String, String) = call.body().deserialize().unwrap();
                match prop.as_str() {
                    "Name" | "Description" => ok_reply(call, &Variant::new("")),
                    _ => err_unknown(call),
                }
            }
            _ => err_unknown(call),
        }
    }

    #[test]
    fn a_child_whose_changes_go_to_its_parent_is_walked_again_with_it() {
        let harness = start_p2p(Duration::from_secs(1), |m| Action::Reply(err_unknown(m)));
        let mut objs = HashMap::new();
        objs.insert(
            "/list".to_owned(),
            Obj {
                rendered: true,
                child_reuse: true,
                ..Obj::default()
            },
        );
        for (path, escalate) in [("/plain", false), ("/selected", true)] {
            objs.insert(
                path.to_owned(),
                Obj {
                    rendered: true,
                    escalate,
                    parent: Some("/list".to_owned()),
                    ..Obj::default()
                },
            );
        }
        let outer = Outer {
            objs: Rc::new(RefCell::new(objs)),
            dirty: ["/list".to_owned()].into_iter().collect(),
            reuse: true,
        };
        let walk = Walk::new(harness.client.clone(), Some(outer), 100, Duration::from_secs(1));
        assert!(walk.reusable("/plain", "/list"));
        assert!(!walk.reusable("/selected", "/list"));
    }

    #[test]
    fn timed_out_request_queues_behind_normal_work_and_retries_once() {
        let harness = start_p2p(Duration::from_secs(1), |call| {
            Action::Reply(default_field_reply(call, &[]))
        });
        let mut walk = Walk::new(harness.client.clone(), None, 1000, Duration::from_secs(10));
        walk.start("/a", vec![0]);
        walk.start("/b", vec![1]);

        let Reverse((_, first_field, first_path)) = walk.heap.pop().unwrap();
        assert_eq!(&*first_path, "/a");
        assert_eq!(first_field, Field::Children);

        // First timeout moves (/a, Children) into retries without re-inserting into heap or
        // clearing o.queued (so followups() cannot duplicate-queue it).
        walk.reply(Rc::from("/a"), Field::Children, Err(timeout_err()));
        assert_eq!(walk.timeouts, 1);
        assert_eq!(walk.retries.len(), 1);
        assert_eq!(
            walk.retries.front(),
            Some(&(Rc::from("/a"), Field::Children))
        );
        assert_ne!(walk.objs["/a"].queued & bit(Field::Children), 0);
        assert!(!walk.objs["/a"].known(Field::Children));
        assert!(
            !walk
                .heap
                .iter()
                .any(|Reverse((_, f, p))| &**p == "/a" && *f == Field::Children),
            "timed-out entry must not be re-inserted into normal heap"
        );
        // Calling queue() again while waiting in retries must be deduplicated.
        walk.queue("/a", Field::Children);
        assert!(
            !walk
                .heap
                .iter()
                .any(|Reverse((_, f, p))| &**p == "/a" && *f == Field::Children)
        );
        // Even if heap is empty, walk is NOT idle while a retry is queued.
        walk.heap.clear();
        assert!(!walk.idle());

        // Second timeout gives up (at most once) and marks the field done.
        let (retry_path, retry_field) = walk.retries.pop_front().unwrap();
        walk.reply(retry_path, retry_field, Err(timeout_err()));
        assert!(walk.retries.is_empty());
        assert!(walk.heap.is_empty());
        assert!(walk.idle());
        assert_eq!(walk.timeouts, 2);
        assert!(walk.objs["/a"].known(Field::Children));
    }

    #[test]
    fn timed_out_request_executes_after_pending_normal_rpcs_over_p2p() {
        let observed: Arc<Mutex<Vec<(String, String)>>> = Arc::new(Mutex::new(Vec::new()));
        let obs = observed.clone();
        let started = Instant::now();
        let role_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let hits = role_hits.clone();

        let harness = start_p2p(Duration::from_millis(80), move |call| {
            let header = call.header();
            let path = header.path().map(|p| p.to_string()).unwrap_or_default();
            let member = header.member().map(|m| m.to_string()).unwrap_or_default();
            obs.lock().unwrap().push((path.clone(), member.clone()));

            if path == "/n0" && member == "GetRole" {
                let n = hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                if n == 0 {
                    // Drop the 1st attempt to trigger a real 80ms zbus timeout.
                    return Action::Drop;
                }
                return Action::Reply(ok_reply(call, &ROLE_PARAGRAPH));
            }
            let reply = default_field_reply(call, &[]);
            // Pace early normal replies so plenty of normal RPCs remain queued when /n0 times out.
            if started.elapsed() < Duration::from_millis(120) {
                Action::Delay(Duration::from_millis(20), reply)
            } else {
                Action::Reply(reply)
            }
        });

        let mut walk = Walk::new(harness.client.clone(), None, 1000, Duration::from_secs(10));
        for i in 0..8u32 {
            walk.start(&format!("/n{i}"), vec![i]);
        }
        zbus::block_on(async {
            while walk.step().await {}
        });

        assert_eq!(walk.timeouts, 1);
        assert_eq!(walk.errors, 1);
        assert_eq!(walk.objs["/n0"].role, ROLE_PARAGRAPH);
        for i in 0..8 {
            assert!(
                walk.objs[&format!("/n{i}")].complete(),
                "/n{i} should be complete"
            );
        }

        let obs = observed.lock().unwrap();
        let role_indices: Vec<usize> = obs
            .iter()
            .enumerate()
            .filter(|(_, (p, m))| p == "/n0" && m == "GetRole")
            .map(|(idx, _)| idx)
            .collect();
        assert_eq!(role_indices.len(), 2, "expected initial + 1 retry: {obs:?}");
        assert_eq!(
            role_indices[1],
            obs.len() - 1,
            "retry must run strictly after all pending normal RPCs, got index {} of {} ({obs:?})",
            role_indices[1],
            obs.len()
        );
    }

    #[test]
    fn repeatedly_timing_out_request_gives_up_after_one_retry() {
        let observed: Arc<Mutex<Vec<(String, String)>>> = Arc::new(Mutex::new(Vec::new()));
        let obs = observed.clone();

        let harness = start_p2p(Duration::from_millis(60), move |call| {
            let header = call.header();
            let path = header.path().map(|p| p.to_string()).unwrap_or_default();
            let member = header.member().map(|m| m.to_string()).unwrap_or_default();
            obs.lock().unwrap().push((path.clone(), member.clone()));
            if path == "/n0" && member == "GetRole" {
                return Action::Drop;
            }
            Action::Reply(default_field_reply(call, &[]))
        });

        let mut walk = Walk::new(harness.client.clone(), None, 1000, Duration::from_secs(10));
        walk.start("/n0", vec![0]);
        zbus::block_on(async {
            while walk.step().await {}
        });

        let obs = observed.lock().unwrap();
        let role_calls = obs
            .iter()
            .filter(|(p, m)| p == "/n0" && m == "GetRole")
            .count();
        assert_eq!(role_calls, 2, "must try initial + at most 1 retry: {obs:?}");
        assert_eq!(walk.timeouts, 2);
        assert!(walk.objs["/n0"].complete());
    }

    #[test]
    fn timeout_retry_waits_for_pending_heavy_subtrees() {
        let observed: Arc<Mutex<Vec<(String, String)>>> = Arc::new(Mutex::new(Vec::new()));
        let obs = observed.clone();
        let p1_role_hits = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let hits = p1_role_hits.clone();

        let harness = start_p2p(Duration::from_millis(100), move |call| {
            let header = call.header();
            let path = header.path().map(|p| p.to_string()).unwrap_or_default();
            let member = header.member().map(|m| m.to_string()).unwrap_or_default();
            obs.lock().unwrap().push((path.clone(), member.clone()));

            match (path.as_str(), member.as_str()) {
                ("/doc", "GetChildren") => {
                    Action::Reply(default_field_reply(call, &["/p1", "/p2", "/p3", "/p4"]))
                }
                ("/doc", "GetRole") => Action::Reply(ok_reply(call, &ROLE_DOCUMENT_WEB)),
                ("/p1", "GetRole") => {
                    let n = hits.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    if n == 0 {
                        Action::Drop
                    } else {
                        Action::Reply(ok_reply(call, &ROLE_PARAGRAPH))
                    }
                }
                (p @ ("/p1" | "/p2" | "/p3" | "/p4"), "GetMatches") => {
                    let matches = vec![(APP_BUS, ObjectPath::try_from(p).unwrap())];
                    let reply = ok_reply(call, &matches);
                    if p == "/p1" {
                        Action::Reply(reply)
                    } else {
                        Action::Delay(Duration::from_millis(35), reply)
                    }
                }
                (p @ ("/p1" | "/p2" | "/p3" | "/p4"), "GetTree") => {
                    let mut props: HashMap<&str, Variant<'_>> = HashMap::new();
                    props.insert("Name", Variant::new(p));
                    props.insert("Description", Variant::new(""));
                    props.insert("ChildCount", Variant::new(0i32));
                    let tree = vec![((APP_BUS, ObjectPath::try_from(p).unwrap()), props)];
                    let reply = ok_reply(call, &tree);
                    if p == "/p1" {
                        Action::Reply(reply)
                    } else {
                        Action::Delay(Duration::from_millis(35), reply)
                    }
                }
                _ => Action::Reply(default_field_reply(call, &[])),
            }
        });

        let mut walk = Walk::new(harness.client.clone(), None, 1000, Duration::from_secs(10))
            .by_subtrees();
        walk.start("/doc", Vec::new());
        zbus::block_on(async {
            while walk.step().await {}
        });

        assert_eq!(walk.timeouts, 1);
        for p in ["/doc", "/p1", "/p2", "/p3", "/p4"] {
            assert!(walk.objs[p].complete(), "{p} should be complete");
        }
        assert_eq!(walk.objs["/p1"].role, ROLE_PARAGRAPH);
        assert_eq!(walk.objs["/p4"].role, ROLE_PARAGRAPH);

        let obs = observed.lock().unwrap();
        let retry_idx = obs
            .iter()
            .enumerate()
            .filter(|(_, (p, m))| p == "/p1" && m == "GetRole")
            .map(|(idx, _)| idx)
            .nth(1)
            .expect("expected /p1 GetRole retry");

        for needed in [
            ("/p2", "GetMatches"),
            ("/p2", "GetTree"),
            ("/p2", "GetRole"),
            ("/p3", "GetMatches"),
            ("/p3", "GetTree"),
            ("/p3", "GetRole"),
            ("/p4", "GetMatches"),
            ("/p4", "GetTree"),
            ("/p4", "GetRole"),
            ("/p4", "GetState"),
        ] {
            let idx = obs
                .iter()
                .position(|(p, m)| p == needed.0 && m == needed.1)
                .unwrap_or_else(|| panic!("missing {needed:?} in {obs:?}"));
            assert!(
                retry_idx > idx,
                "retry (/p1, GetRole) at {retry_idx} ran before {needed:?} at {idx}: {obs:?}"
            );
        }
    }

    #[test]
    fn walk_key_ordering_rc_sharing_and_match_all_wire_signatures() {
        assert_eq!(std::mem::size_of::<Key>(), 16);
        let empty = Key::default();
        assert!(empty.as_slice().is_empty());
        assert!(empty.0.is_none());
        let k_a = Key::from_slice(&[0]);
        let k_a_clone = k_a.clone();
        assert!(Rc::ptr_eq(
            k_a.0.as_ref().unwrap(),
            k_a_clone.0.as_ref().unwrap()
        ));
        let samples: [&[u32]; 6] = [&[], &[0], &[0, 0], &[0, 1], &[1], &[1, 0]];
        for a in samples {
            for b in samples {
                assert_eq!(Key::from_slice(a).cmp(&Key::from_slice(b)), a.cmp(b));
            }
        }

        // Verify zero-alloc static-slice MatchAll & TREE_PROPERTIES keep exact AT-SPI wire signatures.
        let m_size = Message::method_call("/doc", "GetMatches")
            .build(&(match_all(), SORT_CANONICAL, SUBTREE_LIMIT as i32, true))
            .unwrap();
        assert_eq!(m_size.body().signature().to_string(), "((aiia{ss}iaiiasib)uib)");
        let m_tree = Message::method_call("/doc", "GetTree")
            .build(&(match_all(), &TREE_PROPERTIES[..]))
            .unwrap();
        assert_eq!(m_tree.body().signature().to_string(), "((aiia{ss}iaiiasib)as)");

        // Verify relations() decodes label_visible, has_details, and error_targets accurately.
        let rel_msg = Message::method_call("/x", "GetRelationSet")
            .build(&vec![
                (
                    RELATION_LABELLED_BY,
                    vec![(APP_BUS, ObjectPath::try_from("/lbl").unwrap())],
                ),
                (
                    RELATION_ERROR_MESSAGE,
                    vec![
                        (APP_BUS, ObjectPath::try_from("/err1").unwrap()),
                        (APP_BUS, ObjectPath::try_from("/err2").unwrap()),
                    ],
                ),
                (RELATION_DETAILS, Vec::<(&str, ObjectPath<'_>)>::new()),
            ])
            .unwrap();
        let mut o = Obj::default();
        relations(&mut o, &rel_msg).unwrap();
        assert!(o.label_visible);
        assert_eq!(o.error_targets, vec!["/err1", "/err2"]);
        assert!(!o.has_details);
    }

    #[test]
    fn first_link_ignores_non_focusable_anchor_links_and_followups_dedup() {
        let harness = start_p2p(Duration::from_secs(1), |call| {
            Action::Reply(default_field_reply(call, &[]))
        });
        let mut walk = Walk::new(harness.client.clone(), None, 1000, Duration::from_secs(10));
        let link_role = ROLE_NAMES.iter().position(|&r| r == "link").unwrap() as u32;

        // 1. Non-focusable <a name="top"> anchor link must NOT be chosen as first_link.
        walk.objs.insert(
            "/anchor".into(),
            Obj {
                role: link_role,
                states: [0, 0],
                interfaces: iface_bit(IFACE_ACCESSIBLE) | iface_bit(IFACE_ACTION),
                done: bit(Field::Role) | bit(Field::States) | bit(Field::Interfaces) | bit(Field::Name),
                queued: bit(Field::Role) | bit(Field::States) | bit(Field::Interfaces) | bit(Field::Name),
                ..Obj::default()
            },
        );
        walk.followups("/anchor");
        assert_eq!(walk.first_link, None);

        // 2. Focusable link WITHOUT Action interface (and non-partial) must NOT be chosen.
        walk.objs.insert(
            "/no_action".into(),
            Obj {
                role: link_role,
                states: [1 << ATSPI_FOCUSABLE, 0],
                interfaces: iface_bit(IFACE_ACCESSIBLE),
                done: bit(Field::Role) | bit(Field::States) | bit(Field::Interfaces) | bit(Field::Name),
                queued: bit(Field::Role) | bit(Field::States) | bit(Field::Interfaces) | bit(Field::Name),
                ..Obj::default()
            },
        );
        walk.followups("/no_action");
        assert_eq!(walk.first_link, None);

        // 3. Focusable link WITH Action interface IS chosen, and repeated followups() never re-queues.
        walk.objs.insert(
            "/real_link".into(),
            Obj {
                role: link_role,
                states: [1 << ATSPI_FOCUSABLE, 0],
                interfaces: iface_bit(IFACE_ACCESSIBLE) | iface_bit(IFACE_ACTION),
                done: bit(Field::Role) | bit(Field::States) | bit(Field::Interfaces) | bit(Field::Name),
                queued: bit(Field::Role) | bit(Field::States) | bit(Field::Interfaces) | bit(Field::Name),
                ..Obj::default()
            },
        );
        walk.followups("/real_link");
        assert_eq!(walk.first_link.as_deref(), Some("/real_link"));
        let heap_after_first = walk.heap.len();
        walk.followups("/real_link");
        assert_eq!(walk.heap.len(), heap_after_first);

        // 4. GetTree negative CharacterCount & ChildCount = -1 must not wrap/panic.
        let mut props: HashMap<&str, Variant<'_>> = HashMap::new();
        props.insert("Name", Variant::new("bad"));
        props.insert("ChildCount", Variant::new(-1i32));
        props.insert("Text.CharacterCount", Variant::new(-1i32));
        let msg = Message::method_call("/neg", "GetTree")
            .build(&vec![((APP_BUS, ObjectPath::try_from("/neg").unwrap()), props)])
            .unwrap();
        walk.objs.insert(
            "/neg".into(),
            Obj {
                awaiting_tree: true,
                ..Obj::default()
            },
        );
        walk.tree("/neg", Some(&msg));
        assert_eq!(walk.objs["/neg"].text, None);
    }
    #[test]
    fn text_as_long_as_the_name_is_not_taken_for_embedded_objects() {
        let harness = start_p2p(Duration::from_secs(1), |call| {
            Action::Reply(default_field_reply(call, &[]))
        });
        let mut walk = Walk::new(harness.client.clone(), None, 1000, Duration::from_secs(10));
        let mut tree = |path: &str, name: &str| {
            let mut props: HashMap<&str, Variant<'_>> = HashMap::new();
            props.insert("Name", Variant::new(name));
            props.insert("ChildCount", Variant::new(2i32));
            props.insert("Text.CharacterCount", Variant::new(2i32));
            let msg = Message::method_call(path, "GetTree")
                .build(&vec![((APP_BUS, ObjectPath::try_from(path).unwrap()), props)])
                .unwrap();
            walk.objs.insert(
                path.into(),
                Obj {
                    awaiting_tree: true,
                    ..Obj::default()
                },
            );
            walk.tree(path, Some(&msg));
            walk.objs[path].text.clone()
        };
        // <a><span>g</span><span>o</span></a> in Chromium: two text leaves, so its text is "go".
        assert_eq!(tree("/letters", "go"), None);
        // A paragraph holding two links: its text is two embedded objects.
        assert_eq!(tree("/links", ""), Some("\u{fffc}\u{fffc}".to_owned()));
    }
    #[test]
    fn text_with_a_text_leaf_among_its_children_is_not_taken_for_embedded_objects() {
        let harness = start_p2p(Duration::from_secs(1), |call| {
            Action::Reply(default_field_reply(call, &[]))
        });
        let mut walk = Walk::new(harness.client.clone(), None, 1000, Duration::from_secs(10));
        // The parent, then its two children, each a name, the tag it stands for if any, and its
        // character count.
        let mut tree = |path: &str, children: [(&str, Option<&str>, i32); 2]| {
            let entry = |path: String,
                         parent: Option<&str>,
                         name: &str,
                         tag: Option<&str>,
                         count: i32,
                         characters: i32| {
                let mut props: HashMap<&str, Variant<'_>> = HashMap::new();
                props.insert("Name", Variant::new(name.to_owned()));
                props.insert("ChildCount", Variant::new(count));
                props.insert("Text.CharacterCount", Variant::new(characters));
                if let Some(parent) = parent {
                    let parent = ObjectPath::try_from(parent.to_owned()).unwrap();
                    props.insert("Parent", Variant::from((APP_BUS, parent)));
                }
                if let Some(tag) = tag {
                    props.insert(
                        "Attributes",
                        Variant::new(HashMap::from([("tag", tag.to_owned())])),
                    );
                }
                ((APP_BUS, ObjectPath::try_from(path).unwrap()), props)
            };
            let mut entries = vec![entry(path.to_owned(), None, "", Some("div"), 2, 2)];
            for (i, (name, tag, characters)) in children.into_iter().enumerate() {
                entries.push(entry(
                    format!("{path}/{i}"),
                    Some(path),
                    name,
                    tag,
                    0,
                    characters,
                ));
            }
            let msg = Message::method_call(path, "GetTree")
                .build(&entries)
                .unwrap();
            walk.objs.insert(
                path.into(),
                Obj {
                    awaiting_tree: true,
                    ..Obj::default()
                },
            );
            walk.tree(path, Some(&msg));
            walk.objs[path].text.clone()
        };
        // An empty line of a Slate editor in Chromium: U+FEFF and a line break, two text leaves, so
        // its text is those two characters.
        assert_eq!(
            tree("/line", [("\u{feff}", None, 1), ("\n", None, 1)]),
            None
        );
        // A paragraph holding two links, as Firefox gives it: two embedded objects.
        assert_eq!(
            tree("/links", [("one", Some("a"), 3), ("two", Some("a"), 3)]),
            Some("\u{fffc}\u{fffc}".to_owned())
        );
    }
}
