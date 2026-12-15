#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

#[cfg(windows)]
mod owned_process;

use std::io::{Read, Write};
use std::net::TcpStream;
use std::sync::atomic::{AtomicBool, AtomicU16, Ordering};
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

static CORE_CHILD: Mutex<Option<tauri_plugin_shell::process::CommandChild>> = Mutex::new(None);
static CORE_PORT: AtomicU16 = AtomicU16::new(8765);
static QUITTING: AtomicBool = AtomicBool::new(false);
static EXIT_PENDING: AtomicBool = AtomicBool::new(false);
static CORE_ENDED: AtomicBool = AtomicBool::new(true);
static CORE_EXIT_CLEAN: AtomicBool = AtomicBool::new(false);
static CORE_INSTANCE: OnceLock<String> = OnceLock::new();
static DATA_HOME: OnceLock<std::path::PathBuf> = OnceLock::new();
#[cfg(target_os = "macos")]
static MAC_STARTUP_DONE: AtomicBool = AtomicBool::new(false);
#[cfg(target_os = "macos")]
static MAC_STARTUP_FAILED: AtomicBool = AtomicBool::new(false);
#[cfg(target_os = "macos")]
static MAC_STARTUP_CANCEL: AtomicBool = AtomicBool::new(false);

struct FloatPlace {
    x: f64,
    y: f64,
}

static FLOAT_PLACE: Mutex<Option<FloatPlace>> = Mutex::new(None);

fn float_on_top_allowed() -> bool {
    // «Поверх окон» только после живой проверки на Windows и Mac. Без неё флаг выключен.
    matches!(
        std::env::var("UCHENIK_FLOAT_ONTOP_PROVEN").ok().as_deref(),
        Some("win+mac")
    )
}

fn remember_float(window: &tauri::WebviewWindow) {
    let scale = window.scale_factor().unwrap_or(1.0);
    if scale <= 0.0 {
        return;
    }
    let Ok(size) = window.inner_size() else {
        return;
    };
    if size.height as f64 / scale <= 180.0 {
        return;
    }
    let Ok(pos) = window.outer_position() else {
        return;
    };
    *FLOAT_PLACE.lock().expect("float place") = Some(FloatPlace {
        x: pos.x as f64 / scale,
        y: pos.y as f64 / scale,
    });
}

fn place_float(window: &tauri::WebviewWindow) {
    if let Some(place) = FLOAT_PLACE.lock().expect("float place").as_ref() {
        let _ = window.set_position(tauri::Position::Logical(tauri::LogicalPosition {
            x: place.x,
            y: place.y,
        }));
        return;
    }
    let Ok(Some(monitor)) = window.current_monitor() else {
        return;
    };
    let area = monitor.work_area();
    let scale = monitor.scale_factor();
    if scale <= 0.0 {
        return;
    }
    let x = area.position.x as f64 / scale + area.size.width as f64 / scale - 320.0 - 16.0;
    let y = area.position.y as f64 / scale + 72.0;
    let _ = window.set_position(tauri::Position::Logical(tauri::LogicalPosition { x, y }));
}

use tauri::Manager;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem, Submenu};
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_shell::ShellExt;

fn install_russian_menu(app: &tauri::AppHandle) -> tauri::Result<()> {
    // На Mac первый пункт меню система оставляет за именем программы.
    // «Файл» должен быть вторым, иначе он пропадает.
    let application = Submenu::with_items(
        app,
        "Ученик",
        true,
        &[&MenuItem::with_id(app, "app-exit", "Выход", true, None::<&str>)?],
    )?;
    let file = Submenu::with_items(
        app,
        "Файл",
        true,
        &[
            &PredefinedMenuItem::close_window(app, Some("Закрыть окно"))?,
            &MenuItem::with_id(app, "file-exit", "Выход", true, None::<&str>)?,
        ],
    )?;
    let edit = Submenu::with_items(
        app,
        "Правка",
        true,
        &[
            &PredefinedMenuItem::undo(app, Some("Отменить"))?,
            &PredefinedMenuItem::redo(app, Some("Повторить"))?,
            &PredefinedMenuItem::separator(app)?,
            &PredefinedMenuItem::cut(app, Some("Вырезать"))?,
            &PredefinedMenuItem::copy(app, Some("Скопировать"))?,
            &PredefinedMenuItem::paste(app, Some("Вставить"))?,
            &PredefinedMenuItem::select_all(app, Some("Выделить всё"))?,
        ],
    )?;
    let view = Submenu::with_items(
        app,
        "Вид",
        true,
        &[&PredefinedMenuItem::fullscreen(app, Some("На весь экран"))?],
    )?;
    let window = Submenu::with_items(
        app,
        "Окно",
        true,
        &[
            &PredefinedMenuItem::minimize(app, Some("Свернуть"))?,
            &PredefinedMenuItem::maximize(app, Some("Развернуть"))?,
        ],
    )?;
    let about = MenuItem::with_id(app, "about-uchenik", "Об Ученике", true, None::<&str>)?;
    let help = Submenu::with_items(app, "Справка", true, &[&about])?;
    let menu = Menu::with_items(app, &[&application, &file, &edit, &view, &window, &help])?;
    app.set_menu(menu)?;
    Ok(())
}

