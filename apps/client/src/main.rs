#![forbid(unsafe_code)]
use std::path::PathBuf;

use cpui::Options;
use unidock_client::api::ApiEndpoint;
use unidock_client::app::StudioApp;
use unidock_client::cyrillic_font_set;
use unidock_client::original_opener::resolve_local_tmp_dir;
use unidock_client::settings::load_default_settings;

fn parse_args() -> Result<(ApiEndpoint, String, PathBuf), String> {
    let mut api_url: Option<String> = None;
    let mut socket_path: Option<PathBuf> = None;
    let mut tmp_dir_arg: Option<PathBuf> = None;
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
            "--tmp-dir" => {
                tmp_dir_arg = Some(PathBuf::from(
                    args.next()
                        .ok_or_else(|| "missing value for --tmp-dir".to_string())?,
                ));
            }
            "--help" | "-h" => {
                println!(
                    "unidock-client [--api http://127.0.0.1:8765 | --socket /path/to.sock] [--reviewer NAME] [--tmp-dir LOCAL_TMP]"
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
    let tmp_dir = resolve_local_tmp_dir(tmp_dir_arg)?;
    Ok((endpoint, reviewer, tmp_dir))
}

fn main() -> Result<(), cpui::Error> {
    let (endpoint, reviewer, tmp_dir) = match parse_args() {
        Ok(cfg) => cfg,
        Err(err) => {
            eprintln!("error: {err}");
            std::process::exit(2);
        }
    };
    let (settings, settings_path) = load_default_settings();
    let options = Options::new("unidock Studio — Сверка эталонов")
        .size(1480, 920)
        .min_size(1024, 640)
        .appearance(settings.theme.to_appearance())
        .fonts(cyrillic_font_set())
        .centered();
    cpui::run(
        options,
        StudioApp::new(endpoint, reviewer, tmp_dir, settings, settings_path),
    )
}
