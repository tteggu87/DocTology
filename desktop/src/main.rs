#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod sidecar;

use sidecar::Backend;
use std::{env, ffi::OsString, io, path::PathBuf, sync::Mutex, thread, time::Duration};
use tauri::{webview::NewWindowResponse, Manager, WebviewUrl, WebviewWindowBuilder};

type Service = Mutex<Option<Backend>>;

fn selected_root(mut args: impl Iterator<Item = OsString>) -> io::Result<Option<PathBuf>> {
    match (args.next(), args.next(), args.next()) {
        (None, None, None) => Ok(None),
        (Some(key), Some(value), None) if key == "--root" && !value.is_empty() => {
            let root = dunce::canonicalize(value)?;
            if !root.is_dir() {
                return Err(io::Error::other("작업 폴더를 선택해 주세요."));
            }
            Ok(Some(root))
        }
        _ => Err(io::Error::other("사용법: doctology-desktop --root <폴더>")),
    }
}

fn show_error(message: &str) {
    rfd::MessageDialog::new()
        .set_level(rfd::MessageLevel::Error)
        .set_title("DocTology Studio")
        .set_description(message)
        .show();
}

fn start(app: &mut tauri::App) -> Result<(), Box<dyn std::error::Error>> {
    let root = selected_root(env::args_os().skip(1))?.or_else(|| {
        rfd::FileDialog::new()
            .set_title("위키 또는 프로젝트 폴더 선택")
            .pick_folder()
    });
    let Some(root) = root else {
        app.handle().exit(0);
        return Ok(());
    };
    let root = dunce::canonicalize(root)?;
    let (backend, url) = Backend::start(&app.path().resource_dir()?, &root)?;
    let window = WebviewWindowBuilder::new(app, "studio", WebviewUrl::External(url.clone()))
        .title("DocTology Studio")
        .inner_size(1280.0, 840.0)
        .min_inner_size(780.0, 540.0)
        .disable_drag_drop_handler()
        .on_navigation(move |target| sidecar::accepts(&url, target))
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build()?;
    app.manage(Service::new(Some(backend)));

    // Never leave a stale webview pointing at a port the backend has released.
    let handle = app.handle().clone();
    thread::spawn(move || loop {
        thread::sleep(Duration::from_secs(1));
        let mut service = handle.state::<Service>().inner().lock().unwrap();
        let Some(child) = service.as_mut() else {
            break;
        };
        if !child.exited() {
            continue;
        }
        drop(service.take());
        drop(service);
        let _ = window.close();
        let _ = handle.run_on_main_thread(|| {
            show_error("Studio 서버가 종료되었습니다. 앱을 다시 열어 주세요.")
        });
        handle.exit(1);
        break;
    });
    Ok(())
}

fn main() {
    let app = tauri::Builder::default()
        .setup(|app| {
            if let Err(error) = start(app) {
                show_error(&format!("Studio를 시작하지 못했습니다.\n{error}"));
                app.handle().exit(1);
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to initialize DocTology Studio");

    app.run(|handle, event| {
        if let tauri::RunEvent::Exit = event {
            if let Some(service) = handle.try_state::<Service>() {
                drop(service.lock().unwrap().take());
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn workspace_arguments_are_strict() {
        assert!(selected_root(std::iter::empty()).unwrap().is_none());
        assert!(selected_root(["--root", "."].map(Into::into).into_iter())
            .unwrap()
            .unwrap()
            .is_absolute());
        for invalid in [
            vec!["--root"],
            vec!["--root", ""],
            vec!["--root", "Cargo.toml"],
            vec!["--root", ".", "--open"],
        ] {
            assert!(selected_root(invalid.into_iter().map(Into::into)).is_err());
        }
    }
}