#[cfg(target_os = "macos")]
fn prefer_russian_menus() {
    // Стандартные пункты File/Edit/View/Window/Help берёт система из языка приложения.
    // Ставим русский до создания NSApplication, иначе меню останется английским.
    use objc2::runtime::AnyObject;
    use objc2_foundation::{NSArray, NSString, NSUserDefaults};

    let language = NSString::from_str("ru");
    let languages: objc2::rc::Retained<NSArray<NSString>> = NSArray::from_slice(&[&*language]);
    let key = NSString::from_str("AppleLanguages");
    let value: &AnyObject = &*languages;
    unsafe {
        NSUserDefaults::standardUserDefaults().setObject_forKey(Some(value), &key);
    }
}

fn show_float(app: &tauri::AppHandle) {
    let port = CORE_PORT.load(Ordering::SeqCst);
    let url = format!("http://127.0.0.1:{port}/float.html");
    if let Some(window) = app.get_webview_window("float") {
        if let Ok(parsed) = url.parse() {
            let _ = window.navigate(parsed);
        }
        let _ = window.set_always_on_top(float_on_top_allowed());
        let _ = window.show();
        let _ = window.set_focus();
        return;
    }
    let Ok(parsed) = url.parse() else {
        return;
    };
    let Ok(window) = tauri::WebviewWindowBuilder::new(app, "float", tauri::WebviewUrl::External(parsed))
        .title("Ученик · Учимся вместе")
        .inner_size(320.0, 460.0)
        .min_inner_size(320.0, 96.0)
        .max_inner_size(320.0, 640.0)
        .decorations(false)
        .resizable(false)
        .always_on_top(float_on_top_allowed())
        .skip_taskbar(false)
        .build()
    else {
        return;
    };
    let _ = window.set_always_on_top(float_on_top_allowed());
    place_float(&window);
    let watched = window.clone();
    window.on_window_event(move |event| {
        if let tauri::WindowEvent::Moved(_) = event {
            remember_float(&watched);
        }
    });
    let _ = window.show();
    let _ = window.set_focus();
}

#[tauri::command]
async fn open_float(app: tauri::AppHandle) {
    // WebView2: build второго окна в sync command блокирует UI-поток Windows.
    let _ = tauri::async_runtime::spawn_blocking(move || show_float(&app)).await;
}

#[tauri::command]
fn float_compact(app: tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("float") {
        remember_float(&window);
        let _ = window.set_size(tauri::Size::Logical(tauri::LogicalSize { width: 320.0, height: 160.0 }));
    }
}

#[tauri::command]
fn float_restore(app: tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("float") {
        let _ = window.set_size(tauri::Size::Logical(tauri::LogicalSize { width: 320.0, height: 460.0 }));
        place_float(&window);
        let _ = window.show();
        let _ = window.set_focus();
    }
}

#[tauri::command]
fn pick_folder(app: tauri::AppHandle) -> Option<String> {
    app.dialog()
        .file()
        .set_title("Выбери папку с учебными материалами")
        .blocking_pick_folder()
        .map(|path| path.to_string())
}

fn port_open(port: u16) -> bool {
    let address = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    TcpStream::connect_timeout(&address, Duration::from_millis(200)).is_ok()
}

fn bootstrap_dir() -> std::path::PathBuf {
    if let Ok(home) = std::env::var("UCHENIK_HOME") {
        if !home.is_empty() {
            return std::path::PathBuf::from(home);
        }
    }
    #[cfg(windows)]
    {
        return std::path::PathBuf::from(std::env::var("APPDATA").unwrap_or_default()).join("Uchenik");
    }
    #[cfg(target_os = "macos")]
    {
        return std::path::PathBuf::from(std::env::var("HOME").unwrap_or_default())
            .join("Library")
            .join("Application Support")
            .join("Uchenik");
    }
    #[cfg(not(any(windows, target_os = "macos")))]
    {
        std::path::PathBuf::from(std::env::var("HOME").unwrap_or_default())
            .join(".local")
            .join("share")
            .join("uchenik")
    }
}

fn is_link(path: &std::path::Path) -> bool {
    let Ok(metadata) = std::fs::symlink_metadata(path) else { return false; };
    if metadata.file_type().is_symlink() { return true; }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        return metadata.file_attributes() & 0x400 != 0;
    }
    #[cfg(not(windows))]
    false
}

