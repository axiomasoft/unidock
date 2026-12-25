use anyhow::{Context, Result, ensure};
use fasynthes_model::*;

pub(crate) fn array(records: &[Vec<u8>]) -> Vec<u8> {
    let mut raw = vec![b'['];
    for (i, s) in records.iter().enumerate() {
        if i > 0 {
            raw.push(b',')
        }
        raw.extend(s);
    }
    raw.push(b']');
    raw
}
pub(crate) fn frames(
    records: &[Vec<u8>],
    mode: &str,
    starts: &mut Vec<usize>,
) -> Result<Vec<Vec<u8>>> {
    let mut chunks = vec![];
    if mode == "rows" {
        return Ok(records.to_vec());
    }
    if mode.starts_with("IRF") {
        // IRF1 uses one logical part per frame. IRF2 groups four parts.
        let mut dir = vec![];
        let mut body = vec![];
        let grouped = mode == "IRF2";
        let parts: Vec<_> = records.chunks(64).map(array).collect();
        let data = parts
            .chunks(if grouped { 4 } else { 1 })
            .map(|s| if grouped { array(s) } else { s[0].clone() });
        for raw in std::iter::once(b"{}".to_vec()).chain(data) {
            let frame = zstd::bulk::compress(&raw, 3)?;
            dir.extend((body.len() as u32).to_be_bytes());
            dir.extend((frame.len() as u32).to_be_bytes());
            dir.extend(sha(&frame));
            body.extend(frame);
        }
        let mut all = mode.as_bytes().to_vec();
        all.extend((dir.len() as u32).to_be_bytes());
        all.extend(if grouped {
            sha([&all[..], &dir].concat())
        } else {
            sha(&dir)
        });
        all.extend(dir);
        all.extend(body);
        return Ok(vec![all]);
    }
    let pack = |rows: &[Vec<u8>]| -> Result<Vec<u8>> {
        let bytes = array(rows);
        if mode.starts_with('j') {
            Ok(bytes)
        } else {
            Ok(zstd::bulk::compress(&bytes, 3)?)
        }
    };
    let limit = if mode.ends_with("64") { 65536 } else { 262144 };
    let (mut base, mut size) = (0, 2);
    for (i, rec) in records.iter().enumerate() {
        if size + rec.len() + 1 > limit {
            ensure!(i > base, "record too large");
            starts.push(base);
            chunks.push(pack(&records[base..i])?);
            base = i;
            size = 2;
        }
        size += rec.len() + 1;
    }
    starts.push(base);
    chunks.push(pack(&records[base..])?);
    Ok(chunks)
}
pub(crate) fn decode(mode: &str, buf: &[u8], index: usize) -> Result<Vec<u8>> {
    if mode == "rows" || mode.starts_with('j') {
        return Ok(buf.to_vec());
    }
    let mut input = buf;
    if mode.starts_with("IRF") {
        let int = |p| -> Result<usize> {
            Ok(u32::from_be_bytes(buf.get(p..p + 4).context("bounds")?.try_into()?) as usize)
        };
        let end = 40 + int(4)?;
        let dir = buf.get(40..end).context("directory")?;
        ensure!(
            buf.starts_with(mode.as_bytes())
                && dir.len().is_multiple_of(40)
                && dir.len() <= 4000000,
            "header"
        );
        let grouped = mode == "IRF2";
        ensure!(
            buf[8..40]
                == if grouped {
                    sha([&buf[..8], dir].concat())
                } else {
                    sha(dir)
                },
            "directory"
        );
        let n = 1 + index / if grouped { 256 } else { 64 };
        let off = 40 + n * 40;
        ensure!(off + 40 <= end, "entry");
        let start = end + int(off)?;
        input = buf.get(start..start + int(off + 4)?).context("frame")?;
        ensure!(sha(input) == buf[off + 8..off + 40], "frame digest");
    }
    Ok(zstd::bulk::decompress(input, 1048576)?)
}
pub(crate) fn usage() -> Result<(u64, u64)> {
    let s = std::fs::read_to_string("/proc/self/status")?;
    let rss = s
        .lines()
        .find(|x| x.starts_with("VmHWM:"))
        .context("rss")?
        .split_whitespace()
        .nth(1)
        .context("units")?
        .parse()?;
    let stat = std::fs::read_to_string("/proc/self/stat")?;
    let fields: Vec<_> = stat.split_whitespace().collect();
    Ok((rss, fields[13].parse::<u64>()? + fields[14].parse::<u64>()?))
}
