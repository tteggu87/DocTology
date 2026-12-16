#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod sidecar;

use sidecar::Backend;
use std::{
    env,
    ffi::OsString,
    fs, io,
    path::{Path, PathBuf},
    process::Command,
    sync::{Arc, Mutex},
    thread,
    time::Duration,
};
use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem, Submenu},
    webview::NewWindowResponse,
    AppHandle, Manager, Url, WebviewUrl, WebviewWindowBuilder,
};

const LAST_WORKSPACE_FILE: &str = "last_workspace.txt";
const DEFAULT_WORKSPACE_FOLDER: &str = "DocTology Studio";
const MENU_SWITCH_WORKSPACE: &str = "switch-workspace";
const MENU_RESET_WORKSPACE: &str = "reset-workspace";
const MENU_OPEN_WORKSPACE_FOLDER: &str = "open-workspace-folder";

struct ActiveBackend {
    backend: Option<Backend>,
    generation: u64,
    root: PathBuf,
    switching: bool,
}

struct DesktopState {
    service: Mutex<ActiveBackend>,
    allowed_origin: Arc<Mutex<Url>>,
    resources: PathBuf,
    config_dir: Option<PathBuf>,
    fallback_dir: Option<PathBuf>,
}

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

/// Detect OS-managed or installer-managed directories where writing user data
/// next to the executable risks Access Denied or deletion on uninstall.
fn is_managed_install_dir(dir: &Path) -> bool {
    let norm = dir.to_string_lossy().replace('\\', "/").to_ascii_lowercase();
    let norm = norm.trim_end_matches('/');
    if norm.contains("/program files/")
        || norm.ends_with("/program files")
        || norm.contains("/program files (x86)/")
        || norm.ends_with("/program files (x86)")
        || norm.contains("/appdata/local/programs/")
        || norm.contains("/appdata/local/doctology")
        || norm.ends_with("/appdata/local/doctology studio")
        || norm.contains("/windows/")
        || norm.starts_with("/applications/")
        || norm == "/applications"
        || norm.starts_with("/usr/")
        || norm.starts_with("/opt/")
        || norm.contains(".app/contents/")
    {
        return true;
    }
    false
}

fn ensure_wiki_workspace(dir: &Path) -> io::Result<PathBuf> {
    fs::create_dir_all(dir.join("wiki"))?;
    fs::create_dir_all(dir.join("raw"))?;
    dunce::canonicalize(dir)
}

fn can_use_portable_dir(dir: &Path) -> bool {
    if !dir.is_dir() {
        return false;
    }
    if dir.join("wiki").is_dir() || dir.join("raw").is_dir() {
        return true;
    }
    !is_managed_install_dir(dir)
}

fn resolve_default_workspace(exe_dir: Option<&Path>, fallback_base: Option<&Path>) -> io::Result<PathBuf> {
    if let Some(dir) = exe_dir {
        if can_use_portable_dir(dir) {
            if let Ok(ready) = ensure_wiki_workspace(dir) {
                return Ok(ready);
            }
        }
    }
    if let Some(base) = fallback_base {
        let candidate = base.join(DEFAULT_WORKSPACE_FOLDER);
        return ensure_wiki_workspace(&candidate);
    }
    if let Some(dir) = exe_dir {
        return ensure_wiki_workspace(dir);
    }
    Err(io::Error::other("기본 위키 작업 폴더를 만들 수 없습니다."))
}

fn load_saved_workspace(config_dir: Option<&Path>) -> Option<PathBuf> {
    let file = config_dir?.join(LAST_WORKSPACE_FILE);
    let text = fs::read_to_string(file).ok()?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return None;
    }
    let path = dunce::canonicalize(trimmed).ok()?;
    path.is_dir().then_some(path)
}

fn save_workspace_path(config_dir: Option<&Path>, root: &Path) {
    let Some(dir) = config_dir else {
        return;
    };
    if fs::create_dir_all(dir).is_ok() {
        let _ = fs::write(dir.join(LAST_WORKSPACE_FILE), root.to_string_lossy().as_bytes());
    }
}

fn clear_saved_workspace(config_dir: Option<&Path>) {
    if let Some(dir) = config_dir {
        let _ = fs::remove_file(dir.join(LAST_WORKSPACE_FILE));
    }
}

fn open_folder_in_os(dir: &Path) -> io::Result<()> {
    #[cfg(target_os = "windows")]
    {
        Command::new("explorer.exe").arg(dir).spawn()?;
        return Ok(());
    }
    #[cfg(target_os = "macos")]
    {
        Command::new("open").arg(dir).spawn()?;
        return Ok(());
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        Command::new("xdg-open").arg(dir).spawn()?;
        return Ok(());
    }
}

