//! The virtual buffer's renderer: walks a web document over a peer-to-peer connection to its
//! application, writes it as the render stream libnvdaVbuf builds NVDA's buffer storage from, and
//! then watches it, writing each change as an update to that buffer. render.rs describes the stream.
//!
//! It is loaded into NVDA's process and called through ctypes, which releases the GIL; nothing here
//! touches Python. All the work happens on one thread of the engine's own, which the first render
//! starts; the functions below hand it requests and take what it produced.

#[allow(dead_code)]
#[rustfmt::skip]
mod tables;

mod chromium;
mod engine;
mod named;
mod render;
mod walk;

use std::collections::VecDeque;
use std::ffi::{CStr, CString, c_char};
use std::sync::atomic::{AtomicBool, AtomicU8, AtomicU64, Ordering};
use std::sync::{
    Arc, Condvar, LazyLock, Mutex, MutexGuard, PoisonError, WaitTimeoutResult, mpsc,
};
use std::task::{Context, Poll};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use futures_util::task::AtomicWaker;

/// Batches nobody has taken are dropped beyond this many, oldest first: without a reader they only
/// grow.
const MAX_QUEUED_BATCHES: usize = 4096;
const RENDER_FLAGS_KNOWN: u32 = 3;
/// The engine's thread recurses once for each level of a document's nesting, down to
/// render::MAX_DEPTH: under a kilobyte a level in a release build, over eight in a debug one. An
/// overflow takes NVDA's whole process down, and only the pages touched are ever committed.
pub(crate) const ENGINE_STACK: usize = 32 << 20;
/// Upper bound on how long bre_vbuf_render waits for the engine thread. Strictly larger than
/// engine::MAX_WALK_TIME so a slow legitimate walk hits Walk's own truncation rather than timing
/// out at the FFI boundary.
const RENDER_TIMEOUT: Duration = Duration::from_secs(engine::MAX_WALK_TIME.as_secs() + 15);
const RENDER_POLL_SLICE: Duration = Duration::from_millis(250);
/// Upper bound on how long bre_vbuf_shutdown waits for the engine thread to exit before detaching.
const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(2);

pub(crate) fn lock_recover<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

fn wait_timeout_recover<'a, T>(
    cv: &Condvar,
    guard: MutexGuard<'a, T>,
    dur: Duration,
) -> (MutexGuard<'a, T>, WaitTimeoutResult) {
    cv.wait_timeout(guard, dur)
        .unwrap_or_else(PoisonError::into_inner)
}

fn ffi_guard<T>(fallback: impl FnOnce() -> T, f: impl FnOnce() -> T) -> T {
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(f)) {
        Ok(val) => val,
        Err(_) => fallback(),
    }
}

pub(crate) enum Request {
    Render {
        bus: String,
        doc: String,
        handle: i32,
        flags: u32,
        cancel: Arc<AtomicBool>,
        reply: mpsc::Sender<RenderReply>,
    },
    Unwatch {
        bus: String,
        doc: String,
    },
    Reconcile {
        bus: String,
        doc: String,
    },
    Resync {
        bus: String,
        doc: String,
    },
    CancelRender,
    Shutdown,
}

pub(crate) struct RenderReply {
    pub stream: Option<Vec<u16>>,
    pub info: String,
}

struct InboxState {
    queue: VecDeque<Request>,
    closed: bool,
}

/// Requests into the engine's thread, which waits for them among its other work.
pub(crate) struct Inbox {
    state: Mutex<InboxState>,
    waker: AtomicWaker,
}

impl Inbox {
    pub(crate) fn new() -> Self {
        Self {
            state: Mutex::new(InboxState {
                queue: VecDeque::new(),
                closed: false,
            }),
            waker: AtomicWaker::new(),
        }
    }

    pub(crate) fn send(&self, r: Request) -> bool {
        let sent = {
            let mut st = lock_recover(&self.state);
            if st.closed {
                false
            } else {
                st.queue.push_back(r);
                true
            }
        };
        if sent {
            self.waker.wake();
        }
        sent
    }

    fn close(&self) {
        let dropped = {
            let mut st = lock_recover(&self.state);
            st.closed = true;
            std::mem::take(&mut st.queue)
        };
        drop(dropped);
        self.waker.wake();
    }

    pub(crate) fn try_recv(&self) -> Option<Request> {
        lock_recover(&self.state).queue.pop_front()
    }

    pub(crate) fn poll_recv(&self, cx: &mut Context<'_>) -> Poll<Request> {
        self.waker.register(cx.waker());
        match lock_recover(&self.state).queue.pop_front() {
            Some(r) => Poll::Ready(r),
            None => Poll::Pending,
        }
    }
}

struct Batch {
    stream: Option<Vec<u16>>,
    info: String,
}

const NOT_STARTED: u8 = 0;
const RUNNING: u8 = 1;
const SHUT_DOWN: u8 = 2;

struct SharedQueue {
    batches: Mutex<VecDeque<Batch>>,
    ready: Condvar,
    state: AtomicU8,
    epoch: AtomicU64,
    #[cfg(test)]
    waiters: std::sync::atomic::AtomicUsize,
}

impl SharedQueue {
    fn new() -> Self {
        Self {
            batches: Mutex::new(VecDeque::new()),
            ready: Condvar::new(),
            state: AtomicU8::new(NOT_STARTED),
            epoch: AtomicU64::new(0),
            #[cfg(test)]
            waiters: std::sync::atomic::AtomicUsize::new(0),
        }
    }
}

/// Batches out of the engine's thread, for bre_vbuf_next.
pub(crate) struct Shared {
    queue: Arc<SharedQueue>,
    /// 0 for static SHARED used by engine.rs unit tests; >= 1 for live engine threads.
    epoch: u64,
}

impl Shared {
    #[cfg(test)]
    pub(crate) fn new_for_test() -> Self {
        Self {
            queue: Arc::new(SharedQueue::new()),
            epoch: 0,
        }
    }

