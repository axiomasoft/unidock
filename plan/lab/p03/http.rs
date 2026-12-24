// Проверка явного исключения прокси, перенаправлений и повторов. Только loopback.
use std::{
    io::{Read, Write},
    net::TcpListener,
    thread,
    time::Duration,
};
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let dst = TcpListener::bind("127.0.0.1:0")?;
    let observer = TcpListener::bind("127.0.0.1:0")?;
    let addr = dst.local_addr()?;
    // До создания потоков, только окружение программы опыта.
    unsafe {
        for k in ["HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"] {
            std::env::set_var(k, format!("http://{}", observer.local_addr()?));
        }
        for k in ["no_proxy", "NO_PROXY"] {
            std::env::remove_var(k)
        }
    }
    let test = thread::spawn(move || {
        dst.set_nonblocking(true).unwrap();
        let start = std::time::Instant::now();
        let mut calls = 0;
        while start.elapsed() < Duration::from_secs(2) {
            if let Ok((mut client, _)) = dst.accept() {
                client
                    .set_read_timeout(Some(Duration::from_secs(1)))
                    .unwrap();
                let mut buf = [0; 4096];
                let n = client.read(&mut buf).unwrap();
                assert!(n > 0);
                calls += 1;
                if calls == 1 {
                    write!(client,"HTTP/1.1 307 Temporary Redirect\r\nLocation: http://{addr}/other\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").unwrap();
                }
            }
            thread::sleep(Duration::from_millis(5));
        }
        calls
    });
    let client = reqwest::blocking::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .timeout(Duration::from_secs(1))
        .build()?;
    assert_eq!(
        client
            .get(format!("http://{addr}/doc"))
            .send()?
            .status()
            .as_u16(),
        307
    );
    assert!(
        client
            .post(format!("http://{addr}/v1/responses"))
            .body("synthetic")
            .send()
            .is_err()
    );
    assert_eq!(test.join().unwrap(), 2);
    observer.set_nonblocking(true)?;
    assert_eq!(
        observer.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
    println!("direct=2 proxy=0 redirects=0 second POST=0");
    Ok(())
}
