//! The engine's own thread: one connection to the accessibility bus for signals, one connection to
//! each application for calls, peer to peer where the application's own server can be reached and
//! over the bus where it cannot, the documents rendered and watched, and the updates their changes
//! make. Everything here runs on that one thread, so nothing is shared but the queues in lib.rs.

use std::cell::{Cell, RefCell};
use std::collections::{HashMap, HashSet, VecDeque};
use std::ffi::OsStr;
use std::future::poll_fn;
use std::num::NonZeroUsize;
use std::rc::{Rc, Weak};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, OnceLock, mpsc};
use std::task::{Poll, Waker};
use std::time::{Duration, Instant};

use futures_util::FutureExt;
use futures_util::future::{
    Either, LocalBoxFuture, join, join4, join_all, select, try_join, try_join_all,
};
use futures_util::stream::{FuturesUnordered, StreamExt};
use mirror::client::{Client, Transport, is_connection_lost, is_gone, is_unknown_method};
use mirror::consts::{
    IFACE_ACCESSIBLE, IFACE_APPLICATION, IFACE_COLLECTION, IFACE_PROPERTIES, ROOT_PATH,
};
use mirror::decode;
use mirror::discovery::{self, Timeouts};
use mirror::{app, time};
use serde_json::{Map, Value, json};
use zbus::message::Type;
use zbus::{Connection, MatchRule, Message, MessageStream};

use crate::render::{Mark, Renderer};
use crate::walk::{Obj, Outer, Walk, has};
use crate::{Inbox, RenderReply, Request, Shared};

const IFACE_DOCUMENT: &str = "org.a11y.atspi.Document";
const IFACE_ACTION: &str = "org.a11y.atspi.Action";
const EVENT_OBJECT: &str = "org.a11y.atspi.Event.Object";
const EVENT_DOCUMENT: &str = "org.a11y.atspi.Event.Document";
/// The events registered with the registry, so that applications send them at all.
const EVENTS: [&str; 5] = [
    "object:children-changed",
    "object:text-changed",
    "object:property-change",
    "object:state-changed",
    "document:",
];
/// Property changes that change what a document reads as. The rest, above all the accessible-parent
/// Firefox sends for every object the first time it is touched, are left with the bus.
const PROPERTIES: [&str; 4] = [
    "accessible-name",
    "accessible-description",
    "accessible-role",
    "accessible-value",
];
/// State changes that change nothing the buffer holds, or that come in floods.
const IGNORED_STATES: [&str; 6] = [
    "focused",
    "showing",
    "active",
    "stale",
    "armed",
    "selectable-text",
];
/// Changes are gathered this long after the first before the changed parts are walked again.
const COALESCE: Duration = Duration::from_millis(100);
/// Delays between Chromium structural reconciliation checks after user/DOM activity, followed by
/// a steady low-frequency fallback to catch SPA updates when Chromium omits ChildrenChanged
/// signals for ignored generic <div> wrappers (issue #110).
const RECONCILE_DELAYS: [Duration; 4] = [
    Duration::from_millis(150),
    Duration::from_millis(450),
    Duration::from_millis(900),
    Duration::from_millis(2000),
];
/// Skip Collection.GetMatches structural reconciliation on enormous documents so huge pages keep
/// full responsiveness.
const MAX_RECONCILE_OBJECTS: usize = 15_000;
const MAX_RECONCILE_ADD_RUNS: usize = 16;
const MAX_RECONCILE_PARENT_HOPS: usize = 16;
/// The top of a large document is returned once this many objects are complete, or once this much
/// time has passed, whichever comes first.
const FIRST_PART_OBJECTS: usize = 2_000;
const FULL_RELOAD_OBJECTS: usize = FIRST_PART_OBJECTS;
const FIRST_PART_TIME: Duration = Duration::from_millis(300);
const MAX_OBJECTS: usize = 500_000;
pub(crate) const MAX_WALK_TIME: Duration = Duration::from_secs(120);
/// Bounded capacity for the shared accessibility bus `MessageStream`.
/// `zruntime::broadcast::channel` eagerly preallocates this many slots and applies socket
/// backpressure when full; 4096 cuts eager reservation from ~380 MiB per app down to ~160 KiB
/// total while comfortably absorbing large DOM mutation bursts during renders.
const SIGNAL_QUEUE: usize = 4096;
/// Maximum per-app hints retained after idle `App` entries are evicted so reconnects avoid
/// retrying broken P2P sockets or duplicating `"Browse mode reads ..."` transport logs.
const MAX_APP_HINTS: usize = 256;
/// How many changes a document's walk in progress keeps to look at once it ends: a busy page can
/// send a thousand a second through a walk that takes two minutes, and past this many the whole
/// document is walked again once it is done instead.
const MAX_EARLY: usize = 4096;
/// Upper bound on queued inbox requests drained during a single Wake::Request turn so back-to-back
/// control sequences (such as Render followed immediately by Unwatch or a superseding Render)
/// apply in strict FIFO order before newly-pushed tasks issue RPCs, without starving signals/tasks.
const MAX_INBOX_BURST: usize = 32;

static NEXT_DOC_ID: AtomicU64 = AtomicU64::new(1);
static WALK_BY_SUBTREES: OnceLock<bool> = OnceLock::new();

fn next_doc_id() -> u64 {
    NEXT_DOC_ID.fetch_add(1, Ordering::Relaxed)
}

fn walk_by_subtrees_from(value: Option<&OsStr>) -> bool {
    value != Some(OsStr::new("objects"))
}

fn walk_by_subtrees() -> bool {
    *WALK_BY_SUBTREES.get_or_init(|| {
        walk_by_subtrees_from(std::env::var_os("LINDA_VBUF_WALK").as_deref())
    })
}

/// Calls over the bus: activation can take a second and more on a large page.
fn bus_timeouts() -> Timeouts {
    Timeouts {
        method: Duration::from_secs(10),
        connect: Duration::from_secs(5),
    }
}

/// Calls over an application's own connection, each of which has a second; and those of a walk over
/// the bus, which then gives up on a call as soon.
fn p2p_timeouts() -> Timeouts {
    Timeouts {
        method: Duration::from_secs(1),
        connect: Duration::from_secs(5),
    }
}

struct App {
    /// Peer to peer until that connection is lost, then over the bus for as long as the application
    /// keeps its name.
    client: RefCell<Rc<Client>>,
    name: String,
    toolkit: String,
    p2p_failed: Cell<bool>,
    primed: Cell<bool>,
    actions_primed: Cell<bool>,
    /// D-Bus match rule strings installed on `State::bus` for this application; removed in 1 RTT
    /// when the application becomes idle or exits.
    match_rules: RefCell<Vec<String>>,
    /// Which way the engine reaches the application and why, for the info of the next reply or
    /// batch, so that it is told once each time it is decided.
    note: RefCell<Option<Map<String, Value>>>,
}

impl App {
    fn client(&self) -> Rc<Client> {
        self.client.borrow().clone()
    }

    fn is_gecko(&self) -> bool {
        self.toolkit.eq_ignore_ascii_case("gecko")
    }

    fn is_chromium(&self) -> bool {
        self.toolkit.eq_ignore_ascii_case("chromium")
    }

    fn take_note(&self, info: &mut Map<String, Value>) {
        if let Some(note) = self.note.borrow_mut().take() {
            info.extend(note);
        }
    }
}

#[derive(Clone)]
struct AppHint {
    name: String,
    toolkit: String,
    transport: Transport,
    p2p_failed: bool,
    primed: bool,
    actions_primed: bool,
    note_emitted: bool,
}

#[derive(Default)]
struct AppHints {
    map: HashMap<String, AppHint>,
    order: VecDeque<String>,
}

impl AppHints {
    fn get(&self, bus: &str) -> Option<&AppHint> {
        self.map.get(bus)
    }

    fn insert(&mut self, bus: String, hint: AppHint) {
        if let Some(slot) = self.map.get_mut(&bus) {
            *slot = hint;
            return;
        }
        self.map.insert(bus.clone(), hint);
        self.order.push_back(bus);
        while self.map.len() > MAX_APP_HINTS {
            let Some(oldest) = self.order.pop_front() else {
                break;
            };
            self.map.remove(&oldest);
        }
    }

    fn remove(&mut self, bus: &str) {
        if self.map.remove(bus).is_some() {
            self.order.retain(|b| b != bus);
        }
    }
}

/// What the log says of how the engine reaches an application: transport, transportWhy, appName,
/// and peerToPeerFailed when its own server was offered and could not be used.
fn transport_note(
    client: &Client,
    name: &str,
    why: String,
    p2p_failed: bool,
) -> Map<String, Value> {
    let mut note = Map::new();
    note.insert("transport".into(), json!(client.transport));
    note.insert("transportWhy".into(), why.into());
    note.insert("appName".into(), name.into());
    if p2p_failed {
        note.insert("peerToPeerFailed".into(), true.into());
    }
    note
}

#[derive(Default)]
struct Pending {
    /// The first walk is still running; what changed meanwhile is looked at once it has finished.
    walking: bool,
    early: Vec<(String, String)>,
    invalid: HashSet<String>,
    since: Option<Instant>,
    url_check: bool,
    updating: bool,
    unwatched: bool,
    /// Document:LoadComplete arrived on this document; the next update walks the whole document
    /// again and carries "loadComplete" with it, because Chromium withholds children-changed
    /// signals while a page is still loading.
    load_complete: bool,
    /// Explicit full re-walk requested when buffer storage could not wholly apply an update batch.
    resync: bool,
    /// Whether the most recent walk hit MAX_OBJECTS or MAX_WALK_TIME (so GetMatches diffing is
    /// skipped to avoid false diffs against unwalked tail nodes).
    truncated: bool,
    /// Document root returned UnknownMethod for Collection.GetMatches; do not retry reconciliation.
    collection_unsupported: bool,
    /// A Chromium structural reconciliation task is in flight for this document.
    reconciling: bool,
    /// Next scheduled Chromium structural reconciliation check, if any.
    reconcile_due: Option<Instant>,
    /// Index into `RECONCILE_DELAYS` for the next scheduled check.
    reconcile_stage: u8,
    /// (live count, FNV-1a hash) of the last live tree that triggered a reconcile invalidation,
    /// preventing repeated invalidations if a browser quirk leaves a node unwalked.
    last_reconcile_fingerprint: Option<(usize, u64)>,
    /// The first few signals behind the next update, for its info.
    why: Vec<String>,
    /// Wakes an in-flight or_cancel wait immediately when this document is unwatched or superseded.
    cancel_waker: Option<Waker>,
}

struct Doc {
    id: u64,
    bus: String,
    root: String,
    handle: i32,
    reuse: bool,
    frame: RefCell<Option<String>>,
    url: RefCell<String>,
    objs: Rc<RefCell<HashMap<String, Obj>>>,
    p: RefCell<Pending>,
    /// Set by bre_vbuf_render when the caller gives up waiting (timeout or shutdown).
    cancel: Arc<AtomicBool>,
}

impl Drop for Doc {
    fn drop(&mut self) {
        crate::named::release_doc(self.id);
    }
}

struct State {
    shared: Arc<Shared>,
    bus: RefCell<Option<Connection>>,
    bus_address: RefCell<Option<String>>,
    bus_stream: RefCell<Option<MessageStream>>,
    bus_stream_needs_poll: Cell<bool>,
    registered: Cell<bool>,
    apps: RefCell<HashMap<String, Rc<App>>>,
    app_hints: RefCell<AppHints>,
    docs: RefCell<HashMap<(String, String), Rc<Doc>>>,
    spawned: RefCell<Vec<LocalBoxFuture<'static, ()>>>,
}

fn reply_error(reply: &mpsc::Sender<RenderReply>, mut info: Map<String, Value>, error: String) {
    info.insert("error".into(), error.into());
    let _ = reply.send(RenderReply {
        stream: None,
        info: Value::Object(info).to_string(),
    });
}

fn mark_unwatched(d: &Doc) {
    let waker = {
        let mut p = d.p.borrow_mut();
        p.unwatched = true;
        p.resync = false;
        p.reconcile_due = None;
        p.cancel_waker.take()
    };
    if let Some(w) = waker {
        w.wake();
    }
}

fn is_aborted(st: &State, d: &Rc<Doc>) -> bool {
    d.p.borrow().unwatched || !st.is_current(d) || d.cancel.load(Ordering::Acquire)
}

async fn cancelled(st: &State, d: &Rc<Doc>) {
    poll_fn(|cx| {
        if is_aborted(st, d) {
            return Poll::Ready(());
        }
        d.p.borrow_mut().cancel_waker = Some(cx.waker().clone());
        Poll::Pending
    })
    .await
}

async fn or_cancel<F: std::future::Future>(
    st: &State,
    d: &Rc<Doc>,
    fut: F,
) -> Option<F::Output> {
    if is_aborted(st, d) {
        return None;
    }
    let fut = std::pin::pin!(fut);
    let cancel = std::pin::pin!(cancelled(st, d));
    let out = match select(fut, cancel).await {
        Either::Left((val, _)) => (!is_aborted(st, d)).then_some(val),
        Either::Right(((), _)) => None,
    };
    d.p.borrow_mut().cancel_waker = None;
    out
}

fn abort_render(
    st: &State,
    d: &Rc<Doc>,
    first_sent: bool,
    reply: &mpsc::Sender<RenderReply>,
    info: Map<String, Value>,
) {
    let timed_out = d.cancel.load(Ordering::Acquire);
    st.drop_doc(d);
    {
        let mut p = d.p.borrow_mut();
        p.walking = false;
        p.early.clear();
        p.invalid.clear();
        p.load_complete = false;
        p.resync = false;
        p.reconciling = false;
        p.reconcile_due = None;
        p.last_reconcile_fingerprint = None;
        p.url_check = false;
        p.since = None;
        p.why.clear();
        p.cancel_waker = None;
    }
    if !first_sent {
        let reason = if timed_out {
            "render timed out"
        } else {
            "unwatched"
        };
        reply_error(reply, info, reason.into());
    }
}

impl State {
    fn install_bus(&self, mut conn: Connection, address: Option<String>) -> Connection {
        if let Some(existing) = self.bus.borrow().as_ref() {
            return existing.clone();
        }
        if let Some(cap) = NonZeroUsize::new(SIGNAL_QUEUE) {
            conn.set_max_queued(cap);
        }
        let stream = MessageStream::from(&conn);
        *self.bus.borrow_mut() = Some(conn.clone());
        *self.bus_address.borrow_mut() = address;
        *self.bus_stream.borrow_mut() = Some(stream);
        self.bus_stream_needs_poll.set(true);
        conn
    }

    async fn bus(&self) -> Result<Connection, String> {
        if let Some(c) = self.bus.borrow().as_ref() {
            return Ok(c.clone());
        }
        let address = discovery::find_bus_address(bus_timeouts())
            .await
            .map_err(|e| e.to_string())?;
        let conn = discovery::connect_bus(&address.address, bus_timeouts())
            .await
            .map_err(|e| e.to_string())?;
        Ok(self.install_bus(conn, Some(address.address)))
    }

    /// A connection of its own to the accessibility bus for one application's calls, where its own
    /// server cannot be used: each call then has the second it would have had peer to peer, and the
    /// walk's bulk does not queue with the signals of every document. The signal connection, whose
    /// calls have ten seconds, when that connection cannot be made.
    async fn bus_client(&self, bus_name: &str) -> Result<Client, String> {
        let shared = self.bus().await?;
        let address = self.bus_address.borrow().clone();
        let own = match address {
            Some(a) => discovery::connect_bus(&a, p2p_timeouts()).await.ok(),
            None => None,
        };
        Ok(Client::bus(own.unwrap_or(shared), bus_name))
    }

    /// Moves an application whose peer-to-peer connection was lost to the bus, for as long as it
    /// keeps its name, and returns the client to use; that of another task when one moved it first.
    async fn fall_back(
        &self,
        app: &App,
        lost: &Rc<Client>,
        why: String,
    ) -> Result<Rc<Client>, String> {
        if !Rc::ptr_eq(&app.client(), lost) {
            return Ok(app.client());
        }
        let client = Rc::new(self.bus_client(&lost.app_bus).await?);
        if !Rc::ptr_eq(&app.client(), lost) {
            return Ok(app.client());
        }
        app.p2p_failed.set(true);
        *app.note.borrow_mut() = Some(transport_note(&client, &app.name, why, true));
        *app.client.borrow_mut() = client.clone();
        Ok(client)
    }

    async fn app(
        self: &Rc<Self>,
        bus_name: &str,
        doc: &str,
        info: &mut Map<String, Value>,
    ) -> Result<Rc<App>, String> {
        if let Some(a) = self.apps.borrow().get(bus_name) {
            info.insert("connectSeconds".into(), 0.0.into());
            return Ok(a.clone());
        }
        let t = Instant::now();
        let conn = self.bus().await?;
        // Subscribed before anything is fetched, so that no change after the fetch is missed.
        // Pipeline all 9 AddMatch rules and 5 RegisterEvent calls concurrently in 1 RTT.
        let (rule_guard, ()) = try_join(
            subscribe_rules(self, &conn, bus_name),
            register_events(self, &conn),
        )
        .await?;
        let hint = self.app_hints.borrow().get(bus_name).cloned();
        let (client, name, toolkit, p2p_failed, note) = if let Some(ref h) = hint
            && h.p2p_failed
            && h.note_emitted
        {
            // Previously fell back to the bus and logged transport once: reconnect directly over
            // the bus without retrying the unreachable P2P socket or duplicating the log line.
            let client = self.bus_client(bus_name).await?;
            (client, h.name.clone(), h.toolkit.clone(), true, None)
        } else {
            let on_bus = Client::bus(conn.clone(), bus_name);
            let (address, name, toolkit, owner) = join4(
                private_address(&on_bus, doc, info),
                async {
                    app::property_string(&on_bus, ROOT_PATH, IFACE_ACCESSIBLE, "Name")
                        .await
                        .unwrap_or_default()
                },
                async {
                    app::property_string(&on_bus, ROOT_PATH, IFACE_APPLICATION, "ToolkitName")
                        .await
                        .unwrap_or_default()
                },
                app::owner(&conn, bus_name),
            )
            .await;
            let address = address?;
            // A program in a container, Flatpak's or Steam's, offers a socket in a runtime directory of
            // its own, which is not there outside it, and its name on the bus belongs to the proxy
            // between it and the bus, not to the process holding that socket. Everything it offers on
            // the bus still works, only slower.
            let (client, why, p2p_failed) = if address.is_empty() {
                (on_bus, "it offers no peer-to-peer server".to_owned(), false)
            } else {
                let p2p = match owner {
                    Ok(owner) => discovery::connect_p2p(&address, owner, p2p_timeouts()).await,
                    Err(e) => Err(e),
                };
                match p2p {
                    Ok(p2p) => (
                        Client::p2p(p2p, bus_name),
                        format!("its own server at {address} answered"),
                        false,
                    ),
                    Err(e) => (
                        self.bus_client(bus_name).await?,
                        format!("its peer-to-peer server at {address} could not be used: {e}"),
                        true,
                    ),
                }
            };
            let note = if hint.as_ref().is_some_and(|h| {
                h.note_emitted && h.transport == client.transport && h.p2p_failed == p2p_failed
            }) {
                None
            } else {
                Some(transport_note(&client, &name, why, p2p_failed))
            };
            (client, name, toolkit, p2p_failed, note)
        };
        info.insert("connectSeconds".into(), t.elapsed().as_secs_f64().into());
        if let Some(a) = self.apps.borrow().get(bus_name) {
            // Concurrent connect won; dropping rule_guard removes our extra AddMatch refcount.
            return Ok(a.clone());
        }
        if !self.has_docs_of(bus_name) {
            // All docs for this bus were unwatched mid-connect; dropping rule_guard removes rules.
            return Err("unwatched".into());
        }
        let match_rules = rule_guard.defuse();
        let a = Rc::new(App {
            client: RefCell::new(Rc::new(client)),
            name,
            toolkit,
            p2p_failed: Cell::new(p2p_failed),
            primed: Cell::new(hint.as_ref().is_some_and(|h| h.primed)),
            actions_primed: Cell::new(hint.as_ref().is_some_and(|h| h.actions_primed)),
            match_rules: RefCell::new(match_rules),
            note: RefCell::new(note),
        });
        self.apps
            .borrow_mut()
            .insert(bus_name.to_owned(), a.clone());
        Ok(a)
    }

    fn has_docs_of(&self, bus: &str) -> bool {
        self.docs.borrow().values().any(|d| d.bus == bus)
    }

    fn docs_of(&self, bus: &str) -> Vec<Rc<Doc>> {
        self.docs
            .borrow()
            .values()
            .filter(|d| d.bus == bus)
            .cloned()
            .collect()
    }

    fn doc(&self, bus: &str, path: &str) -> Option<Rc<Doc>> {
        self.docs
            .borrow()
            .get(&(bus.to_owned(), path.to_owned()))
            .cloned()
    }

    fn is_current(&self, d: &Rc<Doc>) -> bool {
        self.docs.borrow().values().any(|c| Rc::ptr_eq(c, d))
    }

    fn queue_unsubscribe(&self, rules: Vec<String>) {
        if rules.is_empty() {
            return;
        }
        if let Some(conn) = self.bus.borrow().clone()
            && let Ok(mut spawned) = self.spawned.try_borrow_mut()
        {
            spawned.push(Box::pin(unsubscribe_rules(conn, rules)));
        }
    }

    fn cleanup_app_if_idle(&self, bus: &str) {
        if self.has_docs_of(bus) {
            return;
        }
        let Some(app) = self.apps.borrow_mut().remove(bus) else {
            return;
        };
        let hint = AppHint {
            name: app.name.clone(),
            toolkit: app.toolkit.clone(),
            transport: app.client().transport,
            p2p_failed: app.p2p_failed.get(),
            primed: app.primed.get(),
            actions_primed: app.actions_primed.get(),
            note_emitted: app.note.borrow().is_none(),
        };
        self.app_hints.borrow_mut().insert(bus.to_owned(), hint);
        let rules = std::mem::take(&mut *app.match_rules.borrow_mut());
        self.queue_unsubscribe(rules);
    }

    fn drop_doc(&self, d: &Rc<Doc>) {
        {
            let key = (d.bus.clone(), d.root.clone());
            let mut docs = self.docs.borrow_mut();
            if docs.get(&key).is_some_and(|c| Rc::ptr_eq(c, d)) {
                docs.remove(&key);
            }
        }
        mark_unwatched(d);
        crate::named::release_doc(d.id);
        self.cleanup_app_if_idle(&d.bus);
    }

    fn emit(
        &self,
        bus: &str,
        doc: &str,
        events: &[&str],
        stream: Option<Vec<u16>>,
        mut info: Map<String, Value>,
    ) {
        info.insert("bus".into(), bus.into());
        info.insert("doc".into(), doc.into());
        info.insert("events".into(), json!(events));
        if !info.contains_key("docURL") {
            let url = self
                .doc(bus, doc)
                .map(|d| d.url.borrow().clone())
                .unwrap_or_default();
            info.insert("docURL".into(), url.into());
        }
        self.shared.push(stream, Value::Object(info).to_string());
    }

    fn lifecycle(&self, d: &Rc<Doc>, event: &str) {
        self.emit(&d.bus, &d.root, &[event], None, Map::new());
    }

    fn is_chromium_bus(&self, bus: &str) -> bool {
        self.apps
            .borrow()
            .get(bus)
            .is_some_and(|a| a.is_chromium())
    }

    fn trigger_reconcile_doc(&self, d: &Doc) {
        let mut p = d.p.borrow_mut();
        if p.unwatched || p.collection_unsupported || p.truncated {
            return;
        }
        let target = Instant::now() + RECONCILE_DELAYS[0];
        p.reconcile_stage = 0;
        p.last_reconcile_fingerprint = None;
        p.reconcile_due = Some(match p.reconcile_due {
            Some(existing) if existing < target => existing,
            _ => target,
        });
    }

    fn schedule_reconcile_doc(&self, d: &Doc, stage: u8) {
        let mut p = d.p.borrow_mut();
        if p.unwatched || p.collection_unsupported || p.truncated || p.reconcile_due.is_some() {
            return;
        }
        let idx = usize::from(stage).min(RECONCILE_DELAYS.len() - 1);
        p.reconcile_stage = idx as u8;
        p.reconcile_due = Some(Instant::now() + RECONCILE_DELAYS[idx]);
    }

