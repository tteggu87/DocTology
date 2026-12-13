//! The HTTP origin is learned only from this child's private stdout pipe.
use std::{
    io::{self, BufRead, BufReader, Read},
    path::Path,
    process::{Child, Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};
use tauri::Url;

pub struct Backend {
    process: Child,
    #[cfg(windows)]
    _job: std::os::windows::io::OwnedHandle,
}

fn endpoint(line: &str) -> Option<Url> {
    let port = line
        .trim_end_matches(['\r', '\n'])
        .strip_prefix("DocTology Studio v2 (")?
        .split_once(") listening on http://127.0.0.1:")?;
    if !matches!(port.0, "wiki" | "project") || !port.1.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let number = port.1.parse::<std::num::NonZeroU16>().ok()?;
    Url::parse(&format!("http://127.0.0.1:{number}/")).ok()
}

pub fn accepts(origin: &Url, url: &Url) -> bool {
    url.scheme() == "http"
        && url.origin() == origin.origin()
        && url.username().is_empty()
        && url.password().is_none()
}

fn command(resources: &Path) -> Command {
    let folder = resources.join("backend");
    let executable = folder.join(format!("doctology-studio{}", std::env::consts::EXE_SUFFIX));
    #[cfg(debug_assertions)]
    if !executable.is_file() {
        let checkout = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        let python = if cfg!(windows) {
            ".venv/Scripts/python.exe"
        } else {
            ".venv/bin/python"
        };
        let mut cmd = Command::new(checkout.join(python));
        cmd.arg(checkout.join("scripts/run_studio.py"))
            .current_dir(checkout);
        return cmd;
    }
    let mut cmd = Command::new(executable);
    cmd.current_dir(folder);
    cmd
}

impl Backend {
    pub fn start(resources: &Path, root: &Path) -> io::Result<(Self, Url)> {
        let mut cmd = command(resources);
        cmd.arg("--desktop")
            .arg("--root")
            .arg(root)
            .args(["--port", "0"])
            .env("STUDIO_RERANK", "0")
            .env("PYTHONUTF8", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(windows_sys::Win32::System::Threading::CREATE_NO_WINDOW);
        }
        Self::spawn(&mut cmd, Duration::from_secs(60))
    }

    fn spawn(cmd: &mut Command, timeout: Duration) -> io::Result<(Self, Url)> {
        let mut process = cmd.spawn()?;
        #[cfg(windows)]
        let job = attach_job(&mut process).inspect_err(|_| {
            let _ = process.kill();
            let _ = process.wait();
        })?;
        let stdout = process.stdout.take().expect("piped stdout");
        let mut backend = Backend {
            process,
            #[cfg(windows)]
            _job: job,
        };
        let (sender, receiver) = mpsc::channel();
        thread::Builder::new()
            .name("studio-ready".into())
            .spawn(move || {
                let mut stream = BufReader::new(stdout);
                let mut line = String::new();
                let ready =
                    (&mut stream).take(256).read_line(&mut line).is_ok() && line.ends_with('\n');
                let _ = sender.send(if ready { endpoint(&line) } else { None });
                // Drain diagnostics so a full stdout buffer never stalls the service.
                let _ = io::copy(&mut stream, &mut io::sink());
            })?;
        let url = receiver
            .recv_timeout(timeout)
            .map_err(|_| {
                io::Error::new(
                    io::ErrorKind::TimedOut,
                    "Studio 시작 응답 시간이 초과되었습니다.",
                )
            })?
            .ok_or_else(|| io::Error::other("Studio 서버 시작 정보를 확인할 수 없습니다."))?;
        if backend.exited() {
            return Err(io::Error::other("Studio 서버가 시작 직후 종료되었습니다."));
        }
        Ok((backend, url))
    }

    pub fn exited(&mut self) -> bool {
        !matches!(self.process.try_wait(), Ok(None))
    }
}

impl Drop for Backend {
    fn drop(&mut self) {
        // --desktop handles EOF by shutting down the server and closing its stores.
        drop(self.process.stdin.take());
        let deadline = Instant::now() + Duration::from_secs(5);
        while matches!(self.process.try_wait(), Ok(None)) {
            if Instant::now() >= deadline {
                let _ = self.process.kill();
                let _ = self.process.wait();
                break;
            }
            thread::sleep(Duration::from_millis(50));
        }
    }
}

#[cfg(windows)]
fn attach_job(process: &mut Child) -> io::Result<std::os::windows::io::OwnedHandle> {
    use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };
    // SAFETY: the job handle is newly owned, the borrowed child handle is
    // live throughout the call, and both structures have the Win32 ABI.
    unsafe {
        let raw = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if raw.is_null() {
            return Err(io::Error::last_os_error());
        }
        let job = OwnedHandle::from_raw_handle(raw);
        let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if SetInformationJobObject(
            raw,
            JobObjectExtendedLimitInformation,
            std::ptr::from_ref(&info).cast(),
            std::mem::size_of_val(&info) as u32,
        ) == 0
            || AssignProcessToJobObject(raw, process.as_raw_handle()) == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(job)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_only_the_assigned_loopback_origin() {
        for mode in ["wiki", "project"] {
            let origin = endpoint(&format!(
                "DocTology Studio v2 ({mode}) listening on http://127.0.0.1:32489\r\n"
            ))
            .unwrap();
            assert!(accepts(&origin, &origin.join("api/v2/health").unwrap()));
            for bad in [
                "http://127.0.0.1:32488",
                "https://127.0.0.1:32489",
                "http://user@127.0.0.1:32489",
                "http://localhost:32489",
                "file:///tmp/secret",
                "https://example.com/",
            ] {
                assert!(!accepts(&origin, &Url::parse(bad).unwrap()));
            }
        }
    }

    #[test]
    fn rejects_malformed_startup_lines() {
        for bad in ["0", "65536", "+80", "1/another", "1@other", "80?query", ""] {
            assert!(endpoint(&format!(
                "DocTology Studio v2 (wiki) listening on http://127.0.0.1:{bad}"
            ))
            .is_none());
        }
        assert!(
            endpoint("DocTology Studio v2 (wiki) listening on http://example.org:8192").is_none()
        );
    }

    #[cfg(debug_assertions)]
    #[test]
    #[ignore = "requires a Studio backend or the source checkout's Python environment"]
    fn live_workspace_roundtrip() {
        use std::io::Write;
        use std::net::TcpStream;

        let workspace = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("target")
            .join(format!("한글 작업 폴더-{}", std::process::id()));
        std::fs::create_dir_all(&workspace).unwrap();
        let resources = Path::new(env!("CARGO_MANIFEST_DIR"));
        for mode in ["project", "wiki"] {
            if mode == "wiki" {
                std::fs::create_dir(workspace.join("wiki")).unwrap();
            }
            let (backend, url) = Backend::start(resources, &workspace).unwrap();
            let addr = ("127.0.0.1", url.port_or_known_default().unwrap());
            let mut socket = TcpStream::connect(addr).unwrap();
            socket
                .set_read_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            write!(
                socket,
                "GET /api/v2/health HTTP/1.0\r\nHost: 127.0.0.1:{}\r\nConnection: close\r\n\r\n",
                addr.1
            )
            .unwrap();
            let mut response = String::new();
            socket.read_to_string(&mut response).unwrap();
            let compact = response.replace(' ', "");
            assert!(response.contains("200 OK"));
            assert!(compact.contains(&format!("\"mode\":\"{mode}\"")));
            assert!(compact.contains("\"rerank\":false"));
            drop(socket);
            let started = Instant::now();
            drop(backend);
            assert!(
                started.elapsed() < Duration::from_secs(5),
                "backend required forced termination"
            );
            assert!(TcpStream::connect(addr).is_err());
        }
        std::fs::remove_dir_all(workspace).unwrap();
    }
}
