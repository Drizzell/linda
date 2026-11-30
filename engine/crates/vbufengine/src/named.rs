//! Identifiers for objects whose path does not end in a number. The ATK bridge and Qt number their
//! objects, and the buffer takes that number as the object's ID; WebKitGTK names each object with a
//! UUID, so its documents had no IDs and rendered empty. Such a path is given a number of its own
//! the first time it is seen, counting down monotonically from u32::MAX - 1 through (1 << 31) + 1:
//! the ATK bridge counts up from 1 and Qt up from 2^31, so neither reaches these.
//!
//! Entries created while rendering a watched document are reference-counted per document instance
//! and evicted automatically when the document is unwatched, superseded, updated, or its
//! application exits. Direct unscoped lookups (via `bre_vbuf_named_id`) are bounded by an LRU cap
//! that never evicts entries owned by live watched documents.

use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::{LazyLock, Mutex};

const FIRST: u32 = u32::MAX - 1; // 0xFFFF_FFFE (-2i32)
const MIN_ID: u32 = (1u32 << 31) + 1; // 0x8000_0001 (-2147483647i32)

/// Maximum direct/unscoped entries (not owned by any live watched document).
pub(crate) const MAX_UNSCOPED: usize = 4096;

struct Entry {
    path: String,
    /// Number of live watched documents currently owning this entry.
    doc_refs: usize,
    /// Generation tag when tracked in the unscoped LRU queue (`None` while doc-owned).
    unscoped_gen: Option<u64>,
}

struct Named {
    ids: HashMap<String, i32>,
    entries: HashMap<i32, Entry>,
    doc_sets: HashMap<u64, HashSet<i32>>,
    unscoped_queue: VecDeque<(i32, u64)>,
    unscoped_count: usize,
    gen_counter: u64,
    next_id: u32,
    max_unscoped: usize,
}

impl Default for Named {
    fn default() -> Self {
        Self::with_max_unscoped(MAX_UNSCOPED)
    }
}

impl Named {
    fn with_max_unscoped(max_unscoped: usize) -> Self {
        Self {
            ids: HashMap::new(),
            entries: HashMap::new(),
            doc_sets: HashMap::new(),
            unscoped_queue: VecDeque::new(),
            unscoped_count: 0,
            gen_counter: 0,
            next_id: FIRST,
            max_unscoped: max_unscoped.max(1),
        }
    }

    fn alloc_id(&mut self) -> i32 {
        let span = FIRST - MIN_ID + 1;
        for _ in 0..span {
            let cur = self.next_id;
            self.next_id = if cur == MIN_ID { FIRST } else { cur - 1 };
            let id = cur as i32;
            if !self.entries.contains_key(&id) {
                return id;
            }
        }
        0
    }

    fn compact_unscoped_queue(&mut self) {
        if self.unscoped_queue.len() <= self.max_unscoped.saturating_mul(2) {
            return;
        }
        self.unscoped_queue.retain(|&(qid, qgen)| {
            self.entries
                .get(&qid)
                .is_some_and(|e| e.doc_refs == 0 && e.unscoped_gen == Some(qgen))
        });
    }

    fn evict_unscoped_overflow(&mut self) {
        while self.unscoped_count > self.max_unscoped {
            let Some((old_id, old_gen)) = self.unscoped_queue.pop_front() else {
                self.unscoped_count = 0;
                break;
            };
            let is_live_unscoped = self
                .entries
                .get(&old_id)
                .is_some_and(|e| e.doc_refs == 0 && e.unscoped_gen == Some(old_gen));
            if is_live_unscoped && let Some(e) = self.entries.remove(&old_id) {
                self.ids.remove(&e.path);
                self.unscoped_count = self.unscoped_count.saturating_sub(1);
            }
        }
        self.compact_unscoped_queue();
    }

    fn decrement_doc_ref(&mut self, id: i32) {
        let evict = if let Some(e) = self.entries.get_mut(&id) {
            e.doc_refs = e.doc_refs.saturating_sub(1);
            e.doc_refs == 0 && e.unscoped_gen.is_none()
        } else {
            false
        };
        if evict && let Some(e) = self.entries.remove(&id) {
            self.ids.remove(&e.path);
        }
    }