    fn request_reconcile(&self, bus: &str, doc: &str) {
        if !self.is_chromium_bus(bus) {
            return;
        }
        if let Some(d) = self.doc(bus, doc) {
            self.trigger_reconcile_doc(&d);
        }
    }

    fn request_resync(&self, bus: &str, doc: &str) {
        if let Some(d) = self.doc(bus, doc) {
            let mut p = d.p.borrow_mut();
            if p.unwatched {
                return;
            }
            p.resync = true;
            p.last_reconcile_fingerprint = None;
            p.reconcile_due = None;
            if p.why.len() < 8 {
                p.why.push("resync".to_owned());
            }
        }
    }

    /// Marks the rendered object nearest path as changed, in whichever watched document holds it.
    fn invalidate(&self, bus: &str, path: &str, why: &str) {
        for d in self.docs_of(bus) {
            let mut p = d.p.borrow_mut();
            if p.unwatched {
                continue;
            }
            // The objects a walk in progress finds are not known until it ends, and a change to one
            // of them would be lost; it is looked at once the walk's objects are in.
            if p.walking || p.updating {
                if p.early.len() < MAX_EARLY {
                    p.early
                        .push((path.to_owned(), format!("{why} while walking")));
                } else {
                    p.resync = true;
                }
                continue;
            }
            let objs = d.objs.borrow();
            if let Some(t) = target_for(&objs, path, &d.root) {
                if p.why.len() < 8 {
                    p.why
                        .push(format!("{why} {}", path.rsplit('/').next().unwrap_or("")));
                }
                p.last_reconcile_fingerprint = None;
                p.invalid.insert(t);
                p.since.get_or_insert_with(Instant::now);
            }
        }
    }

    fn check_url(&self, d: &Rc<Doc>) {
        let mut p = d.p.borrow_mut();
        p.url_check = true;
        p.since.get_or_insert_with(Instant::now);
    }

    /// Chromium emits `children-changed:remove` with `detail1 = -1` both for static text leaves
    /// (which are followed by `text-changed`) and when detaching real subtrees such as a replaced
    /// SPA view. Keep the invalidation when the removed child is a known non-text-leaf object.
    fn is_structural_negative_children_change(&self, e: &decode::Event) -> bool {
        if e.minor_kind() != "remove" {
            return false;
        }
        let decode::AnyData::Ref(r) = &e.any else {
            return false;
        };
        if r.bus != e.sender || r.is_null() {
            return false;
        }
        self.docs.borrow().values().any(|d| {
            d.bus == e.sender
                && !d.p.borrow().unwatched
                && d.objs
                    .borrow()
                    .get(&r.path)
                    .is_some_and(|obj| !crate::chromium::is_text_leaf(obj))
        })
    }

    fn on_signal(self: &Rc<Self>, msg: &Message) {
        if msg.message_type() != Type::Signal {
            return;
        }
        let header = msg.header();
        if header
            .member()
            .is_some_and(|m| m.as_str() == "NameOwnerChanged")
        {
            let body = msg.body();
            if let Ok((name, _old, new)) = body.deserialize::<(&str, &str, &str)>()
                && new.is_empty()
            {
                self.app_gone(name);
            }
            return;
        }
        let Ok(Some(e)) = decode::event(msg) else {
            return;
        };
        match (e.class.as_str(), e.member.as_str()) {
            ("Document", "LoadComplete") => self.load_complete(&e.sender, &e.path),
            ("Document", "Reload") => {
                if let Some(d) = self.doc(&e.sender, &e.path) {
                    self.lifecycle(&d, "reload");
                }
            }
            ("Object", "ChildrenChanged") => {
                // A text leaf comes and goes with index -1; the TextChanged after it says what changed.
                // Structural subtrees removed with index -1 (such as an SPA route swap) still need an update.
                if e.detail1 >= 0 || self.is_structural_negative_children_change(&e) {
                    self.invalidate(&e.sender, &e.path, &format!("children-changed:{}", e.minor));
                }
            }
            ("Object", "TextChanged") => {
                self.invalidate(&e.sender, &e.path, &format!("text-changed:{}", e.minor))
            }
            ("Object", "StateChanged") => {
                let state = e.minor.split(':').next().unwrap_or("");
                let root = self.doc(&e.sender, &e.path);
                match (state, root) {
                    // A link to a place in the same page moves focus to the document, and nothing else
                    // says the address changed.
                    ("focused", Some(d)) if e.detail1 == 1 => {
                        self.check_url(&d);
                        if self.is_chromium_bus(&e.sender) {
                            self.trigger_reconcile_doc(&d);
                        }
                    }
                    ("focused", None) if e.detail1 == 1 => {
                        if self.is_chromium_bus(&e.sender) {
                            for d in self.docs_of(&e.sender) {
                                if d.objs.borrow().contains_key(&e.path) {
                                    self.trigger_reconcile_doc(&d);
                                }
                            }
                        }
                    }
                    ("defunct", Some(d)) if e.detail1 == 1 => {
                        self.lifecycle(&d, "gone");
                        self.drop_doc(&d);
                    }
                    ("busy", Some(_)) => {}
                    (s, _) if IGNORED_STATES.contains(&s) => {}
                    _ => {
                        self.invalidate(
                            &e.sender,
                            &e.path,
                            &format!("state-changed:{} {}", e.minor, e.detail1),
                        );
                        if matches!(state, "selected" | "checked" | "pressed" | "expanded")
                            && self.is_chromium_bus(&e.sender)
                        {
                            for d in self.docs_of(&e.sender) {
                                if d.root == e.path || d.objs.borrow().contains_key(&e.path) {
                                    self.trigger_reconcile_doc(&d);
                                }
                            }
                        }
                    }
                }
            }
            ("Object", "PropertyChange") => {
                self.invalidate(&e.sender, &e.path, &format!("property-change:{}", e.minor));
                if e.minor == "accessible-name"
                    && let Some(d) = self.doc(&e.sender, &e.path)
                {
                    self.check_url(&d);
                    if self.is_chromium_bus(&e.sender) {
                        self.trigger_reconcile_doc(&d);
                    }
                }
            }
            _ => {}
        }
    }

    fn load_complete(self: &Rc<Self>, bus: &str, path: &str) {
        if let Some(d) = self.doc(bus, path) {
            let mut p = d.p.borrow_mut();
            if p.unwatched {
                return;
            }
            p.load_complete = true;
            p.url_check = true;
            if p.why.len() < 8 {
                p.why.push("load-complete".to_owned());
            }
            if !p.walking && !p.updating {
                p.since.get_or_insert_with(Instant::now);
            }
            return;
        }
        if self.docs_of(bus).is_empty() {
            return;
        }
        self.emit(bus, path, &["loadComplete"], None, Map::new());
        // A new document in a frame that held a watched one replaces it.
        let st = self.clone();
        let bus = bus.to_owned();
        let path = path.to_owned();
        self.spawned.borrow_mut().push(Box::pin(async move {
            let Some(a) = st.apps.borrow().get(&bus).cloned() else {
                return;
            };
            let Some(frame) = parent_of(&a.client(), &path).await else {
                return;
            };
            for d in st.docs_of(&bus) {
                if d.root != path && d.frame.borrow().as_deref() == Some(frame.as_str()) {
                    st.lifecycle(&d, "gone");
                    st.drop_doc(&d);
                }
            }
            st.invalidate(&bus, &frame, "load-complete");
        }));
    }

    fn app_gone(&self, bus: &str) {
        let app = self.apps.borrow_mut().remove(bus);
        self.app_hints.borrow_mut().remove(bus);
        if let Some(app) = app {
            let rules = std::mem::take(&mut *app.match_rules.borrow_mut());
            self.queue_unsubscribe(rules);
        }
        for d in self.docs_of(bus) {
            self.lifecycle(&d, "gone");
            self.drop_doc(&d);
        }
    }

    fn unwatch(&self, bus: &str, doc: &str) {
        if let Some(d) = self.doc(bus, doc) {
            self.drop_doc(&d);
        }
    }

    fn drop_cancelled(&self) {
        let cancelled: Vec<Rc<Doc>> = self
            .docs
            .borrow()
            .values()
            .filter(|d| d.cancel.load(Ordering::Acquire))
            .cloned()
            .collect();
        for d in cancelled {
            self.drop_doc(&d);
        }
    }

    /// Documents whose changes have waited long enough, and when the next one will have.
    fn due(&self, now: Instant) -> (Vec<Rc<Doc>>, Option<Instant>, Vec<Rc<Doc>>) {
        let mut ready = Vec::new();
        let mut reconcile = Vec::new();
        let mut next: Option<Instant> = None;
        for d in self.docs.borrow().values() {
            let p = d.p.borrow();
            if p.walking || p.updating || p.reconciling || p.unwatched {
                continue;
            }
            if p.resync || p.load_complete {
                ready.push(d.clone());
                continue;
            }
            if let Some(since) = p.since {
                let at = since + COALESCE;
                if at <= now {
                    ready.push(d.clone());
                } else {
                    next = Some(next.map_or(at, |n| n.min(at)));
                }
                continue;
            }
            if let Some(due) = p.reconcile_due {
                if due <= now {
                    reconcile.push(d.clone());
                } else {
                    next = Some(next.map_or(due, |n| n.min(due)));
                }
            }
        }
        (ready, next, reconcile)
    }
}

/// The rendered object a change to path changes: path or its nearest rendered ancestor, or the
/// parent of one that is rendered as part of its parent. None when path is not in the document.
fn target_for(objs: &HashMap<String, Obj>, path: &str, root: &str) -> Option<String> {
    // A chain of parents longer than there are objects goes round a loop, as a partial walk can
    // leave until the document is walked again.
    let mut hops = 0;
    let mut cur = path.to_owned();
    loop {
        let o = objs.get(&cur)?;
        if o.rendered {
            break;
        }
        hops += 1;
        if hops > objs.len() {
            return None;
        }
        cur = o.parent.clone()?;
    }
    while objs.get(&cur).is_some_and(|o| o.escalate) && cur != root {
        let mut up = objs.get(&cur).and_then(|o| o.parent.clone());
        loop {
            hops += 1;
            if hops > objs.len() {
                return Some(cur);
            }
            let Some(u) = up else { return Some(cur) };
            let Some(o) = objs.get(&u) else {
                return Some(cur);
            };
            if o.rendered {
                cur = u;
                break;
            }
            up = o.parent.clone();
        }
    }
    Some(cur)
}

/// Whether path's parents lead back to one already passed: a walk of part of the document that met
/// an ancestor of where it started below it, as a page moving an object above its own parent can
/// have it, links them so.
fn parent_cycle(objs: &HashMap<String, Obj>, path: &str) -> bool {
    let mut seen = HashSet::new();
    let mut cur = Some(path);
    while let Some(here) = cur {
        if !seen.insert(here) {
            return true;
        }
        cur = objs.get(here).and_then(|o| o.parent.as_deref());
    }
    false
}

fn build_match_rules(bus: &str) -> zbus::Result<Vec<String>> {
    let mut rules = Vec::with_capacity(9);
    for member in ["ChildrenChanged", "TextChanged", "StateChanged"] {
        rules.push(
            MatchRule::builder()
                .msg_type(Type::Signal)
                .sender(bus)
                .interface(EVENT_OBJECT)
                .member(member)
                .build()?
                .to_string(),
        );
    }
    for property in PROPERTIES {
        rules.push(
            MatchRule::builder()
                .msg_type(Type::Signal)
                .sender(bus)
                .interface(EVENT_OBJECT)
                .member("PropertyChange")
                .arg(0, property)
                .build()?
                .to_string(),
        );
    }
    rules.push(
        MatchRule::builder()
            .msg_type(Type::Signal)
            .sender(bus)
            .interface(EVENT_DOCUMENT)
            .build()?
            .to_string(),
    );
    rules.push(
        MatchRule::builder()
            .msg_type(Type::Signal)
            .sender("org.freedesktop.DBus")
            .interface("org.freedesktop.DBus")
            .member("NameOwnerChanged")
            .arg(0, bus)
            .build()?
            .to_string(),
    );
    Ok(rules)
}

async fn unsubscribe_rules(conn: Connection, rules: Vec<String>) {
    if rules.is_empty() {
        return;
    }
    let _ = join_all(rules.iter().map(|rule| {
        conn.call_method(
            Some("org.freedesktop.DBus"),
            "/org/freedesktop/DBus",
            Some("org.freedesktop.DBus"),
            "RemoveMatch",
            rule,
        )
    }))
    .await;
}

/// RAII guard for D-Bus match rules installed during `State::app()`. If connecting fails, loses
/// a race, or is cancelled by `or_cancel`, dropping the guard queues 1-RTT `RemoveMatch` cleanup
/// onto `State::spawned` without panicking.
struct RuleGuard {
    state: Weak<State>,
    conn: Connection,
    rules: Vec<String>,
}

impl RuleGuard {
    fn defuse(mut self) -> Vec<String> {
        std::mem::take(&mut self.rules)
    }
}

impl Drop for RuleGuard {
    fn drop(&mut self) {
        if self.rules.is_empty() {
            return;
        }
        let rules = std::mem::take(&mut self.rules);
        if let Some(st) = self.state.upgrade()
            && let Ok(mut spawned) = st.spawned.try_borrow_mut()
        {
            spawned.push(Box::pin(unsubscribe_rules(self.conn.clone(), rules)));
        }
    }
}

async fn subscribe_rules(
    st: &Rc<State>,
    conn: &Connection,
    bus: &str,
) -> Result<RuleGuard, String> {
    let rules = build_match_rules(bus).map_err(|e| format!("subscribing: {e}"))?;
    let mut guard = RuleGuard {
        state: Rc::downgrade(st),
        conn: conn.clone(),
        rules: rules.clone(),
    };
    let results = join_all(rules.iter().map(|rule| {
        conn.call_method(
            Some("org.freedesktop.DBus"),
            "/org/freedesktop/DBus",
            Some("org.freedesktop.DBus"),
            "AddMatch",
            rule,
        )
    }))
    .await;
    let mut first_err: Option<zbus::Error> = None;
    let mut succeeded = Vec::new();
    for (rule, res) in rules.into_iter().zip(results) {
        match res {
            Ok(_) => succeeded.push(rule),
            Err(e) => {
                if first_err.is_none() {
                    first_err = Some(e);
                }
            }
        }
    }
    if let Some(err) = first_err {
        guard.rules.clear();
        unsubscribe_rules(conn.clone(), succeeded).await;
        return Err(format!("subscribing: {err}"));
    }
    Ok(guard)
}

async fn register_events(st: &State, conn: &Connection) -> Result<(), String> {
    if st.registered.get() {
        return Ok(());
    }
    try_join_all(EVENTS.into_iter().map(|e| async move {
        app::register_event(conn, e)
            .await
            .map_err(|err| format!("registering {e}: {err}"))
    }))
    .await?;
    st.registered.set(true);
    Ok(())
}

/// The address of the application's own server, which also activates its bridge, or an empty
/// string when it is to be read over the bus. Not every application keeps its root at the standard
/// path: WebKitGTK's web process keeps it under /org/a11y/webkit and offers no server of its own, so
/// the root the document names is asked next, and an application that answers neither is read over
/// the bus. Only a call that failed without an answer fails the render.
async fn private_address(
    bus: &Client,
    doc: &str,
    info: &mut Map<String, Value>,
) -> Result<String, String> {
    let answered =
        |e: &mirror::Error| matches!(e, mirror::Error::Call(c) if !c.kind.worth_retrying());
    let first = match app::activate(bus).await {
        Ok(address) => return Ok(address),
        Err(e) if answered(&e) => e,
        Err(e) => return Err(e.to_string()),
    };
    let mut refused = vec![first.to_string()];
    if let Ok(root) = app::application_of(bus, doc).await
        && root.bus == bus.app_bus
        && root.path != mirror::consts::ROOT_PATH
    {
        info.insert("appRoot".into(), root.path.clone().into());
        match app::activate_at(bus, &root.path).await {
            Ok(address) => return Ok(address),
            Err(e) if answered(&e) => refused.push(e.to_string()),
            Err(e) => return Err(e.to_string()),
        }
    }
    info.insert("overBus".into(), json!(refused));
    Ok(String::new())
}

async fn parent_of(client: &Client, path: &str) -> Option<String> {
    let msg = client
        .call(path, IFACE_PROPERTIES, "Get", &(IFACE_ACCESSIBLE, "Parent"))
        .await
        .ok()?;
    decode::ref_property(&msg).ok().map(|r| r.path)
}

async fn doc_url(client: &Client, doc: &str) -> String {
    let Ok(msg) = client.call(doc, IFACE_DOCUMENT, "GetAttributes", &()).await else {
        return String::new();
    };
    decode::attributes(&msg)
        .unwrap_or_default()
        .into_iter()
        .find(|(k, _)| crate::chromium::is_doc_url(k))
        .map(|(_, v)| v)
        .unwrap_or_default()
}

/// Delays between Firefox/Gecko cache-priming retries (ms): fast 10ms ramp up to 50ms,
/// ~950ms ceiling across 23 attempts with no trailing sleep after the final attempt.
const PRIME_DELAYS_MS: [u64; 22] = [
    10, 10, 20, 20, 40, 50, 50, 50, 50, 50, 50, 50, 50, 50, 50, 50, 50, 50, 50, 50, 50, 50,
];

/// Delays between Firefox/Gecko action-priming retries (ms): ~450ms ceiling across 13 attempts
/// with no trailing sleep after the final attempt.
const ACTION_PRIME_DELAYS_MS: [u64; 12] = [10, 10, 20, 20, 40, 50, 50, 50, 50, 50, 50, 50];

enum ActionPrime {
    Ready,
    AnsweredZero,
    Failed,
}

/// Firefox answers the first question about each kind of data with nothing and only then starts
/// keeping it, for every document for the rest of its life, without saying when it is there. Asking
/// for the object attributes asks for all of them: attributes, actions, text, tables and values.
async fn prime(client: &Client, doc: &str) -> usize {
    let attempts = PRIME_DELAYS_MS.len() + 1;
    for attempt in 0..attempts {
        match client
            .call(doc, IFACE_ACCESSIBLE, "GetAttributes", &())
            .await
        {
            Ok(msg) => match decode::attributes(&msg) {
                Ok(a) if !a.is_empty() => return attempt + 1,
                Ok(_) => {}
                Err(_) => return attempt + 1,
            },
            Err(e) if is_connection_lost(&e) || is_gone(&e) || is_unknown_method(&e) => {
                return attempt + 1;
            }
            Err(_) => {}
        }
        if let Some(&ms) = PRIME_DELAYS_MS.get(attempt)
            && let Ok(s) = time::sleep(Duration::from_millis(ms))
        {
            s.await;
        }
    }
    attempts
}

/// Until a link says it has an action, the first DoAction on one is dropped.
async fn prime_actions(client: &Client, link: &str) -> ActionPrime {
    let attempts = ACTION_PRIME_DELAYS_MS.len() + 1;
    let mut answered = false;
    for attempt in 0..attempts {
        match client
            .call(link, IFACE_PROPERTIES, "Get", &(IFACE_ACTION, "NActions"))
            .await
        {
            Ok(msg) => {
                let body = msg.body();
                let count = match body.deserialize::<zbus::Variant<'_>>() {
                    Ok(zbus::Variant::I32(n)) => Some(n),
                    Ok(zbus::Variant::Variant(inner)) => match *inner {
                        zbus::Variant::I32(n) => Some(n),
                        _ => None,
                    },
                    _ => None,
                };
                match count {
                    Some(n) if n > 0 => return ActionPrime::Ready,
                    Some(_) => answered = true,
                    None => return ActionPrime::Failed,
                }
            }
            Err(_) => return ActionPrime::Failed,
        }
        if let Some(&ms) = ACTION_PRIME_DELAYS_MS.get(attempt)
            && let Ok(s) = time::sleep(Duration::from_millis(ms))
        {
            s.await;
        }
    }
    if answered {
        ActionPrime::AnsweredZero
    } else {
        ActionPrime::Failed
    }
}

fn apply_marks(objs: &mut HashMap<String, Obj>, marks: Vec<Mark>, everything: bool) {
    if everything {
        for o in objs.values_mut() {
            o.rendered = false;
        }
    }
    for m in marks {
        if let Some(o) = objs.get_mut(&m.path) {
            o.rendered = true;
            o.child_reuse = m.child_reuse;
            o.escalate = m.escalate;
            o.child_ctx = m.child_ctx;
        }
    }
}

fn render_whole(
    objs: &HashMap<String, Obj>,
    root: &str,
    handle: i32,
    doc_id: u64,
    prefix_only: bool,
    replace_root_id: Option<i32>,
) -> (Vec<u16>, usize, Vec<Mark>, HashSet<i32>, bool) {
    let none = HashSet::new();
    let mut r = Renderer::new(objs, handle, root, prefix_only, &none).for_doc(doc_id);
    let prefix_len = if let Some(root_id) = replace_root_id {
        crate::render::push_replace_prefix(&mut r.out, handle, root_id);
        r.out.len()
    } else {
        0
    };
    r.render(root, Default::default());
    let has_content = r.out.len() > prefix_len;
    (r.out, r.nodes, r.marks, r.named_ids, has_content)
}

fn begin_render(
    st: &State,
    bus: String,
    root: String,
    handle: i32,
    flags: u32,
    cancel: Arc<AtomicBool>,
    reply: &mpsc::Sender<RenderReply>,
) -> Option<Rc<Doc>> {
    if cancel.load(Ordering::Acquire) {
        reply_error(reply, Map::new(), "render timed out".into());
        return None;
    }
    let d = Rc::new(Doc {
        id: next_doc_id(),
        bus: bus.clone(),
        root: root.clone(),
        handle,
        reuse: flags & 2 != 0,
        frame: RefCell::new(None),
        url: RefCell::new(String::new()),
        objs: Rc::new(RefCell::new(HashMap::new())),
        p: RefCell::new(Pending {
            walking: true,
            ..Pending::default()
        }),
        cancel,
    });
    let replaced = st.docs.borrow_mut().insert((bus, root), d.clone());
    if let Some(old) = replaced {
        // Carry over old doc's named ID references until the replacement finishes rendering and
        // prunes obsolete entries, keeping shared WebKitGTK UUID IDs stable across re-renders.
        crate::named::clone_doc(old.id, d.id);
        mark_unwatched(&old);
    }
    Some(d)
}

