//! The engine against fake applications on the rig's accessibility bus, each offering a server of
//! its own that cannot be used: a socket that is not there, one nobody listens on, or one that
//! closes in the middle of a render. Each document is rendered over the bus instead, the log is told
//! once, and the application is read over the bus from then on. Like everything that speaks D-Bus
//! these run only inside tests/linux/rig, where cargo test starts them.

use std::collections::HashMap;
use std::ffi::{CStr, CString};
use std::os::unix::net::UnixListener;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use futures_util::StreamExt;
use mirror::consts::ROOT_PATH;
use mirror::discovery::{self, Timeouts};
use serde_json::Value;
use zbus::message::Type;
use zbus::{Connection, Message, MessageStream, ObjectPath, Variant};

const DOC: &str = "/doc";
const PARAGRAPH: &str = "/doc/p";
const TEXT: &str = "Read over the bus.";
const ROLE_DOCUMENT_WEB: u32 = 95;
const ROLE_PARAGRAPH: u32 = 73;

fn rig() {
    let inside = std::env::var("LINDA_RIG").as_deref() == Ok("1")
        && std::fs::read_to_string("/proc/1/comm").is_ok_and(|c| c.trim_end() == "bwrap")
        && !std::path::Path::new("/run/user").exists();
    assert!(
        inside,
        "speaks D-Bus, so runs only inside tests/linux/rig, as cargo test does"
    );
}

fn timeouts() -> Timeouts {
    Timeouts {
        method: Duration::from_secs(5),
        connect: Duration::from_secs(5),
    }
}

fn reply<B: zbus::export::serde::Serialize + zbus::DynamicType>(
    call: &Message,
    body: &B,
) -> Message {
    Message::method_return(&call.header()).build(body).unwrap()
}

