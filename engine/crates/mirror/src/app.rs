//! Finding an application on the desktop, activating its bridge and opening
//! a peer-to-peer connection to it.

use std::collections::HashSet;
use std::time::{Duration, Instant};

use futures_util::future::try_join;
use zbus::Connection;

use crate::Error;
use crate::client::Client;
use crate::consts::{
    IFACE_ACCESSIBLE, IFACE_APPLICATION, IFACE_PROPERTIES, REGISTRY_NAME, ROLE_DOCUMENT_WEB,
    ROOT_PATH,
};
use crate::decode::{self, ObjRef};
use crate::discovery::Peer;
use crate::time;

pub async fn desktop_apps(bus: &Connection) -> Result<Vec<ObjRef>, Error> {
    let reg = Client::bus(bus.clone(), REGISTRY_NAME);
    let msg = reg
        .request(ROOT_PATH, IFACE_ACCESSIBLE, "GetChildren", &())
        .await?;
    reg.decode(
        &msg,
        ROOT_PATH,
        IFACE_ACCESSIBLE,
        "GetChildren",
        "a(so)",
        decode::children,
    )
}

pub async fn property_string(
    client: &Client,
    path: &str,
    iface: &str,
    name: &str,
) -> Result<String, Error> {
    let msg = client
        .request(path, IFACE_PROPERTIES, "Get", &(iface, name))
        .await?;
    client.decode(
        &msg,
        path,
        IFACE_PROPERTIES,
        "Get",
        "v holding s",
        decode::string_property,
    )
}

/// The unique bus name of the first registered application whose accessible
/// name contains `want`, ignoring case. Polls until `timeout`.
pub async fn find_app(bus: &Connection, want: &str, timeout: Duration) -> Result<String, Error> {
    let end = Instant::now() + timeout;
    let want = want.to_lowercase();
    loop {
        for app in desktop_apps(bus).await.unwrap_or_default() {
            let c = Client::bus(bus.clone(), &app.bus);
            if let Ok(name) = property_string(&c, &app.path, IFACE_ACCESSIBLE, "Name").await
                && name.to_lowercase().contains(&want)
            {
                return Ok(app.bus);
            }
        }
        if Instant::now() >= end {
            return Err(Error::NotFound(format!(
                "no application named like {want:?}"
            )));
        }
        time::sleep(Duration::from_millis(250))?.await;
    }
}

/// `GetApplicationBusAddress` sent over the bus. Besides returning the
/// peer-to-peer address, this is what activates the application's bridge: it
/// builds the bridge cache and registers `/org/a11y/atspi/cache`. Returns an
/// empty string when the application offers no peer-to-peer server. `bus`
/// must be a bus client: the same call over a peer-to-peer connection would
/// need one to exist already.
pub async fn activate(bus: &Client) -> Result<String, Error> {
    activate_at(bus, ROOT_PATH).await
}

/// [`activate`] on an application whose root is at `root`, for toolkits
/// that keep it away from the standard path.
pub async fn activate_at(bus: &Client, root: &str) -> Result<String, Error> {
    let member = "GetApplicationBusAddress";
    let msg = bus.request(root, IFACE_APPLICATION, member, &()).await?;
    bus.decode(&msg, root, IFACE_APPLICATION, member, "s", decode::string)
}

/// The application object `path` says it belongs to, through
/// `Accessible.GetApplication`.
pub async fn application_of(client: &Client, path: &str) -> Result<ObjRef, Error> {
    let member = "GetApplication";
    let msg = client.request(path, IFACE_ACCESSIBLE, member, &()).await?;
    client.decode(
        &msg,
        path,
        IFACE_ACCESSIBLE,
        member,
        "(so)",
        decode::obj_ref,
    )
}

/// Retries `GetItems` while it answers UnknownMethod, which means activation
/// has not finished, and returns the first real answer.
pub async fn get_items_once_active(
    client: &Client,
    timeout: Duration,
) -> Result<Vec<decode::CacheItem>, Error> {
    let end = Instant::now() + timeout;
    loop {
        match crate::fetch::get_items(client).await {
            Err(Error::Call(c)) if c.kind.is_unknown_method() && Instant::now() < end => {
                time::sleep(Duration::from_millis(100))?.await;
            }
            r => return r,
        }
    }
}

/// The process and user that own `name` on the bus, as the bus daemon saw
/// them when that connection was made.
pub async fn owner(bus: &Connection, name: &str) -> Result<Peer, Error> {
    let ask = |member: &'static str| async move {
        let msg = bus
            .call_method(
                Some("org.freedesktop.DBus"),
                "/org/freedesktop/DBus",
                Some("org.freedesktop.DBus"),
                member,
                &name,
            )
            .await?;
        Ok::<u32, Error>(msg.body().deserialize()?)
    };
    let (pid, uid) = try_join(
        ask("GetConnectionUnixProcessID"),
        ask("GetConnectionUnixUser"),
    )
    .await?;
    Ok(Peer { pid, uid })
}

/// Registers an event class with the registry, as a client that wants
/// events must, so the registry and every bridge count it as a listener.
pub async fn register_event(bus: &Connection, event: &str) -> Result<(), Error> {
    let reg = Client::bus(bus.clone(), REGISTRY_NAME);
    reg.request(
        crate::consts::REGISTRY_PATH,
        "org.a11y.atspi.Registry",
        "RegisterEvent",
        &(event, Vec::<&str>::new()),
    )
    .await?;
    Ok(())
}

/// How many objects [`find_document`] looks at before it gives up. An
/// application's own windows and toolbars come to a few thousand at most,
/// and documents are not descended into.
pub const FIND_DOCUMENT_MAX_OBJECTS: usize = 100_000;

