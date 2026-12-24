// One synthetic PDF with uncompressed streams. Not a general PDF traverser.
use lopdf::Document;
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let d = Document::load("mixed.pdf")?;
    let cat = d.catalog()?;
    let tree = cat
        .get(b"Names")?
        .as_dict()?
        .get(b"EmbeddedFiles")?
        .as_dict()?
        .get(b"Names")?
        .as_array()?;
    let af = cat.get(b"AF")?.as_array()?;
    let mut bodies = vec![];
    for (origin, r) in tree
        .iter()
        .skip(1)
        .step_by(2)
        .map(|r| ("Names", r))
        .chain(af.iter().map(|r| ("AF", r)))
    {
        let spec = r.as_reference()?;
        let stream = d
            .get_object(spec)?
            .as_dict()?
            .get(b"EF")?
            .as_dict()?
            .get(b"F")?
            .as_reference()?;
        let data = &d.get_object(stream)?.as_stream()?.content;
        let body = std::str::from_utf8(data)?;
        println!("lopdf {origin} spec={spec:?} stream={stream:?} data={body}");
        bodies.push(body);
    }
    assert_eq!(bodies, ["one", "two", "onlyAF"]);
    Ok(())
}
