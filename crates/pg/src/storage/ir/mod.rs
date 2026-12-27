//! PostgreSQL 19 adapters for `lib_ir_*` structural graph, append-only overlays,
//! raster blob references, and `lib_summary_*` epoch-tracked page summaries.
//! Uses PG 19 `ON CONFLICT ... DO SELECT`, `IGNORE NULLS`, and `WITH RECURSIVE ... CYCLE`.

mod graph;
mod links;
mod overlay;
mod summary;

pub use graph::{
    IrEdgeInput, IrNodeInput, insert_edge, insert_node, record_part_gap, traverse_subgraph,
};
pub use links::{AnchorInput, LinkInput, commit_anchors_and_links_batch, traverse_link_chain};
pub use overlay::{
    append_overlay, latest_non_null_decimal_by_anchor, load_overlays_for_anchor,
    load_overlays_for_snapshot,
};
pub use summary::{
    PageSummaryState, RasterRefInput, put_summary_blob, upsert_page_summary, upsert_raster_ref,
};