/// Depth first from the application root for a web document whose name
/// contains `title`, without descending into other documents. Each object is
/// looked at once, however the application lists it.
pub async fn find_document(client: &Client, title: &str) -> Result<Option<String>, Error> {
    let mut stack = vec![ROOT_PATH.to_owned()];
    let mut seen = HashSet::new();
    while let Some(p) = stack.pop() {
        if !seen.insert(p.clone()) {
            continue;
        }
        if seen.len() > FIND_DOCUMENT_MAX_OBJECTS {
            return Err(Error::NotFound(format!(
                "no document titled {title:?} among the first {FIND_DOCUMENT_MAX_OBJECTS} objects"
            )));
        }
        let Ok(msg) = client.call(&p, IFACE_ACCESSIBLE, "GetRole", &()).await else {
            continue;
        };
        let role = client.decode(&msg, &p, IFACE_ACCESSIBLE, "GetRole", "u", decode::role)?;
        if role == ROLE_DOCUMENT_WEB {
            let name = property_string(client, &p, IFACE_ACCESSIBLE, "Name")
                .await
                .unwrap_or_default();
            if name.contains(title) {
                return Ok(Some(p));
            }
            continue;
        }
        let Ok(msg) = client.call(&p, IFACE_ACCESSIBLE, "GetChildren", &()).await else {
            continue;
        };
        let kids = client.decode(
            &msg,
            &p,
            IFACE_ACCESSIBLE,
            "GetChildren",
            "a(so)",
            decode::children,
        )?;
        stack.extend(
            kids.into_iter()
                .rev()
                .filter(|k| !k.is_null() && k.bus == client.app_bus)
                .map(|k| k.path),
        );
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use std::os::unix::net::UnixStream;
    use std::time::Duration;

    use futures_util::StreamExt;
    use futures_util::future::{Either, select};
    use zbus::message::Type;
    use zbus::{Guid, Message, MessageStream};

    use super::*;

    #[test]
    fn owner_pipelines_pid_and_uid_concurrently_and_fails_fast_on_error() {
        // 1. Barrier test: fake server holds both calls until 2 are simultaneously in flight.
        // Sequential execution deterministically times out at 500ms; pipelined try_join finishes immediately.
        let peer = zbus::block_on(async {
            let (ours, theirs) = UnixStream::pair().unwrap();
            let server = zbus::connection::Builder::unix_stream(theirs)
                .server(Guid::generate())
                .p2p()
                .build();
            let client = zbus::connection::Builder::unix_stream(ours)
                .p2p()
                .method_timeout(Duration::from_millis(500))
                .build();
            let (server, client) = futures_util::future::join(server, client).await;
            let server = server.unwrap();
            let client = client.unwrap();

            let serving = std::pin::pin!(async {
                let mut calls = MessageStream::from(&server);
                let mut held = Vec::new();
                while let Some(Ok(call)) = calls.next().await {
                    if call.message_type() != Type::MethodCall {
                        continue;
                    }
                    held.push(call);
                    if held.len() == 2 {
                        for c in held.drain(..) {
                            let hdr = c.header();
                            let member = hdr.member().map(|m| m.as_str()).unwrap_or("");
                            let target: String = c.body().deserialize().unwrap();
                            assert_eq!(target, ":1.42");
                            let val: u32 = match member {
                                "GetConnectionUnixProcessID" => 4242,
                                "GetConnectionUnixUser" => 1000,
                                other => panic!("unexpected member {other}"),
                            };
                            let r = Message::method_return(&c.header()).build(&val).unwrap();
                            let _ = server.send(&r).await;
                        }
                    }
                }
            });
            let testing = std::pin::pin!(owner(&client, ":1.42"));
            match select(testing, serving).await {
                Either::Left((res, _)) => res,
                Either::Right(_) => panic!("fake server stopped before replying"),
            }
        })
        .expect("pipelined owner() must satisfy the 2-call concurrency barrier");
        assert_eq!(peer, Peer { pid: 4242, uid: 1000 });

        // 2. Fail-fast test: an error on one call fails owner() promptly without waiting for the sibling timeout.
        let (res, elapsed) = zbus::block_on(async {
            let (ours, theirs) = UnixStream::pair().unwrap();
            let server = zbus::connection::Builder::unix_stream(theirs)
                .server(Guid::generate())
                .p2p()
                .build();
            let client = zbus::connection::Builder::unix_stream(ours)
                .p2p()
                .method_timeout(Duration::from_secs(5))
                .build();
            let (server, client) = futures_util::future::join(server, client).await;
            let server = server.unwrap();
            let client = client.unwrap();

            let serving = std::pin::pin!(async {
                let mut calls = MessageStream::from(&server);
                while let Some(Ok(call)) = calls.next().await {
                    if call.message_type() != Type::MethodCall {
                        continue;
                    }
                    let hdr = call.header();
                    let member = hdr.member().map(|m| m.as_str()).unwrap_or("");
                    if member == "GetConnectionUnixProcessID" {
                        let err = Message::error(
                            &call.header(),
                            "org.freedesktop.DBus.Error.NameHasNoOwner",
                        )
                        .build(&("no such owner",))
                        .unwrap();
                        let _ = server.send(&err).await;
                    }
                    // Intentionally leave GetConnectionUnixUser unanswered to verify fail-fast cancellation.
                }
            });
            let t0 = Instant::now();
            let testing = std::pin::pin!(owner(&client, ":1.gone"));
            let res = match select(testing, serving).await {
                Either::Left((res, _)) => res,
                Either::Right(_) => panic!("fake server stopped"),
            };
            (res, t0.elapsed())
        });
        assert!(res.is_err(), "expected error reply, got {res:?}");
        assert!(
            elapsed < Duration::from_secs(1),
            "owner() waited {elapsed:?} instead of failing fast"
        );
    }
}