fn selected_home(root: &std::path::Path) -> std::path::PathBuf {
    let choice = root.join("active-instance.json");
    if is_link(root) || is_link(&choice) { return root.to_path_buf(); }
    let valid = || -> Option<std::path::PathBuf> {
        if std::fs::metadata(&choice).ok()?.len() > 1024 { return None; }
        let value: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(choice).ok()?).ok()?;
        if value.get("schema_version")?.as_u64()? != 1 { return None; }
        let id = value.get("instance_id")?.as_str()?;
        if id == "original" { return Some(root.to_path_buf()); }
        if id.len() != 36 || !id.bytes().enumerate().all(|(i,c)| {
            if [8,13,18,23].contains(&i) { c == b'-' } else { c.is_ascii_digit() || (b'a'..=b'f').contains(&c) }
        }) { return None; }
        let instances = root.join("instances");
        let home = instances.join(id);
        let database = home.join("uchenik.sqlite");
        let receipt = home.join("restore.json");
        if [&instances,&home,&database,&receipt].iter().any(|p| is_link(p)) || !database.is_file() || !receipt.is_file() { return None; }
        let restored: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(receipt).ok()?).ok()?;
        if restored.get("schema_version")?.as_u64()? != 1 || restored.get("instance_id")?.as_str()? != id { return None; }
        Some(home)
    };
    valid().unwrap_or_else(|| root.to_path_buf())
}

fn data_dir() -> std::path::PathBuf {
    DATA_HOME.get_or_init(|| selected_home(&bootstrap_dir())).clone()
}

fn read_token(role: &str) -> String {
    std::fs::read_to_string(data_dir().join("runtime").join(format!("{role}.token")))
        .unwrap_or_default()
        .trim()
        .to_string()
}

fn http_exchange(method: &str, port: u16, path: &str, token: &str, body: &str) -> String {
    http_exchange_with_timeout(method, port, path, token, body, Duration::from_secs(3))
}

fn http_exchange_with_timeout(method: &str, port: u16, path: &str, token: &str, body: &str, timeout: Duration) -> String {
    let address = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = match TcpStream::connect_timeout(&address, Duration::from_millis(800)) {
        Ok(stream) => stream,
        Err(_) => return String::new(),
    };
    #[cfg(windows)]
    if path == "/v1/runtime/stop" && !owned_process::connection_is_owned_server(&stream) {
        // Проверяем уже установленный канал: после проверки его нельзя подменить новым listener.
        return String::new();
    }
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    let host = format!("127.0.0.1:{port}");
    let mut headers = format!("{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n");
    if !token.is_empty() {
        headers.push_str(&format!("Authorization: Bearer {token}\r\n"));
    }
    if method != "GET" {
        headers.push_str("Content-Type: application/json\r\n");
        headers.push_str(&format!("Content-Length: {}\r\n", body.len()));
    }
    headers.push_str("\r\n");
    if stream.write_all(headers.as_bytes()).is_err() || (method != "GET" && stream.write_all(body.as_bytes()).is_err()) {
        return String::new();
    }
    let mut raw = Vec::new();
    let _ = stream.read_to_end(&mut raw);
    let text = String::from_utf8_lossy(&raw);
    text.split_once("\r\n\r\n").map(|(_, found)| found.to_string()).unwrap_or_default()
}

fn health_of(port: u16, token: &str) -> Option<serde_json::Value> {
    let body = http_exchange("GET", port, "/health", token, "");
    serde_json::from_str(&body).ok()
}

fn version_matches(health: &serde_json::Value) -> bool {
    health.get("name").and_then(|item| item.as_str()) == Some("uchenik")
        && health.get("version").and_then(|item| item.as_str()) == Some(env!("CARGO_PKG_VERSION"))
        && health.get("token").is_none()
}

fn refresh_core_exit() {
    #[cfg(windows)]
    if let Some(clean) = owned_process::exit_state() {
        CORE_EXIT_CLEAN.store(clean, Ordering::SeqCst);
        CORE_ENDED.store(true, Ordering::SeqCst);
    }
}

#[cfg(windows)]
fn bind_owned_server(health: &serde_json::Value, port: u16) -> Result<(), std::io::Error> {
    let path = data_dir().join("runtime").join("instance.json");
    if is_link(&path) || std::fs::metadata(&path)?.len() > 2048 {
        return Err(std::io::Error::other("Привязка собственного ядра недоступна."));
    }
    let instance: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(path)?)
        .map_err(std::io::Error::other)?;
    if instance.get("instance_id").and_then(|v| v.as_str()) != health.get("instance_id").and_then(|v| v.as_str())
        || instance.get("version").and_then(|v| v.as_str()) != Some(env!("CARGO_PKG_VERSION"))
        || instance.get("port").and_then(|v| v.as_u64()) != Some(port as u64) {
        return Err(std::io::Error::other("Привязка собственного ядра изменилась."));
    }
    let pid = instance.get("pid").and_then(|v| v.as_u64())
        .and_then(|v| u32::try_from(v).ok()).filter(|v| *v > 0)
        .ok_or_else(|| std::io::Error::other("Не подтверждён процесс собственного ядра."))?;
    owned_process::pin_server(pid, &std::env::current_exe()?.with_file_name("uchenik-core.exe"))
}