async fn render_doc(
    st: Rc<State>,
    d: Rc<Doc>,
    progressive: bool,
    reply: mpsc::Sender<RenderReply>,
) {
    let t0 = Instant::now();
    let mut info = Map::new();
    if is_aborted(&st, &d) {
        abort_render(&st, &d, false, &reply, info);
        return;
    }
    let app = match or_cancel(&st, &d, st.app(&d.bus, &d.root, &mut info)).await {
        Some(Ok(a)) => a,
        Some(Err(e)) => {
            st.drop_doc(&d);
            {
                let mut p = d.p.borrow_mut();
                p.walking = false;
                p.early.clear();
                p.cancel_waker = None;
            }
            return reply_error(&reply, info, e);
        }
        None => {
            abort_render(&st, &d, false, &reply, info);
            return;
        }
    };
    let mut first_sent = false;
    let (client, mut walk, calls_before, t_walk) = loop {
        if is_aborted(&st, &d) {
            abort_render(&st, &d, first_sent, &reply, info);
            return;
        }
        let client = app.client();
        if app.is_gecko() && !app.primed.get() {
            let t = Instant::now();
            let Some(calls) = or_cancel(&st, &d, prime(&client, &d.root)).await else {
                abort_render(&st, &d, first_sent, &reply, info);
                return;
            };
            info.insert("primeCalls".into(), calls.into());
            info.insert("primeSeconds".into(), t.elapsed().as_secs_f64().into());
            if client.lost().is_none() {
                app.primed.set(true);
            }
        }
        let Some((url, frame)) = or_cancel(
            &st,
            &d,
            join(doc_url(&client, &d.root), parent_of(&client, &d.root)),
        )
        .await
        else {
            abort_render(&st, &d, first_sent, &reply, info);
            return;
        };
        *d.url.borrow_mut() = url.clone();
        info.insert("docURL".into(), url.into());
        *d.frame.borrow_mut() = frame;

        let calls_before = client.counters().calls;
        let t_walk = Instant::now();
        let mut walk = Walk::new(client.clone(), None, MAX_OBJECTS, MAX_WALK_TIME);
        // LINDA_VBUF_WALK=objects asks every object for every field, for bisecting.
        if walk_by_subtrees() {
            walk = walk.by_subtrees();
        }
        walk.start(&d.root, Vec::new());
        while let Some(more) = or_cancel(&st, &d, walk.step()).await {
            if !more {
                break;
            }
            if progressive
                && !first_sent
                && client.lost().is_none()
                && walk.objs.get(&d.root).is_some_and(Obj::complete)
                && (walk.complete >= FIRST_PART_OBJECTS || t_walk.elapsed() >= FIRST_PART_TIME)
            {
                let (out, nodes, _, _, _) =
                    render_whole(&walk.objs, &d.root, d.handle, d.id, true, None);
                let mut part = info.clone();
                app.take_note(&mut part);
                part.insert("complete".into(), false.into());
                part.insert("busy".into(), busy(&walk.objs, &d.root).into());
                part.insert("objects".into(), nodes.into());
                part.insert("seconds".into(), t0.elapsed().as_secs_f64().into());
                if reply
                    .send(RenderReply {
                        stream: Some(out),
                        info: Value::Object(part).to_string(),
                    })
                    .is_err()
                {
                    abort_render(&st, &d, true, &reply, Map::new());
                    return;
                }
                first_sent = true;
            }
        }
        if is_aborted(&st, &d) {
            abort_render(&st, &d, first_sent, &reply, info);
            return;
        }
        // What the walk found after its connection went is holes, not the document: it is walked
        // again over the bus, and a top already sent is replaced whole when that walk is done.
        if client.transport == Transport::PeerToPeer
            && let Some(lost) = client.lost()
        {
            let Some(fb) = or_cancel(
                &st,
                &d,
                st.fall_back(
                    &app,
                    &client,
                    format!("its peer-to-peer connection was lost during a render: {lost}"),
                ),
            )
            .await
            else {
                abort_render(&st, &d, first_sent, &reply, info);
                return;
            };
            if fb.is_ok() {
                continue;
            }
        }
        break (client, walk, calls_before, t_walk);
    };
    if !is_aborted(&st, &d)
        && app.is_gecko()
        && !app.actions_primed.get()
        && let Some(link) = walk.first_link.clone()
    {
        if walk
            .objs
            .get(&link)
            .is_some_and(|o| o.n_actions.is_some_and(|n| n > 0))
        {
            app.actions_primed.set(true);
        } else {
            let Some(res) = or_cancel(&st, &d, prime_actions(&client, &link)).await else {
                abort_render(&st, &d, first_sent, &reply, info);
                return;
            };
            if matches!(res, ActionPrime::Ready | ActionPrime::AnsweredZero) {
                app.actions_primed.set(true);
            }
        }
    }
    info.insert("walkSeconds".into(), t_walk.elapsed().as_secs_f64().into());
    info.insert(
        "calls".into(),
        (client.counters().calls - calls_before).into(),
    );
    info.insert("walkErrors".into(), walk.errors.into());
    info.insert("walkTimeouts".into(), walk.timeouts.into());
    info.insert("walkTruncated".into(), walk.truncated.into());
    info.insert(
        "slowestCall".into(),
        json!([
            walk.slowest.0.as_secs_f64(),
            format!("{:?}", walk.slowest.1),
            walk.slowest.2
        ]),
    );
    info.insert("documentObjects".into(), walk.objs.len().into());
    let Some(busy_live) = or_cancel(&st, &d, busy_now(&client, &d.root)).await else {
        abort_render(&st, &d, first_sent, &reply, info);
        return;
    };
    let still_busy = match busy_live {
        Some(b) => b,
        None => busy(&walk.objs, &d.root),
    } || d.p.borrow().load_complete;
    info.insert("busy".into(), still_busy.into());
    let t_render = Instant::now();
    let root_id = if first_sent {
        crate::render::id_of_for_doc(d.id, &d.root)
    } else {
        None
    };
    let replace_root_id = if first_sent {
        Some(root_id.unwrap_or(0))
    } else {
        None
    };
    let (out, nodes, marks, mut named_ids, _has_content) = render_whole(
        &walk.objs,
        &d.root,
        d.handle,
        d.id,
        false,
        replace_root_id,
    );
    if is_aborted(&st, &d) {
        abort_render(&st, &d, first_sent, &reply, info);
        return;
    }
    if let Some(rid) = root_id
        && crate::render::is_named_path(&d.root)
    {
        named_ids.insert(rid);
    }
    crate::named::prune_doc(d.id, &named_ids);
    info.insert(
        "renderSeconds".into(),
        t_render.elapsed().as_secs_f64().into(),
    );
    info.insert("objects".into(), nodes.into());
    info.insert("complete".into(), true.into());
    info.insert("seconds".into(), t0.elapsed().as_secs_f64().into());
    {
        let mut objs = d.objs.borrow_mut();
        *objs = std::mem::take(&mut walk.objs);
        apply_marks(&mut objs, marks, true);
    }
    if first_sent {
        if !is_aborted(&st, &d) {
            app.take_note(&mut info);
            st.emit(&d.bus, &d.root, &["complete"], Some(out), info);
        } else {
            abort_render(&st, &d, true, &reply, Map::new());
            return;
        }
    } else {
        app.take_note(&mut info);
        if reply
            .send(RenderReply {
                stream: Some(out),
                info: Value::Object(info).to_string(),
            })
            .is_err()
        {
            abort_render(&st, &d, true, &reply, Map::new());
            return;
        }
    }
    let early = {
        let mut p = d.p.borrow_mut();
        p.walking = false;
        p.truncated = walk.truncated;
        p.cancel_waker = None;
        std::mem::take(&mut p.early)
    };
    let mut seen = HashSet::new();
    for (path, why) in early {
        if seen.insert(path.clone()) {
            st.invalidate(&d.bus, &path, &why);
        }
    }
    if app.is_chromium() && !walk.truncated {
        st.schedule_reconcile_doc(&d, 2);
    }
}

#[cfg(test)]
async fn render_task(
    st: Rc<State>,
    bus: String,
    root: String,
    handle: i32,
    flags: u32,
    cancel: Arc<AtomicBool>,
    reply: mpsc::Sender<RenderReply>,
) {
    if let Some(d) = begin_render(&st, bus, root, handle, flags, cancel, &reply) {
        render_doc(st, d, flags & 1 != 0, reply).await;
    }
}

fn busy(objs: &HashMap<String, Obj>, root: &str) -> bool {
    objs.get(root)
        .is_some_and(|o| has(o.states, mirror::consts::STATE_BUSY))
}

/// Whether the document is still loading now, which may have changed while it was walked.
async fn busy_now(client: &Client, root: &str) -> Option<bool> {
    let msg = client
        .call(root, IFACE_ACCESSIBLE, "GetState", &())
        .await
        .ok()?;
    decode::states(&msg)
        .ok()
        .map(|s| has(s, mirror::consts::STATE_BUSY))
}

/// Root and the trailing last-child chain down to the first node whose children were not kept.
fn trailing_spine(objs: &HashMap<String, Obj>, root: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    let mut cur = Some(root.to_owned());
    while let Some(path) = cur {
        if out.len() >= 64 || !seen.insert(path.clone()) {
            break;
        }
        out.push(path.clone());
        let Some(obj) = objs.get(&path) else {
            break;
        };
        if !obj.child_reuse {
            break;
        }
        cur = obj.children.last().cloned();
    }
    out
}

/// The objects that have to be walked again: each changed one whose ancestors have not changed.
/// And every changed object with its ancestors, none of which can be kept as it was.
fn targets(
    objs: &HashMap<String, Obj>,
    invalid: &HashSet<String>,
) -> (Vec<String>, HashSet<String>) {
    let mut dirty = HashSet::new();
    let mut out = Vec::new();
    for t in invalid {
        let Some(o) = objs.get(t) else { continue };
        dirty.insert(t.clone());
        let mut nested = false;
        let mut p = o.parent.clone();
        // Bounded as in target_for, for parents that go round a loop.
        let mut hops = 0;
        while let Some(here) = p {
            hops += 1;
            if hops > objs.len() {
                break;
            }
            nested |= invalid.contains(&here);
            p = objs.get(&here).and_then(|o| o.parent.clone());
            dirty.insert(here);
        }
        if !nested {
            out.push(t.clone());
        }
    }
    (out, dirty)
}

/// Swaps each target's subtree for what the walk found, keeping the children it kept.
/// Returns any removed non-numeric (UUID) paths not re-inserted by `found`, so callers can detach
/// them from `NAMED` without incurring lock overhead on numeric paths.
fn merge(
    objs: &mut HashMap<String, Obj>,
    mut found: HashMap<String, Obj>,
    targets: &[String],
    kept: &HashSet<String>,
) -> Vec<String> {
    let mut parents = HashMap::new();
    let mut remove = Vec::new();
    for t in targets {
        parents.insert(t.clone(), objs.get(t).and_then(|o| o.parent.clone()));
        let mut stack = vec![t.clone()];
        while let Some(p) = stack.pop() {
            if kept.contains(&p) {
                continue;
            }
            if let Some(o) = objs.get(&p) {
                for c in &o.children {
                    // Only remove children that still belong to `p`; a child already reparented
                    // into another live subtree must not be evicted when its former parent merges.
                    if objs
                        .get(c)
                        .and_then(|child| child.parent.as_deref())
                        == Some(p.as_str())
                    {
                        stack.push(c.clone());
                    }
                }
            }
            remove.push(p);
        }
    }
    let mut removed_named = Vec::new();
    for p in remove {
        objs.remove(&p);
        if !found.contains_key(&p) && crate::render::is_named_path(&p) {
            removed_named.push(p);
        }
    }
    for (path, parent) in parents {
        if let Some(o) = found.get_mut(&path) {
            o.parent = parent;
        }
    }
    objs.extend(found);
    removed_named
}

/// Whether two document URLs differ outside their fragment (`#...`), i.e. a route navigation
/// rather than an in-page anchor jump.
fn route_changed(old: &str, new: &str) -> bool {
    !old.is_empty() && !new.is_empty() && old.split('#').next() != new.split('#').next()
}

enum FullRewalk {
    Done(Option<Vec<u16>>),
    Unwatched,
    Lost(Rc<Client>, String),
}

async fn full_rewalk(
    st: &Rc<State>,
    app: &Rc<App>,
    d: &Rc<Doc>,
    info: &mut Map<String, Value>,
) -> FullRewalk {
    if is_aborted(st, d) {
        return FullRewalk::Unwatched;
    }
    let client = app.client();
    let mut walk = Walk::new(client.clone(), None, MAX_OBJECTS, MAX_WALK_TIME);
    if walk_by_subtrees() {
        walk = walk.by_subtrees();
    }
    walk.start(&d.root, Vec::new());
    while let Some(more) = or_cancel(st, d, walk.step()).await {
        if !more {
            break;
        }
    }
    if is_aborted(st, d) {
        return FullRewalk::Unwatched;
    }
    if client.transport == Transport::PeerToPeer
        && let Some(lost) = client.lost()
    {
        return FullRewalk::Lost(
            client,
            format!("its peer-to-peer connection was lost during an update: {lost}"),
        );
    }
    let mut stream = None;
    if !walk.gone.contains(&d.root) {
        let doc_objects = walk.objs.len();
        let root_id = crate::render::id_of_for_doc(d.id, &d.root);
        let (out, nodes, marks, mut named_ids, has_content) = render_whole(
            &walk.objs,
            &d.root,
            d.handle,
            d.id,
            false,
            root_id,
        );
        {
            let mut objs = d.objs.borrow_mut();
            *objs = std::mem::take(&mut walk.objs);
            apply_marks(&mut objs, marks, true);
        }
        d.p.borrow_mut().truncated = walk.truncated;
        if has_content && let Some(rid) = root_id {
            if crate::render::is_named_path(&d.root) {
                named_ids.insert(rid);
            }
            stream = Some(out);
        }
        crate::named::prune_doc(d.id, &named_ids);
        info.insert("objects".into(), nodes.into());
        info.insert("documentObjects".into(), doc_objects.into());
        info.insert("targets".into(), json!([&d.root]));
        info.insert("calls".into(), walk.calls.into());
        info.insert("walkSeconds".into(), walk.seconds().into());
        info.insert(
            "slowestCall".into(),
            json!([
                walk.slowest.0.as_secs_f64(),
                format!("{:?}", walk.slowest.1),
                walk.slowest.2
            ]),
        );
        info.insert("reused".into(), 0usize.into());
    }
    FullRewalk::Done(stream)
}

async fn update_task(st: Rc<State>, d: Rc<Doc>) {
    let (resync, load_complete, invalid, url_check, signals) = {
        let mut p = d.p.borrow_mut();
        p.since = None;
        p.updating = true;
        (
            std::mem::take(&mut p.resync),
            std::mem::take(&mut p.load_complete),
            std::mem::take(&mut p.invalid),
            std::mem::take(&mut p.url_check),
            std::mem::take(&mut p.why),
        )
    };
    if is_aborted(&st, &d) {
        end_update(&st, &d);
        return;
    }
    let Some(app) = st.apps.borrow().get(&d.bus).cloned() else {
        end_update(&st, &d);
        return;
    };
    let t0 = Instant::now();
    let mut events: Vec<&str> = Vec::new();
    let mut stream = None;
    let mut info = Map::new();
    let mut did_full_walk = false;
    if resync || (load_complete && d.objs.borrow().len() <= FULL_RELOAD_OBJECTS) {
        match full_rewalk(&st, &app, &d, &mut info).await {
            FullRewalk::Done(full_stream) => {
                if resync {
                    events.push("resync");
                }
                if load_complete {
                    events.push("loadComplete");
                }
                stream = full_stream;
                did_full_walk = true;
            }
            FullRewalk::Unwatched => {
                end_update(&st, &d);
                return;
            }
            FullRewalk::Lost(client, why) => {
                if or_cancel(&st, &d, st.fall_back(&app, &client, why))
                    .await
                    .is_some_and(|r| r.is_ok())
                    && !is_aborted(&st, &d)
                {
                    let mut p = d.p.borrow_mut();
                    p.resync |= resync;
                    p.load_complete |= load_complete;
                    p.invalid.extend(invalid);
                    p.url_check |= url_check;
                    p.why.extend(signals);
                    p.since.get_or_insert_with(Instant::now);
                }
                end_update(&st, &d);
                return;
            }
        }
    } else {
        let mut invalid = invalid;
        if load_complete {
            events.push("loadComplete");
            invalid.extend(trailing_spine(&d.objs.borrow(), &d.root));
        }
        let (targets, dirty) = targets(&d.objs.borrow(), &invalid);
        if !targets.is_empty() {
            let outer = Outer {
                objs: d.objs.clone(),
                dirty: if d.reuse { dirty } else { HashSet::new() },
                reuse: d.reuse,
            };
            let client = app.client();
            let mut walk = Walk::new(client.clone(), Some(outer), MAX_OBJECTS, MAX_WALK_TIME);
            for t in &targets {
                walk.start(t, Vec::new());
            }
            while let Some(more) = or_cancel(&st, &d, walk.step()).await {
                if !more {
                    break;
                }
            }
            if is_aborted(&st, &d) {
                end_update(&st, &d);
                return;
            }
            // Merged, what the walk found after its connection went would take the changed parts out of
            // the buffer; the same changes are walked again over the bus.
            if client.transport == Transport::PeerToPeer
                && let Some(lost) = client.lost()
            {
                let why = format!("its peer-to-peer connection was lost during an update: {lost}");
                if or_cancel(&st, &d, st.fall_back(&app, &client, why))
                    .await
                    .is_some_and(|r| r.is_ok())
                    && !is_aborted(&st, &d)
                {
                    let mut p = d.p.borrow_mut();
                    p.load_complete |= load_complete;
                    p.invalid.extend(invalid);
                    p.url_check |= url_check;
                    p.why.extend(signals);
                    p.since.get_or_insert_with(Instant::now);
                }
                end_update(&st, &d);
                return;
            }
            let gone: HashSet<String> = walk.gone.iter().cloned().collect();
            let live: Vec<String> = targets
                .iter()
                .filter(|t| !gone.contains(*t))
                .cloned()
                .collect();
            let reused = std::mem::take(&mut walk.reused);
            let found: HashMap<String, Obj> = std::mem::take(&mut walk.objs)
                .into_iter()
                .filter(|(p, _)| !gone.contains(p))
                .collect();
            let removed_named = {
                let mut objs = d.objs.borrow_mut();
                merge(&mut objs, found, &live, &reused)
            };
            let looped = {
                let objs = d.objs.borrow();
                live.iter().any(|t| parent_cycle(&objs, t))
            };
            if looped {
                // Rendered, the loop would never end; the whole document is walked again instead.
                if !removed_named.is_empty() {
                    crate::named::detach_doc_paths(d.id, &removed_named, &Default::default());
                }
                let mut p = d.p.borrow_mut();
                p.resync = true;
                if p.why.len() < 8 {
                    p.why.push("resync".to_owned());
                }
            } else {
                let (out, marks, rendered_named) = {
                    let objs = d.objs.borrow();
                    let mut r =
                        Renderer::new(&objs, d.handle, &d.root, false, &reused).for_doc(d.id);
                    for t in &live {
                        r.replace(t);
                    }
                    (r.out, r.marks, r.named_ids)
                };
                apply_marks(&mut d.objs.borrow_mut(), marks, false);
                if !removed_named.is_empty() {
                    crate::named::detach_doc_paths(d.id, &removed_named, &rendered_named);
                }
                if !out.is_empty() {
                    stream = Some(out);
                }
            }
            // A target the application no longer has went with its parent, whose own change says so.
            for g in gone {
                let parent = d.objs.borrow().get(&g).and_then(|o| o.parent.clone());
                if let Some(parent) = parent {
                    st.invalidate(&d.bus, &parent, "gone");
                }
            }
            info.insert("objects".into(), live.len().into());
            info.insert(
                "targets".into(),
                json!(live.iter().take(16).collect::<Vec<_>>()),
            );
            info.insert("calls".into(), walk.calls.into());
            info.insert("walkSeconds".into(), walk.seconds().into());
            info.insert(
                "slowestCall".into(),
                json!([
                    walk.slowest.0.as_secs_f64(),
                    format!("{:?}", walk.slowest.1),
                    walk.slowest.2
                ]),
            );
            info.insert("reused".into(), reused.len().into());
        }
    }
    if url_check || stream.is_some() {
        let Some(url) = or_cancel(&st, &d, doc_url(&app.client(), &d.root)).await else {
            end_update(&st, &d);
            return;
        };
        if is_aborted(&st, &d) {
            end_update(&st, &d);
            return;
        }
        if !url.is_empty() && *d.url.borrow() != url {
            let old_url = std::mem::replace(&mut *d.url.borrow_mut(), url.clone());
            events.push("urlChanged");
            if !did_full_walk
                && route_changed(&old_url, &url)
                && d.objs.borrow().len() <= FULL_RELOAD_OBJECTS
            {
                match full_rewalk(&st, &app, &d, &mut info).await {
                    FullRewalk::Done(full_stream) => {
                        stream = full_stream;
                    }
                    FullRewalk::Unwatched => {
                        end_update(&st, &d);
                        return;
                    }
                    FullRewalk::Lost(client, why) => {
                        *d.url.borrow_mut() = old_url;
                        if or_cancel(&st, &d, st.fall_back(&app, &client, why))
                            .await
                            .is_some_and(|r| r.is_ok())
                            && !is_aborted(&st, &d)
                        {
                            let mut p = d.p.borrow_mut();
                            p.url_check = true;
                            p.why.extend(signals);
                            p.since.get_or_insert_with(Instant::now);
                        }
                        end_update(&st, &d);
                        return;
                    }
                }
            } else if app.is_chromium() && route_changed(&old_url, &url) {
                st.trigger_reconcile_doc(&d);
            }
        }
    }
    info.insert("seconds".into(), t0.elapsed().as_secs_f64().into());
    info.insert("signals".into(), json!(signals));
    if (stream.is_some() || !events.is_empty()) && !is_aborted(&st, &d) {
        app.take_note(&mut info);
        st.emit(&d.bus, &d.root, &events, stream, info);
    }
    end_update(&st, &d);
}

/// Ends an update: the changes that came while it walked are looked at now that its objects are in.
fn end_update(st: &State, d: &Rc<Doc>) {
    let aborted = is_aborted(st, d);
    let early = {
        let mut p = d.p.borrow_mut();
        p.updating = false;
        p.cancel_waker = None;
        if aborted {
            p.early.clear();
            p.invalid.clear();
            p.load_complete = false;
            p.resync = false;
            p.reconcile_due = None;
            p.last_reconcile_fingerprint = None;
            p.url_check = false;
            p.since = None;
            p.why.clear();
            return;
        }
        std::mem::take(&mut p.early)
    };
    let mut seen = HashSet::new();
    for (path, why) in early {
        if seen.insert(path.clone()) {
            st.invalidate(&d.bus, &path, &why);
        }
    }
    if st.is_chromium_bus(&d.bus) {
        st.schedule_reconcile_doc(d, (RECONCILE_DELAYS.len() - 1) as u8);
    }
}

fn fingerprint_paths(paths: &[String]) -> (usize, u64) {
    let mut hash = 0xcbf2_9ce4_8422_2325u64;
    for path in paths {
        for b in path.as_bytes() {
            hash ^= u64::from(*b);
            hash = hash.wrapping_mul(0x0100_0000_01b3);
        }
        hash ^= 0xff;
        hash = hash.wrapping_mul(0x0100_0000_01b3);
    }
    (paths.len(), hash)
}

fn dfs_order_in_objs(objs: &HashMap<String, Obj>, root: &str) -> Vec<String> {
    let mut out = Vec::with_capacity(objs.len().saturating_sub(1));
    let mut seen: HashSet<&str> = HashSet::with_capacity(objs.len());
    seen.insert(root);
    let mut stack: Vec<&str> = Vec::new();
    if let Some(r) = objs.get(root) {
        for c in r.children.iter().rev() {
            stack.push(c.as_str());
        }
    }
    while let Some(path) = stack.pop() {
        if !seen.insert(path) {
            continue;
        }
        out.push(path.to_owned());
        if let Some(o) = objs.get(path) {
            for c in o.children.iter().rev() {
                stack.push(c.as_str());
            }
        }
    }
    out
}

fn lca_in_objs(
    objs: &HashMap<String, Obj>,
    a: Option<&str>,
    b: Option<&str>,
    root: &str,
) -> String {
    let (Some(mut ca), Some(mut cb)) = (a, b) else {
        return a.or(b).unwrap_or(root).to_owned();
    };
    let mut ancestors: HashSet<&str> = HashSet::new();
    loop {
        if !ancestors.insert(ca) {
            break;
        }
        if ca == root {
            break;
        }
        let Some(p) = objs.get(ca).and_then(|o| o.parent.as_deref()) else {
            break;
        };
        ca = p;
    }
    let mut visited: HashSet<&str> = HashSet::new();
    loop {
        if ancestors.contains(cb) {
            return cb.to_owned();
        }
        if !visited.insert(cb) || cb == root {
            break;
        }
        let Some(p) = objs.get(cb).and_then(|o| o.parent.as_deref()) else {
            break;
        };
        cb = p;
    }
    root.to_owned()
}

struct ReconcileAddRun {
    start: usize,
    end: usize,
    prev_known: Option<String>,
    next_known: Option<String>,
}

struct ReconcilePlan {
    invalid: HashSet<String>,
    add_runs: Vec<ReconcileAddRun>,
    reorder_check: Option<(String, String)>,
}

impl ReconcilePlan {
    fn is_empty(&self) -> bool {
        self.invalid.is_empty() && self.add_runs.is_empty() && self.reorder_check.is_none()
    }
}

