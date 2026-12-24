//! Emit an offline psql program. This binary is never shipped in the application.
fn main() {
    print!("{}", include_str!(concat!(env!("OUT_DIR"), "/install.sql")));
}