fn ensure_core(app: &tauri::AppHandle) -> Result<(), std::io::Error> {
    let port = 8765u16;
    if let Some(health) = health_of(port, &read_token("human")) {
        if version_matches(&health) && health.get("role").and_then(|item| item.as_str()) == Some("human") {
            if let Some(id) = health.get("instance_id").and_then(|v| v.as_str()) {
                let _ = CORE_INSTANCE.set(id.to_string());
            }
            CORE_PORT.store(port, Ordering::SeqCst);
            return Ok(());
        }
        // Чужую или старую сессию не завершаем по имени, PID или занятому порту.
        return Err(std::io::Error::other("Уже запущено другое ядро. Закрой его через его окно; оно не было остановлено."));
    }
    if port_open(port) {
        return Err(std::io::Error::other("Порт ядра занят. Второе ядро не запускаю."));
    }
    let command = app
        .shell()
        .sidecar("uchenik-core")
        .map_err(|err| std::io::Error::other(err.to_string()))?
        .env("NO_PROXY", "*")
        .env("no_proxy", "*")
        .env("UCHENIK_PORT", port.to_string());
    CORE_ENDED.store(false, Ordering::SeqCst);
    let (mut events, child) = command.spawn().map_err(|err| {
        CORE_ENDED.store(true, Ordering::SeqCst);
        std::io::Error::other(err.to_string())
    })?;
    #[cfg(windows)]
    if let Err(error) = owned_process::pin_wrapper(child.pid()) {
        let _ = child.kill();
        return Err(error);
    }
    *CORE_CHILD.lock().expect("core child") = Some(child);
    tauri::async_runtime::spawn(async move {
        while let Some(event) = events.recv().await {
            if let tauri_plugin_shell::process::CommandEvent::Terminated(payload) = event {
                #[cfg(not(windows))]
                {
                    CORE_EXIT_CLEAN.store(payload.code == Some(0), Ordering::SeqCst);
                    CORE_ENDED.store(true, Ordering::SeqCst);
                }
                #[cfg(windows)]
                {
                    let _ = payload;
                    refresh_core_exit();
                }
                break;
            }
        }
    });
    let start = Instant::now();
    let timeout = if cfg!(target_os = "macos") { 120 } else { 60 };
    while start.elapsed() < Duration::from_secs(timeout) {
        #[cfg(target_os = "macos")]
        if MAC_STARTUP_CANCEL.load(Ordering::SeqCst) || CORE_ENDED.load(Ordering::SeqCst) {
            break;
        }
        if let Some(health) = health_of(port, &read_token("human")) {
            if version_matches(&health) && health.get("role").and_then(|item| item.as_str()) == Some("human") {
                #[cfg(windows)]
                if let Err(error) = bind_owned_server(&health, port) {
                    if let Some(child) = CORE_CHILD.lock().expect("core child").take() {
                        let _ = child.kill();
                    }
                    return Err(error);
                }
                if let Some(id) = health.get("instance_id").and_then(|v| v.as_str()) {
                    let _ = CORE_INSTANCE.set(id.to_string());
                }
                CORE_PORT.store(port, Ordering::SeqCst);
                return Ok(());
            }
        }
        thread::sleep(Duration::from_millis(40));
    }
    if let Some(child) = CORE_CHILD.lock().expect("core child").take() {
        let _ = child.kill();
    }
    Err(std::io::Error::other("Своё ядро не ответило своей версией."))
}

fn stop_acknowledged(body: &str) -> bool {
    serde_json::from_str::<serde_json::Value>(body).ok().is_some_and(|value| {
        value.get("schema_version").and_then(|v| v.as_u64()) == Some(1)
            && value.get("status").and_then(|v| v.as_str()) == Some("stopping")
    })
}

fn wait_for_confirmation(
    mut confirmed: impl FnMut() -> bool,
    mut wait: impl FnMut(),
    rounds: usize,
) -> bool {
    for _ in 0..rounds {
        if confirmed() { return true; }
        wait();
    }
    confirmed()
}

fn wait_for_core_stop(
    request: impl FnOnce() -> String,
    mut is_open: impl FnMut() -> bool,
    wait: impl FnMut(),
    rounds: usize,
) -> bool {
    // Только одна попытка: HTTP 202 и timeout не означают cleanup.
    if !stop_acknowledged(&request()) {
        return false;
    }
    wait_for_confirmation(|| !is_open(), wait, rounds)
}