/// Pure structural diff between the engine's cached document tree (`objs`) and the canonical DFS
/// pre-order list of live descendants (`live`) returned by `Collection.GetMatches`.
fn plan_reconcile(objs: &HashMap<String, Obj>, root: &str, live: &[String]) -> ReconcilePlan {
    let mut live_set: HashSet<&str> = HashSet::with_capacity(live.len() + 1);
    live_set.insert(root);
    for path in live {
        live_set.insert(path.as_str());
    }

    let mut invalid = HashSet::new();
    // 1. Removed nodes: invalidate the nearest ancestor still alive in `live_set`.
    for (path, obj) in objs {
        if path == root || live_set.contains(path.as_str()) {
            continue;
        }
        let mut cur = obj.parent.as_deref();
        let mut seen: HashSet<&str> = HashSet::new();
        let mut survivor = root;
        while let Some(p) = cur {
            if !seen.insert(p) {
                break;
            }
            if live_set.contains(p) {
                survivor = p;
                break;
            }
            cur = objs.get(p).and_then(|o| o.parent.as_deref());
        }
        invalid.insert(survivor.to_owned());
    }

    // 2. Added nodes: group contiguous unknown runs in DFS pre-order so resolving the run's
    //    endpoints with `parent_of` locates the containing parent(s) in O(runs) RPCs.
    let mut add_runs = Vec::new();
    let mut i = 0;
    while i < live.len() {
        if objs.contains_key(&live[i]) {
            i += 1;
            continue;
        }
        let start = i;
        let prev_known = if start > 0 && objs.contains_key(&live[start - 1]) {
            Some(live[start - 1].clone())
        } else {
            None
        };
        while i < live.len() && !objs.contains_key(&live[i]) {
            i += 1;
        }
        let end = i - 1;
        let next_known = if i < live.len() && objs.contains_key(&live[i]) {
            Some(live[i].clone())
        } else {
            None
        };
        add_runs.push(ReconcileAddRun {
            start,
            end,
            prev_known,
            next_known,
        });
    }

    // 3. Pure reorders / reparentings when the path sets match exactly.
    let mut reorder_check = None;
    if invalid.is_empty() && add_runs.is_empty() {
        let cached = dfs_order_in_objs(objs, root);
        if cached.len() != live.len() {
            invalid.insert(root.to_owned());
        } else {
            for (expected, actual) in cached.iter().zip(live.iter()) {
                if expected != actual {
                    reorder_check = Some((expected.clone(), actual.clone()));
                    break;
                }
            }
        }
    }

    ReconcilePlan {
        invalid,
        add_runs,
        reorder_check,
    }
}

async fn find_known_ancestor(
    st: &Rc<State>,
    d: &Rc<Doc>,
    client: &Rc<Client>,
    start_path: &str,
    stop_at: Option<&str>,
    live_set: &HashSet<String>,
) -> Option<Option<String>> {
    let mut cur = start_path.to_owned();
    let mut seen: HashSet<String> = HashSet::new();
    for _ in 0..MAX_RECONCILE_PARENT_HOPS {
        if !seen.insert(cur.clone()) {
            return Some(None);
        }
        let Some(parent) = or_cancel(st, d, parent_of(client, &cur)).await else {
            return None;
        };
        let Some(parent) = parent else {
            return Some(None);
        };
        if stop_at.is_some_and(|s| s == parent) {
            return Some(Some(parent));
        }
        if live_set.contains(&parent) && d.objs.borrow().contains_key(&parent) {
            return Some(Some(parent));
        }
        if parent == d.root {
            return Some(Some(d.root.clone()));
        }
        cur = parent;
    }
    Some(None)
}

fn finish_reconcile(st: &State, d: &Rc<Doc>, next_stage: Option<u8>) {
    let aborted = is_aborted(st, d);
    let mut p = d.p.borrow_mut();
    p.reconciling = false;
    p.cancel_waker = None;
    if aborted || p.collection_unsupported || p.truncated {
        p.reconcile_due = None;
        return;
    }
    if let Some(stage) = next_stage
        && p.reconcile_due.is_none()
    {
        let idx = usize::from(stage).min(RECONCILE_DELAYS.len() - 1);
        p.reconcile_stage = idx as u8;
        p.reconcile_due = Some(Instant::now() + RECONCILE_DELAYS[idx]);
    }
}

async fn reconcile_task(st: Rc<State>, d: Rc<Doc>) {
    let stage = {
        let mut p = d.p.borrow_mut();
        p.reconcile_due = None;
        p.reconcile_stage
    };
    if is_aborted(&st, &d) {
        finish_reconcile(&st, &d, None);
        return;
    }
    let Some(app) = st.apps.borrow().get(&d.bus).cloned() else {
        finish_reconcile(&st, &d, None);
        return;
    };
    if !app.is_chromium() || d.p.borrow().collection_unsupported || d.p.borrow().truncated {
        finish_reconcile(&st, &d, None);
        return;
    }
    let steady_stage = (RECONCILE_DELAYS.len() - 1) as u8;
    if d.objs.borrow().len() > MAX_RECONCILE_OBJECTS {
        finish_reconcile(&st, &d, Some(steady_stage));
        return;
    }
    let client = app.client();
    let max_count = (MAX_RECONCILE_OBJECTS + 1) as i32;
    let Some(reply) = or_cancel(
        &st,
        &d,
        client.call(
            &d.root,
            IFACE_COLLECTION,
            "GetMatches",
            &(crate::walk::match_all(), crate::walk::SORT_CANONICAL, max_count, true),
        ),
    )
    .await
    else {
        finish_reconcile(&st, &d, None);
        return;
    };
    if is_aborted(&st, &d) {
        finish_reconcile(&st, &d, None);
        return;
    }
    let msg = match reply {
        Ok(m) => m,
        Err(e) => {
            if is_unknown_method(&e) {
                d.p.borrow_mut().collection_unsupported = true;
                finish_reconcile(&st, &d, None);
                return;
            }
            if client.transport == Transport::PeerToPeer
                && let Some(lost) = client.lost()
            {
                let why = format!("its peer-to-peer connection was lost during reconcile: {lost}");
                let _ = or_cancel(&st, &d, st.fall_back(&app, &client, why)).await;
                finish_reconcile(&st, &d, Some(stage));
                return;
            }
            finish_reconcile(&st, &d, Some(stage.saturating_add(1).min(steady_stage)));
            return;
        }
    };
    let Ok(refs) = decode::children(&msg) else {
        finish_reconcile(&st, &d, Some(stage.saturating_add(1).min(steady_stage)));
        return;
    };
    let mut live = Vec::with_capacity(refs.len());
    let mut live_set: HashSet<String> = HashSet::with_capacity(refs.len() + 1);
    live_set.insert(d.root.clone());
    for r in refs {
        if r.bus != d.bus || r.is_null() || r.path == d.root {
            continue;
        }
        if live_set.insert(r.path.clone()) {
            live.push(r.path);
        }
    }
    if live.len() > MAX_RECONCILE_OBJECTS {
        finish_reconcile(&st, &d, Some(steady_stage));
        return;
    }
    let fp = fingerprint_paths(&live);
    let plan = {
        let objs = d.objs.borrow();
        plan_reconcile(&objs, &d.root, &live)
    };
    if plan.is_empty() {
        d.p.borrow_mut().last_reconcile_fingerprint = None;
        finish_reconcile(&st, &d, Some(stage.saturating_add(1).min(steady_stage)));
        return;
    }
    if d.p.borrow().last_reconcile_fingerprint == Some(fp) {
        finish_reconcile(&st, &d, Some(steady_stage));
        return;
    }

    let mut to_invalidate = plan.invalid;
    let mut need_resync = false;
    if plan.add_runs.len() > MAX_RECONCILE_ADD_RUNS {
        need_resync = true;
    } else {
        for run in plan.add_runs {
            let first = &live[run.start];
            let Some(anc_first) =
                find_known_ancestor(&st, &d, &client, first, None, &live_set).await
            else {
                finish_reconcile(&st, &d, None);
                return;
            };
            let anc_last = if run.end > run.start {
                let last = &live[run.end];
                let Some(found) =
                    find_known_ancestor(&st, &d, &client, last, Some(first.as_str()), &live_set)
                        .await
                else {
                    finish_reconcile(&st, &d, None);
                    return;
                };
                match found {
                    Some(ref p) if p == first => anc_first.clone(),
                    other => other,
                }
            } else {
                anc_first.clone()
            };
            // Every known ancestor of any node inside a contiguous unknown DFS run lies on the
            // chain from `anc_first` up to `anc_last`. Inserting both ensures `targets()` marks
            // the entire chain dirty so `reuse` cannot skip an intermediate updated container.
            let mut unresolved = false;
            if let Some(a) = anc_first {
                to_invalidate.insert(a);
            } else {
                unresolved = true;
            }
            if let Some(b) = anc_last {
                to_invalidate.insert(b);
            } else {
                unresolved = true;
            }
            if unresolved {
                let objs = d.objs.borrow();
                if let Some(prev) = run.prev_known.as_deref() {
                    to_invalidate.insert(prev.to_owned());
                }
                let fallback = lca_in_objs(
                    &objs,
                    run.prev_known.as_deref(),
                    run.next_known.as_deref(),
                    &d.root,
                );
                to_invalidate.insert(fallback);
            }
        }
    }
    if !need_resync
        && to_invalidate.is_empty()
        && let Some((expected, actual)) = plan.reorder_check
    {
        {
            let objs = d.objs.borrow();
            if let Some(p) = objs.get(&expected).and_then(|o| o.parent.clone()) {
                to_invalidate.insert(p);
            }
            if let Some(p) = objs.get(&actual).and_then(|o| o.parent.clone()) {
                to_invalidate.insert(p);
            }
        }
        let Some(new_parent) = or_cancel(&st, &d, parent_of(&client, &actual)).await else {
            finish_reconcile(&st, &d, None);
            return;
        };
        if let Some(p) = new_parent
            && d.objs.borrow().contains_key(&p)
        {
            to_invalidate.insert(p);
        }
        if to_invalidate.is_empty() {
            need_resync = true;
        }
    }

    if need_resync {
        let mut p = d.p.borrow_mut();
        p.resync = true;
        p.why.push("reconcile".to_owned());
        p.since.get_or_insert_with(Instant::now);
    } else {
        for target in to_invalidate {
            st.invalidate(&d.bus, &target, "reconcile");
        }
    }
    {
        let mut p = d.p.borrow_mut();
        p.last_reconcile_fingerprint = Some(fp);
        p.url_check = true;
    }
    finish_reconcile(&st, &d, Some(1));
}

enum Wake {
    Request(Request),
    Signal(Message),
    Nothing,
}

fn dispatch_request(
    st: &Rc<State>,
    tasks: &mut FuturesUnordered<LocalBoxFuture<'static, ()>>,
    request: Request,
) -> bool {
    match request {
        Request::Render {
            bus,
            doc,
            handle,
            flags,
            cancel,
            reply,
        } => {
            if let Some(d) = begin_render(st, bus, doc, handle, flags, cancel, &reply) {
                tasks.push(Box::pin(render_doc(st.clone(), d, flags & 1 != 0, reply)));
            }
            true
        }
        Request::Unwatch { bus, doc } => {
            st.unwatch(&bus, &doc);
            true
        }
        Request::Reconcile { bus, doc } => {
            st.request_reconcile(&bus, &doc);
            true
        }
        Request::Resync { bus, doc } => {
            st.request_resync(&bus, &doc);
            true
        }
        Request::CancelRender => {
            st.drop_cancelled();
            true
        }
        Request::Shutdown => false,
    }
}

pub async fn run(inbox: Arc<Inbox>, shared: Arc<Shared>) {
    let st = Rc::new(State {
        shared,
        bus: RefCell::new(None),
        bus_address: RefCell::new(None),
        bus_stream: RefCell::new(None),
        bus_stream_needs_poll: Cell::new(false),
        registered: Cell::new(false),
        apps: RefCell::new(HashMap::new()),
        app_hints: RefCell::new(AppHints::default()),
        docs: RefCell::new(HashMap::new()),
        spawned: RefCell::new(Vec::new()),
    });
    run_with_state(st, inbox).await;
}

fn poll_bus_stream(st: &State, cx: &mut std::task::Context<'_>) -> Option<Wake> {
    let mut guard = st.bus_stream.borrow_mut();
    let stream = guard.as_mut()?;
    match stream.poll_next_unpin(cx) {
        Poll::Ready(Some(Ok(m))) => Some(Wake::Signal(m)),
        Poll::Ready(Some(Err(_))) => Some(Wake::Nothing),
        Poll::Ready(None) => {
            *guard = None;
            None
        }
        Poll::Pending => None,
    }
}

async fn run_with_state(st: Rc<State>, inbox: Arc<Inbox>) {
    let mut tasks: FuturesUnordered<LocalBoxFuture<'static, ()>> = FuturesUnordered::new();
    let mut timer: Option<(Instant, LocalBoxFuture<'static, ()>)> = None;
    let mut turn = 0usize;
    'run: loop {
        tasks.extend(st.spawned.borrow_mut().drain(..));
        let now = Instant::now();
        let (ready, next, reconciles) = st.due(now);
        for d in ready {
            d.p.borrow_mut().updating = true;
            tasks.push(Box::pin(update_task(st.clone(), d)));
        }
        for d in reconciles {
            d.p.borrow_mut().reconciling = true;
            tasks.push(Box::pin(reconcile_task(st.clone(), d)));
        }
        if next != timer.as_ref().map(|t| t.0) {
            timer = next.and_then(|at| {
                let sleep = time::sleep_until(at).ok()?;
                Some((at, sleep.map(|_| ()).boxed_local()))
            });
        }
        let wake = poll_fn(|cx| {
            turn = turn.wrapping_add(1);
            for i in 0..4 {
                match (turn + i) % 4 {
                    0 => {
                        if let Poll::Ready(r) = inbox.poll_recv(cx) {
                            return Poll::Ready(Wake::Request(r));
                        }
                    }
                    1 => {
                        st.bus_stream_needs_poll.set(false);
                        if let Some(wake) = poll_bus_stream(&st, cx) {
                            return Poll::Ready(wake);
                        }
                    }
                    2 => {
                        if !tasks.is_empty()
                            && let Poll::Ready(Some(())) = tasks.poll_next_unpin(cx)
                        {
                            return Poll::Ready(Wake::Nothing);
                        }
                    }
                    _ => {
                        if let Some((_, t)) = timer.as_mut()
                            && t.poll_unpin(cx).is_ready()
                        {
                            timer = None;
                            return Poll::Ready(Wake::Nothing);
                        }
                    }
                }
            }
            // Ensure a newly-installed bus_stream or newly-queued cleanup task always registers
            // cx.waker() before poll_fn suspends.
            if st.bus_stream_needs_poll.replace(false)
                && let Some(wake) = poll_bus_stream(&st, cx)
            {
                return Poll::Ready(wake);
            }
            if !st.spawned.borrow().is_empty() {
                tasks.extend(st.spawned.borrow_mut().drain(..));
                if let Poll::Ready(Some(())) = tasks.poll_next_unpin(cx) {
                    return Poll::Ready(Wake::Nothing);
                }
            }
            Poll::Pending
        })
        .await;
        match wake {
            Wake::Request(r) => {
                if !dispatch_request(&st, &mut tasks, r) {
                    break 'run;
                }
                for _ in 0..MAX_INBOX_BURST {
                    let Some(next) = inbox.try_recv() else {
                        break;
                    };
                    if !dispatch_request(&st, &mut tasks, next) {
                        break 'run;
                    }
                }
            }
            Wake::Signal(m) => st.on_signal(&m),
            Wake::Nothing => {}
        }
    }
}

#[cfg(test)]
mod transport_tests;

#[cfg(test)]
mod tests {
    use super::*;

    fn tree() -> HashMap<String, Obj> {
        let mut objs = HashMap::new();
        for (path, parent, children) in [
            ("/r", None, vec!["/p", "/q"]),
            ("/p", Some("/r"), vec!["/l"]),
            ("/l", Some("/p"), vec![]),
            ("/q", Some("/r"), vec!["/i"]),
            ("/i", Some("/q"), vec![]),
        ] {
            objs.insert(
                path.to_owned(),
                Obj {
                    parent: parent.map(str::to_owned),
                    children: children.into_iter().map(str::to_owned).collect(),
                    rendered: path != "/i",
                    ..Obj::default()
                },
            );
        }
        objs
    }

    #[test]
    fn a_partial_walk_that_meets_an_ancestor_is_found_to_loop_and_bounded() {
        // The document held /r > /a > /l > /b; the page moved /b above /a, and a walk of /b alone
        // found /b > /l2 > /a > /l. Merged, /b keeps its old parent /l, and the parents go round.
        let mut objs = HashMap::new();
        for (path, parent, children) in [
            ("/r", None, vec!["/a"]),
            ("/a", Some("/r"), vec!["/l"]),
            ("/l", Some("/a"), vec!["/b"]),
            ("/b", Some("/l"), vec![]),
        ] {
            objs.insert(
                path.to_owned(),
                Obj {
                    parent: parent.map(str::to_owned),
                    children: children.into_iter().map(str::to_owned).collect(),
                    ..Obj::default()
                },
            );
        }
        let mut found = HashMap::new();
        for (path, parent, children) in [
            ("/b", None, vec!["/l2"]),
            ("/l2", Some("/b"), vec!["/a"]),
            ("/a", Some("/l2"), vec!["/l"]),
            ("/l", Some("/a"), vec![]),
        ] {
            found.insert(
                path.to_owned(),
                Obj {
                    parent: parent.map(str::to_owned),
                    children: children.into_iter().map(str::to_owned).collect(),
                    ..Obj::default()
                },
            );
        }
        merge(&mut objs, found, &["/b".to_owned()], &HashSet::new());
        assert!(parent_cycle(&objs, "/b"));
        assert!(!parent_cycle(&tree(), "/i"));
        // None of the loop is rendered: the walk up ends rather than going round for ever.
        assert_eq!(target_for(&objs, "/b", "/r"), None);
        // And so does the walk up for what a change makes dirty, which comes round to /b itself.
        let invalid: HashSet<String> = ["/b".to_owned()].into();
        let (_walked, dirty) = targets(&objs, &invalid);
        assert!(dirty.contains("/l2"));
    }

    #[test]
    fn a_change_inside_a_changed_object_is_walked_with_it() {
        let objs = tree();
        let invalid: HashSet<String> = ["/p", "/l"].iter().map(|s| (*s).to_owned()).collect();
        let (walked, dirty) = targets(&objs, &invalid);
        assert_eq!(walked, vec!["/p".to_owned()]);
        let mut dirty: Vec<_> = dirty.into_iter().collect();
        dirty.sort();
        assert_eq!(dirty, vec!["/l", "/p", "/r"]);
    }

    #[test]
    fn a_change_goes_to_the_nearest_rendered_object_and_past_one_rendered_with_its_parent() {
        let mut objs = tree();
        assert_eq!(target_for(&objs, "/i", "/r").as_deref(), Some("/q"));
        objs.get_mut("/q").unwrap().escalate = true;
        assert_eq!(target_for(&objs, "/i", "/r").as_deref(), Some("/r"));
        assert_eq!(target_for(&objs, "/elsewhere", "/r"), None);
    }

    #[test]
    fn a_merge_swaps_the_subtree_and_keeps_what_was_kept() {
        let mut objs = tree();
        let mut found = HashMap::new();
        found.insert(
            "/q".to_owned(),
            Obj {
                children: vec!["/n".into()],
                ..Obj::default()
            },
        );
        found.insert(
            "/n".to_owned(),
            Obj {
                parent: Some("/q".into()),
                ..Obj::default()
            },
        );
        merge(&mut objs, found, &["/q".to_owned()], &HashSet::new());
        assert!(!objs.contains_key("/i"));
        assert_eq!(objs["/q"].parent.as_deref(), Some("/r"));
        assert_eq!(objs["/q"].children, vec!["/n".to_owned()]);
        let kept: HashSet<String> = ["/l".to_owned()].into();
        let found = HashMap::from([(
            "/p".to_owned(),
            Obj {
                children: vec!["/l".into()],
                ..Obj::default()
            },
        )]);
        merge(&mut objs, found, &["/p".to_owned()], &kept);
        assert!(
            objs["/l"].rendered,
            "a kept child stays as the buffer holds it"
        );
    }

    fn test_state(shared: Arc<Shared>) -> Rc<State> {
        Rc::new(State {
            shared,
            bus: RefCell::new(None),
            bus_address: RefCell::new(None),
            bus_stream: RefCell::new(None),
            bus_stream_needs_poll: Cell::new(false),
            registered: Cell::new(false),
            apps: RefCell::new(HashMap::new()),
            app_hints: RefCell::new(AppHints::default()),
            docs: RefCell::new(HashMap::new()),
            spawned: RefCell::new(Vec::new()),
        })
    }

    #[test]
    fn load_complete_schedules_an_immediate_walk_once_idle() {
        let st = test_state(crate::SHARED.clone());
        let d = Rc::new(Doc {
            id: next_doc_id(),
            bus: ":1.1".to_owned(),
            root: "/doc".to_owned(),
            handle: 1,
            reuse: true,
            frame: RefCell::new(None),
            url: RefCell::new(String::new()),
            objs: Rc::new(RefCell::new(HashMap::new())),
            p: RefCell::new(Pending {
                walking: true,
                ..Pending::default()
            }),
            cancel: Arc::new(AtomicBool::new(false)),
        });
        st.docs
            .borrow_mut()
            .insert((":1.1".to_owned(), "/doc".to_owned()), d.clone());
        st.load_complete(":1.1", "/doc");
        let now = Instant::now();
        assert!(d.p.borrow().load_complete);
        assert!(st.due(now).0.is_empty());

        d.p.borrow_mut().walking = false;
        assert_eq!(st.due(now).0.len(), 1);

        d.p.borrow_mut().updating = true;
        assert!(st.due(now).0.is_empty());
    }

    #[test]
    fn changes_while_walking_are_kept_up_to_a_limit_then_resync() {
        let st = test_state(crate::SHARED.clone());
        let d = Rc::new(Doc {
            id: next_doc_id(),
            bus: ":1.2".to_owned(),
            root: "/doc".to_owned(),
            handle: 1,
            reuse: true,
            frame: RefCell::new(None),
            url: RefCell::new(String::new()),
            objs: Rc::new(RefCell::new(HashMap::new())),
            p: RefCell::new(Pending {
                walking: true,
                ..Pending::default()
            }),
            cancel: Arc::new(AtomicBool::new(false)),
        });
        st.docs
            .borrow_mut()
            .insert((":1.2".to_owned(), "/doc".to_owned()), d.clone());
        for _ in 0..MAX_EARLY {
            st.invalidate(":1.2", "/doc/ticker", "text-changed");
        }
        assert_eq!(d.p.borrow().early.len(), MAX_EARLY);
        assert!(!d.p.borrow().resync);
        st.invalidate(":1.2", "/doc/ticker", "text-changed");
        assert_eq!(d.p.borrow().early.len(), MAX_EARLY);
        assert!(d.p.borrow().resync);
    }

    #[test]
    fn trailing_spine_follows_reusable_last_children() {
        let mut objs = HashMap::new();
        objs.insert(
            "/doc".to_owned(),
            Obj {
                children: vec!["/a".to_owned(), "/b".to_owned()],
                child_reuse: true,
                ..Obj::default()
            },
        );
        objs.insert(
            "/b".to_owned(),
            Obj {
                children: vec!["/c".to_owned(), "/d".to_owned()],
                child_reuse: true,
                ..Obj::default()
            },
        );
        objs.insert(
            "/d".to_owned(),
            Obj {
                children: vec!["/e".to_owned()],
                child_reuse: false,
                ..Obj::default()
            },
        );
        assert_eq!(
            trailing_spine(&objs, "/doc"),
            vec!["/doc".to_owned(), "/b".to_owned(), "/d".to_owned()]
        );
    }

    #[test]
    fn route_changed_distinguishes_spa_navigation_from_fragment_jumps() {
        assert!(route_changed(
            "https://example.com/inbox",
            "https://example.com/settings"
        ));
        assert!(route_changed(
            "https://example.com/search?q=a",
            "https://example.com/search?q=b"
        ));
        assert!(!route_changed(
            "https://example.com/page",
            "https://example.com/page#section"
        ));
        assert!(!route_changed(
            "https://example.com/page#one",
            "https://example.com/page#two"
        ));
        assert!(!route_changed("", "https://example.com/page"));
        assert!(!route_changed("https://example.com/page", ""));
    }

