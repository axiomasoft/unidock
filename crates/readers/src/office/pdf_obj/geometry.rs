use super::*;

fn numbers(o: &Object) -> Result<Vec<f64>> {
    Ok(o.as_array()?
        .iter()
        .map(Object::as_float_f64)
        .collect::<lopdf::Result<_>>()?)
}

pub(crate) fn geometry(doc: &Pdf, id: ObjectId) -> Result<Option<Value>> {
    let page = doc.get_object(id)?.as_dict()?;
    let Some(media_obj) = inherited(doc, page, b"MediaBox")? else {
        return Ok(None);
    };
    let media = numbers(media_obj)?;
    let crop = inherited(doc, page, b"CropBox")?
        .map(numbers)
        .transpose()?
        .unwrap_or_else(|| media.clone());
    let rotate = inherited(doc, page, b"Rotate")?
        .map(Object::as_i64)
        .transpose()?
        .map(|r| r.rem_euclid(360))
        .unwrap_or(0);
    let unit = inherited(doc, page, b"UserUnit")?
        .map(Object::as_float_f64)
        .transpose()?
        .unwrap_or(1.);
    Ok(Some(json!({
        "media": media,
        "crop": crop,
        "rotate": rotate,
        "unit": unit,
    })))
}
