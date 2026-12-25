use anyhow::{Result, bail};
use serde_json::Value;
#[cfg(not(feature = "xlsx"))]
use unidock_model::Error;
use unidock_reader_api::Reader;
pub struct Office<'a> {
    #[cfg(feature = "xlsx")]
    pub(crate) scratch: std::cell::RefCell<&'a mut [u8]>,
    #[cfg(feature = "xlsx")]
    pub(crate) sst: Option<std::cell::RefCell<&'a mut [u8]>>,
    #[cfg(not(feature = "xlsx"))]
    _marker: std::marker::PhantomData<&'a mut [u8]>,
}

impl<'a> Office<'a> {
    pub fn new(scratch: &'a mut [u8]) -> Self {
        #[cfg(feature = "xlsx")]
        {
            Self {
                scratch: std::cell::RefCell::new(scratch),
                sst: None,
            }
        }
        #[cfg(not(feature = "xlsx"))]
        {
            let _ = scratch;
            Self {
                _marker: std::marker::PhantomData,
            }
        }
    }

    pub fn with_sst(scratch: &'a mut [u8], sst: &'a mut [u8]) -> Self {
        #[cfg(feature = "xlsx")]
        {
            Self {
                scratch: std::cell::RefCell::new(scratch),
                sst: Some(std::cell::RefCell::new(sst)),
            }
        }
        #[cfg(not(feature = "xlsx"))]
        {
            let _ = (scratch, sst);
            Self {
                _marker: std::marker::PhantomData,
            }
        }
    }
}

#[cfg(not(feature = "xlsx"))]
impl Reader for Office<'_> {
    fn probe(&self, _: &[u8]) -> Result<Value> {
        bail!(Error::Unsupported)
    }
    fn visit(&self, _: &[u8], _: &mut dyn FnMut(Value) -> Result<()>) -> Result<Value> {
        bail!(Error::Unsupported)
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
pub use opc::sst_arena::SstArena;
#[cfg(feature = "xlsx")]
mod xlsx;
#[cfg(feature = "xlsx")]
pub use dispatch::node_test;
