"""A two-level fixture. The inner archive contains two entries with the same name."""
from pathlib import Path
import tempfile, warnings, io, zipfile, subprocess

def pack(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf,"w") as z, warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Duplicate name:")
        for data in entries:
            z.writestr(zipfile.ZipInfo("value"), data)
    return buf.getvalue()

def libarchive(raw):
    # Only for this tiny, locally created ZIP. Never extract paths.
    import ctypes as c
    lib = c.CDLL("libarchive.so.13")
    ptr, sz = c.c_void_p, c.c_size_t
    def call(name, result, *args):
        f = getattr(lib,"archive_read_"+name)
        f.argtypes, f.restype = args,result
        return f
    handle = call("new",ptr)()
    assert handle
    try:
        assert call("support_format_zip",c.c_int,ptr)(handle)==0
        assert call("open_memory",c.c_int,ptr,ptr,sz)(handle,raw,len(raw))==0
        head = call("next_header",c.c_int,ptr,c.POINTER(ptr))
        read = call("data",c.c_ssize_t,ptr,ptr,sz)
        entry, buf, bodies = ptr(), c.create_string_buffer(8), []
        while True:
            code = head(handle,c.byref(entry))
            if code==1: break
            assert code==0 and read(handle,buf,8)==3
            bodies.append(buf.raw[:3])
        assert bodies==[b"one",b"two"]
        print("libarchive:",bodies,flush=True)
    finally:
        call("free",c.c_int,ptr)(handle)

with tempfile.TemporaryDirectory() as d:
    p = Path(d)
    with zipfile.ZipFile(io.BytesIO(pack([pack([b"one", b"two"])]))) as outer:
        inner = outer.read(outer.infolist()[0])
    with zipfile.ZipFile(io.BytesIO(inner)) as z:
        bodies = [z.read(e) for e in z.infolist()]
        assert bodies == [b"one",b"two"]
        print("central directory:", bodies, flush=True)
    libarchive(inner)
    (p/"nested.zip").write_bytes(inner)
    (p/"Cargo.toml").write_text("""[package]
name="duplicate-entry-probe"
version="0.0.0"
edition="2024"
[dependencies]
zip = { version = "=9.9.0", default-features = false, features = ["deflate"] }
""")
    (p/"src").mkdir()
    (p/"src/main.rs").write_bytes(Path(__file__).with_suffix(".rs").read_bytes())
    subprocess.run(["cargo","+1.99.1","run","--offline","--quiet"],cwd=p,check=True)
