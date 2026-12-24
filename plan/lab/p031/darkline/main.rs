use reader_core::{CancelToken, Document, OcrParams, RenderRequest, ocr::OcrEngine};
use std::path::Path;
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let ct = CancelToken::new();
    let doc = Document::open("long.pdf")?;
    let mut auto = vec![];
    let mut empty = vec![];
    for i in 0..doc.page_count() {
        let text = doc.text_page(i)?.text();
        if text.trim().is_empty() {
            empty.push(i + 1);
        }
        if !doc.ocr_regions(i)?.is_empty() {
            auto.push(i + 1);
        }
        let b = doc.render_complete(&RenderRequest::page(i, 1.), &ct)?;
        assert_eq!((b.width, b.height), (200, 200));
        if i == 491 {
            assert!(text.contains("x1000"));
        }
    }
    println!(
        "long complete renders={} auto={auto:?} empty text={empty:?} repairs={}",
        doc.page_count(),
        doc.repairs().len()
    );
    assert_eq!(doc.page_count(), 500);
    let doc = Document::open("mixed.pdf")?;
    for i in 0..doc.page_count() {
        let t = doc.text_page(i)?.text();
        let a = doc.analyze(i)?;
        println!(
            "p{} {:?} glyphs={} coverage={:.2} auto={} native={:?}",
            i + 1,
            a.kind,
            a.chars,
            a.image_coverage,
            doc.ocr_regions(i)?.len(),
            t
        );
    }
    let inspector = reader_ops::inspect::Inspector::open(
        std::sync::Arc::new(reader_ops::Bytes::open("mixed.pdf")?),
        None,
    )?;
    for page in [0, 5] {
        let hits = inspector.page_image_hits(page)?;
        let h = &hits[0];
        println!(
            "image hit page={} place.page={} id={} bbox={:?} dpi={:?}",
            h.page, h.placement.page, h.info.id, h.visible_bbox, h.placement.dpi
        );
    }
    for att in inspector.attachments() {
        println!(
            "attachment index={} name={} content={}",
            att.index,
            att.filename,
            String::from_utf8(inspector.attachment_bytes(att.index)?)?
        );
    }
    let mut md = Vec::new();
    let report = reader_export::export(&doc, &[6], &Default::default(), None, &ct, &mut md)?;
    println!(
        "export tables={:?} failed={:?} markdown={:?}",
        report.tables,
        report.failed_pages,
        String::from_utf8(md)?
    );
    for (dir, lang, explicit) in [
        ("models", "ru", false),
        ("models", "ru", true),
        ("models", "", false),
        ("extra", "ru", false),
    ] {
        println!("engine explicit={explicit}");
        let doc = Document::open("mixed.pdf")?;
        let langs = if lang.is_empty() {
            vec![]
        } else {
            vec![lang.to_string()]
        };
        let engine = OcrEngine::platform_default(Some(Path::new(dir)), langs, false)?
            .with_engine(explicit.then(|| "paddle".to_string()));
        for i in if dir == "extra" {
            vec![0, 3, 4, 5]
        } else {
            vec![0]
        } {
            let first = doc.recognize(i, &engine, OcrParams::default(), &ct);
            let auto = match first {
                Ok(v) => v,
                Err(e) => {
                    println!("{dir} {lang} p{} error {e}", i + 1);
                    continue;
                }
            };
            let changed = doc.recognize(
                i,
                &engine,
                OcrParams {
                    dpi: 148.,
                    force: false,
                },
                &ct,
            )?;
            let same = std::sync::Arc::ptr_eq(&auto, &changed);
            let answer = if i == 0 {
                auto.clone()
            } else {
                doc.recognize(
                    i,
                    &engine,
                    OcrParams {
                        dpi: 300.,
                        force: true,
                    },
                    &ct,
                )?
            };
            let words = answer.lines.iter().map(|l| l.text()).collect::<Vec<_>>();
            let valid = answer
                .lines
                .iter()
                .flat_map(|l| &l.words)
                .filter(|w| !w.quad.bbox().is_empty())
                .count();
            println!(
                "{dir} lang={lang:?} p{} auto_words={} same_arc_changed_dpi={} force={} boxes={} text={words:?}",
                i + 1,
                auto.word_count(),
                same,
                i != 0,
                valid
            );
            if i == 4 {
                println!("merged p5 {:?}", doc.text_page(i)?.text());
            }
        }
    }
    Ok(())
}