    #[test]
    fn negative_children_changed_keeps_structural_removals_and_skips_text_leaves() {
        let role_id = |name: &str| {
            crate::tables::ROLE_NAMES
                .iter()
                .position(|r| *r == name)
                .unwrap() as u32
        };
        let st = test_state(crate::SHARED.clone());
        let mut objs = HashMap::new();
        objs.insert(
            "/leaf".to_owned(),
            Obj {
                role: role_id("static"),
                ..Obj::default()
            },
        );
        objs.insert(
            "/section".to_owned(),
            Obj {
                role: role_id("section"),
                ..Obj::default()
            },
        );
        objs.insert(
            "/img".to_owned(),
            Obj {
                role: role_id("static"),
                attributes: vec![("tag".to_owned(), "img".to_owned())],
                ..Obj::default()
            },
        );
        let d = Rc::new(Doc {
            id: next_doc_id(),
            bus: ":1.1".to_owned(),
            root: "/doc".to_owned(),
            handle: 1,
            reuse: true,
            frame: RefCell::new(None),
            url: RefCell::new(String::new()),
            objs: Rc::new(RefCell::new(objs)),
            p: RefCell::new(Pending::default()),
            cancel: Arc::new(AtomicBool::new(false)),
        });
        st.docs
            .borrow_mut()
            .insert((":1.1".to_owned(), "/doc".to_owned()), d);

        let make = |minor: &str, child_path: &str| decode::Event {
            sender: ":1.1".to_owned(),
            path: "/doc".to_owned(),
            class: "Object".to_owned(),
            member: "ChildrenChanged".to_owned(),
            minor: minor.to_owned(),
            detail1: -1,
            detail2: 0,
            any: decode::AnyData::Ref(decode::ObjRef {
                bus: ":1.1".to_owned(),
                path: child_path.to_owned(),
            }),
        };

        assert!(!st.is_structural_negative_children_change(&make("remove", "/leaf")));
        assert!(st.is_structural_negative_children_change(&make("remove", "/section")));
        assert!(st.is_structural_negative_children_change(&make("remove:system", "/img")));
        assert!(!st.is_structural_negative_children_change(&make("add", "/section")));
        assert!(!st.is_structural_negative_children_change(&make("remove", "/unknown")));
    }

    const FAKE_BUS: &str = ":1.cancel";
    const ROLE_DOCUMENT_WEB: u32 = 95;
    const ROLE_PARAGRAPH: u32 = 73;

    struct FakeP2pApp {
        st: Rc<State>,
        app: Rc<App>,
        calls: Arc<std::sync::atomic::AtomicUsize>,
        all_calls: Arc<std::sync::atomic::AtomicUsize>,
        server: Option<std::thread::JoinHandle<()>>,
    }

    impl Drop for FakeP2pApp {
        fn drop(&mut self) {
            let conn = self.app.client().conn.clone();
            let _ = zbus::block_on(conn.close());
            if let Some(h) = self.server.take() {
                let _ = h.join();
            }
        }
    }