    #[cfg(test)]
    pub(crate) fn len_for_test(&self) -> usize {
        lock_recover(&self.queue.batches).len()
    }

    #[cfg(test)]
    pub(crate) fn pop_for_test(&self) -> Option<(Option<Vec<u16>>, String)> {
        lock_recover(&self.queue.batches)
            .pop_front()
            .map(|b| (b.stream, b.info))
    }

    pub(crate) fn push(&self, stream: Option<Vec<u16>>, info: String) {
        let mut q = lock_recover(&self.queue.batches);
        if self.epoch != 0 && self.queue.epoch.load(Ordering::SeqCst) != self.epoch {
            return;
        }
        q.push_back(Batch { stream, info });
        while q.len() > MAX_QUEUED_BATCHES {
            q.pop_front();
        }
        self.queue.ready.notify_all();
    }
}

static SHARED_QUEUE: LazyLock<Arc<SharedQueue>> = LazyLock::new(|| Arc::new(SharedQueue::new()));

#[cfg(test)]
pub(crate) static SHARED: LazyLock<Arc<Shared>> = LazyLock::new(|| {
    Arc::new(Shared {
        queue: SHARED_QUEUE.clone(),
        epoch: 0,
    })
});

struct ExitSignal {
    exited: Mutex<bool>,
    cv: Condvar,
}

impl ExitSignal {
    fn new() -> Self {
        Self {
            exited: Mutex::new(false),
            cv: Condvar::new(),
        }
    }

    fn is_exited(&self) -> bool {
        *lock_recover(&self.exited)
    }

    fn mark_exited(&self) {
        *lock_recover(&self.exited) = true;
        self.cv.notify_all();
    }

    fn wait_timeout(&self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        let mut exited = lock_recover(&self.exited);
        while !*exited {
            let now = Instant::now();
            if now >= deadline {
                return false;
            }
            let (g, _) = wait_timeout_recover(
                &self.cv,
                exited,
                deadline.saturating_duration_since(now),
            );
            exited = g;
        }
        true
    }
}

struct ThreadExitGuard {
    inbox: Arc<Inbox>,
    exit: Arc<ExitSignal>,
}

impl Drop for ThreadExitGuard {
    fn drop(&mut self) {
        self.inbox.close();
        self.exit.mark_exited();
    }
}

struct Engine {
    inbox: Arc<Inbox>,
    stopping: Arc<AtomicBool>,
    exit: Arc<ExitSignal>,
    thread: JoinHandle<()>,
}

static ENGINE: Mutex<Option<Engine>> = Mutex::new(None);

#[cfg(test)]
pub(crate) static GLOBAL_FFI_TEST_LOCK: Mutex<()> = Mutex::new(());

fn spawn_engine_thread(
    thread_inbox: Arc<Inbox>,
    shared: Arc<Shared>,
    thread_exit: Arc<ExitSignal>,
) -> std::io::Result<JoinHandle<()>> {
    std::thread::Builder::new()
        .name("vbuf engine".into())
        .stack_size(ENGINE_STACK)
        .spawn(move || {
            let _guard = ThreadExitGuard {
                inbox: thread_inbox.clone(),
                exit: thread_exit,
            };
            let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                zbus::block_on(engine::run(thread_inbox, shared));
            }));
        })
}

fn ensure_engine(
    slot: &Mutex<Option<Engine>>,
    queue: &Arc<SharedQueue>,
    spawn: impl FnOnce(Arc<Inbox>, Arc<Shared>, Arc<ExitSignal>) -> std::io::Result<JoinHandle<()>>,
) -> Result<(Arc<Inbox>, Arc<AtomicBool>), String> {
    let mut dead: Option<Engine> = None;
    let result = {
        let mut e = lock_recover(slot);
        if let Some(engine) = e.as_ref() {
            if !engine.exit.is_exited() {
                return Ok((engine.inbox.clone(), engine.stopping.clone()));
            }
            dead = e.take();
        }
        let inbox = Arc::new(Inbox::new());
        let stopping = Arc::new(AtomicBool::new(false));
        let exit = Arc::new(ExitSignal::new());
        let (prev_state, epoch) = {
            let _q = lock_recover(&queue.batches);
            let prev_state = queue.state.swap(RUNNING, Ordering::SeqCst);
            let epoch = queue.epoch.fetch_add(1, Ordering::SeqCst) + 1;
            (prev_state, epoch)
        };
        let shared = Arc::new(Shared {
            queue: queue.clone(),
            epoch,
        });
        match spawn(inbox.clone(), shared, exit.clone()) {
            Ok(thread) => {
                *e = Some(Engine {
                    inbox: inbox.clone(),
                    stopping: stopping.clone(),
                    exit,
                    thread,
                });
                Ok((inbox, stopping))
            }
            Err(err) => {
                let _q = lock_recover(&queue.batches);
                queue.state.store(prev_state, Ordering::SeqCst);
                Err(format!("failed to start engine thread: {err}"))
            }
        }
    };
    if let Some(dead) = dead {
        let _ = dead.thread.join();
    }
    result
}

fn engine_handle() -> Result<(Arc<Inbox>, Arc<AtomicBool>), String> {
    ensure_engine(&ENGINE, &SHARED_QUEUE, spawn_engine_thread)
}

unsafe fn cstr_arg(p: *const c_char) -> Result<String, &'static str> {
    if p.is_null() {
        return Err("null string argument");
    }
    unsafe { CStr::from_ptr(p) }
        .to_str()
        .map(str::to_owned)
        .map_err(|_| "invalid UTF-8 argument")
}

unsafe fn clear_out(stream: *mut *mut u16, length: *mut usize, info: *mut *mut c_char) {
    if !stream.is_null() {
        unsafe { *stream = std::ptr::null_mut() };
    }
    if !length.is_null() {
        unsafe { *length = 0 };
    }
    if !info.is_null() {
        unsafe { *info = std::ptr::null_mut() };
    }
}

unsafe fn give_cstr(s: &CStr, out: *mut *mut c_char) {
    if !out.is_null() {
        unsafe { *out = s.to_owned().into_raw() };
    }
}

