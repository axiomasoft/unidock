//! Single-use worker. No URI, caller path, language fallback or engine override.
mod objects;
use reader_core::{CancelToken, Document, RenderRequest};
use reader_ocr::{ImageRef, Ocr, OcrOptions, OcrRequest};
use reader_ops::inspect::Inspector;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    io::{Read, Write},
    path::Path,
    sync::Arc,
    time::Instant,
};
type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
fn sha(b: &[u8]) -> String {
    format!("{:x}", Sha256::digest(b))
}
fn frame(v: Value, data: &[u8]) -> Result<()> {
    let meta = serde_json::to_vec(&json!({"v":1,"result":v,"bytes":data.len(),"sha":sha(data)}))?;
    if meta.len() > 32 << 20 || data.len() > 64 << 20 {
        return Err("limit".into());
    }
    let mut w = std::io::stdout().lock();
    w.write_all(&(meta.len() as u32).to_be_bytes())?;
    w.write_all(&meta)?;
    w.write_all(data)?;
    Ok(())
}
fn ocr(w: u32, h: u32) -> Result<()> {
    let mut pixels = vec![];
    std::io::stdin()
        .take((64 << 20) + 1)
        .read_to_end(&mut pixels)?;
    if pixels.len() > 64 << 20
        || u64::from(w) * u64::from(h) > 16 << 20
        || pixels.len() != w as usize * h as usize * 4
    {
        return Err("pixels".into());
    }
    let image = ImageRef::new(&pixels, w, h, w as usize * 4)?;
    let start = Instant::now();
    for line in include_str!("../upstream.lock")
        .lines()
        .filter(|l| l.contains("inference."))
    {
        let (want, path) = line.split_once("  ").ok_or("lock")?;
        if sha(&std::fs::read(path)?) != want {
            return Err("MissingAsset".into());
        }
    }
    let engine = Ocr::platform_default(Some(Path::new("extra")))?;
    let load = start.elapsed().as_micros();
    let result = engine.recognize(&OcrRequest::new(image).with_options(OcrOptions {
        languages: vec!["ru".into()],
        min_confidence: 0.,
        skip_blank: false,
        ..Default::default()
    }))?;
    frame(
        json!({"layer":result,"pixels":sha(&pixels),"load_us":load,"cold_us":start.elapsed().as_micros()}),
        &[],
    )
}
fn run() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    if args.len() == 2 && args[0] == "hello" {
        return frame(
            json!({"nonce":args[1],"operations":["inspect","page","ocr.ru","tables"],"max_frame":32<<20,
            "isolated":!Path::new("/home").exists()&&!Path::new("/ipc").exists()}),
            &[],
        );
    }
    if args.len() == 3 && args[0] == "ocr.ru" {
        return ocr(args[1].parse()?, args[2].parse()?);
    }
    let doc = Document::open("input.pdf")?;
    let pdf = lopdf::Document::load("input.pdf")?;
    if pdf.is_encrypted() || doc.page_count() > 4096 {
        return Err("unsupported".into());
    }
    let inspect = Inspector::open(Arc::new(reader_ops::Bytes::open("input.pdf")?), None)?;
    if args == ["inspect"] {
        let mut v = objects::inventory(&pdf)?;
        v["pages"] = json!(doc.page_count());
        v["repairs"] = json!(doc.repairs().len());
        v["darkline_files"]=json!(inspect.attachments().iter().map(|a|
            json!({"name":a.filename,"index":a.index,"sha":inspect.attachment_bytes(a.index).ok().map(|b|sha(&b))})).collect::<Vec<_>>());
        return frame(v, &[]);
    }
    let n: usize = args.get(1).ok_or("page")?.parse()?;
    if !(1..=doc.page_count()).contains(&n) {
        return Err("page".into());
    }
    let i = n - 1;
    let ct = CancelToken::new();
    if args[0] == "tables" {
        use reader_export::{Options, Tables, export};
        let mut reports = vec![];
        for tables in [Tables::Lattice, Tables::Stream, Tables::Auto] {
            let mut md = vec![];
            let report = export(
                &doc,
                &[i],
                &Options {
                    tables,
                    ..Default::default()
                },
                None,
                &ct,
                &mut md,
            )?;
            reports.push(
                json!({"mode":format!("{tables:?}"),"methods":format!("{:?}",report.tables),
                "failed":report.failed_pages.len(),"markdown":String::from_utf8(md)?}),
            );
        }
        return frame(json!(reports), &[]);
    }
    if args[0] != "page" || args.len() != 3 {
        return Err("operation".into());
    }
    let dpi: u32 = args[2].parse()?;
    if !(36..=600).contains(&dpi) {
        return Err("dpi".into());
    }
    let id = pdf.get_pages()[&(n as u32)];
    let geo = objects::geometry(&pdf, id)?;
    let (text, c) = doc.styled_page(i)?;
    let glyphs = c
        .glyphs
        .iter()
        .map(|g| {
            json!([
                g.text,
                g.font,
                g.quad.points.map(|p| [p.x, p.y]),
                g.invisible,
                g.covered
            ])
        })
        .collect::<Vec<_>>();
    let visible = c
        .glyphs
        .iter()
        .filter(|g| !g.invisible && !g.covered)
        .map(|g| g.text.as_str())
        .collect::<String>();
    let hidden = c
        .glyphs
        .iter()
        .filter(|g| g.invisible || g.covered)
        .map(|g| g.text.as_str())
        .collect::<String>();
    let hits = inspect.page_image_hits(i)?;
    let images = hits
        .iter()
        .map(|h| {
            json!({"page0":h.page,"ordinal":h.ordinal,"info":h.info,"placement":h.placement,
        "visible":h.visible_bbox,"clipped":h.clipped})
        })
        .collect::<Vec<_>>();
    let annotations = doc
        .annots(i)
        .iter()
        .map(|a| json!({"index":a.index,"type":a.subtype,"rect":a.rect,"text":a.contents}))
        .collect::<Vec<_>>();
    let b = doc.render_complete(&RenderRequest::page(i, dpi as f32 / 72.), &ct)?;
    if b.truncated || b.provisional {
        return Err("render_failed".into());
    }
    let m = b.page_to_pixel;
    let mut meta = json!({"page":n,"geometry":geo,"size":[b.width,b.height],"device":[m.a,m.b,m.c,m.d,m.e,m.f],
        "native":{"glyphs":glyphs,"visible":visible,"hidden":hidden,"fonts":c.fonts.iter().map(|f|(&f.key,&f.name)).collect::<Vec<_>>()},
        "raster":images,"drawn":c.images.len(),"paths":c.paths,"rules":c.rules.iter().map(|r|[r.x0,r.y0,r.x1,r.y1]).collect::<Vec<_>>(),
        "annotations":annotations,"auto":doc.ocr_regions(i)?.len(),"chars":text.chars.len()});
    meta["operators"] = objects::operators(&pdf, id).unwrap_or(Value::Null);
    frame(meta, &b.data)
}
fn main() {
    if let Err(e) = run() {
        eprintln!("{e}");
        std::process::exit(1)
    }
}
