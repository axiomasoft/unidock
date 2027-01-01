//! Document-free discovery over the existing ingest handshake.
use super::*;
use unidock_core::{Permit, hardening::Priority};

const CONTRACT: &[u8] = include_bytes!("../../../../schemas/host/v1/host-capabilities.json");

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    schema: String,
}

pub(super) fn serve(
    raw: &[u8],
    request_id: &mut String,
    gate: &Policy,
    worker: &Worker,
    guard: &mut Option<Permit>,
    admit: &mut impl FnMut(Priority) -> Result<(), Error>,
) -> Result<Value> {
    let request: Envelope<Request> =
        serde_json::from_slice(raw).map_err(|_| anyhow::anyhow!(Error::BadSchema))?;
    ensure!(
        request.v == 1 && id(&request.id) && request.op == "host.capabilities",
        Error::BadSchema
    );
    *request_id = request.id;
    ensure!(request.payload.schema == hash(CONTRACT), Error::BadSchema);
    admit(Priority::P1).map_err(errors::admission)?;
    let permit = gate.library()?;
    // The sandbox must acknowledge the full pinned manifest before we advertise
    // any format. Do not copy application-side OCR settings or source data.
    let manifest = worker.ready()?;
    let formats = manifest["formats"].as_array().context(Error::Unavailable)?;
    let pdf = if formats.iter().any(|fmt| fmt == "pdf") {
        "structure_only"
    } else {
        "disabled"
    };
    *guard = Some(permit);
    Ok(json!({
        "formats":formats,
        "pdf":pdf,
        "reader_sha":manifest["binary_sha"],
        "limits":manifest["limits"],
    }))
}
