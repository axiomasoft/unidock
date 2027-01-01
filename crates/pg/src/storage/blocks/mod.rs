//! Snapshot block storage read/write adapters and codec helpers.

mod read;
mod write;

pub use super::codec::{decode_block, encode_block};
pub use read::{read, row, search};
pub use unidock_core::blocks::{
    BlockCodec, MAX_PACKED_BLOCK_BYTES, MAX_RAW_BLOCK_BYTES, bounds, refs,
};
pub use write::{
    Lease, abort_building_snapshot, claim, finish, plan, prefix, put, put_encoded_with_codec,
    put_with_codec, seal, start, transfer_snapshot_epoch,
};