fn matching_stop_receipt(body: &str, instance: &str, port: u16) -> bool {
    if instance.is_empty() || port == 0 { return false; }
    serde_json::from_str::<serde_json::Value>(body).ok().is_some_and(|value| {
        value.get("schema_version").and_then(|v| v.as_u64()) == Some(1)
            && value.get("status").and_then(|v| v.as_str()) == Some("stopping")
            && value.get("cleanup_confirmed").and_then(|v| v.as_bool()) == Some(true)
            && value.get("instance_id").and_then(|v| v.as_str()) == Some(instance)
            && value.get("version").and_then(|v| v.as_str()) == Some(env!("CARGO_PKG_VERSION"))
            && value.get("port").and_then(|v| v.as_u64()) == Some(port as u64)
    })
}

fn previous_owned_stop_confirmed(port: u16) -> bool {
    refresh_core_exit();
    #[cfg(windows)]
    if owned_process::exit_state() != Some(true) { return false; }
    // Освободившийся порт сам по себе не доказывает штатный cleanup.
    // Нужны и завершение нашего sidecar с кодом 0, и квитанция той же instance_id.
    if !CORE_ENDED.load(Ordering::SeqCst) || !CORE_EXIT_CLEAN.load(Ordering::SeqCst)
        || CORE_CHILD.lock().expect("core child").is_none() || port_open(port) {
        return false;
    }
    let Some(instance) = CORE_INSTANCE.get() else { return false; };
    let path = data_dir().join("runtime").join("stop-receipt.json");
    if is_link(&path) || !std::fs::metadata(&path).ok().is_some_and(|m| m.len() <= 2048) { return false; }
    std::fs::read_to_string(path).ok().is_some_and(|body| matching_stop_receipt(&body, instance, port))
}

fn running_owned_core(ended: bool, has_child: bool) -> bool {
    !ended && has_child
}

fn stop_target_is_running_owned_core(has_child: bool) -> bool {
    refresh_core_exit();
    #[cfg(windows)]
    { has_child && owned_process::server_running() }
    #[cfg(not(windows))]
    { running_owned_core(CORE_ENDED.load(Ordering::SeqCst), has_child) }
}

fn explicit_exit(app: &tauri::AppHandle) {
    finish_application(app, false);
}

#[tauri::command]
fn restart_application(app: tauri::AppHandle) {
    finish_application(&app, true);
}

fn finish_application(app: &tauri::AppHandle, restart: bool) {
    if EXIT_PENDING.swap(true, Ordering::SeqCst) {
        return;
    }
    let app = app.clone();
    // Не блокировать UI и не убивать ядро через 200 мс: media cleanup может ждать worker.
    thread::spawn(move || {
        #[cfg(target_os = "macos")]
        {
            MAC_STARTUP_CANCEL.store(true, Ordering::SeqCst);
            while !MAC_STARTUP_DONE.load(Ordering::SeqCst) {
                thread::sleep(Duration::from_millis(40));
            }
            if MAC_STARTUP_FAILED.load(Ordering::SeqCst) {
                // Только наш не запустившийся sidecar. К чужому HTTP не обращаемся.
                if let Some(child) = CORE_CHILD.lock().expect("core child").take() {
                    let _ = child.kill();
                }
                QUITTING.store(true, Ordering::SeqCst);
                app.exit(0);
                return;
            }
        }
        let port = CORE_PORT.load(Ordering::SeqCst);
        let token = read_token("human");
        let has_child = CORE_CHILD.lock().expect("core child").is_some();
        if !has_child && CORE_ENDED.load(Ordering::SeqCst) {
            // Окно, подключённое к уже работающему ядру, закрывает только себя.
            QUITTING.store(true, Ordering::SeqCst);
            if restart { app.restart(); }
            app.exit(0);
            return;
        }
        // HTTP уже мог завершиться, пока bootloader и обработчик Terminated ещё заканчивают работу.
        // В этой ветви только ждём собственное завершение и точную квитанцию; stop не повторяем.
        let previous_stopped = previous_owned_stop_confirmed(port) || (has_child && !port_open(port)
            && wait_for_confirmation(
                || previous_owned_stop_confirmed(port),
                || thread::sleep(Duration::from_millis(200)),
                100,
            ));
        let can_request_stop = stop_target_is_running_owned_core(has_child);
        let stopped = previous_stopped || (can_request_stop && port != 0 && !token.is_empty() && port_open(port) && wait_for_core_stop(
            || http_exchange_with_timeout("POST", port, "/v1/runtime/stop", &token,
                                          "{\"confirmation\":true}", Duration::from_secs(110)),
            || port_open(port) || !CORE_ENDED.load(Ordering::SeqCst),
            || thread::sleep(Duration::from_millis(200)),
            100,
        ) && previous_owned_stop_confirmed(port)) || previous_owned_stop_confirmed(port);
        if stopped {
            QUITTING.store(true, Ordering::SeqCst);
            CORE_CHILD.lock().expect("core child").take();
            if restart { app.restart(); }
            app.exit(0);
        } else {
            // Диагностика отказа: только состояние собственного процесса, без ключей и содержимого.
            let receipt_path = data_dir().join("runtime").join("stop-receipt.json");
            let receipt_matches = CORE_INSTANCE.get().is_some_and(|instance| {
                !is_link(&receipt_path) && std::fs::read_to_string(&receipt_path).ok()
                    .is_some_and(|body| matching_stop_receipt(&body, instance, port))
            });
            let diagnostic = serde_json::json!({
                "schema_version": 1,
                "core_ended": CORE_ENDED.load(Ordering::SeqCst),
                "core_exit_clean": CORE_EXIT_CLEAN.load(Ordering::SeqCst),
                "owns_child": CORE_CHILD.lock().expect("core child").is_some(),
                "instance_known": CORE_INSTANCE.get().is_some(),
                "receipt_matches": receipt_matches,
                "listener_open": port_open(port),
            });
            let _ = std::fs::write(data_dir().join("runtime").join("last-exit-check.json"), diagnostic.to_string());
            EXIT_PENDING.store(false, Ordering::SeqCst);
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.show();
                let _ = window.set_focus();
            }
            app.dialog()
                .message("Завершение работы пока не подтверждено. Ученик остался открыт. Подожди и повтори выход. Если сообщение появится снова, сохрани его для поддержки.")
                .title("Выход не завершён")
                .buttons(tauri_plugin_dialog::MessageDialogButtons::OkCustom("Вернуться".into()))
                .show(|_| {});
        }
    });
}