    fn fake_p2p_app(
        child_count: usize,
        reply_delay: Duration,
        stall_walk: bool,
        method_timeout: Duration,
    ) -> FakeP2pApp {
        use std::os::unix::net::UnixStream;
        use std::sync::atomic::AtomicUsize;
        use zbus::{Guid, ObjectPath, Variant};

        let calls = Arc::new(AtomicUsize::new(0));
        let all_calls = Arc::new(AtomicUsize::new(0));
        let server_calls = calls.clone();
        let server_all_calls = all_calls.clone();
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
                let children: Vec<String> = (0..child_count)
                    .map(|i| format!("/doc/p{i}"))
                    .collect();

                loop {
                    enum Ev {
                        Msg(Option<zbus::Result<Message>>),
                        DelayedDone,
                    }
                    let ev = poll_fn(|cx| {
                        if let Poll::Ready(Some(())) = delayed.poll_next_unpin(cx) {
                            return Poll::Ready(Ev::DelayedDone);
                        }
                        if let Poll::Ready(item) = stream.poll_next_unpin(cx) {
                            return Poll::Ready(Ev::Msg(item));
                        }
                        Poll::Pending
                    })
                    .await;
                    match ev {
                        Ev::DelayedDone => {}
                        Ev::Msg(Some(Ok(call))) => {
                            if call.message_type() != Type::MethodCall {
                                continue;
                            }
                            server_all_calls.fetch_add(1, Ordering::SeqCst);
                            let header = call.header();
                            let path = header.path().map(|p| p.to_string()).unwrap_or_default();
                            let member =
                                header.member().map(|m| m.to_string()).unwrap_or_default();
                            let iface = header
                                .interface()
                                .map(|i| i.to_string())
                                .unwrap_or_default();

                            // Let pre-walk doc_url/parent_of succeed fast even in stall_walk mode
                            // so the stall specifically occurs inside walk.step().await.
                            let is_pre_walk = (iface == IFACE_DOCUMENT
                                && member == "GetAttributes")
                                || (member == "Get"
                                    && call
                                        .body()
                                        .deserialize::<(String, String)>()
                                        .is_ok_and(|(_, p)| p == "Parent"));

                            if !is_pre_walk {
                                server_calls.fetch_add(1, Ordering::SeqCst);
                                if stall_walk {
                                    // Never reply: forces the walk RPC to sit pending.
                                    continue;
                                }
                            }

                            let reply = match (member.as_str(), path.as_str()) {
                                ("GetAttributes", _) if iface == IFACE_DOCUMENT => {
                                    Message::method_return(&header)
                                        .build(&HashMap::from([("DocURL", "https://example.test/")]))
                                        .unwrap()
                                }
                                ("GetAttributes", _) => Message::method_return(&header)
                                    .build(&HashMap::from([("tag", "p")]))
                                    .unwrap(),
                                ("GetChildren", "/doc") => {
                                    let kids: Vec<(&str, ObjectPath<'_>)> = children
                                        .iter()
                                        .map(|p| (FAKE_BUS, ObjectPath::try_from(p.as_str()).unwrap()))
                                        .collect();
                                    Message::method_return(&header).build(&kids).unwrap()
                                }
                                ("GetChildren", _) => Message::method_return(&header)
                                    .build(&Vec::<(&str, ObjectPath<'_>)>::new())
                                    .unwrap(),
                                ("GetRole", "/doc") => {
                                    Message::method_return(&header)
                                        .build(&ROLE_DOCUMENT_WEB)
                                        .unwrap()
                                }
                                ("GetRole", _) => {
                                    Message::method_return(&header)
                                        .build(&ROLE_PARAGRAPH)
                                        .unwrap()
                                }
                                ("GetState", _) => {
                                    Message::method_return(&header).build(&vec![0u32, 0]).unwrap()
                                }
                                ("GetInterfaces", _) => Message::method_return(&header)
                                    .build(&vec!["org.a11y.atspi.Accessible"])
                                    .unwrap(),
                                ("Get", _) => {
                                    let (_, prop): (String, String) =
                                        call.body().deserialize().unwrap();
                                    match prop.as_str() {
                                        "Name" | "Description" => Message::method_return(&header)
                                            .build(&Variant::new(""))
                                            .unwrap(),
                                        _ => Message::error(
                                            &header,
                                            "org.freedesktop.DBus.Error.UnknownMethod",
                                        )
                                        .build(&("unknown property",))
                                        .unwrap(),
                                    }
                                }
                                // Force object-by-object walk (GetMatches/GetTree unsupported).
                                _ => Message::error(
                                    &header,
                                    "org.freedesktop.DBus.Error.UnknownMethod",
                                )
                                .build(&("unsupported",))
                                .unwrap(),
                            };

                            if !is_pre_walk && !reply_delay.is_zero() {
                                let c = conn.clone();
                                delayed.push(Box::pin(async move {
                                    if let Ok(s) = time::sleep(reply_delay) {
                                        s.await;
                                    }
                                    let _ = c.send(&reply).await;
                                }));
                            } else {
                                let _ = conn.send(&reply).await;
                            }
                        }
                        Ev::Msg(_) => break,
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
        let app = Rc::new(App {
            client: RefCell::new(Rc::new(Client::p2p(client_conn, FAKE_BUS))),
            name: "Fake".into(),
            toolkit: String::new(),
            p2p_failed: Cell::new(false),
            primed: Cell::new(true),
            actions_primed: Cell::new(true),
            match_rules: RefCell::new(Vec::new()),
            note: RefCell::new(None),
        });
        let st = test_state(Arc::new(Shared::new_for_test()));
        st.registered.set(true);
        st.apps
            .borrow_mut()
            .insert(FAKE_BUS.to_owned(), app.clone());
        FakeP2pApp {
            st,
            app,
            calls,
            all_calls,
            server: Some(server),
        }
    }

    fn make_test_doc(bus: &str, root: &str) -> Rc<Doc> {
        Rc::new(Doc {
            id: next_doc_id(),
            bus: bus.to_owned(),
            root: root.to_owned(),
            handle: 1,
            reuse: false,
            frame: RefCell::new(None),
            url: RefCell::new(String::new()),
            objs: Rc::new(RefCell::new(HashMap::new())),
            p: RefCell::new(Pending::default()),
            cancel: Arc::new(AtomicBool::new(false)),
        })
    }

    #[test]
    fn render_task_aborts_mid_walk_on_unwatch() {
        let fake = fake_p2p_app(60, Duration::from_millis(5), false, Duration::from_secs(2));
        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        let st = fake.st.clone();
        let calls = fake.calls.clone();

        zbus::block_on(async {
            let render = render_task(
                st.clone(),
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                cancel,
                tx,
            );
            let trigger = async {
                while calls.load(Ordering::SeqCst) < 15 {
                    time::sleep(Duration::from_millis(2)).unwrap().await;
                }
                st.unwatch(FAKE_BUS, "/doc");
            };
            futures_util::future::join(render, trigger).await;
        });

        let reply = rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(reply.stream.is_none());
        let info: Value = serde_json::from_str(&reply.info).unwrap();
        assert_eq!(info["error"], "unwatched", "{info}");
        assert!(
            fake.calls.load(Ordering::SeqCst) < 60,
            "walk should have aborted early, made {} calls",
            fake.calls.load(Ordering::SeqCst)
        );
        assert!(fake.st.doc(FAKE_BUS, "/doc").is_none());
    }

    #[test]
    fn render_task_aborts_mid_walk_when_superseded() {
        let fake = fake_p2p_app(60, Duration::from_millis(5), false, Duration::from_secs(2));
        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        let st = fake.st.clone();
        let calls = fake.calls.clone();
        let replacement = make_test_doc(FAKE_BUS, "/doc");
        let rep = replacement.clone();

        zbus::block_on(async {
            let render = render_task(
                st.clone(),
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                cancel,
                tx,
            );
            let trigger = async {
                while calls.load(Ordering::SeqCst) < 15 {
                    time::sleep(Duration::from_millis(2)).unwrap().await;
                }
                // Replace st.docs entry WITHOUT marking old.unwatched so !st.is_current(&d) is exercised.
                st.docs
                    .borrow_mut()
                    .insert((FAKE_BUS.to_owned(), "/doc".to_owned()), rep);
            };
            futures_util::future::join(render, trigger).await;
        });

        let reply = rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(reply.stream.is_none());
        let info: Value = serde_json::from_str(&reply.info).unwrap();
        assert_eq!(info["error"], "unwatched", "{info}");
        assert!(
            fake.calls.load(Ordering::SeqCst) < 60,
            "walk should have aborted early when superseded, made {} calls",
            fake.calls.load(Ordering::SeqCst)
        );
        let current = fake.st.doc(FAKE_BUS, "/doc").expect("replacement doc must stay");
        assert!(Rc::ptr_eq(&current, &replacement));
    }

    #[test]
    fn render_task_aborts_mid_hung_rpc_immediately() {
        let fake = fake_p2p_app(10, Duration::ZERO, true, Duration::from_secs(10));
        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        let st = fake.st.clone();
        let calls = fake.calls.clone();

        let elapsed = zbus::block_on(async {
            let render = render_task(
                st.clone(),
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                cancel,
                tx,
            );
            let trigger = async {
                while calls.load(Ordering::SeqCst) < 4 {
                    time::sleep(Duration::from_millis(2)).unwrap().await;
                }
                let t = Instant::now();
                st.unwatch(FAKE_BUS, "/doc");
                t
            };
            let ((), t_cancel) = futures_util::future::join(render, trigger).await;
            t_cancel.elapsed()
        });

        let reply = rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(reply.stream.is_none());
        let info: Value = serde_json::from_str(&reply.info).unwrap();
        assert_eq!(info["error"], "unwatched", "{info}");
        assert!(
            elapsed < Duration::from_millis(300),
            "mid-RPC cancel waited too long: {elapsed:?} (method_timeout is 10s)"
        );
    }

    #[test]
    fn render_task_aborts_when_cancel_flag_is_set() {
        let fake = fake_p2p_app(60, Duration::from_millis(5), false, Duration::from_secs(2));
        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        let cancel_trigger = cancel.clone();
        let st = fake.st.clone();
        let calls = fake.calls.clone();

        zbus::block_on(async {
            let render = render_task(
                st.clone(),
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                cancel,
                tx,
            );
            let trigger = async {
                while calls.load(Ordering::SeqCst) < 15 {
                    time::sleep(Duration::from_millis(2)).unwrap().await;
                }
                cancel_trigger.store(true, Ordering::Release);
            };
            futures_util::future::join(render, trigger).await;
        });

        let reply = rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(reply.stream.is_none());
        let info: Value = serde_json::from_str(&reply.info).unwrap();
        assert_eq!(info["error"], "render timed out", "{info}");
        assert!(fake.calls.load(Ordering::SeqCst) < 60);
        assert!(
            fake.st.doc(FAKE_BUS, "/doc").is_none(),
            "timed-out doc must be removed from st.docs"
        );
    }

    #[test]
    fn full_rewalk_aborts_mid_walk_on_unwatch_and_when_superseded() {
        // Case 1: unwatch mid-walk.
        {
            let fake = fake_p2p_app(60, Duration::from_millis(5), false, Duration::from_secs(2));
            let d = make_test_doc(FAKE_BUS, "/doc");
            fake.st
                .docs
                .borrow_mut()
                .insert((FAKE_BUS.to_owned(), "/doc".to_owned()), d.clone());
            let mut info = Map::new();
            let st = fake.st.clone();
            let app = fake.app.clone();
            let calls = fake.calls.clone();

            let res = zbus::block_on(async {
                let walk = full_rewalk(&st, &app, &d, &mut info);
                let trigger = async {
                    while calls.load(Ordering::SeqCst) < 15 {
                        time::sleep(Duration::from_millis(2)).unwrap().await;
                    }
                    st.unwatch(FAKE_BUS, "/doc");
                };
                futures_util::future::join(walk, trigger).await.0
            });
            assert!(matches!(res, FullRewalk::Unwatched));
            assert!(
                fake.calls.load(Ordering::SeqCst) < 60,
                "full_rewalk should abort on unwatch, made {} calls",
                fake.calls.load(Ordering::SeqCst)
            );
        }

        // Case 2: superseded mid-walk (!st.is_current(&d) without unwatched=true).
        {
            let fake = fake_p2p_app(60, Duration::from_millis(5), false, Duration::from_secs(2));
            let d = make_test_doc(FAKE_BUS, "/doc");
            fake.st
                .docs
                .borrow_mut()
                .insert((FAKE_BUS.to_owned(), "/doc".to_owned()), d.clone());
            let mut info = Map::new();
            let st = fake.st.clone();
            let app = fake.app.clone();
            let calls = fake.calls.clone();
            let replacement = make_test_doc(FAKE_BUS, "/doc");

            let res = zbus::block_on(async {
                let walk = full_rewalk(&st, &app, &d, &mut info);
                let trigger = async {
                    while calls.load(Ordering::SeqCst) < 15 {
                        time::sleep(Duration::from_millis(2)).unwrap().await;
                    }
                    st.docs
                        .borrow_mut()
                        .insert((FAKE_BUS.to_owned(), "/doc".to_owned()), replacement.clone());
                };
                futures_util::future::join(walk, trigger).await.0
            });
            assert!(matches!(res, FullRewalk::Unwatched));
            assert!(
                fake.calls.load(Ordering::SeqCst) < 60,
                "full_rewalk should abort when superseded, made {} calls",
                fake.calls.load(Ordering::SeqCst)
            );
        }
    }

    #[test]
    fn update_task_partial_walk_aborts_mid_walk_on_unwatch() {
        let fake = fake_p2p_app(60, Duration::from_millis(5), false, Duration::from_secs(2));
        let d = make_test_doc(FAKE_BUS, "/doc");
        d.objs.borrow_mut().insert(
            "/doc".to_owned(),
            Obj {
                rendered: true,
                ..Obj::default()
            },
        );
        {
            let mut p = d.p.borrow_mut();
            p.invalid.insert("/doc".to_owned());
            p.early.push(("/sibling".to_owned(), "text-changed".into()));
        }
        // Add a sibling doc on the same bus holding "/sibling" to verify end_update does NOT
        // replay the aborted doc's stale p.early onto sibling documents.
        let sibling = make_test_doc(FAKE_BUS, "/sibling");
        sibling.objs.borrow_mut().insert(
            "/sibling".to_owned(),
            Obj {
                rendered: true,
                ..Obj::default()
            },
        );
        {
            let mut docs = fake.st.docs.borrow_mut();
            docs.insert((FAKE_BUS.to_owned(), "/doc".to_owned()), d.clone());
            docs.insert((FAKE_BUS.to_owned(), "/sibling".to_owned()), sibling.clone());
        }

        let st = fake.st.clone();
        let calls = fake.calls.clone();
        zbus::block_on(async {
            let upd = update_task(st.clone(), d.clone());
            let trigger = async {
                while calls.load(Ordering::SeqCst) < 15 {
                    time::sleep(Duration::from_millis(2)).unwrap().await;
                }
                st.unwatch(FAKE_BUS, "/doc");
            };
            futures_util::future::join(upd, trigger).await;
        });

        assert!(
            fake.calls.load(Ordering::SeqCst) < 60,
            "update_task partial walk should abort early, made {} calls",
            fake.calls.load(Ordering::SeqCst)
        );
        assert!(!d.p.borrow().updating);
        assert!(d.p.borrow().early.is_empty());
        assert!(
            sibling.p.borrow().invalid.is_empty(),
            "aborted doc's stale early signals must not invalidate sibling docs"
        );
        assert_eq!(fake.st.shared.len_for_test(), 0);
    }

    #[test]
    fn progressive_render_abort_after_first_paint_suppresses_complete_and_early_replay() {
        let fake = fake_p2p_app(200, Duration::from_millis(5), false, Duration::from_secs(2));
        let sibling = make_test_doc(FAKE_BUS, "/sibling");
        sibling.objs.borrow_mut().insert(
            "/sibling".to_owned(),
            Obj {
                rendered: true,
                ..Obj::default()
            },
        );
        fake.st.docs.borrow_mut().insert(
            (FAKE_BUS.to_owned(), "/sibling".to_owned()),
            sibling.clone(),
        );

        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        let st = fake.st.clone();

        let first = zbus::block_on(async {
            let render = render_task(
                st.clone(),
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                1, // progressive
                cancel,
                tx,
            );
            let trigger = async {
                let first = loop {
                    if let Ok(reply) = rx.try_recv() {
                        break reply;
                    }
                    time::sleep(Duration::from_millis(5)).unwrap().await;
                };
                if let Some(d) = st.doc(FAKE_BUS, "/doc") {
                    d.p.borrow_mut()
                        .early
                        .push(("/sibling".to_owned(), "text-changed".into()));
                }
                st.unwatch(FAKE_BUS, "/doc");
                first
            };
            let ((), first) = futures_util::future::join(render, trigger).await;
            first
        });

        let stream = first.stream.expect("first paint should carry a stream");
        assert!(!stream.is_empty(), "first paint stream must not be empty");
        let info: Value = serde_json::from_str(&first.info).unwrap();
        assert_eq!(info["complete"], false, "{info}");
        assert!(
            fake.calls.load(Ordering::SeqCst) < 1200,
            "progressive walk should abort after unwatch, made {} calls",
            fake.calls.load(Ordering::SeqCst)
        );
        assert_eq!(
            fake.st.shared.len_for_test(),
            0,
            "aborted progressive render must not emit a stale complete batch"
        );
        assert!(
            sibling.p.borrow().invalid.is_empty(),
            "aborted progressive render must not replay stale early signals onto sibling docs"
        );
        assert!(fake.st.doc(FAKE_BUS, "/doc").is_none());
    }

    #[test]
    fn pre_cancelled_render_does_not_evict_live_doc() {
        let fake = fake_p2p_app(4, Duration::ZERO, false, Duration::from_secs(2));
        let existing = make_test_doc(FAKE_BUS, "/doc");
        fake.st.docs.borrow_mut().insert(
            (FAKE_BUS.to_owned(), "/doc".to_owned()),
            existing.clone(),
        );

        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(true));
        zbus::block_on(render_task(
            fake.st.clone(),
            FAKE_BUS.into(),
            "/doc".into(),
            1,
            0,
            cancel,
            tx,
        ));

        let reply = rx.recv_timeout(Duration::from_secs(1)).unwrap();
        assert!(reply.stream.is_none());
        let info: Value = serde_json::from_str(&reply.info).unwrap();
        assert_eq!(info["error"], "render timed out", "{info}");
        let current = fake.st.doc(FAKE_BUS, "/doc").expect("live doc must remain");
        assert!(Rc::ptr_eq(&current, &existing));
        assert!(!existing.p.borrow().unwatched);
        assert_eq!(fake.calls.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn drop_cancelled_wakes_hung_render_without_touching_sibling() {
        let fake = fake_p2p_app(10, Duration::ZERO, true, Duration::from_secs(10));
        let sibling = make_test_doc(FAKE_BUS, "/sibling");
        fake.st.docs.borrow_mut().insert(
            (FAKE_BUS.to_owned(), "/sibling".to_owned()),
            sibling.clone(),
        );

        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        let cancel_trigger = cancel.clone();
        let st = fake.st.clone();
        let calls = fake.calls.clone();

        let elapsed = zbus::block_on(async {
            let render = render_task(
                st.clone(),
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                cancel,
                tx,
            );
            let trigger = async {
                while calls.load(Ordering::SeqCst) < 4 {
                    time::sleep(Duration::from_millis(2)).unwrap().await;
                }
                let t = Instant::now();
                cancel_trigger.store(true, Ordering::Release);
                st.drop_cancelled();
                t
            };
            let ((), t_cancel) = futures_util::future::join(render, trigger).await;
            t_cancel.elapsed()
        });

        let reply = rx.recv_timeout(Duration::from_secs(2)).unwrap();
        assert!(reply.stream.is_none());
        let info: Value = serde_json::from_str(&reply.info).unwrap();
        assert_eq!(info["error"], "render timed out", "{info}");
        assert!(
            elapsed < Duration::from_millis(300),
            "drop_cancelled took {elapsed:?} to abort a 10s hung RPC"
        );
        assert!(fake.st.doc(FAKE_BUS, "/doc").is_none());
        let sib = fake.st.doc(FAKE_BUS, "/sibling").expect("sibling must stay");
        assert!(Rc::ptr_eq(&sib, &sibling));
        assert!(!sibling.p.borrow().unwatched);
    }

    async fn recv_reply(rx: &mpsc::Receiver<RenderReply>) -> RenderReply {
        let start = Instant::now();
        loop {
            if let Ok(r) = rx.try_recv() {
                return r;
            }
            assert!(
                start.elapsed() < Duration::from_secs(5),
                "timed out waiting for RenderReply"
            );
            time::sleep(Duration::from_millis(2)).unwrap().await;
        }
    }

    #[test]
    fn run_back_to_back_render_then_unwatch_aborts_with_zero_rpcs_all_phases() {
        // Subcase A: pre-queued burst `[dummy * phase, Render, Unwatch]` for all 4 turn % 4 phases.
        for phase in 0..4 {
            let fake = fake_p2p_app(10, Duration::ZERO, true, Duration::from_secs(10));
            let existing = if phase >= 2 {
                let d = make_test_doc(FAKE_BUS, "/doc");
                fake.st
                    .docs
                    .borrow_mut()
                    .insert((FAKE_BUS.to_owned(), "/doc".to_owned()), d.clone());
                Some(d)
            } else {
                None
            };

            let inbox = Arc::new(Inbox::new());
            for i in 0..phase {
                assert!(inbox.send(Request::Unwatch {
                    bus: FAKE_BUS.into(),
                    doc: format!("/noop/{i}"),
                }));
            }
            let (tx, rx) = mpsc::channel();
            assert!(inbox.send(Request::Render {
                bus: FAKE_BUS.into(),
                doc: "/doc".into(),
                handle: 1,
                flags: 0,
                cancel: Arc::new(AtomicBool::new(false)),
                reply: tx,
            }));
            assert!(inbox.send(Request::Unwatch {
                bus: FAKE_BUS.into(),
                doc: "/doc".into(),
            }));

            let st = fake.st.clone();
            let run_inbox = inbox.clone();
            let reply = zbus::block_on(async {
                let runner = run_with_state(st, run_inbox);
                let driver = async {
                    let reply = recv_reply(&rx).await;
                    inbox.send(Request::Shutdown);
                    reply
                };
                futures_util::future::join(runner, driver).await.1
            });

            assert!(reply.stream.is_none(), "pre-queued phase={phase}");
            let info: Value = serde_json::from_str(&reply.info).unwrap();
            assert_eq!(info["error"], "unwatched", "pre-queued phase={phase}: {info}");
            assert_eq!(
                fake.all_calls.load(Ordering::SeqCst),
                0,
                "pre-queued phase={phase}: unwatched render must issue 0 RPCs"
            );
            assert!(
                fake.st.doc(FAKE_BUS, "/doc").is_none(),
                "pre-queued phase={phase}: st.docs must have no zombie Doc"
            );
            if let Some(old) = existing {
                assert!(old.p.borrow().unwatched);
            }
        }

        // Subcase B: advance `turn` individually to every `turn % 4` phase before queuing
        // `[Render, Unwatch]`.
        for phase in 0..4 {
            let fake = fake_p2p_app(10, Duration::ZERO, true, Duration::from_secs(10));
            let inbox = Arc::new(Inbox::new());
            let st = fake.st.clone();
            let run_inbox = inbox.clone();

            let reply = zbus::block_on(async {
                let runner = run_with_state(st, run_inbox);
                let driver = async {
                    for i in 0..phase {
                        let (ptx, prx) = mpsc::channel();
                        assert!(inbox.send(Request::Render {
                            bus: FAKE_BUS.into(),
                            doc: format!("/advance/{i}"),
                            handle: 1,
                            flags: 0,
                            cancel: Arc::new(AtomicBool::new(true)),
                            reply: ptx,
                        }));
                        let _ = recv_reply(&prx).await;
                    }
                    let (tx, rx) = mpsc::channel();
                    assert!(inbox.send(Request::Render {
                        bus: FAKE_BUS.into(),
                        doc: "/doc".into(),
                        handle: 1,
                        flags: 0,
                        cancel: Arc::new(AtomicBool::new(false)),
                        reply: tx,
                    }));
                    assert!(inbox.send(Request::Unwatch {
                        bus: FAKE_BUS.into(),
                        doc: "/doc".into(),
                    }));
                    let reply = recv_reply(&rx).await;
                    inbox.send(Request::Shutdown);
                    reply
                };
                futures_util::future::join(runner, driver).await.1
            });

            assert!(reply.stream.is_none(), "turn-aligned phase={phase}");
            let info: Value = serde_json::from_str(&reply.info).unwrap();
            assert_eq!(
                info["error"], "unwatched",
                "turn-aligned phase={phase}: {info}"
            );
            assert_eq!(
                fake.all_calls.load(Ordering::SeqCst),
                0,
                "turn-aligned phase={phase}: unwatched render must issue 0 RPCs"
            );
            assert!(
                fake.st.doc(FAKE_BUS, "/doc").is_none(),
                "turn-aligned phase={phase}: st.docs must have no zombie Doc"
            );
        }
    }

    #[test]
    fn run_back_to_back_renders_enforce_fifo_superseding_all_phases() {
        for phase in 0..4 {
            let fake = fake_p2p_app(3, Duration::ZERO, false, Duration::from_secs(2));
            let inbox = Arc::new(Inbox::new());
            for i in 0..phase {
                assert!(inbox.send(Request::Unwatch {
                    bus: FAKE_BUS.into(),
                    doc: format!("/noop/{i}"),
                }));
            }
            let (tx1, rx1) = mpsc::channel();
            let (tx2, rx2) = mpsc::channel();
            assert!(inbox.send(Request::Render {
                bus: FAKE_BUS.into(),
                doc: "/doc".into(),
                handle: 101,
                flags: 0,
                cancel: Arc::new(AtomicBool::new(false)),
                reply: tx1,
            }));
            assert!(inbox.send(Request::Render {
                bus: FAKE_BUS.into(),
                doc: "/doc".into(),
                handle: 202,
                flags: 0,
                cancel: Arc::new(AtomicBool::new(false)),
                reply: tx2,
            }));

            let st = fake.st.clone();
            let run_inbox = inbox.clone();
            let (r1, r2) = zbus::block_on(async {
                let runner = run_with_state(st, run_inbox);
                let driver = async {
                    let r1 = recv_reply(&rx1).await;
                    let r2 = recv_reply(&rx2).await;
                    inbox.send(Request::Shutdown);
                    (r1, r2)
                };
                futures_util::future::join(runner, driver).await.1
            });

            assert!(r1.stream.is_none(), "phase={phase}: older Render #1 must abort");
            let info1: Value = serde_json::from_str(&r1.info).unwrap();
            assert_eq!(info1["error"], "unwatched", "phase={phase}: {info1}");

            let stream2 = r2
                .stream
                .expect("newer Render #2 must succeed and return a stream");
            let info2: Value = serde_json::from_str(&r2.info).unwrap();
            assert_eq!(info2["complete"], true, "phase={phase}: {info2}");
            let rendered2 = String::from_utf16_lossy(&stream2);
            assert!(
                rendered2.contains("202"),
                "phase={phase}: winning stream should carry Render #2 handle 202: {rendered2:?}"
            );
            assert!(
                !rendered2.contains("101"),
                "phase={phase}: winning stream must not carry superseded handle 101: {rendered2:?}"
            );
            let current = fake
                .st
                .doc(FAKE_BUS, "/doc")
                .expect("winning Render #2 doc must remain watched");
            assert_eq!(current.handle, 202, "phase={phase}");
            assert!(!current.p.borrow().unwatched, "phase={phase}");
        }

        // Subcase B: advance `turn` individually to every `turn % 4` phase before queuing
        // `[Render #1, Render #2]`.
        for phase in 0..4 {
            let fake = fake_p2p_app(3, Duration::ZERO, false, Duration::from_secs(2));
            let inbox = Arc::new(Inbox::new());
            let st = fake.st.clone();
            let run_inbox = inbox.clone();

            let (r1, r2) = zbus::block_on(async {
                let runner = run_with_state(st, run_inbox);
                let driver = async {
                    for i in 0..phase {
                        let (ptx, prx) = mpsc::channel();
                        assert!(inbox.send(Request::Render {
                            bus: FAKE_BUS.into(),
                            doc: format!("/advance/{i}"),
                            handle: 1,
                            flags: 0,
                            cancel: Arc::new(AtomicBool::new(true)),
                            reply: ptx,
                        }));
                        let _ = recv_reply(&prx).await;
                    }
                    let (tx1, rx1) = mpsc::channel();
                    let (tx2, rx2) = mpsc::channel();
                    assert!(inbox.send(Request::Render {
                        bus: FAKE_BUS.into(),
                        doc: "/doc".into(),
                        handle: 101,
                        flags: 0,
                        cancel: Arc::new(AtomicBool::new(false)),
                        reply: tx1,
                    }));
                    assert!(inbox.send(Request::Render {
                        bus: FAKE_BUS.into(),
                        doc: "/doc".into(),
                        handle: 202,
                        flags: 0,
                        cancel: Arc::new(AtomicBool::new(false)),
                        reply: tx2,
                    }));
                    let r1 = recv_reply(&rx1).await;
                    let r2 = recv_reply(&rx2).await;
                    inbox.send(Request::Shutdown);
                    (r1, r2)
                };
                futures_util::future::join(runner, driver).await.1
            });

            assert!(r1.stream.is_none(), "turn-aligned phase={phase}");
            let info1: Value = serde_json::from_str(&r1.info).unwrap();
            assert_eq!(info1["error"], "unwatched", "turn-aligned phase={phase}: {info1}");
            let stream2 = r2.stream.expect("newer Render #2 must succeed");
            let info2: Value = serde_json::from_str(&r2.info).unwrap();
            assert_eq!(info2["complete"], true, "turn-aligned phase={phase}: {info2}");
            let rendered2 = String::from_utf16_lossy(&stream2);
            assert!(rendered2.contains("202"), "turn-aligned phase={phase}: {rendered2:?}");
            assert!(!rendered2.contains("101"), "turn-aligned phase={phase}: {rendered2:?}");
            let current = fake
                .st
                .doc(FAKE_BUS, "/doc")
                .expect("winning Render #2 doc must remain watched");
            assert_eq!(current.handle, 202, "turn-aligned phase={phase}");
        }
    }

    #[test]
    fn begin_render_aborted_before_first_poll_issues_zero_rpcs() {
        // 1. Cross-turn Unwatch before render_doc is ever polled.
        {
            let fake = fake_p2p_app(10, Duration::ZERO, true, Duration::from_secs(10));
            let (tx, rx) = mpsc::channel();
            let d = begin_render(
                &fake.st,
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                Arc::new(AtomicBool::new(false)),
                &tx,
            )
            .expect("begin_render must register Doc");
            fake.st.unwatch(FAKE_BUS, "/doc");
            zbus::block_on(render_doc(fake.st.clone(), d, false, tx));

            let reply = rx.recv_timeout(Duration::from_secs(1)).unwrap();
            assert!(reply.stream.is_none());
            let info: Value = serde_json::from_str(&reply.info).unwrap();
            assert_eq!(info["error"], "unwatched", "{info}");
            assert_eq!(fake.all_calls.load(Ordering::SeqCst), 0);
            assert!(fake.st.doc(FAKE_BUS, "/doc").is_none());
        }

        // 2. Cross-turn NameOwnerChanged (app_gone) signal before render_doc is ever polled.
        {
            let fake = fake_p2p_app(10, Duration::ZERO, true, Duration::from_secs(10));
            let (tx, rx) = mpsc::channel();
            let d = begin_render(
                &fake.st,
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                Arc::new(AtomicBool::new(false)),
                &tx,
            )
            .expect("begin_render must register Doc");
            let sig = Message::signal(
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "NameOwnerChanged",
            )
            .build(&(FAKE_BUS, FAKE_BUS, ""))
            .unwrap();
            fake.st.on_signal(&sig);
            zbus::block_on(render_doc(fake.st.clone(), d, false, tx));

            let reply = rx.recv_timeout(Duration::from_secs(1)).unwrap();
            assert!(reply.stream.is_none());
            let info: Value = serde_json::from_str(&reply.info).unwrap();
            assert_eq!(info["error"], "unwatched", "{info}");
            assert_eq!(fake.all_calls.load(Ordering::SeqCst), 0);
            assert!(fake.st.doc(FAKE_BUS, "/doc").is_none());
        }

        // 3. Cross-turn StateChanged("defunct") signal before render_doc is ever polled.
        {
            let fake = fake_p2p_app(10, Duration::ZERO, true, Duration::from_secs(10));
            let (tx, rx) = mpsc::channel();
            let d = begin_render(
                &fake.st,
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                Arc::new(AtomicBool::new(false)),
                &tx,
            )
            .expect("begin_render must register Doc");
            let props: HashMap<&str, zbus::Variant<'_>> = HashMap::new();
            let sig = Message::signal("/doc", EVENT_OBJECT, "StateChanged")
                .sender(FAKE_BUS)
                .build(&("defunct", 1i32, 0i32, zbus::Variant::new(0i32), props))
                .unwrap();
            fake.st.on_signal(&sig);
            zbus::block_on(render_doc(fake.st.clone(), d, false, tx));

            let reply = rx.recv_timeout(Duration::from_secs(1)).unwrap();
            assert!(reply.stream.is_none());
            let info: Value = serde_json::from_str(&reply.info).unwrap();
            assert_eq!(info["error"], "unwatched", "{info}");
            assert_eq!(fake.all_calls.load(Ordering::SeqCst), 0);
            assert!(fake.st.doc(FAKE_BUS, "/doc").is_none());
        }

        // 4. Cross-turn CancelRender (drop_cancelled) before render_doc is ever polled.
        {
            let fake = fake_p2p_app(10, Duration::ZERO, true, Duration::from_secs(10));
            let (tx, rx) = mpsc::channel();
            let cancel = Arc::new(AtomicBool::new(false));
            let d = begin_render(
                &fake.st,
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                cancel.clone(),
                &tx,
            )
            .expect("begin_render must register Doc");
            cancel.store(true, Ordering::Release);
            fake.st.drop_cancelled();
            zbus::block_on(render_doc(fake.st.clone(), d, false, tx));

            let reply = rx.recv_timeout(Duration::from_secs(1)).unwrap();
            assert!(reply.stream.is_none());
            let info: Value = serde_json::from_str(&reply.info).unwrap();
            assert_eq!(info["error"], "render timed out", "{info}");
            assert_eq!(fake.all_calls.load(Ordering::SeqCst), 0);
            assert!(fake.st.doc(FAKE_BUS, "/doc").is_none());
        }

        // 5. Cross-turn [Render #1, Unwatch, Render #2] before Render #1 is polled:
        //    Render #1 aborts with 0 RPCs and must NOT drop Render #2 from st.docs.
        {
            let fake = fake_p2p_app(10, Duration::ZERO, true, Duration::from_secs(10));
            let (tx1, rx1) = mpsc::channel();
            let (tx2, _rx2) = mpsc::channel();
            let d1 = begin_render(
                &fake.st,
                FAKE_BUS.into(),
                "/doc".into(),
                101,
                0,
                Arc::new(AtomicBool::new(false)),
                &tx1,
            )
            .unwrap();
            fake.st.unwatch(FAKE_BUS, "/doc");
            let d2 = begin_render(
                &fake.st,
                FAKE_BUS.into(),
                "/doc".into(),
                202,
                0,
                Arc::new(AtomicBool::new(false)),
                &tx2,
            )
            .unwrap();
            zbus::block_on(render_doc(fake.st.clone(), d1, false, tx1));

            let reply1 = rx1.recv_timeout(Duration::from_secs(1)).unwrap();
            assert!(reply1.stream.is_none());
            let info1: Value = serde_json::from_str(&reply1.info).unwrap();
            assert_eq!(info1["error"], "unwatched", "{info1}");
            assert_eq!(fake.all_calls.load(Ordering::SeqCst), 0);
            let current = fake.st.doc(FAKE_BUS, "/doc").expect("d2 must stay in st.docs");
            assert!(Rc::ptr_eq(&current, &d2));
            assert!(!d2.p.borrow().unwatched);
        }
    }

    #[test]
    fn walk_by_subtrees_parses_env_and_caches_in_oncelock() {
        assert!(walk_by_subtrees_from(None));
        assert!(walk_by_subtrees_from(Some(OsStr::new(""))));
        assert!(walk_by_subtrees_from(Some(OsStr::new("subtrees"))));
        assert!(!walk_by_subtrees_from(Some(OsStr::new("objects"))));
        assert!(walk_by_subtrees_from(Some(OsStr::new("OBJECTS"))));

        let cell: OnceLock<bool> = OnceLock::new();
        let inits = std::sync::atomic::AtomicUsize::new(0);
        for _ in 0..5 {
            let v = *cell.get_or_init(|| {
                inits.fetch_add(1, Ordering::SeqCst);
                walk_by_subtrees_from(Some(OsStr::new("objects")))
            });
            assert!(!v);
        }
        assert_eq!(inits.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn signal_queue_bound_is_sane_and_survives_burst_and_ignores_non_signals() {
        use std::os::unix::net::UnixStream;
        use zbus::Guid;

        assert_eq!(SIGNAL_QUEUE, 4096);
        const {
            assert!(SIGNAL_QUEUE >= 1024 && SIGNAL_QUEUE <= 16_384);
        }

        zbus::block_on(async {
            let (ours, theirs) = UnixStream::pair().unwrap();
            let server = zbus::connection::Builder::unix_stream(theirs)
                .server(Guid::generate())
                .p2p()
                .build();
            let client = zbus::connection::Builder::unix_stream(ours).p2p().build();
            let (server, client) = join(server, client).await;
            let server = server.unwrap();
            let client = client.unwrap();

            let st = test_state(Arc::new(Shared::new_for_test()));
            let _ = st.install_bus(client, None);
            assert_eq!(
                st.bus_stream.borrow().as_ref().unwrap().max_queued().get(),
                SIGNAL_QUEUE
            );

            // Send a 500-signal burst before polling + verify all 500 arrive intact.
            let props: HashMap<&str, zbus::Variant<'_>> = HashMap::new();
            let sig = Message::signal("/doc/p0", EVENT_OBJECT, "TextChanged")
                .sender(":1.burst")
                .build(&("insert", 0i32, 1i32, zbus::Variant::new("x"), props))
                .unwrap();
            for _ in 0..500 {
                server.send(&sig).await.unwrap();
            }
            let mut got = 0usize;
            let mut stream = st.bus_stream.borrow_mut().take().unwrap();
            while got < 500 {
                let msg = stream.next().await.unwrap().unwrap();
                assert_eq!(msg.message_type(), Type::Signal);
                got += 1;
            }
            *st.bus_stream.borrow_mut() = Some(stream);
            assert_eq!(got, 500);

            // Non-Signal messages (e.g., MethodCall/MethodReturn) are discarded cleanly in O(1).
            let call = Message::method_call("/doc", "Ping").build(&()).unwrap();
            st.on_signal(&call);
            assert_eq!(st.shared.len_for_test(), 0);
        });
    }

    #[test]
    fn subscribe_and_register_events_pipeline_concurrently_with_rollback_and_cancel() {
        use std::os::unix::net::UnixStream;
        use std::sync::Mutex;
        use zbus::Guid;

        // 1. 14-call concurrency barrier: holds all 9 AddMatch + 5 RegisterEvent calls until all
        //    14 are simultaneously in flight, then replies to all 14. Any serialization deadlocks!
        zbus::block_on(async {
            let (ours, theirs) = UnixStream::pair().unwrap();
            let server = zbus::connection::Builder::unix_stream(theirs)
                .server(Guid::generate())
                .p2p()
                .build();
            let client = zbus::connection::Builder::unix_stream(ours)
                .p2p()
                .method_timeout(Duration::from_millis(600))
                .build();
            let (server, client) = join(server, client).await;
            let server = server.unwrap();
            let client = client.unwrap();

            let added: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
            let removed: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
            let registered: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
            let added_s = added.clone();
            let removed_s = removed.clone();
            let registered_s = registered.clone();

            let serving = std::pin::pin!(async move {
                let mut stream = MessageStream::from(&server);
                let mut held = Vec::new();
                let mut barrier_done = false;
                while let Some(Ok(call)) = stream.next().await {
                    if call.message_type() != Type::MethodCall {
                        continue;
                    }
                    let member = call
                        .header()
                        .member()
                        .map(|m| m.to_string())
                        .unwrap_or_default();
                    if !barrier_done {
                        held.push((member, call));
                        if held.len() == 14 {
                            barrier_done = true;
                            for (m, c) in held.drain(..) {
                                match m.as_str() {
                                    "AddMatch" => {
                                        let r: String = c.body().deserialize().unwrap();
                                        added_s.lock().unwrap().push(r);
                                    }
                                    "RegisterEvent" => {
                                        let (ev, _): (String, Vec<String>) =
                                            c.body().deserialize().unwrap();
                                        registered_s.lock().unwrap().push(ev);
                                    }
                                    other => panic!("unexpected member {other}"),
                                }
                                let reply =
                                    Message::method_return(&c.header()).build(&()).unwrap();
                                let _ = server.send(&reply).await;
                            }
                        }
                    } else if member == "RemoveMatch" {
                        let r: String = call.body().deserialize().unwrap();
                        removed_s.lock().unwrap().push(r);
                        let reply = Message::method_return(&call.header()).build(&()).unwrap();
                        let _ = server.send(&reply).await;
                    }
                }
            });

            let testing = std::pin::pin!(async {
                let st = test_state(Arc::new(Shared::new_for_test()));
                let (guard, ()) = try_join(
                    subscribe_rules(&st, &client, ":1.77"),
                    register_events(&st, &client),
                )
                .await
                .expect("all 9 AddMatch + 5 RegisterEvent must pipeline in 1 RTT");
                assert!(st.registered.get());
                assert_eq!(added.lock().unwrap().len(), 9);
                assert_eq!(registered.lock().unwrap().len(), 5);

                // Dropping guard without defuse() queues 1-RTT RemoveMatch onto st.spawned!
                drop(guard);
                let cleanup: Vec<_> = st.spawned.borrow_mut().drain(..).collect();
                assert_eq!(cleanup.len(), 1);
                for fut in cleanup {
                    fut.await;
                }
                assert_eq!(removed.lock().unwrap().len(), 9);
                let mut a_sorted = added.lock().unwrap().clone();
                let mut r_sorted = removed.lock().unwrap().clone();
                a_sorted.sort();
                r_sorted.sort();
                assert_eq!(a_sorted, r_sorted);
            });

            match select(testing, serving).await {
                Either::Left(((), _)) => {}
                Either::Right(_) => panic!("fake server exited early"),
            }
        });

        // 2. Partial AddMatch failure synchronously rolls back ONLY the 8 succeeded rules.
        zbus::block_on(async {
            let (ours, theirs) = UnixStream::pair().unwrap();
            let server = zbus::connection::Builder::unix_stream(theirs)
                .server(Guid::generate())
                .p2p()
                .build();
            let client = zbus::connection::Builder::unix_stream(ours)
                .p2p()
                .method_timeout(Duration::from_secs(2))
                .build();
            let (server, client) = join(server, client).await;
            let server = server.unwrap();
            let client = client.unwrap();

            let succeeded_rules: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
            let removed_rules: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
            let s_rules = succeeded_rules.clone();
            let r_rules = removed_rules.clone();

            let serving = std::pin::pin!(async move {
                let mut stream = MessageStream::from(&server);
                let mut add_count = 0usize;
                while let Some(Ok(call)) = stream.next().await {
                    if call.message_type() != Type::MethodCall {
                        continue;
                    }
                    let member = call
                        .header()
                        .member()
                        .map(|m| m.to_string())
                        .unwrap_or_default();
                    let rule: String = call.body().deserialize().unwrap();
                    match member.as_str() {
                        "AddMatch" => {
                            add_count += 1;
                            if add_count == 5 {
                                let err = Message::error(
                                    &call.header(),
                                    "org.freedesktop.DBus.Error.LimitsExceeded",
                                )
                                .build(&("quota exceeded",))
                                .unwrap();
                                let _ = server.send(&err).await;
                            } else {
                                s_rules.lock().unwrap().push(rule);
                                let ok = Message::method_return(&call.header()).build(&()).unwrap();
                                let _ = server.send(&ok).await;
                            }
                        }
                        "RemoveMatch" => {
                            r_rules.lock().unwrap().push(rule);
                            let ok = Message::method_return(&call.header()).build(&()).unwrap();
                            let _ = server.send(&ok).await;
                        }
                        _ => {}
                    }
                }
            });

            let testing = std::pin::pin!(async {
                let st = test_state(Arc::new(Shared::new_for_test()));
                let res = subscribe_rules(&st, &client, ":1.fail").await;
                assert!(res.is_err());
                // Synchronously rolled back without needing st.spawned!
                assert!(st.spawned.borrow().is_empty());
                let mut ok_sorted = succeeded_rules.lock().unwrap().clone();
                let mut rm_sorted = removed_rules.lock().unwrap().clone();
                ok_sorted.sort();
                rm_sorted.sort();
                assert_eq!(ok_sorted.len(), 8);
                assert_eq!(ok_sorted, rm_sorted);
            });

            match select(testing, serving).await {
                Either::Left(((), _)) => {}
                Either::Right(_) => panic!("fake server exited early"),
            }
        });
    }

    #[test]
    fn unwatch_supersede_app_gone_and_hints_clean_up_idle_apps_and_rules() {
        use std::os::unix::net::UnixStream;
        use std::sync::Mutex;
        use zbus::Guid;

        // 1. Bounded AppHints FIFO cap check.
        let mut hints = AppHints::default();
        for i in 0..(MAX_APP_HINTS + 50) {
            hints.insert(
                format!(":1.{i}"),
                AppHint {
                    name: format!("app-{i}"),
                    toolkit: String::new(),
                    transport: Transport::Bus,
                    p2p_failed: true,
                    primed: false,
                    actions_primed: false,
                    note_emitted: true,
                },
            );
        }
        assert_eq!(hints.map.len(), MAX_APP_HINTS);
        assert_eq!(hints.order.len(), MAX_APP_HINTS);
        assert!(hints.get(":1.0").is_none());
        assert!(hints.get(&format!(":1.{}", MAX_APP_HINTS + 49)).is_some());

        // 2. Sibling doc retention, supersede retention, last-doc idle cleanup -> RemoveMatch + AppHint,
        //    and app_gone while app is not yet in st.apps (mid-connect).
        zbus::block_on(async {
            let (ours, theirs) = UnixStream::pair().unwrap();
            let server = zbus::connection::Builder::unix_stream(theirs)
                .server(Guid::generate())
                .p2p()
                .build();
            let client = zbus::connection::Builder::unix_stream(ours)
                .p2p()
                .method_timeout(Duration::from_secs(2))
                .build();
            let (server, client) = join(server, client).await;
            let server = server.unwrap();
            let client = client.unwrap();

            let removed_count = Arc::new(std::sync::atomic::AtomicUsize::new(0));
            let removed_rules: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
            let rm_c = removed_count.clone();
            let rm_r = removed_rules.clone();

            let serving = std::pin::pin!(async move {
                let mut stream = MessageStream::from(&server);
                while let Some(Ok(call)) = stream.next().await {
                    if call.message_type() != Type::MethodCall {
                        continue;
                    }
                    let hdr = call.header();
                    let member = hdr.member().map(|m| m.as_str()).unwrap_or("");
                    if member == "RemoveMatch" {
                        let rule: String = call.body().deserialize().unwrap();
                        rm_r.lock().unwrap().push(rule);
                        rm_c.fetch_add(1, Ordering::SeqCst);
                    }
                    let ok = Message::method_return(&call.header()).build(&()).unwrap();
                    let _ = server.send(&ok).await;
                }
            });

            let testing = std::pin::pin!(async {
                let st = test_state(Arc::new(Shared::new_for_test()));
                let _ = st.install_bus(client.clone(), None);
                let rules = build_match_rules(":1.idle").unwrap();
                let app = Rc::new(App {
                    client: RefCell::new(Rc::new(Client::bus(client.clone(), ":1.idle"))),
                    name: "Chromium".into(),
                    toolkit: "Chromium".into(),
                    p2p_failed: Cell::new(true),
                    primed: Cell::new(false),
                    actions_primed: Cell::new(false),
                    match_rules: RefCell::new(rules.clone()),
                    note: RefCell::new(None), // already emitted
                });
                st.apps
                    .borrow_mut()
                    .insert(":1.idle".to_owned(), app.clone());

                let d1 = make_test_doc(":1.idle", "/doc1");
                let d2 = make_test_doc(":1.idle", "/doc2");
                {
                    let mut docs = st.docs.borrow_mut();
                    docs.insert((":1.idle".into(), "/doc1".into()), d1.clone());
                    docs.insert((":1.idle".into(), "/doc2".into()), d2.clone());
                }

                // Unwatch /doc1 -> sibling /doc2 keeps App alive and sends 0 RemoveMatch.
                st.unwatch(":1.idle", "/doc1");
                assert!(st.apps.borrow().contains_key(":1.idle"));
                assert!(st.spawned.borrow().is_empty());

                // Supersede /doc2 -> begin_render keeps App alive (Rc::ptr_eq) and 0 RemoveMatch.
                let (tx, _rx) = mpsc::channel();
                let d2_new = begin_render(
                    &st,
                    ":1.idle".into(),
                    "/doc2".into(),
                    2,
                    0,
                    Arc::new(AtomicBool::new(false)),
                    &tx,
                )
                .unwrap();
                st.drop_doc(&d2);
                assert!(Rc::ptr_eq(st.apps.borrow().get(":1.idle").unwrap(), &app));
                assert!(st.spawned.borrow().is_empty());

                // Unwatch last doc /doc2 -> App removed, AppHint saved, 9 RemoveMatch queued & sent!
                st.drop_doc(&d2_new);
                assert!(!st.apps.borrow().contains_key(":1.idle"));
                let hint = st
                    .app_hints
                    .borrow()
                    .get(":1.idle")
                    .cloned()
                    .expect("idle App must save AppHint");
                assert!(hint.p2p_failed && hint.note_emitted);
                assert_eq!(hint.toolkit, "Chromium");
                let cleanup: Vec<_> = st.spawned.borrow_mut().drain(..).collect();
                for fut in cleanup {
                    fut.await;
                }
                assert_eq!(removed_count.load(Ordering::SeqCst), 9);
                assert_eq!(removed_rules.lock().unwrap().len(), 9);

                // app_gone for a bus that is NOT yet in st.apps (mid-connect) still drops its doc,
                // emits "gone", and clears any cached AppHint!
                let pending_doc = make_test_doc(":1.idle", "/pending");
                st.docs
                    .borrow_mut()
                    .insert((":1.idle".into(), "/pending".into()), pending_doc.clone());
                st.app_gone(":1.idle");
                assert!(pending_doc.p.borrow().unwatched);
                assert!(st.docs_of(":1.idle").is_empty());
                assert!(st.app_hints.borrow().get(":1.idle").is_none());
                assert_eq!(st.shared.len_for_test(), 1);
            });

            match select(testing, serving).await {
                Either::Left(((), _)) => {}
                Either::Right(_) => panic!("fake server exited early"),
            }
        });
    }

    #[test]
    fn doc_url_and_parent_of_pipeline_concurrently_and_support_chromium_uri() {
        use std::os::unix::net::UnixStream;
        use zbus::{Guid, ObjectPath, Variant};

        zbus::block_on(async {
            let (ours, theirs) = UnixStream::pair().unwrap();
            let server = zbus::connection::Builder::unix_stream(theirs)
                .server(Guid::generate())
                .p2p()
                .build();
            let client = zbus::connection::Builder::unix_stream(ours)
                .p2p()
                .method_timeout(Duration::from_millis(600))
                .build();
            let (server, client) = join(server, client).await;
            let server = server.unwrap();
            let client = client.unwrap();

            let serving = std::pin::pin!(async move {
                let mut stream = MessageStream::from(&server);
                let mut held = Vec::new();
                let mut barrier_done = false;
                while let Some(Ok(call)) = stream.next().await {
                    if call.message_type() != Type::MethodCall {
                        continue;
                    }
                    let header = call.header();
                    let iface = header.interface().map(|i| i.as_str()).unwrap_or("");
                    let member = header.member().map(|m| m.as_str()).unwrap_or("");
                    let is_pre = (iface == IFACE_DOCUMENT && member == "GetAttributes")
                        || (member == "Get"
                            && call
                                .body()
                                .deserialize::<(String, String)>()
                                .is_ok_and(|(_, p)| p == "Parent"));
                    if !barrier_done && is_pre {
                        held.push(call);
                        if held.len() == 2 {
                            barrier_done = true;
                            for c in held.drain(..) {
                                let h = c.header();
                                let m = h.member().map(|m| m.as_str()).unwrap_or("");
                                let r = if m == "GetAttributes" {
                                    Message::method_return(&h)
                                        .build(&HashMap::from([("URI", "https://chromium.test/page")]))
                                        .unwrap()
                                } else {
                                    let parent = (FAKE_BUS, ObjectPath::try_from("/frame").unwrap());
                                    Message::method_return(&h)
                                        .build(&Variant::new(parent))
                                        .unwrap()
                                };
                                let _ = server.send(&r).await;
                            }
                        }
                        continue;
                    }
                    let r = match member {
                        "GetChildren" => Message::method_return(&header)
                            .build(&Vec::<(&str, ObjectPath<'_>)>::new())
                            .unwrap(),
                        "GetRole" => Message::method_return(&header)
                            .build(&ROLE_DOCUMENT_WEB)
                            .unwrap(),
                        "GetState" => Message::method_return(&header)
                            .build(&vec![0u32, 0])
                            .unwrap(),
                        "GetInterfaces" => Message::method_return(&header)
                            .build(&vec!["org.a11y.atspi.Accessible"])
                            .unwrap(),
                        "GetAttributes" => Message::method_return(&header)
                            .build(&HashMap::<&str, &str>::new())
                            .unwrap(),
                        "Get" => Message::method_return(&header)
                            .build(&Variant::new(""))
                            .unwrap(),
                        _ => Message::error(&header, "org.freedesktop.DBus.Error.UnknownMethod")
                            .build(&("no",))
                            .unwrap(),
                    };
                    let _ = server.send(&r).await;
                }
            });

            let testing = std::pin::pin!(async {
                let st = test_state(Arc::new(Shared::new_for_test()));
                st.registered.set(true);
                let app = Rc::new(App {
                    client: RefCell::new(Rc::new(Client::p2p(client, FAKE_BUS))),
                    name: "Chromium".into(),
                    toolkit: "Chromium".into(),
                    p2p_failed: Cell::new(false),
                    primed: Cell::new(false),
                    actions_primed: Cell::new(false),
                    match_rules: RefCell::new(Vec::new()),
                    note: RefCell::new(None),
                });
                st.apps.borrow_mut().insert(FAKE_BUS.into(), app);

                let (tx, rx) = mpsc::channel();
                render_task(
                    st.clone(),
                    FAKE_BUS.into(),
                    "/doc".into(),
                    1,
                    0,
                    Arc::new(AtomicBool::new(false)),
                    tx,
                )
                .await;
                let reply = rx.recv_timeout(Duration::from_secs(1)).unwrap();
                assert!(reply.stream.is_some(), "{}", reply.info);
                let info: Value = serde_json::from_str(&reply.info).unwrap();
                assert_eq!(info["docURL"], "https://chromium.test/page");
                let doc = st.doc(FAKE_BUS, "/doc").unwrap();
                assert_eq!(doc.frame.borrow().as_deref(), Some("/frame"));
            });

            match select(testing, serving).await {
                Either::Left(((), _)) => {}
                Either::Right(_) => panic!("fake server exited early"),
            }
        });
    }

    #[test]
    fn non_gecko_skips_prime_and_gecko_primes_with_fast_path_and_fast_bailout() {
        use std::os::unix::net::UnixStream;
        use std::sync::atomic::AtomicUsize;
        use zbus::{Guid, ObjectPath, Variant};

        const LINK_ROLE: u32 = 88; // "link"
        const FOCUSABLE_BIT: u32 = 1 << 11;

        #[derive(Clone, Copy)]
        enum Mode {
            NonGeckoEmptyAndZero,
            GeckoWarmsUp,
            GeckoGetTreeNActions,
            GeckoErrorsBailOut,
            GeckoGenuineZero,
        }

        let run_mode = |toolkit: &str, mode: Mode| -> (Duration, Value, bool, bool, usize, usize) {
            let attr_calls = Arc::new(AtomicUsize::new(0));
            let action_calls = Arc::new(AtomicUsize::new(0));
            let attr_c = attr_calls.clone();
            let act_c = action_calls.clone();

            let (ours, theirs) = UnixStream::pair().unwrap();
            let server = std::thread::spawn(move || {
                zbus::block_on(async move {
                    let Ok(conn) = zbus::connection::Builder::unix_stream(theirs)
                        .server(Guid::generate())
                        .p2p()
                        .build()
                        .await
                    else {
                        return;
                    };
                    let mut stream = MessageStream::from(&conn);
                    while let Some(Ok(call)) = stream.next().await {
                        if call.message_type() != Type::MethodCall {
                            continue;
                        }
                        let header = call.header();
                        let path = header.path().map(|p| p.as_str()).unwrap_or("");
                        let iface = header.interface().map(|i| i.as_str()).unwrap_or("");
                        let member = header.member().map(|m| m.as_str()).unwrap_or("");
                        let reply = match (iface, member, path) {
                            (IFACE_DOCUMENT, "GetAttributes", _) => Message::method_return(&header)
                                .build(&HashMap::from([("DocURL", "https://prime.test/")]))
                                .unwrap(),
                            (IFACE_ACCESSIBLE, "GetAttributes", "/doc") => {
                                let n = attr_c.fetch_add(1, Ordering::SeqCst);
                                match mode {
                                    Mode::GeckoErrorsBailOut => Message::error(
                                        &header,
                                        "org.freedesktop.DBus.Error.UnknownObject",
                                    )
                                    .build(&("gone",))
                                    .unwrap(),
                                    Mode::GeckoWarmsUp if n >= 2 => Message::method_return(&header)
                                        .build(&HashMap::from([("tag", "#document")]))
                                        .unwrap(),
                                    Mode::GeckoGetTreeNActions | Mode::GeckoGenuineZero => {
                                        Message::method_return(&header)
                                            .build(&HashMap::from([("tag", "#document")]))
                                            .unwrap()
                                    }
                                    _ => Message::method_return(&header)
                                        .build(&HashMap::<&str, &str>::new())
                                        .unwrap(),
                                }
                            }
                            (IFACE_ACCESSIBLE, "GetAttributes", _) => {
                                Message::method_return(&header)
                                    .build(&HashMap::<&str, &str>::new())
                                    .unwrap()
                            }
                            (IFACE_ACCESSIBLE, "GetChildren", "/doc") => {
                                let kids = vec![(FAKE_BUS, ObjectPath::try_from("/link").unwrap())];
                                Message::method_return(&header).build(&kids).unwrap()
                            }
                            (IFACE_ACCESSIBLE, "GetChildren", _) => Message::method_return(&header)
                                .build(&Vec::<(&str, ObjectPath<'_>)>::new())
                                .unwrap(),
                            (IFACE_ACCESSIBLE, "GetRole", "/doc") => Message::method_return(&header)
                                .build(&ROLE_DOCUMENT_WEB)
                                .unwrap(),
                            (IFACE_ACCESSIBLE, "GetRole", "/link") => {
                                Message::method_return(&header).build(&LINK_ROLE).unwrap()
                            }
                            (IFACE_ACCESSIBLE, "GetState", "/link") => {
                                Message::method_return(&header)
                                    .build(&vec![FOCUSABLE_BIT, 0u32])
                                    .unwrap()
                            }
                            (IFACE_ACCESSIBLE, "GetState", _) => Message::method_return(&header)
                                .build(&vec![0u32, 0u32])
                                .unwrap(),
                            (IFACE_ACCESSIBLE, "GetInterfaces", "/link") => {
                                Message::method_return(&header)
                                    .build(&vec![
                                        "org.a11y.atspi.Accessible",
                                        "org.a11y.atspi.Action",
                                    ])
                                    .unwrap()
                            }
                            (IFACE_ACCESSIBLE, "GetInterfaces", _) => {
                                Message::method_return(&header)
                                    .build(&vec!["org.a11y.atspi.Accessible"])
                                    .unwrap()
                            }
                            ("org.a11y.atspi.Collection", "GetMatches", "/link")
                                if matches!(mode, Mode::GeckoGetTreeNActions) =>
                            {
                                let m = vec![(FAKE_BUS, ObjectPath::try_from("/link").unwrap())];
                                Message::method_return(&header).build(&m).unwrap()
                            }
                            ("org.a11y.atspi.Collection", "GetTree", "/link")
                                if matches!(mode, Mode::GeckoGetTreeNActions) =>
                            {
                                let mut props: HashMap<&str, Variant<'_>> = HashMap::new();
                                props.insert("Name", Variant::new("Go"));
                                props.insert("Description", Variant::new(""));
                                props.insert("ChildCount", Variant::new(0i32));
                                props.insert("Action.NActions", Variant::new(1i32));
                                let tree =
                                    vec![((FAKE_BUS, ObjectPath::try_from("/link").unwrap()), props)];
                                Message::method_return(&header).build(&tree).unwrap()
                            }
                            (IFACE_PROPERTIES, "Get", _) => {
                                let (p_iface, prop): (String, String) =
                                    call.body().deserialize().unwrap();
                                match (p_iface.as_str(), prop.as_str()) {
                                    (IFACE_ACTION, "NActions") => {
                                        let n = act_c.fetch_add(1, Ordering::SeqCst);
                                        match mode {
                                            Mode::GeckoErrorsBailOut => Message::error(
                                                &header,
                                                "org.freedesktop.DBus.Error.UnknownMethod",
                                            )
                                            .build(&("no action",))
                                            .unwrap(),
                                            Mode::GeckoWarmsUp if n >= 2 => {
                                                Message::method_return(&header)
                                                    .build(&Variant::new(1i32))
                                                    .unwrap()
                                            }
                                            _ => Message::method_return(&header)
                                                .build(&Variant::new(0i32))
                                                .unwrap(),
                                        }
                                    }
                                    (_, "Name") if path == "/link" => {
                                        Message::method_return(&header)
                                            .build(&Variant::new("Go"))
                                            .unwrap()
                                    }
                                    (_, "Name" | "Description") => Message::method_return(&header)
                                        .build(&Variant::new(""))
                                        .unwrap(),
                                    _ => Message::error(
                                        &header,
                                        "org.freedesktop.DBus.Error.UnknownMethod",
                                    )
                                    .build(&("unsupported",))
                                    .unwrap(),
                                }
                            }
                            _ => Message::error(&header, "org.freedesktop.DBus.Error.UnknownMethod")
                                .build(&("unsupported",))
                                .unwrap(),
                        };
                        let _ = conn.send(&reply).await;
                    }
                });
            });

            let client_conn = zbus::block_on(async move {
                zbus::connection::Builder::unix_stream(ours)
                    .p2p()
                    .method_timeout(Duration::from_secs(2))
                    .build()
                    .await
                    .unwrap()
            });
            let st = test_state(Arc::new(Shared::new_for_test()));
            st.registered.set(true);
            let app = Rc::new(App {
                client: RefCell::new(Rc::new(Client::p2p(client_conn.clone(), FAKE_BUS))),
                name: toolkit.to_owned(),
                toolkit: toolkit.to_owned(),
                p2p_failed: Cell::new(false),
                primed: Cell::new(false),
                actions_primed: Cell::new(false),
                match_rules: RefCell::new(Vec::new()),
                note: RefCell::new(None),
            });
            st.apps.borrow_mut().insert(FAKE_BUS.into(), app.clone());

            let t0 = Instant::now();
            let (tx, rx) = mpsc::channel();
            zbus::block_on(render_task(
                st.clone(),
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                0,
                Arc::new(AtomicBool::new(false)),
                tx,
            ));
            let elapsed = t0.elapsed();
            let reply = rx.recv_timeout(Duration::from_secs(2)).unwrap();
            assert!(reply.stream.is_some(), "{}", reply.info);
            let info: Value = serde_json::from_str(&reply.info).unwrap();

            let _ = zbus::block_on(client_conn.close());
            let _ = server.join();
            (
                elapsed,
                info,
                app.primed.get(),
                app.actions_primed.get(),
                attr_calls.load(Ordering::SeqCst),
                action_calls.load(Ordering::SeqCst),
            )
        };

        // 1. Non-Gecko toolkits (Chromium, WebKitGTK, empty) skip BOTH prime() and prime_actions().
        for tk in ["Chromium", "WebKitGTK", ""] {
            let (elapsed, info, primed, actions_primed, _, act_calls) =
                run_mode(tk, Mode::NonGeckoEmptyAndZero);
            assert!(
                elapsed < Duration::from_millis(250),
                "non-Gecko {tk:?} must not stall: {elapsed:?}"
            );
            assert!(info.get("primeCalls").is_none(), "{info}");
            assert!(!primed && !actions_primed);
            assert_eq!(act_calls, 0, "non-Gecko {tk:?} must issue 0 NActions RPCs");
        }

        // 2. Gecko warms up attributes (3 calls) and actions (3 calls) fast via 10ms ramp.
        let (elapsed, info, primed, actions_primed, _, act_calls) =
            run_mode("Gecko", Mode::GeckoWarmsUp);
        assert!(elapsed < Duration::from_millis(300), "Gecko warm-up took {elapsed:?}");
        assert_eq!(info["primeCalls"], 3, "{info}");
        assert!(primed && actions_primed);
        assert_eq!(act_calls, 3);

        // 3. Gecko GetTree already returned Action.NActions = 1 -> 0 extra prime_actions RPCs!
        let (elapsed, _, primed, actions_primed, _, act_calls) =
            run_mode("Gecko", Mode::GeckoGetTreeNActions);
        assert!(elapsed < Duration::from_millis(250), "{elapsed:?}");
        assert!(primed && actions_primed);
        assert_eq!(act_calls, 0, "GetTree n_actions > 0 must take 0-RPC fast path");

        // 4. Gecko errors bail out immediately with 0 sleep loops, leaving actions_primed = false.
        let (elapsed, info, _, actions_primed, _, act_calls) =
            run_mode("Gecko", Mode::GeckoErrorsBailOut);
        assert!(elapsed < Duration::from_millis(250), "error bail-out took {elapsed:?}");
        assert_eq!(info["primeCalls"], 1, "{info}");
        assert!(!actions_primed, "error must leave actions_primed false for retry");
        assert_eq!(act_calls, 1);

        // 5. Gecko link genuinely answering Ok(0) forever bounds wait (~450ms) and sets actions_primed = true.
        let (elapsed, _, primed, actions_primed, _, act_calls) =
            run_mode("Gecko", Mode::GeckoGenuineZero);
        assert!(
            elapsed < Duration::from_millis(900),
            "bounded 0-action wait took {elapsed:?}"
        );
        assert!(primed && actions_primed);
        assert_eq!(act_calls, ACTION_PRIME_DELAYS_MS.len() + 1);

        // 6. Unwatching mid-prime aborts immediately via or_cancel (< 250ms, well below ~950ms ceiling).
        {
            let (ours, theirs) = UnixStream::pair().unwrap();
            let server = std::thread::spawn(move || {
                zbus::block_on(async move {
                    let Ok(conn) = zbus::connection::Builder::unix_stream(theirs)
                        .server(Guid::generate())
                        .p2p()
                        .build()
                        .await
                    else {
                        return;
                    };
                    let mut stream = MessageStream::from(&conn);
                    while let Some(Ok(call)) = stream.next().await {
                        if call.message_type() != Type::MethodCall {
                            continue;
                        }
                        let ok = Message::method_return(&call.header())
                            .build(&HashMap::<&str, &str>::new())
                            .unwrap();
                        let _ = conn.send(&ok).await;
                    }
                });
            });
            let client_conn = zbus::block_on(async move {
                zbus::connection::Builder::unix_stream(ours)
                    .p2p()
                    .method_timeout(Duration::from_secs(2))
                    .build()
                    .await
                    .unwrap()
            });
            let st = test_state(Arc::new(Shared::new_for_test()));
            st.registered.set(true);
            let app = Rc::new(App {
                client: RefCell::new(Rc::new(Client::p2p(client_conn.clone(), FAKE_BUS))),
                name: "Firefox".into(),
                toolkit: "Gecko".into(),
                p2p_failed: Cell::new(false),
                primed: Cell::new(false),
                actions_primed: Cell::new(false),
                match_rules: RefCell::new(Vec::new()),
                note: RefCell::new(None),
            });
            st.apps.borrow_mut().insert(FAKE_BUS.into(), app.clone());

            let (tx, rx) = mpsc::channel();
            let t0 = Instant::now();
            zbus::block_on(async {
                let render = render_task(
                    st.clone(),
                    FAKE_BUS.into(),
                    "/doc".into(),
                    1,
                    0,
                    Arc::new(AtomicBool::new(false)),
                    tx,
                );
                let cancel = async {
                    time::sleep(Duration::from_millis(30)).unwrap().await;
                    st.unwatch(FAKE_BUS, "/doc");
                };
                join(render, cancel).await;
            });
            let elapsed = t0.elapsed();
            let reply = rx.recv_timeout(Duration::from_secs(1)).unwrap();
            assert!(reply.stream.is_none());
            let info: Value = serde_json::from_str(&reply.info).unwrap();
            assert_eq!(info["error"], "unwatched", "{info}");
            assert!(
                elapsed < Duration::from_millis(300),
                "mid-prime unwatch took {elapsed:?}"
            );
            assert!(!app.primed.get());
            let _ = zbus::block_on(client_conn.close());
            let _ = server.join();
        }
    }

    #[test]
    fn render_update_supersede_and_unwatch_evict_doc_scoped_named_entries() {
        use std::os::unix::net::UnixStream;
        use std::sync::Mutex;
        use zbus::{Guid, ObjectPath, Variant};

        let _guard = crate::lock_recover(&crate::GLOBAL_FFI_TEST_LOCK);
        crate::named::clear();

        let doc_a = "/org/a11y/webkit/doc_a_uuid";
        let child_a1 = "/org/a11y/webkit/child_a1_uuid";
        let child_a2 = "/org/a11y/webkit/child_a2_uuid";
        let child_a3 = "/org/a11y/webkit/child_a3_uuid";
        let doc_b = "/org/a11y/webkit/doc_b_uuid";
        let child_b1 = "/org/a11y/webkit/child_b1_uuid";

        let children_a: Arc<Mutex<Vec<String>>> =
            Arc::new(Mutex::new(vec![child_a1.into(), child_a2.into()]));
        let kids_a = children_a.clone();

        let (ours, theirs) = UnixStream::pair().unwrap();
        let server = std::thread::spawn(move || {
            zbus::block_on(async move {
                let Ok(conn) = zbus::connection::Builder::unix_stream(theirs)
                    .server(Guid::generate())
                    .p2p()
                    .build()
                    .await
                else {
                    return;
                };
                let mut stream = MessageStream::from(&conn);
                while let Some(Ok(call)) = stream.next().await {
                    if call.message_type() != Type::MethodCall {
                        continue;
                    }
                    let header = call.header();
                    let path = header.path().map(|p| p.as_str()).unwrap_or("");
                    let iface = header.interface().map(|i| i.as_str()).unwrap_or("");
                    let member = header.member().map(|m| m.as_str()).unwrap_or("");
                    let reply = match (iface, member, path) {
                        (IFACE_DOCUMENT, "GetAttributes", _) => Message::method_return(&header)
                            .build(&HashMap::from([("DocURL", "https://webkit.test/")]))
                            .unwrap(),
                        (IFACE_ACCESSIBLE, "GetChildren", p) if p == doc_a => {
                            let list = kids_a.lock().unwrap();
                            let kids: Vec<(&str, ObjectPath<'_>)> = list
                                .iter()
                                .map(|k| (FAKE_BUS, ObjectPath::try_from(k.as_str()).unwrap()))
                                .collect();
                            Message::method_return(&header).build(&kids).unwrap()
                        }
                        (IFACE_ACCESSIBLE, "GetChildren", p) if p == doc_b => {
                            let kids = vec![(FAKE_BUS, ObjectPath::try_from(child_b1).unwrap())];
                            Message::method_return(&header).build(&kids).unwrap()
                        }
                        (IFACE_ACCESSIBLE, "GetChildren", _) => Message::method_return(&header)
                            .build(&Vec::<(&str, ObjectPath<'_>)>::new())
                            .unwrap(),
                        (IFACE_ACCESSIBLE, "GetRole", p) if p == doc_a || p == doc_b => {
                            Message::method_return(&header)
                                .build(&ROLE_DOCUMENT_WEB)
                                .unwrap()
                        }
                        (IFACE_ACCESSIBLE, "GetRole", _) => Message::method_return(&header)
                            .build(&ROLE_PARAGRAPH)
                            .unwrap(),
                        (IFACE_ACCESSIBLE, "GetState", _) => Message::method_return(&header)
                            .build(&vec![(1u32 << 30) | (1u32 << 8) | (1u32 << 24), 0u32])
                            .unwrap(),
                        (IFACE_ACCESSIBLE, "GetInterfaces", _) => Message::method_return(&header)
                            .build(&vec!["org.a11y.atspi.Accessible", "org.a11y.atspi.Text"])
                            .unwrap(),
                        (IFACE_ACCESSIBLE, "GetAttributes", _) => Message::method_return(&header)
                            .build(&HashMap::<&str, &str>::new())
                            .unwrap(),
                        ("org.a11y.atspi.Text", "GetText", p) if p == doc_a => {
                            let count = kids_a.lock().unwrap().len();
                            Message::method_return(&header)
                                .build(&"\u{fffc}".repeat(count))
                                .unwrap()
                        }
                        ("org.a11y.atspi.Text", "GetText", p) if p == doc_b => {
                            Message::method_return(&header).build(&"\u{fffc}").unwrap()
                        }
                        ("org.a11y.atspi.Text", "GetText", _) => {
                            Message::method_return(&header).build(&"hello").unwrap()
                        }
                        (IFACE_PROPERTIES, "Get", _) => {
                            let (_, prop): (String, String) = call.body().deserialize().unwrap();
                            match prop.as_str() {
                                "Name" | "Description" => Message::method_return(&header)
                                    .build(&Variant::new(""))
                                    .unwrap(),
                                _ => Message::error(
                                    &header,
                                    "org.freedesktop.DBus.Error.UnknownMethod",
                                )
                                .build(&("no",))
                                .unwrap(),
                            }
                        }
                        _ => Message::error(&header, "org.freedesktop.DBus.Error.UnknownMethod")
                            .build(&("no",))
                            .unwrap(),
                    };
                    let _ = conn.send(&reply).await;
                }
            });
        });

        let client_conn = zbus::block_on(async move {
            zbus::connection::Builder::unix_stream(ours)
                .p2p()
                .method_timeout(Duration::from_secs(2))
                .build()
                .await
                .unwrap()
        });
        let st = test_state(Arc::new(Shared::new_for_test()));
        st.registered.set(true);
        let app = Rc::new(App {
            client: RefCell::new(Rc::new(Client::p2p(client_conn.clone(), FAKE_BUS))),
            name: "WebKit".into(),
            toolkit: "WebKitGTK".into(),
            p2p_failed: Cell::new(false),
            primed: Cell::new(false),
            actions_primed: Cell::new(false),
            match_rules: RefCell::new(Vec::new()),
            note: RefCell::new(None),
        });
        st.apps.borrow_mut().insert(FAKE_BUS.into(), app);

        zbus::block_on(async {
            // 1. Render Doc A (child_a1, child_a2) and Doc B (child_b1).
            for (doc, handle) in [(doc_a, 1), (doc_b, 2)] {
                let (tx, rx) = mpsc::channel();
                render_task(
                    st.clone(),
                    FAKE_BUS.into(),
                    doc.into(),
                    handle,
                    0,
                    Arc::new(AtomicBool::new(false)),
                    tx,
                )
                .await;
                let r = rx.recv_timeout(Duration::from_secs(2)).unwrap();
                assert!(r.stream.is_some(), "{}", r.info);
            }
            let id_doc_a = crate::named::id(doc_a);
            let id_a1 = crate::named::id(child_a1);
            let id_a2 = crate::named::id(child_a2);
            let id_doc_b = crate::named::id(doc_b);
            let id_b1 = crate::named::id(child_b1);
            assert_eq!(crate::named::path(id_a1).as_deref(), Some(child_a1));
            assert_eq!(crate::named::path(id_a2).as_deref(), Some(child_a2));
            assert_eq!(crate::named::path(id_b1).as_deref(), Some(child_b1));

            // 2. Partial update on Doc A removes child_a2 -> child_a2 evicted, child_a1 survives.
            *children_a.lock().unwrap() = vec![child_a1.into()];
            let da = st.doc(FAKE_BUS, doc_a).unwrap();
            da.p.borrow_mut().invalid.insert(doc_a.into());
            update_task(st.clone(), da).await;
            assert_eq!(crate::named::path(id_a1).as_deref(), Some(child_a1));
            assert_eq!(crate::named::path(id_a2), None, "removed UUID child must be evicted");

            // 3. Superseding render on Doc A switches [child_a1] -> [child_a1, child_a3]:
            //    child_a1 keeps the EXACT same ID, child_a3 gets a fresh ID.
            *children_a.lock().unwrap() = vec![child_a1.into(), child_a3.into()];
            let (tx, rx) = mpsc::channel();
            render_task(
                st.clone(),
                FAKE_BUS.into(),
                doc_a.into(),
                1,
                0,
                Arc::new(AtomicBool::new(false)),
                tx,
            )
            .await;
            assert!(rx.recv_timeout(Duration::from_secs(2)).unwrap().stream.is_some());
            assert_eq!(crate::named::id(child_a1), id_a1, "shared UUID must keep stable ID");
            let id_a3 = crate::named::id(child_a3);
            assert_eq!(crate::named::path(id_a3).as_deref(), Some(child_a3));

            // 4. Unwatch Doc A -> all Doc A UUIDs evicted while sibling Doc B UUIDs stay live!
            st.unwatch(FAKE_BUS, doc_a);
            assert_eq!(crate::named::path(id_doc_a), None);
            assert_eq!(crate::named::path(id_a1), None);
            assert_eq!(crate::named::path(id_a3), None);
            assert_eq!(crate::named::path(id_doc_b).as_deref(), Some(doc_b));
            assert_eq!(crate::named::path(id_b1).as_deref(), Some(child_b1));

            // 5. app_gone -> sibling Doc B UUIDs evicted too!
            st.app_gone(FAKE_BUS);
            assert_eq!(crate::named::path(id_doc_b), None);
            assert_eq!(crate::named::path(id_b1), None);
        });

        let _ = zbus::block_on(client_conn.close());
        let _ = server.join();
        crate::named::clear();
    }

    #[test]
    fn merge_keeps_reparented_children_when_former_parent_updates() {
        let mut objs = HashMap::new();
        objs.insert(
            "/doc".into(),
            Obj {
                children: vec!["/old_parent".into(), "/new_parent".into()],
                ..Default::default()
            },
        );
        objs.insert(
            "/old_parent".into(),
            Obj {
                parent: Some("/doc".into()),
                // Still lists `/moved` as an old child before `/old_parent` itself merges.
                children: vec!["/moved".into(), "/gone".into()],
                ..Default::default()
            },
        );
        objs.insert(
            "/new_parent".into(),
            Obj {
                parent: Some("/doc".into()),
                children: vec!["/moved".into()],
                ..Default::default()
            },
        );
        objs.insert(
            "/moved".into(),
            Obj {
                parent: Some("/new_parent".into()),
                children: vec!["/moved_leaf".into()],
                ..Default::default()
            },
        );
        objs.insert(
            "/moved_leaf".into(),
            Obj {
                parent: Some("/moved".into()),
                ..Default::default()
            },
        );
        objs.insert(
            "/gone".into(),
            Obj {
                parent: Some("/old_parent".into()),
                ..Default::default()
            },
        );

        let mut found = HashMap::new();
        found.insert(
            "/old_parent".into(),
            Obj {
                children: Vec::new(),
                ..Default::default()
            },
        );

        merge(&mut objs, found, &["/old_parent".into()], &HashSet::new());

        assert!(!objs.contains_key("/gone"), "unreparented old child must be evicted");
        assert!(objs.contains_key("/moved"), "reparented child must survive old parent merge");
        assert!(
            objs.contains_key("/moved_leaf"),
            "descendants of reparented child must survive old parent merge"
        );
        assert_eq!(
            objs.get("/moved").and_then(|o| o.parent.as_deref()),
            Some("/new_parent")
        );
    }

    #[test]
    fn plan_reconcile_detects_removals_add_runs_and_reorders() {
        let mut objs = HashMap::new();
        objs.insert(
            "/doc".into(),
            Obj {
                children: vec!["/box".into(), "/footer".into()],
                ..Default::default()
            },
        );
        objs.insert(
            "/box".into(),
            Obj {
                parent: Some("/doc".into()),
                children: vec!["/tab_a".into()],
                ..Default::default()
            },
        );
        objs.insert(
            "/tab_a".into(),
            Obj {
                parent: Some("/box".into()),
                children: vec!["/tab_a_h2".into()],
                ..Default::default()
            },
        );
        objs.insert(
            "/tab_a_h2".into(),
            Obj {
                parent: Some("/tab_a".into()),
                ..Default::default()
            },
        );
        objs.insert(
            "/footer".into(),
            Obj {
                parent: Some("/doc".into()),
                ..Default::default()
            },
        );

        // Identical live tree produces an empty plan.
        let unchanged = vec![
            "/box".into(),
            "/tab_a".into(),
            "/tab_a_h2".into(),
            "/footer".into(),
        ];
        assert!(plan_reconcile(&objs, "/doc", &unchanged).is_empty());

        // Tab swap: `/tab_a` and `/tab_a_h2` vanish while `/tab_b` and `/tab_b_h2` appear.
        let swapped = vec![
            "/box".into(),
            "/tab_b".into(),
            "/tab_b_h2".into(),
            "/footer".into(),
        ];
        let plan = plan_reconcile(&objs, "/doc", &swapped);
        assert_eq!(plan.invalid, HashSet::from(["/box".to_owned()]));
        assert_eq!(plan.add_runs.len(), 1);
        assert_eq!(plan.add_runs[0].start, 1);
        assert_eq!(plan.add_runs[0].end, 2);
        assert_eq!(plan.add_runs[0].prev_known.as_deref(), Some("/box"));
        assert_eq!(plan.add_runs[0].next_known.as_deref(), Some("/footer"));
        assert!(plan.reorder_check.is_none());

        // Pure reorder of siblings with identical path set.
        let reordered = vec![
            "/footer".into(),
            "/box".into(),
            "/tab_a".into(),
            "/tab_a_h2".into(),
        ];
        let plan = plan_reconcile(&objs, "/doc", &reordered);
        assert!(plan.invalid.is_empty());
        assert!(plan.add_runs.is_empty());
        assert_eq!(
            plan.reorder_check,
            Some(("/box".to_owned(), "/footer".to_owned()))
        );

        // LCA of nodes in different branches resolves to `/doc`, same branch to `/box`.
        assert_eq!(
            lca_in_objs(&objs, Some("/tab_a_h2"), Some("/footer"), "/doc"),
            "/doc"
        );
        assert_eq!(
            lca_in_objs(&objs, Some("/tab_a_h2"), Some("/box"), "/doc"),
            "/box"
        );
    }

    #[test]
    fn reconcile_task_recovers_silent_chromium_dom_swap_and_deduplicates() {
        use std::os::unix::net::UnixStream;
        use std::sync::Mutex;
        use zbus::{Message, ObjectPath, Variant};

        #[derive(Clone)]
        struct Tree {
            children: HashMap<String, Vec<String>>,
            parents: HashMap<String, String>,
            texts: HashMap<String, String>,
            live: Vec<String>,
        }

        let initial = Tree {
            children: HashMap::from([
                ("/doc".into(), vec!["/box".into()]),
                ("/box".into(), vec!["/h_old".into()]),
                ("/h_old".into(), Vec::new()),
            ]),
            parents: HashMap::from([
                ("/box".into(), "/doc".into()),
                ("/h_old".into(), "/box".into()),
            ]),
            texts: HashMap::from([
                ("/doc".into(), "\u{fffc}".into()),
                ("/box".into(), "\u{fffc}".into()),
                ("/h_old".into(), "Old tab".into()),
            ]),
            live: vec!["/box".into(), "/h_old".into()],
        };
        let tree = Arc::new(Mutex::new(initial));
        let tree_srv = tree.clone();
        let (ours, theirs) = UnixStream::pair().unwrap();

        let server = std::thread::spawn(move || {
            zbus::block_on(async move {
                let conn = zbus::connection::Builder::unix_stream(theirs)
                    .p2p()
                    .server(zbus::Guid::generate())
                    .build()
                    .await
                    .unwrap();
                let mut stream = zbus::MessageStream::from(&conn);
                while let Some(Ok(call)) = stream.next().await {
                    let header = call.header();
                    if header.message_type() != zbus::message::Type::MethodCall {
                        continue;
                    }
                    let iface = header.interface().map(|s| s.as_str()).unwrap_or("");
                    let member = header.member().map(|s| s.as_str()).unwrap_or("");
                    let path = header.path().map(|s| s.as_str()).unwrap_or("");
                    let snap = tree_srv.lock().unwrap().clone();
                    let reply = match (iface, member, path) {
                        (IFACE_COLLECTION, "GetMatches", "/doc") => {
                            let refs: Vec<(&str, ObjectPath<'_>)> = snap
                                .live
                                .iter()
                                .map(|p| (FAKE_BUS, ObjectPath::try_from(p.as_str()).unwrap()))
                                .collect();
                            Message::method_return(&header).build(&refs).unwrap()
                        }
                        (IFACE_ACCESSIBLE, "GetChildren", p) => {
                            let kids: Vec<(&str, ObjectPath<'_>)> = snap
                                .children
                                .get(p)
                                .into_iter()
                                .flatten()
                                .map(|k| (FAKE_BUS, ObjectPath::try_from(k.as_str()).unwrap()))
                                .collect();
                            Message::method_return(&header).build(&kids).unwrap()
                        }
                        (IFACE_ACCESSIBLE, "GetRole", "/doc") => {
                            Message::method_return(&header)
                                .build(&ROLE_DOCUMENT_WEB)
                                .unwrap()
                        }
                        (IFACE_ACCESSIBLE, "GetRole", _) => {
                            Message::method_return(&header)
                                .build(&ROLE_PARAGRAPH)
                                .unwrap()
                        }
                        (IFACE_ACCESSIBLE, "GetState", _) => Message::method_return(&header)
                            .build(&vec![(1u32 << 30) | (1u32 << 8) | (1u32 << 24), 0u32])
                            .unwrap(),
                        (IFACE_ACCESSIBLE, "GetInterfaces", _) => Message::method_return(&header)
                            .build(&vec!["org.a11y.atspi.Accessible", "org.a11y.atspi.Text"])
                            .unwrap(),
                        (IFACE_ACCESSIBLE, "GetAttributes", _) => Message::method_return(&header)
                            .build(&HashMap::<&str, &str>::new())
                            .unwrap(),
                        (IFACE_DOCUMENT, "GetAttributes", "/doc") => {
                            Message::method_return(&header)
                                .build(&HashMap::from([("DocURL", "https://example.test/tabs")]))
                                .unwrap()
                        }
                        ("org.a11y.atspi.Text", "GetText", p) => {
                            let text = snap.texts.get(p).map(|s| s.as_str()).unwrap_or("");
                            Message::method_return(&header).build(&text).unwrap()
                        }
                        (IFACE_PROPERTIES, "Get", p) => {
                            let (_, prop): (String, String) = call.body().deserialize().unwrap();
                            match prop.as_str() {
                                "Name" | "Description" => Message::method_return(&header)
                                    .build(&Variant::new(""))
                                    .unwrap(),
                                "Parent" => {
                                    if let Some(parent) = snap.parents.get(p) {
                                        let r = (
                                            FAKE_BUS,
                                            ObjectPath::try_from(parent.as_str()).unwrap(),
                                        );
                                        Message::method_return(&header)
                                            .build(&Variant::new(r))
                                            .unwrap()
                                    } else {
                                        let r = ("", ObjectPath::try_from("/org/a11y/atspi/null").unwrap());
                                        Message::method_return(&header)
                                            .build(&Variant::new(r))
                                            .unwrap()
                                    }
                                }
                                _ => Message::error(
                                    &header,
                                    "org.freedesktop.DBus.Error.UnknownMethod",
                                )
                                .build(&("no",))
                                .unwrap(),
                            }
                        }
                        _ => Message::error(&header, "org.freedesktop.DBus.Error.UnknownMethod")
                            .build(&("no",))
                            .unwrap(),
                    };
                    let _ = conn.send(&reply).await;
                }
            });
        });

        let client_conn = zbus::block_on(async move {
            zbus::connection::Builder::unix_stream(ours)
                .p2p()
                .method_timeout(Duration::from_secs(2))
                .build()
                .await
                .unwrap()
        });
        let st = test_state(Arc::new(Shared::new_for_test()));
        st.registered.set(true);
        let app = Rc::new(App {
            client: RefCell::new(Rc::new(Client::p2p(client_conn.clone(), FAKE_BUS))),
            name: "Chromium".into(),
            toolkit: "Chromium".into(),
            p2p_failed: Cell::new(false),
            primed: Cell::new(true),
            actions_primed: Cell::new(true),
            match_rules: RefCell::new(Vec::new()),
            note: RefCell::new(None),
        });
        st.apps.borrow_mut().insert(FAKE_BUS.into(), app);

        zbus::block_on(async {
            // 1. Initial render captures `/h_old` ("Old tab").
            let (tx, rx) = mpsc::channel();
            render_task(
                st.clone(),
                FAKE_BUS.into(),
                "/doc".into(),
                1,
                2,
                Arc::new(AtomicBool::new(false)),
                tx,
            )
            .await;
            let initial_render = rx.recv_timeout(Duration::from_secs(2)).unwrap();
            let initial_text = String::from_utf16_lossy(initial_render.stream.as_ref().unwrap());
            assert!(initial_text.contains("Old tab"), "{initial_text}");

            // 2. Silently swap DOM so `/box` gains `/h_new` AND `/doc` gains `/after_box` in one
            //    contiguous unknown run (zero ChildrenChanged signals emitted!).
            {
                let mut t = tree.lock().unwrap();
                t.children = HashMap::from([
                    ("/doc".into(), vec!["/box".into(), "/after_box".into()]),
                    ("/box".into(), vec!["/h_new".into()]),
                    ("/h_new".into(), Vec::new()),
                    ("/after_box".into(), Vec::new()),
                ]);
                t.parents = HashMap::from([
                    ("/box".into(), "/doc".into()),
                    ("/h_new".into(), "/box".into()),
                    ("/after_box".into(), "/doc".into()),
                ]);
                t.texts = HashMap::from([
                    ("/doc".into(), "\u{fffc}\u{fffc}".into()),
                    ("/box".into(), "\u{fffc}".into()),
                    ("/h_new".into(), "New tab".into()),
                    ("/after_box".into(), "Extra banner".into()),
                ]);
                t.live = vec!["/box".into(), "/h_new".into(), "/after_box".into()];
            }

            let d = st.doc(FAKE_BUS, "/doc").unwrap();
            reconcile_task(st.clone(), d.clone()).await;
            let invalid_after = d.p.borrow().invalid.clone();
            assert!(
                invalid_after.contains("/box") && invalid_after.contains("/doc"),
                "both nested ancestor `/box` and outer ancestor `/doc` must be invalidated: {invalid_after:?}"
            );

            // Running update_task now renders BOTH `/h_new` and `/after_box` cleanly.
            update_task(st.clone(), d.clone()).await;
            let objs = d.objs.borrow();
            assert!(objs.contains_key("/h_new"));
            assert!(objs.contains_key("/after_box"));
            assert!(!objs.contains_key("/h_old"));
            drop(objs);

            // 3. Reconciling again when live matches cached clears the fingerprint and does not invalidate.
            reconcile_task(st.clone(), d.clone()).await;
            assert!(d.p.borrow().invalid.is_empty());
            assert_eq!(d.p.borrow().last_reconcile_fingerprint, None);

            // Drain the incremental batch emitted by step 2 before checking step 4's resync batch.
            while st.shared.pop_for_test().is_some() {}

            // 4. Request::Resync triggers full_rewalk and emits a `"resync"` batch.
            let mut tasks = FuturesUnordered::new();
            assert!(dispatch_request(
                &st,
                &mut tasks,
                Request::Resync {
                    bus: FAKE_BUS.into(),
                    doc: "/doc".into(),
                }
            ));
            assert!(d.p.borrow().resync);
            update_task(st.clone(), d.clone()).await;
            let (stream, info) = st.shared.pop_for_test().unwrap();
            assert!(info.contains("\"resync\""), "{info}");
            assert!(stream.is_some());
        });

        let _ = zbus::block_on(client_conn.close());
        let _ = server.join();
    }
}
