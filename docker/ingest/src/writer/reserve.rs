//! Disk space kept back for the spool, so that a full disk cannot block the writer for good.
//!
//! Opening the spool allocates new segment files. When the spool itself has filled the disk that fails, so nothing
//! can be sent, and nothing sent means no space is freed. The writer therefore keeps a file of [`RESERVE_BYTES`]
//! next to the spool and deletes it only when QuestDB can be reached again; the old frames are then sent before any
//! new row is taken, and the file is written again.

use super::wire::{Wire, WireError};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Two segments of 4 MiB (the active one and its spare), twice.
const RESERVE_BYTES: usize = 16 << 20;
/// How long one connect sends old frames before it looks at the space again. Below `stop_timeout`.
const DRAIN: Duration = Duration::from_secs(10);

/// The space kept back; a trait so that the recovery is tested without a full disk.
pub trait Space: Send {
    /// Make sure the reserve is there. False: the disk has no room for it.
    fn keep(&mut self) -> bool;
    /// Give the reserve up.
    fn release(&mut self);
}

pub struct ReserveFile {
    path: PathBuf,
}

impl ReserveFile {
    pub fn new(sf_dir: &Path) -> Self {
        Self {
            path: sf_dir.join("reserve.bin"),
        }
    }

    /// Real blocks, not a sparse file.
    fn write(&self) -> std::io::Result<()> {
        let mut file = std::fs::File::create(&self.path)?;
        let block = [0u8; 64 << 10];
        for _ in 0..RESERVE_BYTES / block.len() {
            file.write_all(&block)?;
        }
        file.sync_all()
    }
}

impl Space for ReserveFile {
    fn keep(&mut self) -> bool {
        if std::fs::metadata(&self.path).is_ok_and(|m| m.len() == RESERVE_BYTES as u64) {
            return true;
        }
        let written = self.write();
        if written.is_err() {
            self.release(); // a partial file would only use up what is left
        }
        written.is_ok()
    }

