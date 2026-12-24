use std::{env, fs, path::PathBuf};

fn main() {
    let dir = PathBuf::from("../../migrations/pg19")
        .canonicalize()
        .unwrap();
    println!("cargo:rerun-if-changed={}", dir.display());
    let mut files: Vec<_> = fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.extension().is_some_and(|s| s == "sql"))
        .collect();
    files.sort();
    assert!(!files.is_empty());
    let mut array = String::from("&[");
    for (i, file) in files.iter().enumerate() {
        assert!(
            file.file_name()
                .unwrap()
                .to_str()
                .unwrap()
                .starts_with(&format!("{:03}_", i + 1))
        );
        array.push_str(&format!("include_str!({file:?}),"));
    }
    array.push(']');
    fs::write(
        PathBuf::from(env::var("OUT_DIR").unwrap()).join("scripts.rs"),
        array,
    )
    .unwrap();
}
