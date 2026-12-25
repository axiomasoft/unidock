use anyhow::{Context, Result, ensure};
use seccompiler::{BpfProgram, SeccompAction, SeccompFilter};
use serde_json::json;
use std::io::{Read, stdin, stdout};
use std::os::fd::AsRawFd;
use unidock_model::*;
use unidock_reader_api::*;
use unidock_readers::Office;

fn isolate() -> Result<()> {
    use libc::*;
    let allowed = [
        SYS_read,
        SYS_write,
        SYS_writev,
        SYS_close,
        SYS_fstat,
        SYS_brk,
        SYS_mmap,
        SYS_munmap,
        SYS_mremap,
        SYS_mprotect,
        SYS_madvise,
        SYS_futex,
        SYS_clock_gettime,
        SYS_getrandom,
        SYS_rt_sigreturn,
        SYS_rt_sigprocmask,
        SYS_sigaltstack,
        SYS_exit,
        SYS_exit_group,
        SYS_sched_yield,
    ];
    let code: BpfProgram = SeccompFilter::new(
        allowed.into_iter().map(|n| (n, vec![])).collect(),
        SeccompAction::Errno(EPERM as u32),
        SeccompAction::Allow,
        std::env::consts::ARCH.try_into()?,
    )?
    .try_into()?;
    seccompiler::apply_filter(&code)?;
    ensure!(
        std::fs::File::open("/").is_err() && unsafe { socket(AF_INET, SOCK_STREAM, 0) } < 0,
        "sandbox"
    );
    Ok(())
}
fn allocate_scratch(size: u64) -> Result<memmap2::MmapMut> {
    let scratch = tempfile::tempfile_in(".")?;
    // A sparse file can raise SIGBUS long after set_len succeeds on a full tmpfs.
    // The fd is private and remains open for the entire reservation and mmap.
    let errno = unsafe { libc::posix_fallocate(scratch.as_raw_fd(), 0, size as libc::off_t) };
    if errno != 0 {
        if matches!(errno, libc::ENOSPC | libc::EDQUOT) {
            write(
                &mut stdout().lock(),
                &json!({"op":"unavailable","reason":"scratch"}),
            )?;
        }
        return Err(std::io::Error::from_raw_os_error(errno).into());
    }
    let mapped = unsafe { memmap2::MmapMut::map_mut(&scratch)? };
    drop(scratch);
    Ok(mapped)
}
fn main() -> Result<()> {
    let binary = hash(std::fs::read("/proc/self/exe")?);
    // Only the private, unlinked mappings survive entry into the sandbox.
    let mut mapped = allocate_scratch(EXPANDED)?;
    let mut sst_mapped = allocate_scratch(EXPANDED)?;
    let reader = Office::with_sst(&mut mapped, &mut sst_mapped);
    isolate()?;
    unidock_readers::node_test()?;
    let formats: &[&str] = if cfg!(feature = "office") {
        ALL
    } else if cfg!(feature = "xlsx") {
        &["xlsx", "xlsm"]
    } else {
        &[]
    };
    let manifest = descriptor(&binary, formats);
    validate_manifest(&manifest)?;
    if std::env::args().nth(1).as_deref() == Some("describe") {
        println!("{manifest}");
        return Ok(());
    }
    let (mut r, mut w) = (stdin().lock(), stdout().lock());
    let init = read(&mut r)?;
    let nonce = init["nonce"].as_str().context("nonce")?;
    ensure!(id(nonce), "nonce");
    let h = handshake(manifest, nonce);
    ensure!(init == h, "hello");
    write(&mut w, &h)?;
    let cmd = read(&mut r)?;
    if cmd == json!({"op":"stop"}) {
        return Ok(());
    }
    ensure!(
        cmd["nonce"] == nonce
            && cmd["spec"] == h["spec"]
            && cmd["protocol"] == "reader/1"
            && cmd["limits"] == limits(),
        "protocol"
    );
    let size = cmd["bytes"].as_u64().context("bytes")?;
    ensure!(size <= MAX, Error::Limit);
    let mut bytes = vec![0; size as usize];
    r.read_exact(&mut bytes)?;
    ensure!(hash(&bytes) == cmd["input_sha"], Error::Corrupt);
    if cmd["op"] == "probe" {
        let outcome = reader.probe(&bytes);
        let result = match &outcome {
            Ok(_) => "supported",
            Err(e) => match Error::from_anyhow(e) {
                Some(Error::Encrypted) => "encrypted",
                Some(Error::Limit) => "limit",
                Some(Error::RequiresExpansion) => "requires_expansion",
                Some(Error::Unsupported | Error::Multivolume) => "unsupported",
                _ => "ambiguous",
            },
        };
        let format = outcome.as_ref().ok().map(|v| v["format"].clone());
        let proof = hash(json!([cmd["input_sha"], result, outcome.ok()]).to_string());
        write(
            &mut w,
            &json!({"protocol":"reader/1","nonce":nonce,"spec":h["spec"],"op":"probe_result","result":result,"format":format,"evidence":proof}),
        )?;
    } else {
        ensure!(
            cmd["op"] == "inventory" && cmd["snap"].is_string(),
            "inventory"
        );
        let end = reader.visit(&bytes, &mut |event| {
            if event["op"]=="Checkpoint"{
                write(&mut w,&event)?;
                ensure!(read(&mut r)?==json!({"resume":event["layer"]}),"checkpoint");
            }else if event["op"] == "Part"{
                write(&mut w, &event)?;
                let begin=read(&mut r)?;
                ensure!(begin["op"]=="Begin"&&begin["version"]==1&&begin["spec"]==cmd["spec"]&&begin["snap"]==cmd["snap"]&&begin["input_sha"]==cmd["input_sha"]&&begin["limits"]==limits()&&begin["part"]==event["part"]&&begin["fence"].as_i64().is_some_and(|x|x>0),"lease");
            }else if event["op"] == "Block" {
                let body=serde_json::to_vec(&event["data"])?;
                write(&mut w,&json!({"op":"Block","part":event["part"],"n":event["n"],"bytes":body.len(),"sha":hash(&body)}))?;
                write(&mut w,&event["data"])?;
                ensure!(
                    read(&mut r)? == json!({"ack":event["n"],"part":event["part"]}),
                    "ack"
                );
            }else{write(&mut w,&event)?;}
            Ok(())
        })?;
        write(&mut w, &end)?;
    }
    Ok(())
}
