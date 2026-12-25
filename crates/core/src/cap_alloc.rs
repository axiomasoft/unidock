//! Capped global allocator wrapper enforcing hard per-process memory ceilings (e.g., 32 MiB)
//! for fuzz targets and adversarial parser tests without panicking inside the allocator.
use std::alloc::{GlobalAlloc, Layout};
use std::ptr;
use std::sync::atomic::{AtomicUsize, Ordering};

pub const FUZZ_ALLOC_LIMIT_BYTES: usize = 32 << 20;

pub struct CapAllocator<A> {
    inner: A,
    limit: usize,
    current: AtomicUsize,
    peak: AtomicUsize,
}

impl<A> CapAllocator<A> {
    pub const fn new(inner: A, limit: usize) -> Self {
        Self {
            inner,
            limit,
            current: AtomicUsize::new(0),
            peak: AtomicUsize::new(0),
        }
    }

    pub const fn limit(&self) -> usize {
        self.limit
    }

    pub fn current_bytes(&self) -> usize {
        self.current.load(Ordering::Relaxed)
    }

    pub fn peak_bytes(&self) -> usize {
        self.peak.load(Ordering::Relaxed)
    }

    pub fn reset_peak(&self) {
        let cur = self.current.load(Ordering::Relaxed);
        self.peak.store(cur, Ordering::Relaxed);
    }

    fn try_reserve(&self, add: usize) -> bool {
        let mut cur = self.current.load(Ordering::Relaxed);
        loop {
            let Some(next) = cur.checked_add(add) else {
                return false;
            };
            if next > self.limit {
                return false;
            }
            match self
                .current
                .compare_exchange_weak(cur, next, Ordering::AcqRel, Ordering::Relaxed)
            {
                Ok(_) => {
                    self.peak.fetch_max(next, Ordering::Relaxed);
                    return true;
                }
                Err(observed) => cur = observed,
            }
        }
    }

    fn release(&self, sub: usize) {
        self.current.fetch_sub(sub, Ordering::AcqRel);
    }
}

unsafe impl<A: GlobalAlloc> GlobalAlloc for CapAllocator<A> {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let size = layout.size();
        if !self.try_reserve(size) {
            return ptr::null_mut();
        }
        let ptr = unsafe { self.inner.alloc(layout) };
        if ptr.is_null() {
            self.release(size);
        }
        ptr
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        unsafe { self.inner.dealloc(ptr, layout) };
        self.release(layout.size());
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        let old_size = layout.size();
        if new_size > old_size {
            let grow = new_size - old_size;
            if !self.try_reserve(grow) {
                return ptr::null_mut();
            }
            let out = unsafe { self.inner.realloc(ptr, layout, new_size) };
            if out.is_null() {
                self.release(grow);
            }
            out
        } else {
            let out = unsafe { self.inner.realloc(ptr, layout, new_size) };
            if !out.is_null() {
                self.release(old_size - new_size);
            }
            out
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::alloc::System;

    #[test]
    fn cap_allocator_enforces_hard_limit_and_tracks_peak() {
        let alloc = CapAllocator::new(System, 1024);
        let ok_layout = Layout::from_size_align(512, 8).unwrap();
        let big_layout = Layout::from_size_align(768, 8).unwrap();

        let p1 = unsafe { alloc.alloc(ok_layout) };
        assert!(!p1.is_null());
        assert_eq!(alloc.current_bytes(), 512);
        assert_eq!(alloc.peak_bytes(), 512);

        // Exceeds 1024-byte cap -> must return null without panicking or leaking accounting.
        let p2 = unsafe { alloc.alloc(big_layout) };
        assert!(p2.is_null());
        assert_eq!(alloc.current_bytes(), 512);

        let p3 = unsafe { alloc.realloc(p1, ok_layout, 1200) };
        assert!(p3.is_null());
        assert_eq!(alloc.current_bytes(), 512);

        unsafe { alloc.dealloc(p1, ok_layout) };
        assert_eq!(alloc.current_bytes(), 0);
        assert_eq!(alloc.peak_bytes(), 512);
    }
}
