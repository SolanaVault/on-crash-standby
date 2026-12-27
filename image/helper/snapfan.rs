// snapfan: fetch a Solana snapshot over many connections, serve it locally as one ordered stream.
//   snapfan serve UPSTREAM(ip:port) LISTEN(ip:port) CONNS CHUNK_MB WINDOW_CHUNKS
//   snapfan bench UPSTREAM CONNS SECONDS      download only, discard, print Gbit/s
use std::collections::HashMap;
use std::io::{Error, ErrorKind, Read, Result, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::{atomic::{AtomicBool, AtomicU64, Ordering::*}, Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

fn bad(s: &str) -> Error { Error::new(ErrorKind::Other, s.to_string()) }
fn connect(up: &str) -> Result<TcpStream> {
    let s = TcpStream::connect_timeout(&up.parse().map_err(|_| bad("bad upstream"))?, Duration::from_secs(5))?;
    s.set_read_timeout(Some(Duration::from_secs(10)))?; s.set_nodelay(true)?; Ok(s)
}
// read until the blank line; returns (status, headers, surplus body bytes)
fn head(s: &mut TcpStream) -> Result<(u32, HashMap<String, String>, Vec<u8>)> {
    let mut b = Vec::new(); let mut t = [0u8; 16384];
    let end = loop {
        if let Some(p) = b.windows(4).position(|w| w == b"\r\n\r\n") { break p; }
        if b.len() > 65536 { return Err(bad("headers too long")); }
        let n = s.read(&mut t)?; if n == 0 { return Err(bad("closed in headers")); } b.extend_from_slice(&t[..n]);
    };
    let txt = String::from_utf8_lossy(&b[..end]).to_string(); let mut l = txt.split("\r\n");
    let st = l.next().and_then(|x| x.split(' ').nth(1)).and_then(|x| x.parse().ok()).unwrap_or(0);
    let h = l.filter_map(|x| x.split_once(':')).map(|(k, v)| (k.trim().to_lowercase(), v.trim().to_string())).collect();
    Ok((st, h, b[end + 4..].to_vec()))
}
fn range(s: &mut TcpStream, up: &str, path: &str, a: u64, z: u64, buf: &mut Vec<u8>, seen: &AtomicU64) -> Result<()> {
    write!(s, "GET {path} HTTP/1.1\r\nHost: {up}\r\nRange: bytes={a}-{z}\r\n\r\n")?;
    let (st, h, rest) = head(s)?;
    let want = (z - a + 1) as usize;
    if st != 206 || h.get("content-length").and_then(|x| x.parse().ok()) != Some(want) { return Err(bad("no 206")); }
    if !h.get("content-range").map_or(false, |x| x.starts_with(&format!("bytes {a}-{z}/"))) { return Err(bad("wrong range")); }
    buf.resize(want, 0); buf[..rest.len()].copy_from_slice(&rest); let mut o = rest.len(); seen.fetch_add(o as u64, Relaxed);
    while o < want { let e = (o + (1 << 20)).min(want); let n = s.read(&mut buf[o..e])?; if n == 0 { return Err(bad("closed in body")); } o += n; seen.fetch_add(n as u64, Relaxed); }
    Ok(())
}
fn size(up: &str, path: &str) -> Result<u64> {
    let mut s = connect(up)?; write!(s, "GET {path} HTTP/1.1\r\nHost: {up}\r\nRange: bytes=0-0\r\nConnection: close\r\n\r\n")?;
    let (st, h, _) = head(&mut s)?; if st != 206 { return Err(bad("size: no 206")); }
    h.get("content-range").and_then(|x| x.rsplit('/').next()?.parse().ok()).ok_or(bad("size"))
}
// "/snapshot.tar.bz2" -> "/snapshot-<slot>-<hash>.tar.zst"
fn resolve(up: &str, path: &str) -> Result<String> {
    let mut s = connect(up)?; write!(s, "HEAD {path} HTTP/1.1\r\nHost: {up}\r\nConnection: close\r\n\r\n")?;
    let (st, h, _) = head(&mut s)?; if !(300..400).contains(&st) { return Err(bad("no redirect")); }
    let l = h.get("location").ok_or(bad("no location"))?; Ok(format!("/{}", l.rsplit('/').next().unwrap()))
}
struct Shared { ready: Mutex<HashMap<u64, Vec<u8>>>, free: Mutex<Vec<Vec<u8>>>, cv: Condvar, next: AtomicU64, sent: AtomicU64, stop: AtomicBool, seen: AtomicU64 }
fn stream(c: &mut TcpStream, up: &str, path: &str, conns: usize, chunk: u64, window: u64) -> Result<()> {
    let total = size(up, path)?; let n = (total + chunk - 1) / chunk; let t0 = Instant::now();
    write!(c, "HTTP/1.1 200 OK\r\nContent-Length: {total}\r\nContent-Type: application/octet-stream\r\n\r\n")?;
    let sh = Arc::new(Shared { ready: Mutex::new(HashMap::new()), free: Mutex::new(vec![]), cv: Condvar::new(), next: AtomicU64::new(0), sent: AtomicU64::new(0), stop: AtomicBool::new(false), seen: AtomicU64::new(0) });
    let hs: Vec<_> = (0..conns.min(n as usize)).map(|_| { let (sh, up, path) = (sh.clone(), up.to_string(), path.to_string()); std::thread::spawn(move || {
        let mut s: Option<TcpStream> = None;
        loop {
            let i = sh.next.fetch_add(1, SeqCst); if i >= n { return; }
            { let mut g = sh.ready.lock().unwrap(); while i >= sh.sent.load(SeqCst) + window && !sh.stop.load(SeqCst) { g = sh.cv.wait_timeout(g, Duration::from_millis(200)).unwrap().0; } }
            let mut b = sh.free.lock().unwrap().pop().unwrap_or_default(); let (a, z) = (i * chunk, ((i + 1) * chunk).min(total) - 1);
            loop {
                if sh.stop.load(SeqCst) { return; }
                if s.is_none() { match connect(&up) { Ok(x) => s = Some(x), Err(e) => { eprintln!("connect: {e}"); std::thread::sleep(Duration::from_millis(300)); continue; } } }
                match range(s.as_mut().unwrap(), &up, &path, a, z, &mut b, &sh.seen) { Ok(()) => break, Err(e) => { eprintln!("chunk {i}: {e}, retry"); s = None; std::thread::sleep(Duration::from_millis(100)); } }
            }
            sh.ready.lock().unwrap().insert(i, b); sh.cv.notify_all();
        } }) }).collect();
    let (mut r, mut starved, mut blocked, mut last, mut lseen) = (Ok(()), Duration::ZERO, Duration::ZERO, Instant::now(), 0);
    for i in 0..n {
        let t = Instant::now();
        let b = { let mut g = sh.ready.lock().unwrap(); loop { if let Some(b) = g.remove(&i) { break b; } g = sh.cv.wait_timeout(g, Duration::from_millis(200)).unwrap().0; } };
        starved += t.elapsed(); let t = Instant::now();
        if let Err(e) = c.write_all(&b) { r = Err(e); break; }
        blocked += t.elapsed(); sh.free.lock().unwrap().push(b); sh.sent.store(i + 1, SeqCst); sh.cv.notify_all();
        if last.elapsed().as_secs() >= 5 { let s = sh.seen.load(Relaxed); eprintln!("{:5.0}s in {:5.1} Gbit/s  delivered {:5.1} GB  waiting for network {:.0}s, for the reader {:.0}s", t0.elapsed().as_secs_f64(), (s - lseen) as f64 * 8e-9 / last.elapsed().as_secs_f64(), (i + 1) as f64 * chunk as f64 / 1e9, starved.as_secs_f64(), blocked.as_secs_f64()); last = Instant::now(); lseen = s; }
    }
    sh.stop.store(true, SeqCst); sh.cv.notify_all(); for h in hs { let _ = h.join(); }
    let d = t0.elapsed().as_secs_f64(); eprintln!("{path}: {total} bytes in {d:.1}s = {:.1} Gbit/s (waited {:.1}s for the network, {:.1}s for the reader) {r:?}", total as f64 * 8e-9 / d, starved.as_secs_f64(), blocked.as_secs_f64());
    r
}
// fast boot streams grow while they are read: forward request and answer untouched
fn pass(c: &mut TcpStream, up: &str, req: &str) -> Result<()> {
    let mut s = connect(up)?; s.set_read_timeout(None)?;
    let h: Vec<&str> = req.split("\r\n").filter(|l| !l.is_empty() && !l.to_lowercase().starts_with("connection:")).collect();
    write!(s, "{}\r\nConnection: close\r\n\r\n", h.join("\r\n"))?;
    let (mut c2, s2) = (c.try_clone()?, s.try_clone()?); // the reader hung up: drop the upstream too
    std::thread::spawn(move || { let mut t = [0u8; 4096]; while matches!(c2.read(&mut t), Ok(n) if n > 0) {} let _ = s2.shutdown(std::net::Shutdown::Both); });
    let mut b = vec![0u8; 1 << 20]; let mut n = 0u64;
    let r = loop { match s.read(&mut b) { Ok(0) => break Ok(()), Ok(k) => { if let Err(e) = c.write_all(&b[..k]) { break Err(e); } n += k as u64; }, Err(e) => break Err(e) } };
    let _ = c.shutdown(std::net::Shutdown::Both); eprintln!("passed {n} bytes for {} {r:?}", h[0]); Ok(())
}
fn client(mut c: TcpStream, up: &str, conns: usize, chunk: u64, window: u64) -> Result<()> {
    c.set_nodelay(true)?; let mut b = Vec::new(); let mut t = [0u8; 4096];
    loop { // keep-alive: Firedancer sends the redirected GET on a new or on the same connection
        while !b.windows(4).any(|w| w == b"\r\n\r\n") { let n = c.read(&mut t)?; if n == 0 { return Ok(()); } b.extend_from_slice(&t[..n]); }
        let q = String::from_utf8_lossy(&b).to_string(); let l = q.lines().next().unwrap_or("").to_string(); b.clear();
        let mut w = l.split(' '); let (m, p) = (w.next().unwrap_or(""), w.next().unwrap_or("").to_string()); eprintln!("{l}");
        if p.starts_with("/fast-boot-stream-") { return pass(&mut c, up, &q); }
        if p == "/snapshot.tar.bz2" || p == "/incremental-snapshot.tar.bz2" || p == "/fast-boot-stream.tar.zst" {
            match resolve(up, &p) { Ok(x) => write!(c, "HTTP/1.1 303 See Other\r\nLocation: {x}\r\nContent-Length: 0\r\n\r\n")?, Err(e) => { eprintln!("resolve: {e}"); write!(c, "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")? } }
        } else if m == "GET" && p.contains("snapshot-") { stream(&mut c, up, &p, conns, chunk, window)?; }
        else { write!(c, "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")?; }
    }
}
fn main() -> Result<()> {
    let a: Vec<String> = std::env::args().collect(); let num = |i: usize| a[i].parse::<u64>().expect("number");
    if a[1] == "bench" {
        let (up, conns, secs) = (a[2].clone(), num(3), num(4)); let path = resolve(&up, "/snapshot.tar.bz2")?; let seen = Arc::new(AtomicU64::new(0));
        for i in 0..conns { let (up, path, seen) = (up.clone(), path.clone(), seen.clone()); std::thread::spawn(move || { let mut b = vec![]; let mut s = connect(&up).unwrap(); let c = 32u64 << 20;
            for k in 0.. { if let Err(e) = range(&mut s, &up, &path, (i + k * conns) * c, (i + k * conns + 1) * c - 1, &mut b, &seen) { eprintln!("{e}"); return; } } }); }
        std::thread::sleep(Duration::from_secs(2)); let x = seen.load(Relaxed); let t = Instant::now(); std::thread::sleep(Duration::from_secs(secs));
        println!("{conns} connections: {:.1} Gbit/s", (seen.load(Relaxed) - x) as f64 * 8e-9 / t.elapsed().as_secs_f64()); return Ok(());
    }
    let (up, conns, chunk, window) = (a[2].clone(), num(4) as usize, num(5) << 20, num(6)); let l = TcpListener::bind(&a[3])?; eprintln!("listening on {}", a[3]);
    for c in l.incoming() { let up = up.clone(); let c = c?; std::thread::spawn(move || { if let Err(e) = client(c, &up, conns, chunk, window) { eprintln!("client: {e}"); } }); }
    Ok(())
}