fn build_menu(app: &tauri::App) -> tauri::Result<Menu<tauri::Wry>> {
    let switch_item = MenuItem::with_id(
        app,
        MENU_SWITCH_WORKSPACE,
        "작업 폴더 변경…",
        true,
        None::<&str>,
    )?;
    let reset_item = MenuItem::with_id(
        app,
        MENU_RESET_WORKSPACE,
        "기본 위키 폴더로 돌아가기",
        true,
        None::<&str>,
    )?;
    let open_item = MenuItem::with_id(
        app,
        MENU_OPEN_WORKSPACE_FOLDER,
        "현재 작업 폴더 열기",
        true,
        None::<&str>,
    )?;
    let sep = PredefinedMenuItem::separator(app)?;
    let quit = PredefinedMenuItem::quit(app, Some("종료"))?;
    let workspace_menu = Submenu::with_items(
        app,
        "작업실",
        true,
        &[&switch_item, &reset_item, &open_item, &sep, &quit],
    )?;
    Menu::with_items(app, &[&workspace_menu])
}

fn switch_workspace_to(handle: &AppHandle, new_root: PathBuf, persist: bool) {
    let state = handle.state::<DesktopState>();
    let resources = state.resources.clone();
    let config_dir = state.config_dir.clone();
    let allowed_origin = state.allowed_origin.clone();

    {
        let mut active = state.service.lock().unwrap();
        if active.switching {
            return;
        }
        active.switching = true;
    }

    let handle_clone = handle.clone();
    thread::spawn(move || {
        let start_result = Backend::start(&resources, &new_root);
        let state = handle_clone.state::<DesktopState>();
        match start_result {
            Ok((new_backend, new_url)) => {
                if persist {
                    save_workspace_path(config_dir.as_deref(), &new_root);
                } else {
                    clear_saved_workspace(config_dir.as_deref());
                }
                *allowed_origin.lock().unwrap() = new_url.clone();
                let old_backend = {
                    let mut active = state.service.lock().unwrap();
                    active.generation += 1;
                    active.root = new_root;
                    active.switching = false;
                    active.backend.replace(new_backend)
                };
                if let Some(window) = handle_clone.get_webview_window("studio") {
                    let _ = window.navigate(new_url);
                }
                drop(old_backend);
            }
            Err(error) => {
                state.service.lock().unwrap().switching = false;
                let msg = format!("선택한 폴더로 전환하지 못했습니다.\n{error}");
                let _ = handle_clone.run_on_main_thread(move || show_error(&msg));
            }
        }
    });
}

fn handle_menu_event(handle: &AppHandle, id: &str) {
    match id {
        MENU_SWITCH_WORKSPACE => {
            let current = handle.state::<DesktopState>().service.lock().unwrap().root.clone();
            let picked = rfd::FileDialog::new()
                .set_title("전환할 위키 또는 프로젝트 폴더 선택")
                .set_directory(&current)
                .pick_folder();
            let Some(folder) = picked else {
                return;
            };
            let canonical = match dunce::canonicalize(&folder) {
                Ok(p) => p,
                Err(err) => {
                    show_error(&format!("폴더를 열 수 없습니다.\n{err}"));
                    return;
                }
            };
            let target = if canonical.join("wiki").is_dir() {
                canonical
            } else {
                let choice = rfd::MessageDialog::new()
                    .set_level(rfd::MessageLevel::Info)
                    .set_title("DocTology Studio")
                    .set_description(
                        "선택한 폴더에 wiki/ 폴더가 없습니다.\n\n\
                         [예] wiki/와 raw/ 폴더를 만들어 위키 모드로 열기\n\
                         [아니오] 폴더를 변경하지 않고 읽기 전용으로 열기",
                    )
                    .set_buttons(rfd::MessageButtons::YesNoCancel)
                    .show();
                match choice {
                    rfd::MessageDialogResult::Yes => match ensure_wiki_workspace(&canonical) {
                        Ok(ready) => ready,
                        Err(err) => {
                            show_error(&format!("wiki/ 폴더를 만들지 못했습니다.\n{err}"));
                            return;
                        }
                    },
                    rfd::MessageDialogResult::No => canonical,
                    _ => return,
                }
            };
            switch_workspace_to(handle, target, true);
        }
        MENU_RESET_WORKSPACE => {
            let state = handle.state::<DesktopState>();
            let exe_dir = env::current_exe()
                .ok()
                .and_then(|p| p.parent().map(Path::to_path_buf));
            match resolve_default_workspace(exe_dir.as_deref(), state.fallback_dir.as_deref()) {
                Ok(default_root) => switch_workspace_to(handle, default_root, false),
                Err(err) => show_error(&format!("기본 위키 폴더를 준비하지 못했습니다.\n{err}")),
            }
        }
        MENU_OPEN_WORKSPACE_FOLDER => {
            let current = handle.state::<DesktopState>().service.lock().unwrap().root.clone();
            if let Err(err) = open_folder_in_os(&current) {
                show_error(&format!("작업 폴더를 열지 못했습니다.\n{err}"));
            }
        }
        _ => {}
    }
}