fn install_tray(app: &tauri::AppHandle) -> tauri::Result<()> {
    use tauri::tray::TrayIconBuilder;
    let open = MenuItem::with_id(app, "tray-open", "Открыть", true, None::<&str>)?;
    let exit = MenuItem::with_id(app, "tray-exit", "Выход", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&open, &exit])?;
    let mut builder = TrayIconBuilder::with_id("uchenik-tray")
        .tooltip("Ученик")
        .menu(&menu)
        .show_menu_on_left_click(true)
        .on_menu_event(|app, event| dispatch_menu(app, event.id.as_ref()));
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone().to_owned());
    }
    builder.build(app)?;
    Ok(())
}

fn dispatch_menu(app: &tauri::AppHandle, id: &str) {
    if id == "tray-open" {
        if let Some(window) = app.get_webview_window("main") {
            let _ = window.show();
            let _ = window.set_focus();
        }
        return;
    }
    if id == "tray-exit" || id == "app-exit" || id == "file-exit" {
        explicit_exit(app);
    }
}

#[tauri::command]
fn session_token() -> String {
    read_token("human")
}

#[tauri::command]
fn pick_import(app: tauri::AppHandle) -> Option<String> {
    let picked = app
        .dialog()
        .file()
        .set_title("Выбери папку с учебными материалами")
        .blocking_pick_folder()?;
    let port = CORE_PORT.load(Ordering::SeqCst);
    let token = read_token("picker");
    if port == 0 || token.is_empty() {
        return None;
    }
    let body = serde_json::json!({ "path": picked.to_string() }).to_string();
    let raw = http_exchange("POST", port, "/v1/grants", &token, &body);
    let parsed: serde_json::Value = serde_json::from_str(&raw).ok()?;
    parsed.get("grant").and_then(|item| item.as_str()).map(str::to_string)
}

fn core_origin() -> String {
    format!("http://127.0.0.1:{}", CORE_PORT.load(Ordering::SeqCst))
}

fn apply_shot_size(window: &tauri::WebviewWindow, page: &str) {
    let from_env = std::env::var("UCHENIK_WINDOW").unwrap_or_default();
    let spec = if page == "home-1024" { "1024x640" } else { from_env.as_str() };
    let Some((width, height)) = spec.split_once('x') else {
        return;
    };
    let Ok(width) = width.parse::<f64>() else {
        return;
    };
    let Ok(height) = height.parse::<f64>() else {
        return;
    };
    if !(320.0..=4000.0).contains(&width) || !(240.0..=4000.0).contains(&height) {
        return;
    }
    let _ = window.set_size(tauri::Size::Logical(tauri::LogicalSize { width, height }));
}

fn fit_work_area(app: &tauri::App) {
    let Some(window) = app.get_webview_window("main") else {
        return;
    };
    let Ok(Some(monitor)) = window.current_monitor() else {
        return;
    };
    let area = monitor.work_area();
    let scale = monitor.scale_factor();
    if scale <= 0.0 {
        return;
    }
    let max_width = area.size.width as f64 / scale;
    let max_height = area.size.height as f64 / scale;
    let width = 1200_f64.min((max_width - 24.0).max(640.0));
    let height = 800_f64.min((max_height - 24.0).max(480.0));
    let _ = window.set_size(tauri::Size::Logical(tauri::LogicalSize { width, height }));
}

