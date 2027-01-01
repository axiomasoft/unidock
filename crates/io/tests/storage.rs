use anyhow::Result;
use std::sync::Arc;
use unidock_io::Files;
use unidock_model::{HostCommand, MAX_ORIGINAL, hash};

#[test]
fn original_limit_is_checked_before_creation() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let store = Files {
        root: dir.path().to_owned(),
        counter: None,
        reads: Arc::default(),
    };
    let mut cmd: HostCommand =
        serde_json::from_value(serde_json::json!({"v":1,"delivery_key":"one",
        "external":{"kind":"document","object_key":"0042","version_key":"99","occurrence":"direct"},
        "version_no":1,"origin":[],"acl":"acl","bytes":2,"sha":hash("ok")}))?;
    assert_eq!(
        store
            .stage_bounded("one", &mut &b"ok"[..], &cmd, 1)
            .unwrap_err()
            .to_string(),
        "Limit"
    );
    assert_eq!(store.stage_bounded("one", &mut &b"ok"[..], &cmd, 2)?, b"ok");
    assert_eq!(
        store.open_bounded("one", &cmd, 1).unwrap_err().to_string(),
        "Limit"
    );
    cmd.bytes = MAX_ORIGINAL + 1;
    assert_eq!(
        store
            .stage_bounded("two", &mut std::io::empty(), &cmd, u64::MAX)
            .unwrap_err()
            .to_string(),
        "Limit"
    );
    assert!(!dir.path().join("two").exists());
    Ok(())
}

#[test]
fn stage_cleans_up_corrupt_file_on_sha_mismatch() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let store = Files {
        root: dir.path().to_owned(),
        counter: None,
        reads: Arc::default(),
    };
    let cmd: HostCommand = serde_json::from_value(serde_json::json!({"v":1,"delivery_key":"bad",
        "external":{"kind":"document","object_key":"0042","version_key":"99","occurrence":"direct"},
        "version_no":1,"origin":[],"acl":"acl","bytes":4,"sha":hash("expected")}))?;
    let err = store
        .stage_bounded("bad", &mut &b"evil"[..], &cmd, 1024)
        .unwrap_err();
    assert_eq!(
        unidock_model::Error::from_anyhow(&err),
        Some(unidock_model::Error::Corrupt)
    );
    assert!(
        !dir.path().join("bad").exists(),
        "corrupt staged file must be removed after SHA-256 verification failure"
    );
    Ok(())
}

#[test]
fn original_requires_regular_file_even_for_empty_content() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let store = Files {
        root: dir.path().to_owned(),
        counter: None,
        reads: Arc::default(),
    };
    let cmd: HostCommand =
        serde_json::from_value(serde_json::json!({"v":1,"delivery_key":"empty",
        "external":{"kind":"document","object_key":"0042","version_key":"99","occurrence":"direct"},
        "version_no":1,"origin":[],"acl":"acl","bytes":0,"sha":hash("")}))?;
    std::fs::write(dir.path().join("regular"), [])?;
    assert!(store.open_bounded("regular", &cmd, 1)?.is_empty());
    std::os::unix::fs::symlink("regular", dir.path().join("link"))?;
    assert!(store.open_bounded("link", &cmd, 1).is_err());
    let fifo = dir.path().join("fifo");
    assert!(
        std::process::Command::new("mkfifo")
            .arg(&fifo)
            .status()?
            .success()
    );
    let (send, receive) = std::sync::mpsc::channel();
    let reader = std::thread::spawn(move || {
        let _ = send.send(store.open_bounded("fifo", &cmd, 1));
    });
    let outcome = receive.recv_timeout(std::time::Duration::from_secs(3));
    if outcome.is_err() {
        // Release a regressed blocking reader without hanging the rest of the suite.
        drop(std::fs::File::options().read(true).write(true).open(fifo)?);
    }
    reader.join().unwrap();
    let err = outcome.expect("waiting for a FIFO writer").unwrap_err();
    assert_eq!(
        unidock_model::Error::from_anyhow(&err),
        Some(unidock_model::Error::Corrupt)
    );
    Ok(())
}
