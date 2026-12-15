//! Только адаптер штатного ScreenCaptureKit-rs: без драйверов и общего аудиомикса.
use screencapturekit::prelude::*;
use screencapturekit::screenshot_manager::{CGImageExt, SCScreenshotManager};
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::sync::{mpsc, Arc, atomic::{AtomicBool, Ordering}};
use std::time::{Duration, Instant};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
#[link(name = "CoreGraphics", kind = "framework")]
extern "C" {
    fn CGPreflightScreenCaptureAccess() -> bool;
    fn CGRequestScreenCaptureAccess() -> bool;
}
fn permission(request: bool) -> Result<()> {
    if unsafe { CGPreflightScreenCaptureAccess() }
        || (request && unsafe { CGRequestScreenCaptureAccess() }) { return Ok(()); }
    Err("SCREEN_RECORDING_PERMISSION: разреши Ученику запись экрана и звука в Системных настройках → Конфиденциальность и безопасность, затем открой приложение заново".into())
}
fn birth(pid: i32) -> Result<String> {
    if pid <= 0 { return Err("INVALID_PID".into()); }
    let out = std::process::Command::new("/bin/ps")
        .args(["-p", &pid.to_string(), "-o", "lstart="]).env("LC_ALL", "C").output()?;
    let value = String::from_utf8(out.stdout)?.trim().to_owned();
    if !out.status.success() || value.is_empty() { return Err("PROCESS_GONE".into()); }
    Ok(value)
}
fn identity(w: &SCWindow) -> Result<Value> {
    let app = w.owning_application().ok_or("WINDOW_OWNER_GONE")?;
    let pid = app.process_id();
    Ok(json!({"platform":"darwin", "window_id":w.window_id(), "pid":pid,
        "bundle_id":app.bundle_identifier(), "started":birth(pid)?}))
}
fn selected(content: &SCShareableContent, wanted: &Value) -> Result<SCWindow> {
    let id = wanted["window_id"].as_u64().ok_or("INVALID_WINDOW")?;
    let window = content.windows().into_iter().find(|w| u64::from(w.window_id()) == id)
        .ok_or("WINDOW_GONE")?;
    if identity(&window)? != *wanted { return Err("WINDOW_IDENTITY_CHANGED".into()); }
    Ok(window)
}

