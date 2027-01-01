//! Archive metadata scans must neither block ingress nor occupy the queue worker.
use super::*;
use std::sync::mpsc::{self, RecvTimeoutError};
use std::thread::{self, JoinHandle};

const SCAN_INTERVAL: Duration = Duration::from_secs(30);

pub(crate) struct Scanner {
    stop: mpsc::Sender<()>,
    handle: Option<JoinHandle<()>>,
}

impl Scanner {
    pub(crate) fn start(settings: Settings) -> Result<Self> {
        let (stop, signal) = mpsc::channel();
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        let handle = thread::Builder::new()
            .name("originals".into())
            .spawn(move || {
                let paths = ServicePaths::default();
                let report = paths.journal_dir.join(replica::SCAN_FILE);
                let mut last = replica::ScanReport::load(&report);
                loop {
                    let result = rt.block_on(async {
                        let mut db = settings.connection("coordinator").await?;
                        // Check the journal and authority, then release the shared
                        // lock before crossing the archive. Every lost transition
                        // independently rechecks the volume under its row lock.
                        check_gate(&mut db).await?;
                        last.run(&mut db, &paths.originals_dir, &report, || {
                            !matches!(signal.try_recv(), Err(mpsc::TryRecvError::Empty))
                        })
                        .await
                    });
                    match result {
                        Ok(false) => break,
                        Ok(true) => {}
                        Err(e) => {
                            eprintln!("originals scan failed reason={}", reason(&e));
                            last.record(&report, None);
                        }
                    }
                    if !matches!(
                        signal.recv_timeout(SCAN_INTERVAL),
                        Err(RecvTimeoutError::Timeout)
                    ) {
                        break;
                    }
                }
            })?;
        Ok(Self {
            stop,
            handle: Some(handle),
        })
    }

    pub(crate) fn running(&self) -> bool {
        self.handle.as_ref().is_some_and(|h| !h.is_finished())
    }
}

impl Drop for Scanner {
    fn drop(&mut self) {
        let _ = self.stop.send(());
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}