    fn id_unscoped(&mut self, path: &str) -> i32 {
        if let Some(&id) = self.ids.get(path) {
            if let Some(e) = self.entries.get_mut(&id) {
                if e.doc_refs > 0 {
                    // Doc-owned entries stay strictly owned by their live doc(s) so release_doc
                    // evicts them cleanly without pinning them in the unscoped LRU.
                    return id;
                }
                self.gen_counter = self.gen_counter.wrapping_add(1);
                let g = self.gen_counter;
                e.unscoped_gen = Some(g);
                if let Some((back_id, back_gen)) = self.unscoped_queue.back_mut()
                    && *back_id == id
                {
                    *back_gen = g;
                } else {
                    self.unscoped_queue.push_back((id, g));
                }
                self.compact_unscoped_queue();
            }
            return id;
        }
        let id = self.alloc_id();
        if id == 0 {
            return 0;
        }
        self.gen_counter = self.gen_counter.wrapping_add(1);
        let g = self.gen_counter;
        self.ids.insert(path.to_owned(), id);
        self.entries.insert(
            id,
            Entry {
                path: path.to_owned(),
                doc_refs: 0,
                unscoped_gen: Some(g),
            },
        );
        self.unscoped_queue.push_back((id, g));
        self.unscoped_count += 1;
        self.evict_unscoped_overflow();
        id
    }

    fn id_for_doc(&mut self, doc_id: u64, path: &str) -> i32 {
        if let Some(&id) = self.ids.get(path) {
            if self.doc_sets.entry(doc_id).or_default().insert(id)
                && let Some(e) = self.entries.get_mut(&id)
            {
                e.doc_refs += 1;
                if e.unscoped_gen.take().is_some() {
                    self.unscoped_count = self.unscoped_count.saturating_sub(1);
                }
            }
            return id;
        }
        let id = self.alloc_id();
        if id == 0 {
            return 0;
        }
        self.ids.insert(path.to_owned(), id);
        self.entries.insert(
            id,
            Entry {
                path: path.to_owned(),
                doc_refs: 1,
                unscoped_gen: None,
            },
        );
        self.doc_sets.entry(doc_id).or_default().insert(id);
        id
    }

    fn clone_doc(&mut self, from_doc_id: u64, to_doc_id: u64) {
        if from_doc_id == to_doc_id {
            return;
        }
        let Some(ids) = self.doc_sets.get(&from_doc_id).cloned() else {
            return;
        };
        if ids.is_empty() {
            return;
        }
        let dest = self.doc_sets.entry(to_doc_id).or_default();
        for id in ids {
            if dest.insert(id)
                && let Some(e) = self.entries.get_mut(&id)
            {
                e.doc_refs += 1;
            }
        }
    }

    fn prune_doc(&mut self, doc_id: u64, keep: &HashSet<i32>) {
        let mut stale = Vec::new();
        let remove_doc = if let Some(set) = self.doc_sets.get_mut(&doc_id) {
            set.retain(|id| {
                if keep.contains(id) {
                    true
                } else {
                    stale.push(*id);
                    false
                }
            });
            set.is_empty()
        } else {
            false
        };
        if remove_doc {
            self.doc_sets.remove(&doc_id);
        }
        for id in stale {
            self.decrement_doc_ref(id);
        }
    }

    fn detach_doc_paths(&mut self, doc_id: u64, paths: &[String], keep: &HashSet<i32>) {
        if paths.is_empty() {
            return;
        }
        let mut stale = Vec::new();
        let remove_doc = if let Some(set) = self.doc_sets.get_mut(&doc_id) {
            for p in paths {
                if let Some(&id) = self.ids.get(p)
                    && !keep.contains(&id)
                    && set.remove(&id)
                {
                    stale.push(id);
                }
            }
            set.is_empty()
        } else {
            false
        };
        if remove_doc {
            self.doc_sets.remove(&doc_id);
        }
        for id in stale {
            self.decrement_doc_ref(id);
        }
    }