    fn release(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

/// Opens connections and recovers from a full disk.
pub struct Reserve<S> {
    space: S,
    /// The reserve is given up: old frames go out before new rows are taken.
    draining: bool,
}

impl<S: Space> Reserve<S> {
    pub fn new(space: S) -> Self {
        Self {
            space,
            draining: false,
        }
    }

    /// `open` a connection. When that fails for lack of space (`is_full`) and QuestDB answers (`reachable`), the
    /// reserve is released and the spool drained; the connection is returned only once the reserve is back.
    pub fn connect(
        &mut self,
        mut open: impl FnMut() -> Result<Box<dyn Wire>, WireError>,
        is_full: impl Fn(&WireError) -> bool,
        reachable: impl Fn() -> bool,
    ) -> Result<Box<dyn Wire>, WireError> {
        let mut wire = match open() {
            Ok(wire) => wire,
            Err(e) if is_full(&e) && reachable() => {
                log::warn!("the spool disk is full; using the reserve to send what it holds");
                self.draining = true;
                self.space.release();
                open()?
            }
            Err(e) => return Err(e),
        };
        if !self.draining {
            if !self.space.keep() {
                log::warn!("no room for the spool's reserve: the spool disk is almost full");
            }
            return Ok(wire);
        }
        let sent = wire.settle(DRAIN);
        if !self.space.keep() {
            return Err(WireError::Other(
                "the spool disk is still full; sending what it holds".into(),
            ));
        }
        self.draining = false;
        log::info!("the spool disk has room again (old frames all sent: {sent})");
        Ok(wire)
    }
}

/// The client reports a full disk only in its message text: the `Debug` form of the operating system error, as seen
/// from a real full disk, is
/// `Segment(Io(Os { code: 28, kind: StorageFull, message: "No space left on device" }))`; its `Display` form ends
/// in `No space left on device (os error 28)`.
pub fn is_full(e: &WireError) -> bool {
    matches!(
        e,
        WireError::Other(m)
            if m.contains("StorageFull")
                || m.contains("No space left")
                || m.contains("os error 28")
                || m.contains("code: 28,")
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::instrument::Instrument;
    use crate::writer::wire::{Stamped, WireStatus};
    use std::cell::Cell;
    use std::sync::Arc;
    use std::sync::atomic::{AtomicU32, Ordering::SeqCst};

    /// `settle` counts its calls; everything else is unused here.
    struct Old(Arc<AtomicU32>);

    impl Wire for Old {
        fn frame_cap(&self) -> usize {
            0
        }
        fn frame_len(&self) -> usize {
            0
        }
        fn frame_rows(&self) -> usize {
            0
        }
        fn append(&mut self, _: &Instrument, _: &Stamped) -> Result<(), WireError> {
            Ok(())
        }
        fn rewind_row(&mut self) {}
        fn publish(&mut self) -> Result<(), WireError> {
            Ok(())
        }
        fn clear_frame(&mut self) {}
        fn drive(&mut self) -> Result<bool, WireError> {
            Ok(false)
        }
        fn status(&self) -> WireStatus {
            WireStatus::default()
        }
        fn settle(&mut self, _: Duration) -> bool {
            self.0.fetch_add(1, SeqCst);
            true
        }
    }

    /// `room`: how many `keep` calls fail before one succeeds.
    struct Disk {
        kept: bool,
        failures: u32,
    }

    impl Space for Disk {
        fn keep(&mut self) -> bool {
            if !self.kept && self.failures > 0 {
                self.failures -= 1;
                return false;
            }
            self.kept = true;
            true
        }
        fn release(&mut self) {
            self.kept = false;
        }
    }

    fn full() -> WireError {
        WireError::Other(
            r#"Segment(Io(Os { code: 28, kind: StorageFull, message: "No space left on device" }))"#
                .into(),
        )
    }

    #[test]
    fn the_texts_of_a_full_disk_are_recognised_and_others_are_not() {
        assert!(is_full(&full()));
        assert!(is_full(&WireError::Other(
            "could not write: No space left on device (os error 28)".into()
        )));
        assert!(!is_full(&WireError::Other("connection refused".into())));
        assert!(!is_full(&WireError::Terminal("StorageFull".into())));
    }

    #[test]
    fn a_healthy_connect_keeps_the_reserve_and_does_not_drain() {
        let settled = Arc::new(AtomicU32::new(0));
        let mut r = Reserve::new(Disk {
            kept: false,
            failures: 0,
        });
        let open = || Ok(Box::new(Old(settled.clone())) as Box<dyn Wire>);
        assert!(r.connect(open, is_full, || true).is_ok());
        assert!(r.space.kept && !r.draining);
        assert_eq!(settled.load(SeqCst), 0);
    }

    #[test]
    fn the_reserve_stays_while_questdb_is_away_or_the_error_is_another() {
        let mut r = Reserve::new(Disk {
            kept: true,
            failures: 0,
        });
        assert!(r.connect(|| Err(full()), is_full, || false).is_err());
        assert!(r.space.kept, "released only when it can be used");
        let refused = || Err(WireError::Other("connection refused".into()));
        assert!(r.connect(refused, is_full, || true).is_err());
        assert!(r.space.kept);
    }

    #[test]
    fn a_full_disk_is_drained_before_the_connection_is_used() {
        let settled = Arc::new(AtomicU32::new(0));
        let mut r = Reserve::new(Disk {
            kept: true,
            failures: 1,
        });
        let calls = Cell::new(0);
        let open = || {
            calls.set(calls.get() + 1);
            if calls.get() == 1 {
                return Err(full());
            }
            Ok(Box::new(Old(settled.clone())) as Box<dyn Wire>)
        };
        // the reserve does not fit yet: no connection is handed out, so no new row can take the space
        assert!(r.connect(open, is_full, || true).is_err());
        assert!(r.draining);
        // next try: drained further, the reserve is back
        assert!(r.connect(open, is_full, || true).is_ok());
        assert!(r.space.kept && !r.draining);
        assert_eq!(settled.load(SeqCst), 2);
    }

    #[test]
    fn the_file_is_written_once_and_replaced_when_cut_short() {
        let dir = std::env::temp_dir().join(format!("ingest-reserve-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut f = ReserveFile::new(&dir);
        assert!(f.keep() && f.keep());
        std::fs::write(&f.path, b"short").unwrap();
        assert!(f.keep());
        let size = std::fs::metadata(&f.path).unwrap().len();
        assert_eq!(size, RESERVE_BYTES as u64);
        f.release();
        assert!(!f.path.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
