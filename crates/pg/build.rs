//! Compile one reviewed migration catalog for the offline installer and the
//! runtime verifier. The application never needs the DDL or a migration role.
use sha2::{Digest, Sha256};
use std::{env, fmt::Write, fs, path::Path};

const ROOT: &str = "../../migrations";

fn main() {
    println!("cargo:rerun-if-changed={ROOT}");
    let dir = Path::new(ROOT).join("pg19");
    let output = env::var_os("OUT_DIR").expect("Cargo output directory");
    let out = Path::new(&output);
    let mut files: Vec<_> = fs::read_dir(&dir)
        .expect("migration directory")
        .map(|entry| entry.unwrap().file_name().into_string().unwrap())
        .filter(|name| name != "SHA256SUMS")
        .collect();
    files.sort();
    assert!(!files.is_empty(), "empty migration catalog");
    let mut manifest = String::new();
    let mut history = String::from("&[\n");
    let mut sql = include_str!("../../migrations/install/history.sql").to_owned();
    let mut steps = String::new();
    for (index, name) in files.iter().enumerate() {
        let version = index + 1;
        let label = name
            .strip_prefix(&format!("{version:03}_"))
            .and_then(|s| s.strip_suffix(".sql"))
            .expect("expected consecutive NNN_name.sql migrations");
        assert!(
            !label.is_empty()
                && label
                    .bytes()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_'),
            "bad migration name {name}"
        );
        let path = dir.join(name);
        assert!(
            path.is_file() && !path.is_symlink(),
            "invalid migration {name}"
        );
        let source = fs::read_to_string(path).expect("UTF-8 migration");
        let sha = hex::encode(Sha256::digest(source.as_bytes()));
        writeln!(manifest, "{sha}  {name}").unwrap();
        writeln!(history, "({version}, \"{sha}\"),").unwrap();
        writeln!(
            sql,
            "INSERT INTO pg_temp.expected_migration VALUES ({version}, '{name}', '{sha}');"
        )
        .unwrap();
        // Keep the published bytes intact. Strip only the outer transaction,
        // never BEGIN/END inside a function. New migrations are plain SQL.
        let body = body(&source);
        writeln!(
            steps,
            r"
-- {name}
SELECT NOT EXISTS (SELECT FROM install.history WHERE version = {version}) AS pending \gset
\if :pending
SET LOCAL ROLE fs_owner;
SET LOCAL search_path = fs, pg_catalog, pg_temp;
{body}
RESET ROLE;
SET LOCAL search_path = pg_catalog;
INSERT INTO install.history (version, sha)
SELECT version, sha FROM pg_temp.expected_migration WHERE version = {version};
\endif"
        )
        .unwrap();
    }
    assert_eq!(
        manifest,
        fs::read_to_string(dir.join("SHA256SUMS")).unwrap(),
        "migration history changed; append a reviewed migration and its SHA"
    );
    history.push(']');
    sql.push_str(include_str!("../../migrations/install/validate.sql"));
    sql.push_str(&steps);
    sql.push_str(include_str!("../../migrations/install/permissions.sql"));
    sql.push_str("\nCOMMIT;\n");
    fs::write(out.join("install.sql"), sql).unwrap();
    fs::write(out.join("history.rs"), history).unwrap();
}

fn body(source: &str) -> &str {
    let source = source.trim();
    let mut lines = source
        .lines()
        .skip_while(|line| line.trim().is_empty() || line.trim_start().starts_with("--"));
    let body = if lines.next() == Some("BEGIN;") {
        source
            .split_once("BEGIN;\n")
            .unwrap()
            .1
            .strip_suffix("COMMIT;")
            .expect("missing outer COMMIT")
    } else {
        source
    };
    assert!(
        !body.is_empty()
            && !body.lines().any(|line| {
                let line = line.trim();
                line.starts_with('\\')
                    || matches!(
                        line.to_ascii_uppercase().as_str(),
                        "COMMIT;" | "ROLLBACK;" | "BEGIN;"
                    )
            }),
        "migration transaction is owned by the installer"
    );
    body
}