struct Audio {
    tx: mpsc::SyncSender<Vec<u8>>,
    bad: Arc<AtomicBool>,
}
impl SCStreamOutputTrait for Audio {
    fn did_output_sample_buffer(&self, sample: CMSampleBuffer, kind: SCStreamOutputType) {
        if !matches!(kind, SCStreamOutputType::Audio) { return; }
        let packet = (|| -> Result<Vec<u8>> {
            let format = sample.format_description().ok_or("AUDIO_FORMAT_MISSING")?;
            if format.audio_sample_rate() != Some(16000.0) || format.audio_channel_count() != Some(1) {
                return Err("AUDIO_FORMAT_CHANGED".into());
            }
            let list = sample.audio_buffer_list().map_err(|_| "AUDIO_BUFFER_UNAVAILABLE")?;
            let buffer = list.get(0).ok_or("AUDIO_BUFFER_MISSING")?;
            let raw = buffer.data();
            // ScreenCaptureKit выдаёт float32 PCM; проверка размеров запрещает чтение иного формата.
            if list.get(1).is_some() || buffer.number_channels != 1 || raw.len() % 4 != 0
                || raw.len() / 4 != sample.num_samples() as usize || raw.len() > 256_000 {
                return Err("AUDIO_FORMAT_UNSUPPORTED".into());
            }
            let pts = sample.presentation_timestamp();
            if pts.timescale <= 0 { return Err("AUDIO_TIMESTAMP_INVALID".into()); }
            let timestamp = pts.value as f64 / f64::from(pts.timescale);
            if !timestamp.is_finite() { return Err("AUDIO_TIMESTAMP_INVALID".into()); }
            let mut packet = Vec::with_capacity(12 + raw.len());
            packet.extend_from_slice(&(raw.len() as u32).to_le_bytes());
            packet.extend_from_slice(&timestamp.to_le_bytes());
            packet.extend_from_slice(raw);
            Ok(packet)
        })();
        match packet {
            Ok(packet) => { if self.tx.try_send(packet).is_err() { self.bad.store(true, Ordering::Release); } }
            Err(_) => self.bad.store(true, Ordering::Release),
        }
    }
}
fn audio(content: &SCShareableContent, wanted: &Value) -> Result<()> {
    let w = selected(content, wanted)?;
    let app = w.owning_application().ok_or("WINDOW_OWNER_GONE")?;
    let display = content.displays().into_iter().next().ok_or("DISPLAY_GONE")?;
    // Фильтр только включённого приложения; не display-wide audio и не microphone.
    let filter = SCContentFilter::create().with_display(&display)
        .with_including_applications(&[&app], &[]).build()?;
    let config = SCStreamConfiguration::new().with_width(2).with_height(2)
        .with_captures_audio(true).with_sample_rate(16000).with_channel_count(1);
    let (tx, rx) = mpsc::sync_channel(128);
    let bad = Arc::new(AtomicBool::new(false));
    let mut stream = SCStream::new(&filter, &config)?;
    stream.add_output_handler(Audio { tx, bad: bad.clone() }, SCStreamOutputType::Audio)?;
    let stop = Arc::new(AtomicBool::new(false));
    let signal = stop.clone();
    std::thread::spawn(move || {
        let mut byte = [0u8; 1];
        let _ = std::io::stdin().read(&mut byte); // EOF родителя тоже останавливает запись.
        signal.store(true, Ordering::Release);
    });
    selected(&SCShareableContent::get()?, wanted)?;
    stream.start_capture()?;
    let result = (|| -> Result<()> {
        let mut output = std::io::stdout().lock();
        output.write_all(b"UCKPCM1\n")?;
        output.flush()?;
        let mut checked = Instant::now();
        while !stop.load(Ordering::Acquire) {
            if bad.load(Ordering::Acquire) { return Err("AUDIO_OVERFLOW_OR_FORMAT_ERROR".into()); }
            if checked.elapsed() >= Duration::from_millis(500) {
                permission(false)?;
                selected(&SCShareableContent::get()?, wanted)?;
                checked = Instant::now();
            }
            match rx.recv_timeout(Duration::from_millis(50)) {
                Ok(packet) => { output.write_all(&packet)?; output.flush()?; }
                Err(mpsc::RecvTimeoutError::Timeout) => (),
                Err(_) => return Err("AUDIO_STREAM_ENDED".into()),
            }
        }
        Ok(())
    })();
    let stopped = stream.stop_capture();
    // Освобождение последнего stream также освобождает handler; его tx жив,
    // пока выполняются callbacks. Disconnected доказывает завершение отправителей.
    drop(stream);
    result?;
    stopped?;
    if bad.load(Ordering::Acquire) { return Err("AUDIO_OVERFLOW_OR_FORMAT_ERROR".into()); }
    let mut output = std::io::stdout().lock();
    loop {
        match rx.recv_timeout(Duration::from_millis(500)) {
            Ok(packet) => { output.write_all(&packet)?; }
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
            Err(mpsc::RecvTimeoutError::Timeout) => return Err("AUDIO_CALLBACKS_NOT_CLOSED".into()),
        }
    }
    output.flush()?;
    if bad.load(Ordering::Acquire) { return Err("AUDIO_OVERFLOW_OR_FORMAT_ERROR".into()); }
    Ok(())
}
fn os_version() -> Result<(u32, u32)> {
    let output = std::process::Command::new("/usr/bin/sw_vers")
        .arg("-productVersion").output()?;
    if !output.status.success() { return Err("MACOS_VERSION_UNAVAILABLE".into()); }
    let value = String::from_utf8(output.stdout)?;
    let mut parts = value.trim().split('.');
    let major = parts.next().ok_or("MACOS_VERSION_INVALID")?.parse()?;
    let minor = parts.next().ok_or("MACOS_VERSION_INVALID")?.parse()?;
    Ok((major, minor))
}
fn run() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    let command = args.get(1).map(String::as_str).ok_or("COMMAND_REQUIRED")?;
    let version = os_version()?;
    if command == "check" {
        println!("{}", json!({"backend":"ScreenCaptureKit", "permission":unsafe { CGPreflightScreenCaptureAccess() }, "rate":16000, "channels":1}));
        return Ok(());
    }
    // До любого обращения к FFI ScreenCaptureKit; флаг Cargo означает SDK, не ОС.
    if version < (12, 3) {
        return Err("Для выбора окна нужна macOS 12.3 или новее.".into());
    }
    if command == "audio" && version < (13, 0) {
        return Err("На macOS 12 звук компьютера записывается через внешний BlackHole 2ch.".into());
    }
    if command == "shot" && version < (14, 0) {
        return Err("Для снимков окна нужна macOS 14 или новее. Запись звука работает отдельно.".into());
    }
    permission(command == "list")?;
    let content = SCShareableContent::get()?;
    if command == "list" {
        let mut rows = Vec::new();
        for w in content.windows() {
            if !w.is_on_screen() { continue; }
            if let Ok(native) = identity(&w) {
                let title = w.title().unwrap_or_default();
                if title.is_empty() || native["pid"].as_u64() == Some(u64::from(std::process::id())) { continue; }
                rows.push(json!({"kind":"window", "id":format!("mac-window-{}",w.window_id()), "title":title, "native":native}));
            }
        }
        println!("{}", serde_json::to_string(&rows)?);
        return Ok(());
    }
    let wanted: Value = serde_json::from_str(args.get(2).ok_or("IDENTITY_REQUIRED")?)?;
    let window = selected(&content, &wanted)?;
    match command {
        "identity" => println!("{}", identity(&window)?),
        "shot" => {
            let filter = SCContentFilter::create().with_window(&window).build()?;
            let frame = window.frame();
            let width = (frame.size.width * 2.0).clamp(1.0, 3840.0) as u32;
            let height = (frame.size.height * 2.0).clamp(1.0, 2160.0) as u32;
            let config = SCStreamConfiguration::new().with_width(width).with_height(height);
            let image = SCScreenshotManager::capture_image(&filter, &config)?;
            selected(&SCShareableContent::get()?, &wanted)?;
            let pixels = image.rgba_data()?;
            let mut out = Vec::new();
            {
                let mut encoder = png::Encoder::new(&mut out, image.width() as u32, image.height() as u32);
                encoder.set_color(png::ColorType::Rgba);
                encoder.set_depth(png::BitDepth::Eight);
                encoder.write_header()?.write_image_data(&pixels)?;
            }
            if out.len() > 8_000_000 { return Err("FRAME_TOO_LARGE".into()); }
            std::io::stdout().write_all(&out)?;
        }
        "audio" => audio(&content, &wanted)?,
        _ => return Err("UNKNOWN_COMMAND".into()),
    }
    Ok(())
}
fn main() {
    if let Err(error) = run() {
        eprintln!("{error}");
        std::process::exit(2);
    }
}
