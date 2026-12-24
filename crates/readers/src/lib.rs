use anyhow::{Result, bail};
use fasynthes_reader_api::Reader;
use serde_json::Value;
pub struct Office<'a>(pub std::cell::RefCell<&'a mut [u8]>);

#[cfg(not(feature = "xlsx"))]
impl Reader for Office<'_> {
    fn probe(&self, _: &[u8]) -> Result<Value> {
        bail!("unsupported")
    }
    fn visit(&self, _: &[u8], _: &mut dyn FnMut(Value) -> Result<()>) -> Result<Value> {
        bail!("unsupported")
    }
}
#[cfg(not(feature = "xlsx"))]
pub fn node_test() -> Result<()> {
    Ok(())
}
#[cfg(feature = "xlsx")]
mod archive;
#[cfg(feature = "xlsx")]
mod dispatch;
#[cfg(feature = "xlsx")]
mod markup;
#[cfg(feature = "office")]
mod office;
#[cfg(feature = "xlsx")]
mod opc;
#[cfg(feature = "xlsx")]
mod xlsx;
#[cfg(feature = "xlsx")]
pub use dispatch::node_test;