fn open_start_page(app: &tauri::AppHandle) {
    let Ok(page) = std::env::var("UCHENIK_START_PAGE") else {
        return;
    };
    let origin = core_origin();
    let url = match page.as_str() {
        "ready" => format!("{origin}/?page=home&ready=1"),
        "wizard" => format!("{origin}/?page=home&wizard=1"),
        "home-dark" => format!("{origin}/?page=home&ready=1&theme=dark"),
        "home-1024" => format!("{origin}/?page=home&ready=1"),
        "float" => format!("{origin}/float.html"),
        "shtirlits" => format!("{origin}/?page=learning&open=01-shtirlits"),
        "opis" => format!("{origin}/?page=learning&kurs=opis"),
        "predlozheniya" => format!("{origin}/?page=learning&kurs=predlozheniya"),
        "home" | "connect" | "learning" | "notes" | "settings" | "activity" | "chat" | "knowledge"
        | "skills" | "development" | "telegram" => format!("{origin}/?page={page}"),
        _ => return,
    };
    let Some(window) = app.get_webview_window("main") else {
        return;
    };
    if let Ok(url) = url.parse() {
        let _ = window.navigate(url);
    }
    apply_shot_size(&window, &page);
    if page == "float" {
        show_float(app);
    }
}

#[tauri::command]
fn mac_startup_state() -> &'static str {
    #[cfg(target_os = "macos")]
    {
        if MAC_STARTUP_FAILED.load(Ordering::SeqCst) { return "failed"; }
        if MAC_STARTUP_DONE.load(Ordering::SeqCst) { return "ready"; }
    }
    "starting"
}

#[tauri::command]
fn close_startup(app: tauri::AppHandle) {
    explicit_exit(&app);
}

#[cfg(target_os = "macos")]
fn start_mac_core(app: tauri::AppHandle) {
    thread::spawn(move || {
        let started = Instant::now();
        let result = ensure_core(&app);
        MAC_STARTUP_FAILED.store(result.is_err(), Ordering::SeqCst);
        MAC_STARTUP_DONE.store(true, Ordering::SeqCst);
        if std::env::var("UCHENIK_MAC_DIAGNOSTICS").ok().as_deref() == Some("1") {
            eprintln!("MAC_CORE_STARTUP {} {:.3}", if result.is_ok() { "ready" } else { "failed" }, started.elapsed().as_secs_f64());
        }
        if result.is_ok() && !MAC_STARTUP_CANCEL.load(Ordering::SeqCst) {
            let navigate = app.clone();
            let _ = app.run_on_main_thread(move || {
                if let Some(window) = navigate.get_webview_window("main") {
                    if let Ok(url) = core_origin().parse() { let _ = window.navigate(url); }
                }
                open_start_page(&navigate);
            });
        }
        // Сырой stderr/личные пути в WebView не передаются. Статус опрашивает локальная страница.
    });
}

