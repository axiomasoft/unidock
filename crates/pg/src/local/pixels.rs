use super::*;
use fasynthes_core::check_scope;
use fasynthes_model::Error;
use std::io::Cursor;

// Supplied by trusted policy, never deserialized from the task. Coordinates
// are half-open page pixels. The operator CLI has no trial image grant.
pub struct PixelGrant {
    pub address: Address<Value>,
    pub allowed: [i64; 4],
}

fn rectangle(selector: &Value) -> Result<[i64; 4]> {
    let points = selector["polygon"].as_array().context("polygon")?;
    ensure!(points.len() == 4, "polygon");
    let mut xy = Vec::new();
    for p in points {
        let x = p["x"].as_i64().context("x")?;
        let y = p["y"].as_i64().context("y")?;
        ensure!(
            x >= 0 && y >= 0 && x % 1000000 == 0 && y % 1000000 == 0,
            "tile"
        );
        xy.push((x / 1000000, y / 1000000));
    }
    let ((x, y), (r, b)) = (xy[0], xy[2]);
    ensure!(
        xy == [(x, y), (r, y), (r, b), (x, b)] && x < r && y < b && r - x <= 256 && b - y <= 256,
        "tile"
    );
    Ok([x, y, r, b])
}

pub(crate) fn observe(input: &Input, grants: &[PixelGrant], bytes: &[u8]) -> Result<Value> {
    let a = &input.address;
    let [l, t, r, b] = rectangle(&a.selector)?;
    let crop = input.crop.context(Error::Denied)?;
    let mut allowed = grants.iter().filter(|g| json!(g.address) == json!(a));
    let grant = allowed.next().context(Error::Denied)?;
    ensure!(allowed.next().is_none(), "grant conflict");
    for limit in [grant.allowed, [l, t, r, b]] {
        check_scope("DerivedPixels", Some(crop), limit, false, false)?;
    }
    let decoder = png::Decoder::new_with_limits(Cursor::new(bytes), png::Limits { bytes: 2 << 20 });
    let mut reader = decoder.read_info()?;
    ensure!(
        reader.info().animation_control.is_none()
            && reader.info().width as i64 == r - l
            && reader.info().height as i64 == b - t
            && reader.info().color_type == png::ColorType::Rgb
            && reader.info().bit_depth == png::BitDepth::Eight,
        "tile"
    );
    let mut pixels = vec![0; reader.output_buffer_size().context(Error::Limit)?];
    reader.next_frame(&mut pixels)?;
    reader.finish()?;
    let [x, y, right, bottom] = crop;
    let mut region = Vec::new();
    for row in y..bottom {
        let start = 3 * ((row - t) * (r - l) + x - l) as usize;
        region.extend_from_slice(&pixels[start..start + 3 * (right - x) as usize]);
    }
    // Only the exact crop can cross the handler boundary.
    Ok(
        json!({"state":"pixels","tile_sha":hash(bytes),"pixels_sha":hash(&region),
        "crop":crop,"rgb":hex::encode(region)}),
    )
}

pub(super) fn validate_transform(
    a: &Address<Value>,
    w: &Window,
    observations: &Value,
) -> Result<()> {
    let t = w
        .context
        .iter()
        .find(|i| {
            i.address.snap == a.snap
                && i.address.part == a.part
                && i.address.selector["layer"] == "transform"
                && i.address.selector["transform"] == a.selector["transform"]
        })
        .context("transform required")?;
    let tr = &observations[&t.item]["value"]["transform"];
    let [_, _, r, b] = rectangle(&a.selector)?;
    ensure!(
        tr["page"] == a.selector["page"]
            && tr["ambiguous"] == false
            && tr["buffer_px"][0].as_i64().is_some_and(|x| x >= r)
            && tr["buffer_px"][1].as_i64().is_some_and(|y| y >= b)
            && tr["ink_check"].is_string()
            && hash(tr.to_string()) == a.selector["transform"],
        "transform mismatch"
    );
    Ok(())
}