    fn release_doc(&mut self, doc_id: u64) {
        if let Some(ids) = self.doc_sets.remove(&doc_id) {
            for id in ids {
                self.decrement_doc_ref(id);
            }
        }
    }

    fn clear(&mut self) {
        self.ids.clear();
        self.entries.clear();
        self.doc_sets.clear();
        self.unscoped_queue.clear();
        self.unscoped_count = 0;
        // Preserve next_id and gen_counter so restarted sessions never collide with prior IDs.
    }

    fn path(&self, id: i32) -> Option<String> {
        self.entries.get(&id).map(|e| e.path.clone())
    }
}

static NAMED: LazyLock<Mutex<Named>> = LazyLock::new(Mutex::default);

fn id_in(table: &Mutex<Named>, path: &str) -> i32 {
    crate::lock_recover(table).id_unscoped(path)
}

fn id_for_doc_in(table: &Mutex<Named>, doc_id: u64, path: &str) -> i32 {
    crate::lock_recover(table).id_for_doc(doc_id, path)
}

fn path_in(table: &Mutex<Named>, id: i32) -> Option<String> {
    crate::lock_recover(table).path(id)
}

/// The ID of a path whose last part is not a number, given one if it has none yet.
pub fn id(path: &str) -> i32 {
    id_in(&NAMED, path)
}

/// The ID of a path owned by the watched document `doc_id`.
pub(crate) fn id_for_doc(doc_id: u64, path: &str) -> i32 {
    id_for_doc_in(&NAMED, doc_id, path)
}

/// Shares `from_doc_id`'s owned IDs with `to_doc_id` (used when a new render supersedes a live doc
/// so shared UUID paths keep stable IDs until the new render prunes obsolete ones).
pub(crate) fn clone_doc(from_doc_id: u64, to_doc_id: u64) {
    crate::lock_recover(&NAMED).clone_doc(from_doc_id, to_doc_id);
}

/// Releases any IDs owned by `doc_id` that are not in `keep`.
pub(crate) fn prune_doc(doc_id: u64, keep: &HashSet<i32>) {
    crate::lock_recover(&NAMED).prune_doc(doc_id, keep);
}

/// Releases specific removed paths from `doc_id` unless their IDs are in `keep`.
pub(crate) fn detach_doc_paths(doc_id: u64, paths: &[String], keep: &HashSet<i32>) {
    if paths.is_empty() {
        return;
    }
    crate::lock_recover(&NAMED).detach_doc_paths(doc_id, paths, keep);
}

/// Idempotently releases every ID owned by `doc_id`, evicting entries with no remaining owners.
pub(crate) fn release_doc(doc_id: u64) {
    crate::lock_recover(&NAMED).release_doc(doc_id);
}

/// Evicts all entries on engine shutdown while preserving the monotonic ID counter.
pub(crate) fn clear() {
    crate::lock_recover(&NAMED).clear();
}