unsafe fn give_stream(stream: Option<Vec<u16>>, out: *mut *mut u16, length: *mut usize) {
    if out.is_null() || length.is_null() {
        if !out.is_null() {
            unsafe { *out = std::ptr::null_mut() };
        }
        if !length.is_null() {
            unsafe { *length = 0 };
        }
        return;
    }
    let (p, n) = match stream {
        Some(v) => {
            let b = v.into_boxed_slice();
            let n = b.len();
            (Box::into_raw(b) as *mut u16, n)
        }
        None => (std::ptr::null_mut(), 0),
    };
    unsafe {
        *out = p;
        *length = n;
    }
}

unsafe fn give_str(s: String, out: *mut *mut c_char) {
    if out.is_null() {
        return;
    }
    let c = CString::new(s).unwrap_or_else(|_| c"{}".to_owned());
    unsafe { *out = c.into_raw() };
}

fn wait_render_reply(
    rx: &mpsc::Receiver<RenderReply>,
    stopping: &AtomicBool,
    cancel: &AtomicBool,
    timeout: Duration,
) -> RenderReply {
    let deadline = Instant::now() + timeout;
    loop {
        let step = deadline
            .saturating_duration_since(Instant::now())
            .min(RENDER_POLL_SLICE);
        match rx.recv_timeout(step) {
            Ok(reply) => return reply,
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                return RenderReply {
                    stream: None,
                    info: r#"{"error": "the engine shut down"}"#.into(),
                };
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                if stopping.load(Ordering::Acquire) {
                    cancel.store(true, Ordering::Release);
                    return RenderReply {
                        stream: None,
                        info: r#"{"error": "the engine shut down"}"#.into(),
                    };
                }
                if Instant::now() >= deadline {
                    cancel.store(true, Ordering::Release);
                    return RenderReply {
                        stream: None,
                        info: r#"{"error": "render timed out"}"#.into(),
                    };
                }
            }
        }
    }
}

fn render_on(
    inbox: &Inbox,
    stopping: &AtomicBool,
    bus: String,
    doc: String,
    handle: i32,
    flags: u32,
    timeout: Duration,
) -> RenderReply {
    let (tx, rx) = mpsc::channel();
    let cancel = Arc::new(AtomicBool::new(false));
    if !inbox.send(Request::Render {
        bus,
        doc,
        handle,
        flags: flags & RENDER_FLAGS_KNOWN,
        cancel: cancel.clone(),
        reply: tx,
    }) {
        return RenderReply {
            stream: None,
            info: r#"{"error": "the engine shut down"}"#.into(),
        };
    }
    let reply = wait_render_reply(&rx, stopping, &cancel, timeout);
    drop(rx);
    if cancel.load(Ordering::Acquire) && !stopping.load(Ordering::Acquire) {
        let _ = inbox.send(Request::CancelRender);
    }
    reply
}

enum NextResult {
    Batch(Batch),
    Timeout,
    ShutDown,
}

fn next_from(queue: &SharedQueue, timeout_ms: u32) -> NextResult {
    let deadline = Instant::now() + Duration::from_millis(timeout_ms.into());
    let shut_at_entry = queue.state.load(Ordering::SeqCst) == SHUT_DOWN;
    let mut q = lock_recover(&queue.batches);
    loop {
        if !shut_at_entry {
            if let Some(b) = q.pop_front() {
                return NextResult::Batch(b);
            }
            if queue.state.load(Ordering::SeqCst) == SHUT_DOWN {
                return NextResult::ShutDown;
            }
        }
        let now = Instant::now();
        if now >= deadline {
            return if shut_at_entry {
                NextResult::ShutDown
            } else {
                NextResult::Timeout
            };
        }
        #[cfg(test)]
        queue.waiters.fetch_add(1, Ordering::SeqCst);
        let (g, _) = wait_timeout_recover(
            &queue.ready,
            q,
            deadline.saturating_duration_since(now),
        );
        #[cfg(test)]
        queue.waiters.fetch_sub(1, Ordering::SeqCst);
        q = g;
    }
}

fn send_if_running(slot: &Mutex<Option<Engine>>, request: Request) {
    let inbox = {
        let e = lock_recover(slot);
        e.as_ref().map(|engine| engine.inbox.clone())
    };
    if let Some(inbox) = inbox {
        let _ = inbox.send(request);
    }
}

fn unwatch_in(slot: &Mutex<Option<Engine>>, bus: String, doc: String) {
    send_if_running(slot, Request::Unwatch { bus, doc });
}

fn shutdown_in(slot: &Mutex<Option<Engine>>, queue: &Arc<SharedQueue>, timeout: Duration) -> bool {
    let engine = {
        let mut e = lock_recover(slot);
        let engine = e.take();
        {
            let mut q = lock_recover(&queue.batches);
            queue.epoch.fetch_add(1, Ordering::SeqCst);
            queue.state.store(SHUT_DOWN, Ordering::SeqCst);
            q.clear();
            queue.ready.notify_all();
        }
        engine
    };
    let Some(engine) = engine else {
        return true;
    };
    engine.stopping.store(true, Ordering::Release);
    let _ = engine.inbox.send(Request::Shutdown);
    if engine.exit.wait_timeout(timeout) {
        let _ = engine.thread.join();
        true
    } else {
        // Detach the stalled thread; its epoch is already invalidated so it cannot push
        // batches into the queue if it ever unblocks later.
        drop(engine.thread);
        false
    }
}