fn main() {
    #[cfg(target_os = "macos")]
    prefer_russian_menus();
    tauri::Builder::default()
        .on_page_load(|webview, payload| {
            #[cfg(target_os = "macos")]
            if std::env::var("UCHENIK_MAC_DIAGNOSTICS").ok().as_deref() == Some("1") {
                // Только этап и путь локальной страницы; без query, токенов и текста.
                let url = payload.url();
                if url.host_str() == Some("127.0.0.1") {
                    eprintln!("MAC_WEBVIEW {:?} {} {}", payload.event(), webview.label(), url.path());
                }
            }
            #[cfg(not(target_os = "macos"))]
            let _ = (webview, payload);
        })
        .on_permission_request(|webview, kind| {
            // Windows (WebView2) и Mac спрашивают разрешение у окна.
            // Микрофон разрешаем только своей странице на этом компьютере.
            use tauri::webview::{PermissionKind, PermissionResponse};
            if kind != PermissionKind::Microphone {
                return PermissionResponse::Default;
            }
            match webview.url() {
                Ok(url) if matches!(url.host_str(), Some("127.0.0.1") | Some("localhost")) => {
                    PermissionResponse::Allow
                }
                _ => PermissionResponse::Deny,
            }
        })
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_dialog::init())
        .on_menu_event(|app, event| dispatch_menu(app, event.id.as_ref()))
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "main" && !QUITTING.load(Ordering::SeqCst) {
                    api.prevent_close();
                    #[cfg(target_os = "macos")]
                    if !MAC_STARTUP_DONE.load(Ordering::SeqCst) || MAC_STARTUP_FAILED.load(Ordering::SeqCst) {
                        explicit_exit(window.app_handle());
                        return;
                    }
                    let _ = window.hide();
                }
            }
        })
        .invoke_handler(tauri::generate_handler![pick_folder, pick_import, session_token, open_float, float_compact, float_restore, restart_application, mac_startup_state, close_startup])
        .setup(|app| {
            install_tray(app.handle())?;
            #[cfg(not(target_os = "macos"))]
            if !cfg!(debug_assertions) {
                ensure_core(app.handle())?;
                if let Some(window) = app.get_webview_window("main") {
                    if let Ok(url) = core_origin().parse() {
                        let _ = window.navigate(url);
                    }
                }
            }
            fit_work_area(app);
            #[cfg(not(target_os = "macos"))]
            open_start_page(app.handle());
            #[cfg(target_os = "macos")]
            {
                install_russian_menu(app.handle())?;
                if cfg!(debug_assertions) {
                    MAC_STARTUP_DONE.store(true, Ordering::SeqCst);
                    open_start_page(app.handle());
                } else {
                    start_mac_core(app.handle().clone());
                }
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("не удалось открыть окно Ученика")
        .run(|app, event| {
            if let tauri::RunEvent::Exit = event {
                if !QUITTING.swap(true, Ordering::SeqCst) {
                    let port = CORE_PORT.load(Ordering::SeqCst);
                    let token = read_token("human");
                    let has_child = CORE_CHILD.lock().expect("core child").is_some();
                    if stop_target_is_running_owned_core(has_child) && port != 0 && !token.is_empty() {
                        let _ = http_exchange("POST", port, "/v1/runtime/stop", &token, "{\"confirmation\":true}");
                    }
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::{float_on_top_allowed, stop_acknowledged, wait_for_core_stop, matching_stop_receipt, running_owned_core, wait_for_confirmation};

    #[test]
    fn earlier_stop_waits_for_own_termination_without_a_new_request() {
        let mut checks = 0;
        let mut waits = 0;
        assert!(wait_for_confirmation(|| { checks += 1; checks >= 4 }, || waits += 1, 5));
        assert_eq!(checks, 4);
        assert_eq!(waits, 3);
        assert!(!wait_for_confirmation(|| false, || {}, 5));
    }

    #[test]
    fn stop_request_requires_a_running_owned_child() {
        assert!(running_owned_core(false, true));
        assert!(!running_owned_core(true, true));
        assert!(!running_owned_core(false, false));
        assert!(!running_owned_core(true, false));
    }

    #[test]
    fn exit_requires_cleanup_receipt_not_pending_or_empty_body() {
        assert!(stop_acknowledged(r#"{"schema_version":1,"status":"stopping"}"#));
        for body in ["", "{}", r#"{"status":"stopping","running":true}"#,
                     r#"{"schema_version":1,"status":"completed"}"#] {
            assert!(!stop_acknowledged(body));
        }
    }

    #[test]
    fn exit_waits_for_closed_listener_after_cleanup_receipt() {
        let mut checks = 0;
        let mut waits = 0;
        assert!(wait_for_core_stop(
            || r#"{"schema_version":1,"status":"stopping"}"#.into(),
            || { checks += 1; checks < 4 },
            || waits += 1,
            5,
        ));
        assert_eq!(checks, 4);
        assert_eq!(waits, 3);
    }

    #[test]
    fn exit_does_not_claim_success_after_timeout_or_crash() {
        assert!(!wait_for_core_stop(|| String::new(), || false, || {}, 5));
        assert!(!wait_for_core_stop(
            || r#"{"schema_version":1,"status":"stopping"}"#.into(),
            || true, || {}, 5,
        ));
    }

    #[test]
    fn pending_cleanup_does_not_poll_or_repeat_stop() {
        let mut calls = 0;
        assert!(!wait_for_core_stop(
            || { calls += 1; r#"{"status":"stopping","capture":{"running":true}}"#.into() },
            || panic!("Нет квитанции cleanup — завершать окно нельзя"),
            || panic!("Не повторять stop автоматически"),
            5,
        ));
        assert_eq!(calls, 1);
    }

    #[test]
    fn old_or_incomplete_stop_receipt_cannot_close_a_new_instance() {
        let valid = serde_json::json!({"schema_version":1,"status":"stopping","cleanup_confirmed":true,
            "instance_id":"current", "version":env!("CARGO_PKG_VERSION"),"port":8765});
        assert!(matching_stop_receipt(&valid.to_string(), "current", 8765));
        assert!(!matching_stop_receipt(&valid.to_string(), "older", 8765));
        assert!(!matching_stop_receipt(&valid.to_string(), "current", 8766));
        assert!(!matching_stop_receipt(&valid.to_string(), "", 8765));
        for field in ["cleanup_confirmed", "version", "instance_id", "port", "schema_version", "status"] {
            let mut broken = valid.clone(); broken.as_object_mut().unwrap().remove(field);
            assert!(!matching_stop_receipt(&broken.to_string(), "current", 8765));
        }
        let mut pending = valid.clone(); pending["cleanup_confirmed"] = serde_json::json!(false);
        assert!(!matching_stop_receipt(&pending.to_string(), "current", 8765));
    }

    #[test]
    fn float_is_not_on_top_without_native_proof() {
        std::env::remove_var("UCHENIK_FLOAT_ONTOP_PROVEN");
        assert!(!float_on_top_allowed());
        std::env::set_var("UCHENIK_FLOAT_ONTOP_PROVEN", "win+mac");
        assert!(float_on_top_allowed());
        std::env::remove_var("UCHENIK_FLOAT_ONTOP_PROVEN");
    }
}