/// The path given the ID, if one was.
pub fn path(id: i32) -> Option<String> {
    path_in(&NAMED, id)
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;

    #[test]
    fn a_named_path_keeps_its_id_and_leads_back_to_it() {
        let _guard = crate::lock_recover(&crate::GLOBAL_FFI_TEST_LOCK);
        let a = "/org/a11y/atspi/accessible/9aeab73a_d0d4_4d11_a74f_6b13de39d0d7";
        let b = "/org/a11y/atspi/accessible/27ab826a_05ab_456d_b838_b8736bc66fc4";
        let (ia, ib) = (id(a), id(b));
        assert_ne!(ia, ib);
        assert_eq!(id(a), ia);
        assert!((ia as u32) > 1 << 31 && (ib as u32) > 1 << 31);
        assert_eq!(path(ia).as_deref(), Some(a));
        assert_eq!(path(ib).as_deref(), Some(b));
        assert_eq!(path(5), None);
    }

    #[test]
    fn poisoned_mutex_recovers_without_panicking() {
        let table = Arc::new(Mutex::new(Named::with_max_unscoped(8)));
        let pre = id_in(&table, "/org/a11y/atspi/accessible/pre");
        assert_ne!(pre, 0);

        let poison_ref = table.clone();
        let handle = std::thread::spawn(move || {
            let _guard = poison_ref.lock().unwrap();
            panic!("intentional poison");
        });
        assert!(handle.join().is_err());
        assert!(table.is_poisoned());

        assert_eq!(id_in(&table, "/org/a11y/atspi/accessible/pre"), pre);
        assert_eq!(
            path_in(&table, pre).as_deref(),
            Some("/org/a11y/atspi/accessible/pre")
        );

        let doc_id = id_for_doc_in(&table, 1, "/org/a11y/atspi/accessible/doc_post");
        assert_ne!(doc_id, pre);
        assert_eq!(
            path_in(&table, doc_id).as_deref(),
            Some("/org/a11y/atspi/accessible/doc_post")
        );
        crate::lock_recover(&table).prune_doc(1, &HashSet::from([doc_id]));
        crate::lock_recover(&table).detach_doc_paths(
            1,
            &["/org/a11y/atspi/accessible/doc_post".to_owned()],
            &HashSet::new(),
        );
        assert_eq!(path_in(&table, doc_id), None);
        crate::lock_recover(&table).release_doc(1);
        crate::lock_recover(&table).clear();
        assert_eq!(path_in(&table, pre), None);
    }

    #[test]
    fn evicting_doc_frees_unshared_entries_keeps_shared_and_never_collides_ids() {
        let mut n = Named::with_max_unscoped(4);
        let p1 = "/org/a11y/webkit/uuid-1";
        let p2 = "/org/a11y/webkit/uuid-2";
        let p3 = "/org/a11y/webkit/uuid-3";
        let p4 = "/org/a11y/webkit/uuid-4";

        let id1 = n.id_for_doc(1, p1);
        let id2 = n.id_for_doc(1, p2);
        let id2_b = n.id_for_doc(2, p2);
        let id3 = n.id_for_doc(2, p3);
        assert_eq!(id2, id2_b);
        assert_ne!(id1, id2);
        assert_ne!(id2, id3);
        for id in [id1, id2, id3] {
            assert!(id < 0 && (id as u32) > (1 << 31));
        }
        assert_eq!(n.ids.len(), n.entries.len());

        // Calling unscoped id() on a doc-owned entry returns its ID without pinning it past release_doc.
        assert_eq!(n.id_unscoped(p1), id1);
        assert_eq!(n.unscoped_count, 0);

        // Release doc 1 (and confirm idempotency on second release).
        n.release_doc(1);
        n.release_doc(1);
        assert_eq!(n.path(id1), None, "unshared doc 1 path must be evicted");
        assert_eq!(n.path(id2).as_deref(), Some(p2), "shared path must stay");
        assert_eq!(n.path(id3).as_deref(), Some(p3));
        assert_eq!(n.ids.len(), n.entries.len());

        // Insert p4 after eviction: monotonic ID generator must NOT collide with surviving id2/id3.
        let id4 = n.id_for_doc(2, p4);
        assert_ne!(id4, id2);
        assert_ne!(id4, id3);
        assert_ne!(id4, id1);
        assert_eq!(n.path(id4).as_deref(), Some(p4));

        // Prune doc 2 to keep only id2 and id4 -> id3 evicted.
        n.prune_doc(2, &HashSet::from([id2, id4]));
        assert_eq!(n.path(id3), None);
        assert_eq!(n.path(id2).as_deref(), Some(p2));
        assert_eq!(n.path(id4).as_deref(), Some(p4));

        // detach_doc_paths respects keep set and evicts unkept paths.
        n.detach_doc_paths(2, &[p2.to_owned(), p4.to_owned()], &HashSet::from([id2]));
        assert_eq!(n.path(id2).as_deref(), Some(p2));
        assert_eq!(n.path(id4), None);

        // clone_doc shares refs cleanly across superseding doc 3.
        n.clone_doc(2, 3);
        n.release_doc(2);
        assert_eq!(n.path(id2).as_deref(), Some(p2));
        n.release_doc(3);
        assert_eq!(n.path(id2), None);
        assert!(n.ids.is_empty());
        assert!(n.entries.is_empty());
        assert!(n.doc_sets.is_empty());
    }

    #[test]
    fn unscoped_lru_evicts_oldest_compacts_queue_and_never_evicts_doc_entries() {
        let mut n = Named::with_max_unscoped(4);
        let doc_p = "/org/a11y/webkit/pinned-doc";
        let doc_id = n.id_for_doc(10, doc_p);

        // Promote an unscoped path into a doc -> unscoped_count drops and it becomes immune.
        let promoted_p = "/org/a11y/webkit/promoted";
        let promoted_id = n.id_unscoped(promoted_p);
        assert_eq!(n.unscoped_count, 1);
        assert_eq!(n.id_for_doc(10, promoted_p), promoted_id);
        assert_eq!(n.unscoped_count, 0);

        // Insert 4 unscoped entries u0..u3, then touch u0 repeatedly so u1 becomes LRU oldest
        // and verify unscoped_queue compacts cleanly.
        let mut u_ids = Vec::new();
        for i in 0..4 {
            u_ids.push(n.id_unscoped(&format!("/org/a11y/webkit/u{i}")));
        }
        for _ in 0..20 {
            assert_eq!(n.id_unscoped("/org/a11y/webkit/u0"), u_ids[0]);
            assert_eq!(n.id_unscoped("/org/a11y/webkit/u2"), u_ids[2]);
        }
        assert!(
            n.unscoped_queue.len() <= n.max_unscoped * 2,
            "unscoped queue must compact: {}",
            n.unscoped_queue.len()
        );

        // Insert 100 more unscoped paths: cap stays <= 4, oldest evicted, newest + doc paths survive.
        let mut last_ids = Vec::new();
        for i in 4..104 {
            last_ids.push(n.id_unscoped(&format!("/org/a11y/webkit/u{i}")));
        }
        assert_eq!(n.unscoped_count, 4);
        assert_eq!(n.ids.len(), n.entries.len());
        assert_eq!(n.entries.len(), 6, "2 doc entries + 4 unscoped entries");
        assert_eq!(n.path(doc_id).as_deref(), Some(doc_p));
        assert_eq!(n.path(promoted_id).as_deref(), Some(promoted_p));
        assert_eq!(n.path(u_ids[0]), None);
        assert_eq!(n.path(u_ids[1]), None);
        for (offset, &id) in last_ids[last_ids.len() - 4..].iter().enumerate() {
            let expected = format!("/org/a11y/webkit/u{}", 100 + offset);
            assert_eq!(n.path(id).as_deref(), Some(expected.as_str()));
        }
    }

    #[test]
    fn wraparound_skips_live_ids_and_clear_preserves_monotonic_counter() {
        let mut n = Named::with_max_unscoped(16);
        let pinned = n.id_for_doc(1, "/org/a11y/webkit/first");
        assert_eq!(pinned, FIRST as i32);

        // Position counter right at MIN_ID so the next allocation wraps back to FIRST,
        // where `pinned` is still live and must be skipped.
        n.next_id = MIN_ID;
        let at_min = n.id_for_doc(1, "/org/a11y/webkit/min");
        assert_eq!(at_min, MIN_ID as i32);
        assert!((at_min as u32) > (1 << 31) && at_min < 0);

        let wrapped = n.id_for_doc(1, "/org/a11y/webkit/wrapped");
        assert_ne!(wrapped, pinned, "wraparound must skip live occupied ID");
        assert_eq!(wrapped, (FIRST - 1) as i32);
        assert_eq!(n.path(pinned).as_deref(), Some("/org/a11y/webkit/first"));

        // clear() empties all maps while keeping next_id advancing monotonically.
        let before_clear = n.next_id;
        n.clear();
        assert!(n.ids.is_empty());
        assert!(n.entries.is_empty());
        assert!(n.doc_sets.is_empty());
        assert_eq!(n.unscoped_count, 0);
        assert_eq!(n.next_id, before_clear);
        let after = n.id_unscoped("/org/a11y/webkit/after-clear");
        assert_eq!(after, before_clear as i32);
        assert_ne!(after, wrapped);
    }
}
