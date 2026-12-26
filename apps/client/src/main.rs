use std::path::PathBuf;

use cpui::{Appearance, Options};
use unidock_client::api::ApiEndpoint;
use unidock_client::app::StudioApp;

fn parse_args() -> Result<(ApiEndpoint, String), String> {
    let mut api_url: Option<String> = None;
    let mut socket_path: Option<PathBuf> = None;
    let mut reviewer = String::new();
    let mut args = std::env::args().skip(1);

    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--api" => {
                api_url = Some(
                    args.next()
                        .ok_or_else(|| "missing value for --api".to_string())?,
                );
            }
            "--socket" => {
                socket_path = Some(PathBuf::from(
                    args.next()
                        .ok_or_else(|| "missing value for --socket".to_string())?,
                ));
            }
            "--reviewer" => {
                reviewer = args
                    .next()
                    .ok_or_else(|| "missing value for --reviewer".to_string())?;
            }
            "--help" | "-h" => {
                println!(
                    "unidock-client [--api http://127.0.0.1:8765 | --socket /path/to.sock] [--reviewer NAME]"
                );
                std::process::exit(0);
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }

    let endpoint = match (socket_path, api_url) {
        (Some(_), Some(_)) => return Err("cannot combine --api and --socket".into()),
        (Some(path), None) => ApiEndpoint::unix_socket(path)?,
        (None, Some(url)) => ApiEndpoint::parse_loopback_http(&url)?,
        (None, None) => ApiEndpoint::parse_loopback_http("http://127.0.0.1:8765")?,
    };
    Ok((endpoint, reviewer))
}

fn main() -> Result<(), cpui::Error> {
    let (endpoint, reviewer) = match parse_args() {
        Ok(cfg) => cfg,
        Err(err) => {
            eprintln!("error: {err}");
            std::process::exit(2);
        }
    };
    let options = Options::new("unidock Studio")
        .size(1440, 900)
        .min_size(1024, 640)
        .appearance(Appearance::Dark)
        .centered();
    cpui::run(options, StudioApp::new(endpoint, reviewer))
}