/// Renders the document at doc_path in the application bus_name, and from then on watches it.
/// Blocks; never call it on NVDA's main thread. Returns 1 with the stream in *stream and *length (in
/// UTF-16 units, freed with bre_vbuf_free_stream), or 0 with *stream null. Either way *info is a
/// JSON object freed with bre_vbuf_free_str: complete, busy, docURL, objects, seconds and timings,
/// or error.
///
/// flags: 1 returns the top of a large document first, with complete false, and the rest as an
/// update batch whose events hold "complete"; 2 lets updates keep unchanged children with R.
///
/// # Safety
/// bus_name and doc_path are NUL-terminated; stream, length and info are writable.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bre_vbuf_render(
    bus_name: *const c_char,
    doc_path: *const c_char,
    doc_handle: i32,
    flags: u32,
    stream: *mut *mut u16,
    length: *mut usize,
    info: *mut *mut c_char,
) -> i32 {
    ffi_guard(
        || {
            unsafe {
                clear_out(stream, length, info);
                give_cstr(c"{\"error\": \"internal panic in bre_vbuf_render\"}", info);
            }
            0
        },
        || {
            if stream.is_null() || length.is_null() || info.is_null() {
                unsafe {
                    clear_out(stream, length, info);
                    give_cstr(c"{\"error\": \"null output pointer\"}", info);
                }
                return 0;
            }
            let bus = match unsafe { cstr_arg(bus_name) } {
                Ok(s) => s,
                Err(msg) => {
                    unsafe {
                        clear_out(stream, length, info);
                        give_str(serde_json::json!({ "error": msg }).to_string(), info);
                    }
                    return 0;
                }
            };
            let doc = match unsafe { cstr_arg(doc_path) } {
                Ok(s) => s,
                Err(msg) => {
                    unsafe {
                        clear_out(stream, length, info);
                        give_str(serde_json::json!({ "error": msg }).to_string(), info);
                    }
                    return 0;
                }
            };
            let (inbox, stopping) = match engine_handle() {
                Ok(handle) => handle,
                Err(msg) => {
                    unsafe {
                        clear_out(stream, length, info);
                        give_str(serde_json::json!({ "error": msg }).to_string(), info);
                    }
                    return 0;
                }
            };
            let reply = render_on(&inbox, &stopping, bus, doc, doc_handle, flags, RENDER_TIMEOUT);
            let ok = reply.stream.is_some();
            unsafe {
                give_stream(reply.stream, stream, length);
                give_str(reply.info, info);
            }
            ok as i32
        },
    )
}

/// The next batch of changes to any watched document. Returns 1 with a batch, 0 when none came
/// within timeout_ms, -1 once the engine has shut down (after waiting the timeout, so that a loop
/// around it does not spin). *stream is null for a batch that carries events only; *info is a JSON
/// object, freed with bre_vbuf_free_str: bus, doc, events, docURL. Events are drawn from
/// "loadComplete", "reload", "gone", "complete" and "urlChanged".
///
/// # Safety
/// stream, length and info are writable.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bre_vbuf_next(
    timeout_ms: u32,
    stream: *mut *mut u16,
    length: *mut usize,
    info: *mut *mut c_char,
) -> i32 {
    ffi_guard(
        || {
            unsafe { clear_out(stream, length, info) };
            -1
        },
        || {
            if stream.is_null() || length.is_null() || info.is_null() {
                unsafe { clear_out(stream, length, info) };
                return -1;
            }
            match next_from(&SHARED_QUEUE, timeout_ms) {
                NextResult::Batch(b) => {
                    unsafe {
                        give_stream(b.stream, stream, length);
                        give_str(b.info, info);
                    }
                    1
                }
                NextResult::Timeout => {
                    unsafe { clear_out(stream, length, info) };
                    0
                }
                NextResult::ShutDown => {
                    unsafe { clear_out(stream, length, info) };
                    -1
                }
            }
        },
    )
}

/// Stops watching the document; nothing more comes for it.
///
/// # Safety
/// bus_name and doc_path are NUL-terminated.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bre_vbuf_unwatch(bus_name: *const c_char, doc_path: *const c_char) {
    ffi_guard(
        || (),
        || {
            let (Ok(bus), Ok(doc)) = (unsafe { cstr_arg(bus_name) }, unsafe { cstr_arg(doc_path) })
            else {
                return;
            };
            unwatch_in(&ENGINE, bus, doc);
        },
    );
}

/// Schedules a fast structural reconciliation check on a watched Chromium/Electron document (no-op
/// for toolkits that emit complete ChildrenChanged signals).
///
/// # Safety
/// bus_name and doc_path are NUL-terminated.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bre_vbuf_reconcile(bus_name: *const c_char, doc_path: *const c_char) {
    ffi_guard(
        || (),
        || {
            let (Ok(bus), Ok(doc)) = (unsafe { cstr_arg(bus_name) }, unsafe { cstr_arg(doc_path) })
            else {
                return;
            };
            send_if_running(&ENGINE, Request::Reconcile { bus, doc });
        },
    );
}

/// Requests a full document re-walk replacement for a watched document, used to self-heal if an
/// incremental update batch could not be wholly applied to buffer storage.
///
/// # Safety
/// bus_name and doc_path are NUL-terminated.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bre_vbuf_resync(bus_name: *const c_char, doc_path: *const c_char) {
    ffi_guard(
        || (),
        || {
            let (Ok(bus), Ok(doc)) = (unsafe { cstr_arg(bus_name) }, unsafe { cstr_arg(doc_path) })
            else {
                return;
            };
            send_if_running(&ENGINE, Request::Resync { bus, doc });
        },
    );
}

/// Stops the engine's thread and closes its connections. bre_vbuf_next then returns -1; a later
/// render starts it again.
#[unsafe(no_mangle)]
pub extern "C" fn bre_vbuf_shutdown() {
    ffi_guard(
        || (),
        || {
            let _ = shutdown_in(&ENGINE, &SHARED_QUEUE, SHUTDOWN_TIMEOUT);
            named::clear();
        },
    );
}

/// # Safety
/// stream and length are what bre_vbuf_render or bre_vbuf_next gave.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bre_vbuf_free_stream(stream: *mut u16, length: usize) {
    ffi_guard(
        || (),
        || {
            if !stream.is_null() && length > 0 {
                drop(unsafe { Box::from_raw(std::ptr::slice_from_raw_parts_mut(stream, length)) });
            }
        },
    );
}

