//! Lightweight CLI for deterministic A4 300 DPI geometry benchmarking.

use anyhow::{Result, bail};
use std::time::Instant;
use unidock_doc_geom::{PageGeometryConfig, RgbImage, process_page_rgb};

fn synthetic_a4_300dpi() -> RgbImage {
    let w = 2480usize;
    let h = 3508usize;
    let mut im = RgbImage::filled(w, h, [250, 250, 250]);
    // Draw clean horizontal ruled lines and crisp character blocks.
    for row in 0..40 {
        let y = 200 + row * 72;
        for x in 180..2300 {
            im.set(x, y, [30, 30, 30]);
            im.set(x, y + 1, [30, 30, 30]);
        }
        for col in 0..8 {
            let x0 = 200 + col * 250;
            for dy in 12..34 {
                for dx in 0..16 {
                    if (dx + dy) % 5 == 0 {
                        im.set(x0 + dx, y + dy, [20, 20, 20]);
                    }
                }
            }
        }
    }
    // Add vertical ruled borders.
    for col in 0..9 {
        let x = 180 + col * 265;
        for y in 200..(200 + 39 * 72) {
            im.set(x, y, [30, 30, 30]);
        }
    }
    im
}

fn bench_a4(runs: usize) -> Result<()> {
    let img = synthetic_a4_300dpi();
    let cfg = PageGeometryConfig {
        page: 1,
        dpi: 300,
        ..Default::default()
    };
    // Warm-up run.
    let _ = process_page_rgb(&img, &cfg)?;
    let mut times_ms = Vec::with_capacity(runs);
    for _ in 0..runs {
        let t0 = Instant::now();
        let res = process_page_rgb(&img, &cfg)?;
        let elapsed = t0.elapsed().as_secs_f64() * 1000.0;
        times_ms.push(elapsed);
        if !res.dag.roundtrip.valid {
            bail!("roundtrip invalid: {:?}", res.dag.roundtrip);
        }
    }
    times_ms.sort_by(f64::total_cmp);
    let p50 = times_ms[times_ms.len() / 2];
    let p95_idx = ((times_ms.len() as f64 * 0.95).ceil() as usize)
        .saturating_sub(1)
        .min(times_ms.len() - 1);
    let p95 = times_ms[p95_idx];
    let out = serde_json::json!({
        "bench": "a4_300dpi_flat_cpu",
        "width": img.width,
        "height": img.height,
        "runs": runs,
        "p50_ms": (p50 * 100.0).round() / 100.0,
        "p95_ms": (p95 * 100.0).round() / 100.0,
        "budget_p95_ms": 400.0,
        "within_budget": p95 <= 400.0
    });
    println!("{out}");
    if p95 > 400.0 {
        bail!("p95_ms={p95:.2} exceeded budget 400.0 ms");
    }
    Ok(())
}

fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    match args.get(1).map(String::as_str) {
        Some("bench-a4") => bench_a4(7),
        _ => {
            println!("usage: doc-geom bench-a4");
            Ok(())
        }
    }
}
