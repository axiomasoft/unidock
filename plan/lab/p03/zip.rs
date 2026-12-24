// Проверяем доступность одноимённых членов по индексу в закреплённой версии.
use std::{fs::File, io::Read};
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut z = zip::ZipArchive::new(File::open("nested.zip")?)?;
    println!(
        "zip 9.9.0: duplicate={} len={}",
        z.has_duplicate_names(),
        z.len()
    );
    assert!(z.has_duplicate_names());
    let mut bodies = vec![];
    for i in 0..z.len() {
        let mut v = String::new();
        z.by_index(i)?.take(1024).read_to_string(&mut v)?;
        bodies.push(v);
    }
    println!("by_index: {bodies:?}");
    assert_ne!(bodies, ["one", "two"]);
    Ok(())
}
