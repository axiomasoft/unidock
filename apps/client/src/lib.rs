//! Independent desktop GUI client for `unidock` built on `cpui`.
//! Communicates exclusively via `/v1/review/*` and `/v1/control/*` over loopback HTTP or Unix socket.

pub mod api;
pub mod app;
pub mod state;
pub mod views;
