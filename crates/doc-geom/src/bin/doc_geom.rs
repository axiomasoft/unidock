//! Lightweight CLI for deterministic A4 300 DPI geometry benchmarking and parity checks.

use anyhow::{Result, bail};
use serde_json::json;
use std::io::Read;
use std::time::Instant;
use unidock_doc_geom::color::{nick_binarize_lines_only, rgb_to_cielab};
use unidock_doc_geom::{
    Affine2D, GrayImage, PageGeometryConfig, RgbImage, fold_to_pm45, process_page_rgb,
};

fn synthetic_a4_300dpi() -> RgbImage {
    let w = 2480usize;
    let h = 3508usize;
    let mut im = RgbImage::filled(w, h, [250, 250, 250]);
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
    let _ = process_page_rgb(&img, &cfg)?;
    let mut times_ms = Vec::with_capacity(runs);
    for _ in 0..runs {
        let t0 = Instant::now();
        let res = process_page_rgb(&img, &cfg)?;
        times_ms.push(t0.elapsed().as_secs_f64() * 1000.0);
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
    let out = json!({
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

fn parity_cli() -> Result<()> {
    let mut buf = String::new();
    std::io::stdin().read_to_string(&mut buf)?;
    let req: serde_json::Value = serde_json::from_str(&buf)?;
    let op = req["op"].as_str().unwrap_or("");
    let resp = match op {
        "rgb_to_cielab" => {
            let r = req["r"].as_u64().unwrap_or(0) as u8;
            let g = req["g"].as_u64().unwrap_or(0) as u8;
            let b = req["b"].as_u64().unwrap_or(0) as u8;
            let mut lut = [0.0f64; 256];
            for (i, slot) in lut.iter_mut().enumerate() {
                let c = i as f64 / 255.0;
                *slot = if c <= 0.04045 {
                    c / 12.92
                } else {
                    ((c + 0.055) / 1.055).powf(2.4)
                };
            }
            let (l, a, bb) = rgb_to_cielab([r, g, b], &lut);
            json!({"l": l, "a": a, "b": bb})
        }
        "fold_to_pm45" => {
            let deg = req["deg"].as_f64().unwrap_or(0.0);
            json!({"folded": fold_to_pm45(deg)})
        }
        "nick_binarize" => {
            let w = req["width"].as_u64().unwrap_or(0) as usize;
            let h = req["height"].as_u64().unwrap_or(0) as usize;
            let window = req["window"].as_u64().unwrap_or(15) as usize;
            let k = req["k"].as_f64().unwrap_or(-0.15);
            let data: Vec<u8> = req["pixels"]
                .as_array()
                .map(|arr| {
                    arr.iter()
                        .map(|v| v.as_u64().unwrap_or(255) as u8)
                        .collect()
                })
                .unwrap_or_default();
            let out = nick_binarize_lines_only(
                &GrayImage {
                    width: w,
                    height: h,
                    data,
                },
                window,
                k,
            );
            json!({"pixels": out.data})
        }
        "affine_roundtrip" => {
            let m = req["m"].as_array().cloned().unwrap_or_default();
            let aff = Affine2D {
                m: [
                    m.first().and_then(|v| v.as_f64()).unwrap_or(1.0),
                    m.get(1).and_then(|v| v.as_f64()).unwrap_or(0.0),
                    m.get(2).and_then(|v| v.as_f64()).unwrap_or(0.0),
                    m.get(3).and_then(|v| v.as_f64()).unwrap_or(1.0),
                    m.get(4).and_then(|v| v.as_f64()).unwrap_or(0.0),
                    m.get(5).and_then(|v| v.as_f64()).unwrap_or(0.0),
                ],
            };
            let inv = aff.inverse()?;
            let x = req["x"].as_f64().unwrap_or(0.0);
            let y = req["y"].as_f64().unwrap_or(0.0);
            let (fx, fy) = aff.apply((x, y));
            let (rx, ry) = inv.apply((fx, fy));
            json!({"fx": fx, "fy": fy, "rx": rx, "ry": ry})
        }
        other => bail!("unknown parity op: {other}"),
    };
    println!("{resp}");
    Ok(())
}

fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    match args.get(1).map(String::as_str) {
        Some("bench-a4") => bench_a4(7),
        Some("parity") => parity_cli(),
        _ => {
            println!("usage: doc-geom <bench-a4|parity>");
            Ok(())
        }
    }
}