/// A document of one paragraph, answered the same over the bus and over the application's own
/// server.
fn answer(call: &Message, me: &str, address: &str) -> Message {
    let header = call.header();
    let path = header.path().map(|p| p.to_string()).unwrap_or_default();
    let member = header.member().map(|m| m.to_string()).unwrap_or_default();
    let iface = header
        .interface()
        .map(|i| i.to_string())
        .unwrap_or_default();
    match (member.as_str(), path.as_str()) {
        ("GetApplicationBusAddress", _) => reply(call, &address),
        ("GetRole", DOC) => reply(call, &ROLE_DOCUMENT_WEB),
        ("GetRole", _) => reply(call, &ROLE_PARAGRAPH),
        ("GetState", _) => reply(call, &vec![0u32, 0]),
        ("GetChildren", DOC) => reply(call, &vec![(me, ObjectPath::try_from(PARAGRAPH).unwrap())]),
        ("GetChildren", _) => reply(call, &Vec::<(&str, ObjectPath<'_>)>::new()),
        ("GetInterfaces", PARAGRAPH) => reply(
            call,
            &vec!["org.a11y.atspi.Accessible", "org.a11y.atspi.Text"],
        ),
        ("GetInterfaces", _) => reply(
            call,
            &vec!["org.a11y.atspi.Accessible", "org.a11y.atspi.Document"],
        ),
        ("GetAttributes", _) if iface == "org.a11y.atspi.Accessible" => {
            reply(call, &HashMap::from([("tag", "p")]))
        }
        ("GetText", PARAGRAPH) => reply(call, &TEXT),
        ("Get", _) => {
            let (_, property): (String, String) = call.body().deserialize().unwrap();
            let name = match path.as_str() {
                ROOT_PATH => "Fake application",
                DOC => "Fake document",
                _ => "",
            };
            match property.as_str() {
                "Name" => reply(call, &Variant::new(name)),
                "Description" => reply(call, &Variant::new("")),
                _ => unknown(call),
            }
        }
        _ => unknown(call),
    }
}

fn unknown(call: &Message) -> Message {
    Message::error(&call.header(), "org.freedesktop.DBus.Error.UnknownMethod")
        .build(&("not here",))
        .unwrap()
}

async fn serve(
    conn: Connection,
    me: String,
    address: String,
    calls: Arc<AtomicUsize>,
    close_after: Option<usize>,
    stall_walk: bool,
) {
    let mut stream = MessageStream::from(&conn);
    while let Some(Ok(call)) = stream.next().await {
        if call.message_type() != Type::MethodCall {
            continue;
        }
        if stall_walk {
            let header = call.header();
            let path = header.path().map(|p| p.as_str()).unwrap_or("");
            let member = header.member().map(|m| m.as_str()).unwrap_or("");
            if path == DOC
                && matches!(
                    member,
                    "GetChildren" | "GetRole" | "GetState" | "GetInterfaces"
                )
            {
                calls.fetch_add(1, Ordering::SeqCst);
                continue;
            }
        }
        let _ = conn.send(&answer(&call, &me, &address)).await;
        if close_after.is_some_and(|n| calls.fetch_add(1, Ordering::SeqCst) + 1 >= n) {
            break;
        }
    }
    drop(stream);
    let _ = conn.close().await;
}

/// What a fake application's own server does.
enum Server {
    /// A socket path that is not there, as one in a container's own runtime directory.
    Missing,
    /// A socket nobody listens on any more.
    Refused,
    /// A server that answers this many calls and then closes.
    ClosesAfter(usize),
    /// Offers no P2P server (uses the 10-second bus timeout) and stalls walk calls on /doc.
    StallsOnBus,
}

struct Fake {
    bus_name: String,
    /// Calls the server answered (or stalled walk calls for StallsOnBus), and the connections it took.
    p2p_calls: Arc<AtomicUsize>,
    p2p_connections: Arc<AtomicUsize>,
}

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("transport-{}-{name}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// A fake application on the accessibility bus whose own server does what server says.
fn start(name: &str, server: Server) -> Fake {
    let p2p_calls = Arc::new(AtomicUsize::new(0));
    let p2p_connections = Arc::new(AtomicUsize::new(0));
    let socket = scratch(name).join("socket");
    let stall_walk = matches!(server, Server::StallsOnBus);
    let address = if stall_walk {
        String::new()
    } else {
        format!("unix:path={}", socket.display())
    };
    match server {
        Server::Missing | Server::StallsOnBus => {}
        Server::Refused => drop(UnixListener::bind(&socket).unwrap()),
        Server::ClosesAfter(n) => {
            let listener = UnixListener::bind(&socket).unwrap();
            let (calls, connections) = (p2p_calls.clone(), p2p_connections.clone());
            let address = address.clone();
            std::thread::spawn(move || {
                for stream in listener.incoming() {
                    let Ok(stream) = stream else { return };
                    connections.fetch_add(1, Ordering::SeqCst);
                    let (calls, address) = (calls.clone(), address.clone());
                    std::thread::spawn(move || {
                        zbus::block_on(async move {
                            let conn = zbus::connection::Builder::unix_stream(stream)
                                .server(zbus::Guid::generate())
                                .p2p()
                                .build()
                                .await
                                .unwrap();
                            // Object references carry the application's name on the bus, which this
                            // connection does not know; the bus side tells it below.
                            let me = std::fs::read_to_string(socket_name(&address)).unwrap();
                            serve(conn, me, address, calls, Some(n), false).await
                        })
                    });
                }
            });
        }
    }
    let (tx, rx) = std::sync::mpsc::channel();
    let bus_address = address.clone();
    let bus_calls = if stall_walk {
        p2p_calls.clone()
    } else {
        Arc::new(AtomicUsize::new(0))
    };
    std::thread::spawn(move || {
        zbus::block_on(async move {
            let found = discovery::find_bus_address(timeouts()).await.unwrap();
            let bus = discovery::connect_bus(&found.address, timeouts())
                .await
                .unwrap();
            let me = bus.unique_name().unwrap().to_string();
            if !bus_address.is_empty() {
                std::fs::write(socket_name(&bus_address), &me).unwrap();
            }
            tx.send(me.clone()).unwrap();
            serve(bus, me, bus_address, bus_calls, None, stall_walk).await
        })
    });
    let bus_name = rx.recv_timeout(Duration::from_secs(10)).unwrap();
    Fake {
        bus_name,
        p2p_calls,
        p2p_connections,
    }
}

fn socket_name(address: &str) -> PathBuf {
    PathBuf::from(format!("{}.name", address.trim_start_matches("unix:path=")))
}

/// The render of the fake document through the engine's own entry point: its text, and its info.
fn render(fake: &Fake) -> (String, Value) {
    let bus = CString::new(fake.bus_name.as_str()).unwrap();
    let doc = CString::new(DOC).unwrap();
    let mut stream = std::ptr::null_mut();
    let mut length = 0usize;
    let mut info = std::ptr::null_mut();
    let ok = unsafe {
        crate::bre_vbuf_render(
            bus.as_ptr(),
            doc.as_ptr(),
            1,
            0,
            &mut stream,
            &mut length,
            &mut info,
        )
    };
    let details: Value =
        serde_json::from_str(&unsafe { CStr::from_ptr(info) }.to_string_lossy()).unwrap();
    let text = if ok == 1 {
        String::from_utf16_lossy(unsafe { std::slice::from_raw_parts(stream, length) })
    } else {
        String::new()
    };
    unsafe {
        crate::bre_vbuf_free_stream(stream, length);
        crate::bre_vbuf_free_str(info);
    }
    assert_eq!(ok, 1, "{details}");
    (text, details)
}

fn assert_read_over_the_bus(fake: &Fake, why: &str) {
    let (text, info) = render(fake);
    assert!(text.contains(TEXT), "{text:?} {info}");
    assert_eq!(info["transport"], "bus", "{info}");
    assert_eq!(info["peerToPeerFailed"], true, "{info}");
    assert_eq!(info["appName"], "Fake application", "{info}");
    let told = info["transportWhy"].as_str().unwrap_or_default();
    assert!(told.contains(why), "{told:?} does not say {why:?}");
    // The next document is read over the bus at once, and the log is not told again.
    let connections = fake.p2p_connections.load(Ordering::SeqCst);
    let (text, info) = render(fake);
    assert!(text.contains(TEXT), "{text:?} {info}");
    assert!(info.get("transport").is_none(), "{info}");
    assert_eq!(info["connectSeconds"], 0.0, "{info}");
    assert_eq!(fake.p2p_connections.load(Ordering::SeqCst), connections);
}

fn render_raw(bus_name: &str) -> (i32, String, Value) {
    let bus = CString::new(bus_name).unwrap();
    let doc = CString::new(DOC).unwrap();
    let mut stream = std::ptr::null_mut();
    let mut length = 0usize;
    let mut info = std::ptr::null_mut();
    let ok = unsafe {
        crate::bre_vbuf_render(
            bus.as_ptr(),
            doc.as_ptr(),
            1,
            0,
            &mut stream,
            &mut length,
            &mut info,
        )
    };
    let details: Value =
        serde_json::from_str(&unsafe { CStr::from_ptr(info) }.to_string_lossy()).unwrap();
    let text = if ok == 1 {
        String::from_utf16_lossy(unsafe { std::slice::from_raw_parts(stream, length) })
    } else {
        String::new()
    };
    unsafe {
        crate::bre_vbuf_free_stream(stream, length);
        crate::bre_vbuf_free_str(info);
    }
    (ok, text, details)
}

#[test]
fn a_server_of_its_own_that_cannot_be_used_leaves_the_application_on_the_bus() {
    let _guard = crate::lock_recover(&crate::GLOBAL_FFI_TEST_LOCK);
    rig();
    let missing = start("missing", Server::Missing);
    assert_read_over_the_bus(&missing, "No such file or directory");
    let refused = start("refused", Server::Refused);
    assert_read_over_the_bus(&refused, "Connection refused");
    // Answered calls enough to start the walk, then gone with calls still waiting.
    let closing = start("closing", Server::ClosesAfter(6));
    assert_read_over_the_bus(&closing, "lost during a render");
    assert_eq!(closing.p2p_connections.load(Ordering::SeqCst), 1);
    assert!(closing.p2p_calls.load(Ordering::SeqCst) >= 6);
    crate::bre_vbuf_shutdown();
}

#[test]
fn unwatching_mid_hung_walk_aborts_render_immediately_over_ffi() {
    let _guard = crate::lock_recover(&crate::GLOBAL_FFI_TEST_LOCK);
    rig();
    let stalling = start("stalling", Server::StallsOnBus);
    let bus_for_worker = stalling.bus_name.clone();
    let worker = std::thread::spawn(move || render_raw(&bus_for_worker));

    let wait_start = Instant::now();
    while stalling.p2p_calls.load(Ordering::SeqCst) < 4 {
        assert!(
            wait_start.elapsed() < Duration::from_secs(5),
            "walk never parked all window slots on stalling fake application"
        );
        std::thread::sleep(Duration::from_millis(5));
    }

    let t_cancel = Instant::now();
    let bus_c = CString::new(stalling.bus_name.as_str()).unwrap();
    let doc_c = CString::new(DOC).unwrap();
    unsafe { crate::bre_vbuf_unwatch(bus_c.as_ptr(), doc_c.as_ptr()) };

    let (ok, text, info) = worker.join().unwrap();
    let cancel_elapsed = t_cancel.elapsed();
    assert_eq!(ok, 0, "aborted render must return 0: {info}");
    assert!(text.is_empty());
    assert_eq!(info["error"], "unwatched", "{info}");
    assert!(
        cancel_elapsed < Duration::from_millis(500),
        "FFI unwatch took {cancel_elapsed:?} to abort a 10s bus RPC"
    );

    // The engine remains healthy for subsequent renders and shuts down cleanly.
    let healthy = start("healthy-after-unwatch", Server::Missing);
    let (ok, text, info) = render_raw(&healthy.bus_name);
    assert_eq!(ok, 1, "{info}");
    assert!(text.contains(TEXT), "{text:?}");

    let t_shutdown = Instant::now();
    crate::bre_vbuf_shutdown();
    assert!(
        t_shutdown.elapsed() < Duration::from_secs(1),
        "shutdown took {:?}",
        t_shutdown.elapsed()
    );
}

#[test]
fn unwatch_and_rerender_sandboxed_app_preserves_single_transport_log() {
    let _guard = crate::lock_recover(&crate::GLOBAL_FFI_TEST_LOCK);
    rig();
    let missing = start("missing-relog", Server::Missing);

    // 1st render falls back to bus and logs transport once.
    let (text1, info1) = render(&missing);
    assert!(text1.contains(TEXT), "{text1:?} {info1}");
    assert_eq!(info1["transport"], "bus", "{info1}");
    assert_eq!(info1["peerToPeerFailed"], true, "{info1}");

    // Unwatching drops the last doc (evicting the idle App + removing match rules, saving AppHint).
    let bus_c = CString::new(missing.bus_name.as_str()).unwrap();
    let doc_c = CString::new(DOC).unwrap();
    unsafe { crate::bre_vbuf_unwatch(bus_c.as_ptr(), doc_c.as_ptr()) };

    // 2nd render reconnects using AppHint without retrying P2P or emitting a 2nd transport log.
    let (text2, info2) = render(&missing);
    assert!(text2.contains(TEXT), "{text2:?} {info2}");
    assert!(
        info2.get("transport").is_none(),
        "re-rendering after unwatch must not duplicate transport log: {info2}"
    );
    crate::bre_vbuf_shutdown();
}

#[test]
fn unwatch_and_app_gone_remove_real_dbus_match_rules_and_emit_gone() {
    use std::cell::{Cell, RefCell};
    use std::rc::Rc;
    use std::sync::atomic::AtomicBool;
    use std::sync::mpsc;

    let _guard = crate::lock_recover(&crate::GLOBAL_FFI_TEST_LOCK);
    rig();

    enum Ctrl {
        EmitTextChanged(mpsc::Sender<()>),
        Close,
    }

    let spawn_bus_app = || -> (String, mpsc::Sender<Ctrl>) {
        let (name_tx, name_rx) = mpsc::channel();
        let (ctrl_tx, ctrl_rx) = mpsc::channel::<Ctrl>();
        std::thread::spawn(move || {
            zbus::block_on(async move {
                let found = discovery::find_bus_address(timeouts()).await.unwrap();
                let bus = discovery::connect_bus(&found.address, timeouts())
                    .await
                    .unwrap();
                let me = bus.unique_name().unwrap().to_string();
                name_tx.send(me.clone()).unwrap();
                let mut stream = MessageStream::from(&bus);
                loop {
                    while let Ok(cmd) = ctrl_rx.try_recv() {
                        match cmd {
                            Ctrl::EmitTextChanged(ack) => {
                                let props: HashMap<&str, Variant<'_>> = HashMap::new();
                                let sig = Message::signal(
                                    PARAGRAPH,
                                    super::EVENT_OBJECT,
                                    "TextChanged",
                                )
                                .build(&("insert", 0i32, 1i32, Variant::new("x"), props))
                                .unwrap();
                                bus.send(&sig).await.unwrap();
                                // Round-trip a cheap call on the same bus socket so dbus-daemon
                                // has processed our signal before we ack.
                                let _ = bus
                                    .call_method(
                                        Some("org.freedesktop.DBus"),
                                        "/org/freedesktop/DBus",
                                        Some("org.freedesktop.DBus"),
                                        "GetId",
                                        &(),
                                    )
                                    .await;
                                let _ = ack.send(());
                            }
                            Ctrl::Close => {
                                drop(stream);
                                let _ = bus.close().await;
                                return;
                            }
                        }
                    }
                    let tick = std::pin::pin!(mirror::time::sleep(Duration::from_millis(5)).unwrap());
                    let poll = futures_util::future::select(stream.next(), tick).await;
                    match poll {
                        futures_util::future::Either::Left((Some(Ok(call)), _)) => {
                            if call.message_type() == Type::MethodCall {
                                let _ = bus.send(&answer(&call, &me, "")).await;
                            }
                        }
                        futures_util::future::Either::Left((_, _)) => break,
                        futures_util::future::Either::Right(_) => {}
                    }
                }
            });
        });
        let name = name_rx.recv_timeout(Duration::from_secs(10)).unwrap();
        (name, ctrl_tx)
    };

    let (bus_a, ctrl_a) = spawn_bus_app();
    let (bus_b, ctrl_b) = spawn_bus_app();

    let shared = Arc::new(crate::Shared::new_for_test());
    let st = Rc::new(super::State {
        shared: shared.clone(),
        bus: RefCell::new(None),
        bus_address: RefCell::new(None),
        bus_stream: RefCell::new(None),
        bus_stream_needs_poll: Cell::new(false),
        registered: Cell::new(false),
        apps: RefCell::new(HashMap::new()),
        app_hints: RefCell::new(super::AppHints::default()),
        docs: RefCell::new(HashMap::new()),
        spawned: RefCell::new(Vec::new()),
    });
    let inbox = Arc::new(crate::Inbox::new());

    zbus::block_on(async {
        let runner = super::run_with_state(st.clone(), inbox.clone());
        let driver = async {
            // Render both bus_a and bus_b on the real rig accessibility bus.
            for (bus, handle) in [(&bus_a, 1), (&bus_b, 2)] {
                let (tx, rx) = mpsc::channel();
                assert!(inbox.send(crate::Request::Render {
                    bus: bus.clone(),
                    doc: DOC.into(),
                    handle,
                    flags: 0,
                    cancel: Arc::new(AtomicBool::new(false)),
                    reply: tx,
                }));
                let start = Instant::now();
                let reply = loop {
                    if let Ok(r) = rx.try_recv() {
                        break r;
                    }
                    assert!(start.elapsed() < Duration::from_secs(10), "render timed out");
                    mirror::time::sleep(Duration::from_millis(5)).unwrap().await;
                };
                assert!(reply.stream.is_some(), "{}", reply.info);
            }

            // Verify bounded SIGNAL_QUEUE on the shared accessibility bus stream.
            assert_eq!(
                st.bus_stream.borrow().as_ref().unwrap().max_queued().get(),
                super::SIGNAL_QUEUE
            );
            assert!(st.apps.borrow().contains_key(&bus_a));
            assert!(st.apps.borrow().contains_key(&bus_b));

            let bus_conn = st.bus.borrow().clone().unwrap();
            let mut observer = MessageStream::from(&bus_conn);

            // Unwatch bus_a -> evicts idle App and sends pipelined 1-RTT RemoveMatch to dbus-daemon.
            assert!(inbox.send(crate::Request::Unwatch {
                bus: bus_a.clone(),
                doc: DOC.into(),
            }));
            let wait_start = Instant::now();
            while st.apps.borrow().contains_key(&bus_a) || !st.spawned.borrow().is_empty() {
                assert!(wait_start.elapsed() < Duration::from_secs(5));
                mirror::time::sleep(Duration::from_millis(5)).unwrap().await;
            }
            // Wait a couple of ticks + GetId fence so dbus-daemon finishes processing RemoveMatch.
            mirror::time::sleep(Duration::from_millis(40)).unwrap().await;
            let _ = bus_conn
                .call_method(
                    Some("org.freedesktop.DBus"),
                    "/org/freedesktop/DBus",
                    Some("org.freedesktop.DBus"),
                    "GetId",
                    &(),
                )
                .await;

            // Emit TextChanged from bus_a first, then from bus_b.
            let (ack_a_tx, ack_a_rx) = mpsc::channel();
            ctrl_a.send(Ctrl::EmitTextChanged(ack_a_tx)).unwrap();
            let ack_start = Instant::now();
            while ack_a_rx.try_recv().is_err() {
                assert!(ack_start.elapsed() < Duration::from_secs(5));
                mirror::time::sleep(Duration::from_millis(5)).unwrap().await;
            }
            let (ack_b_tx, ack_b_rx) = mpsc::channel();
            ctrl_b.send(Ctrl::EmitTextChanged(ack_b_tx)).unwrap();
            let ack_start = Instant::now();
            while ack_b_rx.try_recv().is_err() {
                assert!(ack_start.elapsed() < Duration::from_secs(5));
                mirror::time::sleep(Duration::from_millis(5)).unwrap().await;
            }

            // Drain observer until bus_b's TextChanged arrives; bus_a must NOT arrive!
            let mut saw_a = false;
            let mut saw_b = false;
            let obs_deadline = Instant::now() + Duration::from_secs(5);
            while !saw_b && Instant::now() < obs_deadline {
                let tick = std::pin::pin!(mirror::time::sleep(Duration::from_millis(20)).unwrap());
                let next = futures_util::future::select(observer.next(), tick).await;
                if let futures_util::future::Either::Left((Some(Ok(m)), _)) = next
                    && m.message_type() == Type::Signal
                    && m.header().member().is_some_and(|mb| mb.as_str() == "TextChanged")
                {
                    let sender = m
                        .header()
                        .sender()
                        .map(|s| s.as_str().to_owned())
                        .unwrap_or_default();
                    if sender == bus_a {
                        saw_a = true;
                    } else if sender == bus_b {
                        saw_b = true;
                    }
                }
            }
            assert!(saw_b, "expected live bus_b signal to still arrive");
            assert!(
                !saw_a,
                "unwatched bus_a signal still arrived — RemoveMatch did not take effect!"
            );

            // Close bus_b -> real NameOwnerChanged triggers app_gone, drops doc/App/hint, emits "gone".
            let batches_before = shared.len_for_test();
            ctrl_b.send(Ctrl::Close).unwrap();
            let gone_start = Instant::now();
            while st.apps.borrow().contains_key(&bus_b)
                || st.doc(&bus_b, DOC).is_some()
                || shared.len_for_test() <= batches_before
            {
                assert!(
                    gone_start.elapsed() < Duration::from_secs(5),
                    "app_gone never fired on bus_b disconnect"
                );
                mirror::time::sleep(Duration::from_millis(5)).unwrap().await;
            }
            assert!(st.app_hints.borrow().get(&bus_b).is_none());

            let _ = ctrl_a.send(Ctrl::Close);
            inbox.send(crate::Request::Shutdown);
        };
        futures_util::future::join(runner, driver).await;
    });
}