fn start(app: &mut tauri::App) -> Result<(), Box<dyn std::error::Error>> {
    let config_dir = app.path().app_config_dir().ok();
    let fallback_dir = app
        .path()
        .document_dir()
        .ok()
        .or_else(|| app.path().home_dir().ok());
    let exe_dir = env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf));

    let root = match selected_root(env::args_os().skip(1))? {
        Some(explicit) => explicit,
        None => match load_saved_workspace(config_dir.as_deref()) {
            Some(saved) => saved,
            None => resolve_default_workspace(exe_dir.as_deref(), fallback_dir.as_deref())?,
        },
    };
    let root = dunce::canonicalize(root)?;
    let resources = app.path().resource_dir()?;
    let (backend, url) = Backend::start(&resources, &root)?;
    let allowed_origin = Arc::new(Mutex::new(url.clone()));
    let nav_origin = allowed_origin.clone();

    let menu = build_menu(app)?;
    app.set_menu(menu)?;

    let window = WebviewWindowBuilder::new(app, "studio", WebviewUrl::External(url))
        .title("DocTology Studio")
        .inner_size(1280.0, 840.0)
        .min_inner_size(780.0, 540.0)
        .disable_drag_drop_handler()
        .on_navigation(move |target| {
            let current = nav_origin.lock().unwrap().clone();
            sidecar::accepts(&current, target)
        })
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build()?;

    app.manage(DesktopState {
        service: Mutex::new(ActiveBackend {
            backend: Some(backend),
            generation: 1,
            root,
            switching: false,
        }),
        allowed_origin,
        resources,
        config_dir,
        fallback_dir,
    });

    // Never leave a stale webview pointing at a port the backend has released.
    let handle = app.handle().clone();
    thread::spawn(move || loop {
        thread::sleep(Duration::from_secs(1));
        let exited = {
            let state = handle.state::<DesktopState>();
            let mut active = state.service.lock().unwrap();
            if active.switching {
                false
            } else if let Some(child) = active.backend.as_mut() {
                if child.exited() {
                    drop(active.backend.take());
                    true
                } else {
                    false
                }
            } else {
                break;
            }
        };
        if exited {
            let _ = window.close();
            let _ = handle.run_on_main_thread(|| {
                show_error("Studio 서버가 종료되었습니다. 앱을 다시 열어 주세요.")
            });
            handle.exit(1);
            break;
        }
    });
    Ok(())
}

fn main() {
    let app = tauri::Builder::default()
        .on_menu_event(|app, event| {
            handle_menu_event(app, event.id().as_ref());
        })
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
            if let Some(state) = handle.try_state::<DesktopState>() {
                drop(state.service.lock().unwrap().backend.take());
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

    #[test]
    fn detects_managed_install_directories() {
        assert!(is_managed_install_dir(Path::new(r"C:\Program Files\DocTology Studio")));
        assert!(is_managed_install_dir(Path::new(r"C:\Program Files (x86)\DocTology Studio")));
        assert!(is_managed_install_dir(Path::new(
            r"C:\Users\alice\AppData\Local\DocTology Studio"
        )));
        assert!(is_managed_install_dir(Path::new(
            r"C:\Users\alice\AppData\Local\Programs\DocTology"
        )));
        assert!(is_managed_install_dir(Path::new(
            "/Applications/DocTology Studio.app/Contents/MacOS"
        )));
        assert!(!is_managed_install_dir(Path::new(r"D:\Portable\DocTology")));
        assert!(!is_managed_install_dir(Path::new("/tmp/doctology_portable")));
    }

    #[test]
    fn portable_exe_dir_auto_creates_wiki_and_raw() {
        let base = env::temp_dir().join(format!(
            "doctology_portable_test_{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&base);
        let portable = base.join("portable");
        let fallback = base.join("docs");
        fs::create_dir_all(&portable).unwrap();

        let chosen = resolve_default_workspace(Some(&portable), Some(&fallback)).unwrap();
        assert_eq!(chosen, dunce::canonicalize(&portable).unwrap());
        assert!(chosen.join("wiki").is_dir());
        assert!(chosen.join("raw").is_dir());

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn managed_install_dir_falls_back_to_documents_workspace() {
        let base = env::temp_dir().join(format!(
            "doctology_managed_test_{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&base);
        let fallback = base.join("Documents");
        fs::create_dir_all(&fallback).unwrap();
        let fake_install = Path::new("/Applications/DocTology Studio.app/Contents/MacOS");

        let chosen = resolve_default_workspace(Some(fake_install), Some(&fallback)).unwrap();
        assert_eq!(
            chosen,
            dunce::canonicalize(fallback.join(DEFAULT_WORKSPACE_FOLDER)).unwrap()
        );
        assert!(chosen.join("wiki").is_dir());
        assert!(chosen.join("raw").is_dir());

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn saved_workspace_round_trips_and_clears() {
        let base = env::temp_dir().join(format!(
            "doctology_saved_ws_test_{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&base);
        let cfg = base.join("config");
        let ws = base.join("my_wiki");
        fs::create_dir_all(&ws).unwrap();

        assert!(load_saved_workspace(Some(&cfg)).is_none());
        save_workspace_path(Some(&cfg), &ws);
        assert_eq!(
            load_saved_workspace(Some(&cfg)).unwrap(),
            dunce::canonicalize(&ws).unwrap()
        );
        clear_saved_workspace(Some(&cfg));
        assert!(load_saved_workspace(Some(&cfg)).is_none());

        let _ = fs::remove_dir_all(&base);
    }
}