/// # Safety
/// s is what bre_vbuf_render or bre_vbuf_next stored in *info.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bre_vbuf_free_str(s: *mut c_char) {
    ffi_guard(
        || (),
        || {
            if !s.is_null() {
                drop(unsafe { CString::from_raw(s) });
            }
        },
    );
}

/// The ID the buffer gives the object at path, whose last part is not a number, as a render
/// gives it; see named.rs.
///
/// # Safety
/// path is NUL-terminated.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bre_vbuf_named_id(path: *const c_char) -> i32 {
    ffi_guard(
        || 0,
        || match unsafe { cstr_arg(path) } {
            Ok(p) => named::id(&p),
            Err(_) => 0,
        },
    )
}

/// The path of the object a render or bre_vbuf_named_id gave id, freed with bre_vbuf_free_str, or
/// null when none was.
#[unsafe(no_mangle)]
pub extern "C" fn bre_vbuf_named_path(id: i32) -> *mut c_char {
    ffi_guard(std::ptr::null_mut, || {
        named::path(id)
            .and_then(|p| CString::new(p).ok())
            .map_or(std::ptr::null_mut(), CString::into_raw)
    })
}

#[cfg(test)]
mod tests {
    use std::task::Waker;

    use super::*;

    fn poison_mutex<T: Send + 'static>(m: &Arc<Mutex<T>>) {
        let m2 = m.clone();
        let h = std::thread::spawn(move || {
            let _g = m2.lock().unwrap();
            panic!("intentional poison");
        });
        assert!(h.join().is_err());
        assert!(m.is_poisoned());
    }

    extern "C" fn panicking_ffi_probe() -> i32 {
        ffi_guard(|| -1, || panic!("ffi probe"))
    }

    #[test]
    fn ffi_guard_catches_panics_and_returns_sentinels() {
        assert_eq!(panicking_ffi_probe(), -1);
        assert_eq!(ffi_guard(|| 0i32, || panic!("render panic")), 0);
        assert_eq!(ffi_guard(|| -1i32, || panic!("next panic")), -1);
        assert!(ffi_guard(std::ptr::null_mut::<c_char>, || panic!("path panic")).is_null());
        ffi_guard(|| (), || panic!("void panic"));
        assert_eq!(ffi_guard(|| 0i32, || 1i32), 1);

        // Verify the exact render panic fallback produces valid error JSON and cleared stream.
        let mut stream = 1usize as *mut u16;
        let mut length = 99usize;
        let mut info = std::ptr::null_mut();
        let ok = ffi_guard(
            || {
                unsafe {
                    clear_out(&mut stream, &mut length, &mut info);
                    give_cstr(
                        c"{\"error\": \"internal panic in bre_vbuf_render\"}",
                        &mut info,
                    );
                }
                0
            },
            || -> i32 { panic!("simulated render panic") },
        );
        assert_eq!(ok, 0);
        assert!(stream.is_null());
        assert_eq!(length, 0);
        assert!(!info.is_null());
        let parsed: serde_json::Value =
            serde_json::from_str(unsafe { CStr::from_ptr(info) }.to_str().unwrap()).unwrap();
        assert!(parsed["error"].as_str().is_some_and(|e| e.contains("panic")));
        unsafe { bre_vbuf_free_str(info) };
    }

    #[test]
    fn ffi_entrypoints_reject_null_and_invalid_utf8_safely() {
        let _guard = lock_recover(&GLOBAL_FFI_TEST_LOCK);
        // Null out-pointers in bre_vbuf_render (all null, and partial null with valid info).
        assert_eq!(
            unsafe {
                bre_vbuf_render(
                    std::ptr::null(),
                    std::ptr::null(),
                    1,
                    0,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                )
            },
            0
        );
        let mut info = std::ptr::null_mut();
        let mut length = 42usize;
        assert_eq!(
            unsafe {
                bre_vbuf_render(
                    c":1.1".as_ptr(),
                    c"/doc".as_ptr(),
                    1,
                    0,
                    std::ptr::null_mut(),
                    &mut length,
                    &mut info,
                )
            },
            0
        );
        assert_eq!(length, 0);
        assert!(!info.is_null());
        let parsed: serde_json::Value =
            serde_json::from_str(unsafe { CStr::from_ptr(info) }.to_str().unwrap()).unwrap();
        assert!(parsed["error"].as_str().is_some_and(|e| e.contains("null")));
        unsafe { bre_vbuf_free_str(info) };

        // Null and invalid UTF-8 string inputs to bre_vbuf_render.
        let bad_utf8: [u8; 2] = [0xff, 0x00];
        for (bus, doc) in [
            (std::ptr::null(), c"/doc".as_ptr()),
            (c":1.1".as_ptr(), std::ptr::null()),
            (bad_utf8.as_ptr() as *const c_char, c"/doc".as_ptr()),
            (c":1.1".as_ptr(), bad_utf8.as_ptr() as *const c_char),
        ] {
            let mut stream = 1usize as *mut u16;
            let mut length = 7usize;
            let mut info = std::ptr::null_mut();
            let ok = unsafe { bre_vbuf_render(bus, doc, 1, 0, &mut stream, &mut length, &mut info) };
            assert_eq!(ok, 0);
            assert!(stream.is_null());
            assert_eq!(length, 0);
            assert!(!info.is_null());
            let parsed: serde_json::Value =
                serde_json::from_str(unsafe { CStr::from_ptr(info) }.to_str().unwrap()).unwrap();
            assert!(parsed["error"].is_string());
            unsafe { bre_vbuf_free_str(info) };
        }

        // Null out-pointers in bre_vbuf_next.
        assert_eq!(
            unsafe {
                bre_vbuf_next(
                    0,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                )
            },
            -1
        );
        let mut stream = 1usize as *mut u16;
        let mut length = 7usize;
        assert_eq!(
            unsafe { bre_vbuf_next(0, &mut stream, &mut length, std::ptr::null_mut()) },
            -1
        );
        assert!(stream.is_null());
        assert_eq!(length, 0);

        // Null / invalid UTF-8 in bre_vbuf_unwatch & bre_vbuf_named_id & free functions,
        // plus valid FFI roundtrip for bre_vbuf_named_id / bre_vbuf_named_path.
        unsafe {
            bre_vbuf_unwatch(std::ptr::null(), std::ptr::null());
            bre_vbuf_unwatch(bad_utf8.as_ptr() as *const c_char, c"/doc".as_ptr());
            assert_eq!(bre_vbuf_named_id(std::ptr::null()), 0);
            assert_eq!(bre_vbuf_named_id(bad_utf8.as_ptr() as *const c_char), 0);
            assert!(bre_vbuf_named_path(0).is_null());
            let sample = c"/org/a11y/atspi/accessible/ffi_roundtrip_probe";
            let id = bre_vbuf_named_id(sample.as_ptr());
            assert_ne!(id, 0);
            let roundtrip = bre_vbuf_named_path(id);
            assert!(!roundtrip.is_null());
            assert_eq!(CStr::from_ptr(roundtrip), sample);
            bre_vbuf_free_str(roundtrip);
            bre_vbuf_free_stream(std::ptr::null_mut(), 0);
            bre_vbuf_free_stream(1usize as *mut u16, 0);
            bre_vbuf_free_str(std::ptr::null_mut());
        }

        // give_str falls back to valid JSON "{}" if an interior NUL ever appears.
        let mut info = std::ptr::null_mut();
        unsafe { give_str("bad\0json".into(), &mut info) };
        assert!(!info.is_null());
        let parsed: serde_json::Value =
            serde_json::from_str(unsafe { CStr::from_ptr(info) }.to_str().unwrap()).unwrap();
        assert_eq!(parsed, serde_json::json!({}));
        unsafe { bre_vbuf_free_str(info) };
    }

    #[test]
    fn poisoned_locks_in_inbox_shared_exit_and_engine_slot_recover() {
        // 1. Inbox::state poisoned.
        let inbox = Arc::new(Inbox::new());
        {
            let inbox2 = inbox.clone();
            let h = std::thread::spawn(move || {
                let _g = inbox2.state.lock().unwrap();
                panic!("poison inbox");
            });
            assert!(h.join().is_err());
        }
        assert!(inbox.state.is_poisoned());
        assert!(inbox.send(Request::Shutdown));
        let mut cx = Context::from_waker(Waker::noop());
        assert!(matches!(inbox.poll_recv(&mut cx), Poll::Ready(Request::Shutdown)));
        inbox.close();
        assert!(!inbox.send(Request::Shutdown));

        // 2. SharedQueue::batches poisoned.
        let queue = Arc::new(SharedQueue::new());
        {
            let q2 = queue.clone();
            let h = std::thread::spawn(move || {
                let _g = q2.batches.lock().unwrap();
                panic!("poison batches");
            });
            assert!(h.join().is_err());
        }
        assert!(queue.batches.is_poisoned());
        let shared = Shared {
            queue: queue.clone(),
            epoch: 0,
        };
        shared.push(Some(vec![65]), r#"{"ok":true}"#.into());
        match next_from(&queue, 10) {
            NextResult::Batch(b) => {
                assert_eq!(b.stream, Some(vec![65]));
                assert_eq!(b.info, r#"{"ok":true}"#);
            }
            _ => panic!("expected batch after poison recovery"),
        }
        assert!(matches!(next_from(&queue, 5), NextResult::Timeout));
        queue.state.store(SHUT_DOWN, Ordering::SeqCst);
        let t0 = Instant::now();
        assert!(matches!(next_from(&queue, 30), NextResult::ShutDown));
        assert!(
            t0.elapsed() >= Duration::from_millis(20),
            "shut_at_entry must still wait timeout to prevent busy-spin"
        );

        // 3. ExitSignal::exited poisoned.
        let exit = Arc::new(ExitSignal::new());
        {
            let e2 = exit.clone();
            let h = std::thread::spawn(move || {
                let _g = e2.exited.lock().unwrap();
                panic!("poison exit");
            });
            assert!(h.join().is_err());
        }
        assert!(exit.exited.is_poisoned());
        assert!(!exit.is_exited());
        assert!(!exit.wait_timeout(Duration::from_millis(10)));
        exit.mark_exited();
        assert!(exit.is_exited());
        assert!(exit.wait_timeout(Duration::from_millis(10)));

        // 4. Engine slot poisoned.
        let slot: Arc<Mutex<Option<Engine>>> = Arc::new(Mutex::new(None));
        poison_mutex(&slot);
        let q_slot = Arc::new(SharedQueue::new());
        q_slot.state.store(RUNNING, Ordering::SeqCst);
        unwatch_in(&slot, ":1.1".into(), "/doc".into());
        assert!(shutdown_in(&slot, &q_slot, Duration::from_millis(50)));
        assert_eq!(q_slot.state.load(Ordering::SeqCst), SHUT_DOWN);
    }

    #[test]
    fn render_on_bounds_wait_and_handles_stopping_disconnect_and_closed_inbox() {
        // 1. Timeout sets cancel=true and returns bounded error JSON.
        let inbox = Inbox::new();
        let stopping = AtomicBool::new(false);
        let t0 = Instant::now();
        let reply = render_on(
            &inbox,
            &stopping,
            ":1.99".into(),
            "/doc".into(),
            1,
            0,
            Duration::from_millis(60),
        );
        let elapsed = t0.elapsed();
        assert!(reply.stream.is_none());
        let parsed: serde_json::Value = serde_json::from_str(&reply.info).unwrap();
        assert!(
            parsed["error"]
                .as_str()
                .is_some_and(|e| e.to_lowercase().contains("timed out")),
            "{parsed}"
        );
        assert!(elapsed >= Duration::from_millis(50) && elapsed < Duration::from_secs(2));
        let mut cx = Context::from_waker(Waker::noop());
        match inbox.poll_recv(&mut cx) {
            Poll::Ready(Request::Render { cancel, .. }) => {
                assert!(cancel.load(Ordering::Acquire), "timeout must set cancel flag");
            }
            _ => panic!("expected queued Request::Render"),
        }
        assert!(
            matches!(inbox.poll_recv(&mut cx), Poll::Ready(Request::CancelRender)),
            "timeout must queue Request::CancelRender to wake hung engine RPCs"
        );

        // 2. Reply sender dropped wakes immediately without setting cancel.
        let (tx, rx) = mpsc::channel::<RenderReply>();
        let cancel = AtomicBool::new(false);
        drop(tx);
        let t0 = Instant::now();
        let reply = wait_render_reply(&rx, &stopping, &cancel, Duration::from_secs(5));
        assert!(reply.stream.is_none());
        assert!(reply.info.contains("the engine shut down"));
        assert!(!cancel.load(Ordering::Acquire));
        assert!(t0.elapsed() < Duration::from_millis(200));

        // 3. Stopping flag unblocks even when reply sender stays held by a hung worker.
        let (tx, rx) = mpsc::channel::<RenderReply>();
        let stopping = Arc::new(AtomicBool::new(false));
        let cancel = AtomicBool::new(false);
        let stopping2 = stopping.clone();
        let h = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(30));
            stopping2.store(true, Ordering::Release);
            // Keep tx alive past when wait_render_reply returns.
            std::thread::sleep(Duration::from_millis(600));
            drop(tx);
        });
        let t0 = Instant::now();
        let reply = wait_render_reply(&rx, &stopping, &cancel, Duration::from_secs(5));
        let elapsed = t0.elapsed();
        assert!(reply.stream.is_none());
        assert!(reply.info.contains("the engine shut down"));
        assert!(cancel.load(Ordering::Acquire));
        assert!(
            elapsed < Duration::from_millis(600),
            "should wake within one RENDER_POLL_SLICE, took {elapsed:?}"
        );
        h.join().unwrap();

        // 4. Closed inbox fails immediately without waiting.
        inbox.close();
        let t0 = Instant::now();
        let reply = render_on(
            &inbox,
            &AtomicBool::new(false),
            ":1.99".into(),
            "/doc".into(),
            1,
            0,
            Duration::from_secs(5),
        );
        assert!(reply.stream.is_none());
        assert!(reply.info.contains("the engine shut down"));
        assert!(t0.elapsed() < Duration::from_millis(100));

        // 5. Normal reply succeeds without setting cancel.
        let (tx, rx) = mpsc::channel();
        let cancel = AtomicBool::new(false);
        tx.send(RenderReply {
            stream: Some(vec![65, 66]),
            info: r#"{"complete":true}"#.into(),
        })
        .unwrap();
        let reply = wait_render_reply(
            &rx,
            &AtomicBool::new(false),
            &cancel,
            Duration::from_secs(5),
        );
        assert_eq!(reply.stream, Some(vec![65, 66]));
        assert!(!cancel.load(Ordering::Acquire));
    }

    #[test]
    fn shutdown_bounds_stalled_worker_wakes_next_and_isolates_stale_epoch() {
        let slot: Mutex<Option<Engine>> = Mutex::new(None);
        let queue = Arc::new(SharedQueue::new());
        queue.state.store(RUNNING, Ordering::SeqCst);
        let old_epoch = queue.epoch.fetch_add(1, Ordering::SeqCst) + 1;

        let (unblock_tx, unblock_rx) = mpsc::channel::<()>();
        let (pushed_tx, pushed_rx) = mpsc::channel::<()>();
        let inbox = Arc::new(Inbox::new());
        let stopping = Arc::new(AtomicBool::new(false));
        let exit = Arc::new(ExitSignal::new());
        let worker_inbox = inbox.clone();
        let worker_exit = exit.clone();
        let old_shared = Shared {
            queue: queue.clone(),
            epoch: old_epoch,
        };
        let thread = std::thread::spawn(move || {
            let _guard = ThreadExitGuard {
                inbox: worker_inbox,
                exit: worker_exit,
            };
            let _ = unblock_rx.recv();
            old_shared.push(Some(vec![99]), r#"{"stale":true}"#.into());
            let _ = pushed_tx.send(());
        });
        *slot.lock().unwrap() = Some(Engine {
            inbox,
            stopping: stopping.clone(),
            exit,
            thread,
        });

        // Start a concurrent next_from reader while RUNNING; shutdown must wake it immediately.
        let reader_queue = queue.clone();
        let reader = std::thread::spawn(move || {
            let t0 = Instant::now();
            let res = next_from(&reader_queue, 5_000);
            (res, t0.elapsed())
        });
        let wait_start = Instant::now();
        while queue.waiters.load(Ordering::SeqCst) == 0 {
            assert!(
                wait_start.elapsed() < Duration::from_secs(2),
                "reader never entered next_from condvar wait"
            );
            std::thread::yield_now();
        }

        let t0 = Instant::now();
        let joined = shutdown_in(&slot, &queue, Duration::from_millis(80));
        let shutdown_elapsed = t0.elapsed();
        assert!(!joined, "stalled worker should detach after timeout");
        assert!(
            shutdown_elapsed >= Duration::from_millis(60)
                && shutdown_elapsed < Duration::from_secs(2),
            "shutdown took {shutdown_elapsed:?}"
        );
        assert!(slot.lock().unwrap().is_none());
        assert_eq!(queue.state.load(Ordering::SeqCst), SHUT_DOWN);
        assert!(stopping.load(Ordering::Acquire));

        let (reader_res, reader_elapsed) = reader.join().unwrap();
        assert!(matches!(reader_res, NextResult::ShutDown));
        assert!(
            reader_elapsed < Duration::from_secs(1),
            "reader was not woken promptly: {reader_elapsed:?}"
        );

        // Start a fresh epoch and let the detached old worker push a stale batch.
        let new_epoch = queue.epoch.fetch_add(1, Ordering::SeqCst) + 1;
        queue.state.store(RUNNING, Ordering::SeqCst);
        unblock_tx.send(()).unwrap();
        pushed_rx.recv_timeout(Duration::from_secs(2)).unwrap();

        assert!(
            matches!(next_from(&queue, 20), NextResult::Timeout),
            "detached stale worker batch must be dropped by epoch check"
        );

        // A batch from the new epoch is delivered normally.
        let new_shared = Shared {
            queue: queue.clone(),
            epoch: new_epoch,
        };
        new_shared.push(Some(vec![42]), r#"{"fresh":true}"#.into());
        match next_from(&queue, 50) {
            NextResult::Batch(b) => {
                assert_eq!(b.stream, Some(vec![42]));
                assert_eq!(b.info, r#"{"fresh":true}"#);
            }
            _ => panic!("expected batch from current epoch"),
        }
    }

    #[test]
    fn shutdown_joins_promptly_when_worker_exits() {
        let slot: Mutex<Option<Engine>> = Mutex::new(None);
        let queue = Arc::new(SharedQueue::new());
        let (inbox, _stopping) = ensure_engine(&slot, &queue, |inbox, _shared, exit| {
            std::thread::Builder::new().spawn(move || {
                let _guard = ThreadExitGuard {
                    inbox: inbox.clone(),
                    exit,
                };
                loop {
                    let mut cx = Context::from_waker(Waker::noop());
                    if let Poll::Ready(Request::Shutdown) = inbox.poll_recv(&mut cx) {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
            })
        })
        .unwrap();
        drop(inbox);

        let t0 = Instant::now();
        assert!(shutdown_in(&slot, &queue, Duration::from_secs(2)));
        assert!(t0.elapsed() < Duration::from_millis(500));
        assert_eq!(queue.state.load(Ordering::SeqCst), SHUT_DOWN);
    }

    #[test]
    fn ensure_engine_rolls_back_on_spawn_error_and_reaps_crashed_worker() {
        let slot: Mutex<Option<Engine>> = Mutex::new(None);
        let queue = Arc::new(SharedQueue::new());
        queue.state.store(SHUT_DOWN, Ordering::SeqCst);

        // 1. Spawn failure rolls back queue.state without poisoning slot.
        let Err(err) = ensure_engine(&slot, &queue, |_inbox, _shared, _exit| {
            Err(std::io::Error::other("simulated EAGAIN"))
        }) else {
            panic!("expected spawn error");
        };
        assert!(err.contains("simulated EAGAIN"));
        assert!(!slot.is_poisoned());
        assert!(slot.lock().unwrap().is_none());
        assert_eq!(queue.state.load(Ordering::SeqCst), SHUT_DOWN);

        // 2. Worker that panics closes inbox, marks exited, and gets reaped by next ensure_engine.
        let (dead_inbox, _stopping) = ensure_engine(&slot, &queue, |inbox, _shared, exit| {
            std::thread::Builder::new().spawn(move || {
                let _guard = ThreadExitGuard {
                    inbox: inbox.clone(),
                    exit,
                };
                let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    panic!("simulated engine crash");
                }));
            })
        })
        .unwrap();
        let dead_exit = slot.lock().unwrap().as_ref().unwrap().exit.clone();
        assert!(
            dead_exit.wait_timeout(Duration::from_secs(2)),
            "crashed worker never marked exited"
        );
        assert!(!dead_inbox.send(Request::Shutdown));

        let (unblock_tx, unblock_rx) = mpsc::channel::<()>();
        let (fresh_inbox, _stopping) = ensure_engine(&slot, &queue, |inbox, _shared, exit| {
            std::thread::Builder::new().spawn(move || {
                let _guard = ThreadExitGuard { inbox, exit };
                let _ = unblock_rx.recv();
            })
        })
        .unwrap();
        assert!(!Arc::ptr_eq(&dead_inbox, &fresh_inbox));
        assert!(fresh_inbox.send(Request::Unwatch {
            bus: ":1.1".into(),
            doc: "/doc".into(),
        }));
        unblock_tx.send(()).unwrap();
        assert!(shutdown_in(&slot, &queue, Duration::from_secs(2)));
    }

    #[test]
    fn ffi_named_id_evicts_past_cap_and_shutdown_clears_named() {
        let _guard = lock_recover(&GLOBAL_FFI_TEST_LOCK);
        bre_vbuf_shutdown();

        let first_c = CString::new("/org/a11y/webkit/ffi-cap-0").unwrap();
        let first_id = unsafe { bre_vbuf_named_id(first_c.as_ptr()) };
        assert!(first_id < 0);

        let total = named::MAX_UNSCOPED + 16;
        let mut last_id = 0;
        let mut last_path = String::new();
        for i in 1..total {
            let p = format!("/org/a11y/webkit/ffi-cap-{i}");
            let c = CString::new(p.as_str()).unwrap();
            last_id = unsafe { bre_vbuf_named_id(c.as_ptr()) };
            assert!(last_id < 0);
            last_path = p;
        }
        // Oldest unscoped entry was evicted while newest roundtrips cleanly.
        assert!(bre_vbuf_named_path(first_id).is_null());
        let ptr = bre_vbuf_named_path(last_id);
        assert!(!ptr.is_null());
        assert_eq!(unsafe { CStr::from_ptr(ptr) }.to_str().unwrap(), last_path);
        unsafe { bre_vbuf_free_str(ptr) };

        // Shutdown clears global NAMED, and post-shutdown allocation stays negative and non-colliding.
        bre_vbuf_shutdown();
        assert!(bre_vbuf_named_path(last_id).is_null());
        let after_c = CString::new("/org/a11y/webkit/ffi-after-shutdown").unwrap();
        let after_id = unsafe { bre_vbuf_named_id(after_c.as_ptr()) };
        assert!(after_id < 0 && after_id != last_id);
        let ptr = bre_vbuf_named_path(after_id);
        assert!(!ptr.is_null());
        assert_eq!(
            unsafe { CStr::from_ptr(ptr) }.to_str().unwrap(),
            "/org/a11y/webkit/ffi-after-shutdown"
        );
        unsafe { bre_vbuf_free_str(ptr) };
        bre_vbuf_shutdown();
    }
}
