//! pwsink_shutdown, in a binary of its own: the library's engine is the process's, and once shut
//! down it is not started again, which would leave every other test in the binary without it.
//! Started inside tests/linux/rig only, as tests/rig.rs is.

use pwsink::{pwsink_close, pwsink_connected, pwsink_init, pwsink_open, pwsink_shutdown};

/// Refuses to go on outside the rig's sandbox, by the same signs tests/linux/harness.py checks.
fn require_rig() {
    let first = std::fs::read_to_string("/proc/1/comm").unwrap_or_default();
    assert!(
        std::env::var_os("LINDA_RIG").is_some_and(|v| v == "1")
            && first.trim() == "bwrap"
            && !std::path::Path::new("/run/user").exists(),
        "refusing to initialise PipeWire outside tests/linux/rig"
    );
}

/// The names of this process's threads.
fn threads() -> Vec<String> {
    std::fs::read_dir("/proc/self/task")
        .unwrap()
        .filter_map(|task| std::fs::read_to_string(task.ok()?.path().join("comm")).ok())
        .map(|name| name.trim().to_owned())
        .collect()
}

#[test]
fn shutdown_ends_the_thread_and_the_library_stays_down() {
    require_rig();
    // Before the library is started, there is nothing to shut down, and it can still start.
    pwsink_shutdown();
    assert_eq!(pwsink_init(), 0);
    assert!(
        threads().iter().any(|name| name == "pwsink"),
        "{:?}",
        threads()
    );
    let mut err = 0;
    let s = unsafe { pwsink_open(1, 1, 8000, 16, std::ptr::null(), &mut err) };
    assert!(!s.is_null(), "{err}");
    unsafe { pwsink_close(s) };

    pwsink_shutdown();
    assert!(
        !threads().iter().any(|name| name == "pwsink"),
        "{:?}",
        threads()
    );
    assert_eq!(pwsink_connected(), 0);
    assert_eq!(pwsink_init(), -libc::ESHUTDOWN);
    let s = unsafe { pwsink_open(1, 1, 8000, 16, std::ptr::null(), &mut err) };
    assert!(s.is_null());
    assert_eq!(err, -libc::ESHUTDOWN);
    // A second time does nothing.
    pwsink_shutdown();
}
