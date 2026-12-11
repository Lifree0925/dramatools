//! DramaTools 桌面壳：管理 Python sidecar 生命周期（动态端口 + 随机会话令牌）。
//!
//! 启动策略：窗口立即显示（不等后端就绪），前端静默重试请求；后端通过
//! backend.lock 单实例锁（数据目录隔离），App 崩溃遗留的孤儿后端会被下一次
//! 启动复用，不产生进程堆积。

use std::io::Write;
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use rand::distributions::Alphanumeric;
use rand::Rng;
use serde::{Deserialize, Serialize};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, State, WindowEvent};
use tauri_plugin_shell::process::{CommandChild, CommandEvent};
use tauri_plugin_shell::ShellExt;

/// 退出清理只执行一次：ExitRequested 与 Exit 会先后触发，重复 taskkill 会闪出多个黑窗。
static EXIT_CLEANUP_DONE: AtomicBool = AtomicBool::new(false);

/// 后端连接信息（前端通过 invoke 获取）。
struct BackendState {
    port: u16,
    token: String,
    data_dir: String,
    process: Mutex<BackendProcess>,
    workbench_ready: AtomicBool,
}

enum BackendProcess {
    Unavailable,
    Reused(u32),
    Spawned {
        child: CommandChild,
        // 每次启动各自保存退出码，旧进程的迟到事件不会覆盖新进程状态。
        exit_code: Arc<AtomicI32>,
    },
}

#[tauri::command]
fn get_backend_config(state: State<'_, BackendState>) -> (u16, String) {
    (state.port, state.token.clone())
}

#[tauri::command]
fn mark_workbench_ready(state: State<'_, BackendState>) {
    if !state.workbench_ready.swap(true, Ordering::SeqCst) {
        append_log(
            &sidecar_log_path(Path::new(&state.data_dir)),
            "[ui] workbench ready",
        );
    }
}

/// 重启本地 sidecar：沿用原端口/令牌，前端无需丢弃已缓存的 API 配置。
#[tauri::command]
fn restart_backend(
    app: AppHandle,
    state: State<'_, BackendState>,
    force: bool,
) -> Result<(), String> {
    let mut process = state
        .process
        .try_lock()
        .map_err(|_| "本地服务正在重启，请稍候".to_string())?;
    if !force && backend_healthy(state.port, &state.token) {
        return Ok(());
    }
    let log_path = sidecar_log_path(Path::new(&state.data_dir));
    append_log(&log_path, "[restart] 应用内重启本地服务");
    stop_backend(&state, &mut process);
    wait_for_port_release(state.port);
    *process = spawn_sidecar(&app, state.port, &state.token, &state.data_dir, &log_path)?;
    Ok(())
}

/// 导出保存（二进制，如 DOCX）：base64 解码后写入文件，返回保存路径。
#[tauri::command]
async fn save_file_base64(
    app: AppHandle,
    default_name: String,
    content_base64: String,
    default_dir: Option<String>,
) -> Result<Option<String>, String> {
    use base64::{engine::general_purpose::STANDARD, Engine as _};
    use tauri_plugin_dialog::DialogExt;

    let mut builder = app.dialog().file().set_file_name(&default_name);
    if let Some(dir) = default_dir {
        if !dir.is_empty() {
            builder = builder.set_directory(&dir);
        }
    }
    let Some(path) = builder.blocking_save_file() else {
        return Ok(None);
    };
    let path_buf = path.into_path().map_err(|e| e.to_string())?;
    let bytes = STANDARD
        .decode(content_base64)
        .map_err(|e| format!("解码失败: {e}"))?;
    std::fs::write(&path_buf, bytes).map_err(|e| e.to_string())?;
    Ok(Some(path_buf.to_string_lossy().to_string()))
}

/// 在系统文件管理器中定位文件：桌面端播放器的“打开文件位置”入口。
#[tauri::command]
fn reveal_in_folder(path: String) -> Result<(), String> {
    // 数据库里可能存着带正斜杠的路径；explorer 的 /select 需要 Windows 分隔符
    #[cfg(target_os = "windows")]
    let normalized = path.replace('/', "\\");
    #[cfg(not(target_os = "windows"))]
    let normalized = path.clone();

    let file = Path::new(&normalized);
    let parent = file.parent().filter(|dir| dir.is_dir());
    if !file.is_file() && parent.is_none() {
        return Err("文件不存在或已被移动".to_string());
    }
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        // explorer 的 /select, 必须与路径紧邻；CREATE_NO_WINDOW 避免闪出控制台窗口。
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        // 文件已被移动时退化为打开所在目录，至少能定位到素材目录
        let arg = if file.is_file() {
            format!("/select,\"{normalized}\"")
        } else {
            parent.unwrap().to_string_lossy().to_string()
        };
        std::process::Command::new("explorer")
            .arg(arg)
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|e| format!("打开文件位置失败: {e}"))?;
    }
    #[cfg(not(target_os = "windows"))]
    {
        // 其他平台没有“选中文件”语义，退化为打开所在目录。
        let target = match parent {
            Some(dir) => dir,
            None => file,
        };
        std::process::Command::new("xdg-open")
            .arg(target)
            .spawn()
            .map_err(|e| format!("打开文件位置失败: {e}"))?;
    }
    Ok(())
}

/// 通用目录选择器（仅返回路径，不持久化）：用于新建任务时选择数据文件夹。
#[tauri::command]
async fn pick_directory(app: AppHandle) -> Result<Option<String>, String> {
    use tauri_plugin_dialog::DialogExt;

    Ok(app
        .dialog()
        .file()
        .blocking_pick_folder()
        .map(|path| path.to_string()))
}

/// 由系统分配空闲端口（绑定 0 后立即释放，交给 sidecar 使用）。
fn find_free_port() -> Option<u16> {
    TcpListener::bind(("127.0.0.1", 0))
        .ok()
        .and_then(|l| l.local_addr().ok())
        .map(|a| a.port())
}

fn wait_for_port_release(port: u16) {
    let target = std::net::SocketAddr::from((std::net::Ipv4Addr::LOCALHOST, port));
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while std::time::Instant::now() < deadline {
        if TcpStream::connect_timeout(&target, Duration::from_millis(100)).is_err() {
            return;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// 每次启动生成高强度随机会话令牌（32 字符）。
fn generate_token() -> String {
    rand::thread_rng()
        .sample_iter(&Alphanumeric)
        .take(32)
        .map(char::from)
        .collect()
}

/// 应用配置文件（固定在系统应用数据目录，不受自定义数据目录影响）。
#[derive(Serialize, Deserialize, Default)]
struct AppConfig {
    /// 用户自定义数据目录（磁盘上的任务数据位置）
    data_dir: Option<String>,
}

fn config_path(app: &AppHandle) -> PathBuf {
    let dir = app
        .path()
        .app_data_dir()
        .unwrap_or_else(|_| PathBuf::from("."));
    let _ = std::fs::create_dir_all(&dir);
    dir.join("config.json")
}

fn load_config(app: &AppHandle) -> AppConfig {
    std::fs::read_to_string(config_path(app))
        .ok()
        .and_then(|text| serde_json::from_str(&text).ok())
        .unwrap_or_default()
}

/// 读取指针文件的 active_path；缺失、损坏或为空时返回 None，由调用方继续回退。
fn read_active_path(path: &Path) -> Option<PathBuf> {
    let text = std::fs::read_to_string(path).ok()?;
    let state = serde_json::from_str::<serde_json::Value>(&text).ok()?;
    let dir = state.get("active_path")?.as_str()?;
    if dir.is_empty() {
        return None;
    }
    Some(PathBuf::from(dir))
}

/// 数据目录优先级：DT_DATA_DIR 环境变量 > config.json > 稳定指针 > bootstrap 指针 > 系统应用数据目录。
fn resolve_data_dir(app: &AppHandle) -> PathBuf {
    if let Ok(dir) = std::env::var("DT_DATA_DIR") {
        if !dir.is_empty() {
            return PathBuf::from(dir);
        }
    }
    if let Some(dir) = load_config(app).data_dir {
        if !dir.is_empty() {
            return PathBuf::from(dir);
        }
    }
    let bootstrap = app
        .path()
        .app_data_dir()
        .unwrap_or_else(|_| PathBuf::from("."));
    // 卸载器清理 bootstrap（%APPDATA%\com.dramatools.desktop）时会删除旧指针；
    // 稳定指针放在同级独立目录，重装后仍能找回用户选择的数据目录。
    let stable_pointer = std::env::var("APPDATA")
        .ok()
        .filter(|appdata| !appdata.is_empty())
        .map(|appdata| PathBuf::from(appdata).join("DramaTools").join("data-location.json"));
    if let Some(pointer) = stable_pointer.as_ref() {
        if let Some(dir) = read_active_path(pointer) {
            return dir;
        }
    }
    // 旧版本指针仍兼容；解析失败时静默走默认目录。
    let legacy_pointer = bootstrap.join("data-location.json");
    if let Some(dir) = read_active_path(&legacy_pointer) {
        // 覆盖升级时指针可能还只在 bootstrap，尽力复制到稳定路径；
        // 否则用户此后卸载并清理应用数据时仍会丢失数据位置选择。
        if let Some(pointer) = stable_pointer.as_ref() {
            if let Some(parent) = pointer.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            let _ = std::fs::copy(&legacy_pointer, pointer);
        }
        return dir;
    }
    bootstrap
}

/// 改名前的 identifier：系统应用数据目录按 identifier 命名，老用户的配置留在这里。
const LEGACY_IDENTIFIER: &str = "com.dramatear.desktop";

/// 按平台还原旧 identifier 对应的应用数据目录。
fn legacy_app_data_dir() -> Option<PathBuf> {
    #[cfg(target_os = "windows")]
    {
        std::env::var_os("APPDATA")
            .filter(|value| !value.is_empty())
            .map(|appdata| PathBuf::from(appdata).join(LEGACY_IDENTIFIER))
    }
    #[cfg(target_os = "macos")]
    {
        std::env::var_os("HOME")
            .filter(|value| !value.is_empty())
            .map(|home| {
                PathBuf::from(home)
                    .join("Library")
                    .join("Application Support")
                    .join(LEGACY_IDENTIFIER)
            })
    }
    #[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
    {
        std::env::var_os("XDG_DATA_HOME")
            .filter(|value| !value.is_empty())
            .map(PathBuf::from)
            .or_else(|| {
                std::env::var_os("HOME")
                    .filter(|value| !value.is_empty())
                    .map(|home| PathBuf::from(home).join(".local").join("share"))
            })
            .map(|base| base.join(LEGACY_IDENTIFIER))
    }
}

/// 老用户数据随 identifier 改名换目录，需要整体迁移避免配置与密钥丢失；
/// 迁移失败只记录日志并继续启动。
fn migrate_legacy_app_data_dir(app: &AppHandle) -> Option<String> {
    let Ok(new_dir) = app.path().app_data_dir() else {
        return Some("[migrate] 无法解析应用数据目录，跳过旧目录迁移".to_string());
    };
    if new_dir.exists() {
        return None;
    }
    let Some(old_dir) = legacy_app_data_dir() else {
        return None;
    };
    if !old_dir.is_dir() {
        return None;
    }
    if let Some(parent) = new_dir.parent() {
        if let Err(err) = std::fs::create_dir_all(parent) {
            return Some(format!("[migrate] 创建新数据目录父级失败，跳过迁移：{err}"));
        }
    }
    match std::fs::rename(&old_dir, &new_dir) {
        Ok(()) => Some(format!(
            "[migrate] 旧数据目录已迁移：{} -> {}",
            old_dir.display(),
            new_dir.display()
        )),
        Err(err) => Some(format!(
            "[migrate] 旧数据目录迁移失败（继续启动）：{} -> {}：{err}",
            old_dir.display(),
            new_dir.display()
        )),
    }
}

/// Windows 稳定指针目录也带旧产品名；后端只认新目录下的指针，
/// 不迁移会让老用户的数据位置选择失效。
#[cfg(target_os = "windows")]
fn migrate_legacy_stable_pointer_dir() -> Option<String> {
    let appdata = std::env::var_os("APPDATA")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)?;
    let old_dir = appdata.join("DramaTear");
    let new_dir = appdata.join("DramaTools");
    if new_dir.exists() || !old_dir.is_dir() {
        return None;
    }
    match std::fs::rename(&old_dir, &new_dir) {
        Ok(()) => Some(format!(
            "[migrate] 旧稳定指针目录已迁移：{} -> {}",
            old_dir.display(),
            new_dir.display()
        )),
        Err(err) => Some(format!(
            "[migrate] 旧稳定指针目录迁移失败（继续启动）：{} -> {}：{err}",
            old_dir.display(),
            new_dir.display()
        )),
    }
}

#[cfg(not(target_os = "windows"))]
fn migrate_legacy_stable_pointer_dir() -> Option<String> {
    None
}

/// sidecar 日志路径：用户数据目录/logs/sidecar.log。
fn sidecar_log_path(data_dir: &Path) -> PathBuf {
    let dir = data_dir.join("logs");
    let _ = std::fs::create_dir_all(&dir);
    dir.join("sidecar.log")
}

fn append_log(path: &Path, line: &str) {
    if let Ok(mut file) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
        let _ = writeln!(file, "{line}");
    }
}

/// 后端单实例锁文件：{data_dir}/backend.lock（JSON：pid/port/token）。
fn backend_lock_path(data_dir: &Path) -> PathBuf {
    data_dir.join("backend.lock")
}

/// 读取既有后端实例信息（不存在/损坏返回 None）。
fn read_backend_lock(data_dir: &Path) -> Option<(u16, String, u32)> {
    let path = backend_lock_path(data_dir);
    let text = std::fs::read_to_string(&path).ok()?;
    let value: serde_json::Value = serde_json::from_str(&text).ok()?;
    let port = value.get("port")?.as_u64()?;
    let token = value.get("token")?.as_str()?.to_string();
    let pid = u32::try_from(value.get("pid")?.as_u64()?).ok()?;
    if port == 0 || port > 65535 || pid == 0 || token.is_empty() {
        return None;
    }
    Some((port as u16, token, pid))
}

fn kill_backend_pid(pid: u32) {
    if pid == 0 || pid == std::process::id() {
        return;
    }
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        // /T 从指定进程向下结束整棵树，镜像过滤避免误杀复用了 PID 的其他程序。
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let _ = std::process::Command::new("taskkill")
            .args([
                "/F",
                "/T",
                "/PID",
                &pid.to_string(),
                "/FI",
                "IMAGENAME eq dramatools-backend.exe",
            ])
            .creation_flags(CREATE_NO_WINDOW)
            .output();
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = std::process::Command::new("kill")
            .args(["-TERM", &pid.to_string()])
            .output();
    }
}

fn stop_backend(state: &BackendState, process: &mut BackendProcess) {
    match std::mem::replace(process, BackendProcess::Unavailable) {
        BackendProcess::Spawned { child, exit_code } => {
            if exit_code.load(Ordering::SeqCst) == i32::MIN {
                #[cfg(target_os = "windows")]
                kill_backend_pid(child.pid());
                let _ = child.kill();
            }
        }
        BackendProcess::Reused(pid) => {
            let current = read_backend_lock(Path::new(&state.data_dir));
            if current.as_ref() == Some(&(state.port, state.token.clone(), pid)) {
                #[cfg(target_os = "windows")]
                kill_backend_pid(pid);
                #[cfg(not(target_os = "windows"))]
                if backend_healthy(state.port, &state.token) {
                    kill_backend_pid(pid);
                }
            }
        }
        BackendProcess::Unavailable => {}
    }
}

fn try_reuse_existing_backend(data_dir: &Path) -> Option<(u16, String, u32)> {
    let mut lock = read_backend_lock(data_dir)?;
    let deadline = std::time::Instant::now() + Duration::from_millis(900);
    while std::time::Instant::now() < deadline {
        if backend_healthy(lock.0, &lock.1) {
            return Some(lock);
        }
        std::thread::sleep(Duration::from_millis(100));
        lock = read_backend_lock(data_dir)?;
    }
    // 元数据归持有目录锁的后端更新，探测超时也可能是对方仍在迁移数据库。
    None
}

fn wait_until_healthy(port: u16, token: &str, log_path: &Path) {
    let deadline = std::time::Instant::now() + Duration::from_secs(30);
    while std::time::Instant::now() < deadline {
        if backend_healthy(port, token) {
            append_log(log_path, "[health] backend ready");
            return;
        }
        std::thread::sleep(Duration::from_millis(300));
    }
    append_log(log_path, "[health] timeout after 30s");
}

fn sidecar_executable_path() -> PathBuf {
    let exe = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("dramatools.exe"));
    let dir = exe.parent().map(Path::to_path_buf).unwrap_or_else(|| PathBuf::from("."));
    #[cfg(target_os = "windows")]
    let name = "dramatools-backend.exe";
    #[cfg(not(target_os = "windows"))]
    let name = "dramatools-backend";
    dir.join(name)
}

fn backend_healthy(port: u16, token: &str) -> bool {
    let Ok(client) = reqwest::blocking::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_millis(200))
        .build()
    else {
        return false;
    };
    client
        .get(format!("http://127.0.0.1:{port}/api/ready"))
        .header("x-auth-token", token)
        .send()
        .map(|r| r.status().is_success())
        .unwrap_or(false)
}

fn spawn_sidecar(
    app: &AppHandle,
    port: u16,
    token: &str,
    data_dir: &str,
    log_path: &Path,
) -> Result<BackendProcess, String> {
    let sidecar_path = sidecar_executable_path();
    let exists = sidecar_path.exists();
    append_log(
        log_path,
        &format!(
            "[spawn] port={port} sidecar={} exists={exists}",
            sidecar_path.display()
        ),
    );
    if !exists {
        let msg = format!(
            "本地服务文件不存在：{}。可能被杀毒软件隔离或安装不完整，请恢复文件或重新安装",
            sidecar_path.display()
        );
        append_log(log_path, &format!("[spawn-error] {msg}"));
        return Err(msg);
    }

    let sidecar = app
        .shell()
        .sidecar("dramatools-backend")
        .map_err(|err| {
            let msg = format!("sidecar 未打包或路径无效：{err}");
            append_log(log_path, &format!("[spawn-error] {msg}"));
            msg
        })?
        .env("DT_HOST", "127.0.0.1")
        .env("DT_PORT", port.to_string())
        .env("DT_AUTH_TOKEN", token)
        .env("DT_DATA_DIR", data_dir)
        .env("DT_MIGRATE_ON_START", "1")
        // Windows 管道默认可能是 cp1252，Python 中文日志会直接抛 UnicodeEncodeError。
        .env("PYTHONIOENCODING", "utf-8")
        .env("PYTHONUTF8", "1");

    match sidecar.spawn() {
        Ok((mut rx, child)) => {
            let event_log = log_path.to_path_buf();
            let exit_code = Arc::new(AtomicI32::new(i32::MIN));
            let event_exit_code = exit_code.clone();
            let ready_app = app.clone();
            tauri::async_runtime::spawn(async move {
                while let Some(event) = rx.recv().await {
                    match event {
                        CommandEvent::Stdout(line) => {
                            let text = String::from_utf8_lossy(&line);
                            append_log(&event_log, &format!("[stdout] {text}"));
                            // 后端就绪信号：立即通知前端，省去健康轮询的等待
                            if text.contains("READY") {
                                let _ = ready_app.emit("backend-ready", ());
                            }
                        }
                        CommandEvent::Stderr(line) => append_log(
                            &event_log,
                            &format!("[stderr] {}", String::from_utf8_lossy(&line)),
                        ),
                        CommandEvent::Error(err) => {
                            append_log(&event_log, &format!("[error] {err}"));
                        }
                        CommandEvent::Terminated(payload) => {
                            event_exit_code.store(payload.code.unwrap_or(-1), Ordering::SeqCst);
                            append_log(
                                &event_log,
                                &format!("[terminated] code={:?}", payload.code),
                            );
                        }
                        _ => {}
                    }
                }
            });
            Ok(BackendProcess::Spawned { child, exit_code })
        }
        Err(err) => {
            let msg = format!(
                "启动本地服务失败：{err}（sidecar={}）",
                sidecar_path.display()
            );
            append_log(log_path, &format!("[spawn-error] {msg}"));
            Err(msg)
        }
    }
}

pub fn run() {
    tauri::Builder::default()
        // 单实例锁：重复启动时聚焦已有窗口，避免 sidecar 后端进程堆积
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                // 常驻模式下窗口可能被隐藏，先恢复显示再聚焦
                let _ = window.show();
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_process::init())
        // 应用内更新：校验签名后由 NSIS 安装器静默完成升级。
        .plugin(tauri_plugin_updater::Builder::new().build())
        // 关闭 = 隐藏驻留：后端常驻让二次启动毫秒级就绪；真正退出走托盘菜单
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                let _ = window.hide();
                api.prevent_close();
            }
        })
        .setup(|app| {
            // 必须先迁移旧目录：resolve_data_dir 会读取新目录下的 config.json。
            let migrate_log = migrate_legacy_app_data_dir(app.handle());
            // 稳定指针也要在解析数据目录前迁移，否则本次启动仍读旧目录。
            let pointer_migrate_log = migrate_legacy_stable_pointer_dir();
            // 数据目录：DT_DATA_DIR > 用户配置 > 系统应用数据目录
            let data_dir = resolve_data_dir(app.handle());
            let log_path = sidecar_log_path(&data_dir);
            if let Some(line) = migrate_log {
                append_log(&log_path, &line);
            }
            if let Some(line) = pointer_migrate_log {
                append_log(&log_path, &line);
            }
            let startup_sidecar_path = sidecar_executable_path();
            append_log(
                &log_path,
                &format!(
                    "[boot] version={} data_dir={} sidecar={} exists={}",
                    env!("CARGO_PKG_VERSION"),
                    data_dir.display(),
                    startup_sidecar_path.display(),
                    startup_sidecar_path.exists()
                ),
            );
            let main_window = app
                .get_webview_window("main")
                .expect("main window missing");

            // 托盘：关闭窗口后常驻的唯一重开/退出入口
            let show_item = MenuItem::with_id(app, "show", "显示主窗口", true, None::<&str>)
                .map_err(|err| format!("托盘菜单创建失败：{err}"))?;
            let quit_item = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)
                .map_err(|err| format!("托盘菜单创建失败：{err}"))?;
            let tray_menu = Menu::with_items(app, &[&show_item, &quit_item])
                .map_err(|err| format!("托盘菜单创建失败：{err}"))?;
            let tray_icon = app
                .default_window_icon()
                .cloned()
                .expect("应用图标缺失");
            TrayIconBuilder::with_id("main-tray")
                .icon(tray_icon)
                .menu(&tray_menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "show" => {
                        if let Some(window) = app.get_webview_window("main") {
                            let _ = window.show();
                            let _ = window.unminimize();
                            let _ = window.set_focus();
                        }
                    }
                    "quit" => app.exit(0),
                    _ => {}
                })
                // 左键单击托盘图标直接唤起主窗口（驻留后的最快入口）
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        if let Some(window) = tray.app_handle().get_webview_window("main") {
                            let _ = window.show();
                            let _ = window.unminimize();
                            let _ = window.set_focus();
                        }
                    }
                })
                .build(app)
                .map_err(|err| format!("托盘创建失败：{err}"))?;

            // 先显示窗口，再做数据目录解析、孤儿后端探测与 sidecar 拉起。
            // 前端会立即渲染骨架；后续连接失败由页面重试与诊断区处理。
            let _ = main_window.show();
            let _ = main_window.set_focus();

            // 复用既有后端：上次 App 崩溃遗留的孤儿 sidecar 仍健康时直接复用，
            // 不新拉进程（消除多后端进程堆积与并发写库）
            if let Some((existing_port, existing_token, existing_pid)) =
                try_reuse_existing_backend(&data_dir)
            {
                append_log(
                    &log_path,
                    &format!("[reuse] 复用已有后端 http://127.0.0.1:{existing_port}"),
                );
                app.manage(BackendState {
                    port: existing_port,
                    token: existing_token,
                    data_dir: data_dir.to_string_lossy().to_string(),
                    process: Mutex::new(BackendProcess::Reused(existing_pid)),
                    workbench_ready: AtomicBool::new(false),
                });
                return Ok(());
            }

            let port = find_free_port().expect("无法分配本地端口");
            let token = generate_token();

            // sidecar 启动失败时不崩溃：记录日志，窗口照常显示，由前端提示错误并允许重启
            let data_dir = data_dir.to_string_lossy().into_owned();
            let process = spawn_sidecar(
                app.handle(),
                port,
                &token,
                &data_dir,
                &log_path,
            )
            .unwrap_or(BackendProcess::Unavailable);

            // 健康检查后台执行，仅写日志供诊断
            if matches!(&process, BackendProcess::Spawned { .. }) {
                let health_token = token.clone();
                tauri::async_runtime::spawn_blocking(move || {
                    wait_until_healthy(port, &health_token, &log_path);
                });
            }

            app.manage(BackendState {
                port,
                token,
                data_dir,
                process: Mutex::new(process),
                workbench_ready: AtomicBool::new(false),
            });
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            get_backend_config,
            mark_workbench_ready,
            restart_backend,
            pick_directory,
            save_file_base64,
            reveal_in_folder
        ])
        .build(tauri::generate_context!())
        .expect("Tauri 构建失败")
        .run(|app, event| {
            if matches!(
                event,
                tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit
            ) {
                if EXIT_CLEANUP_DONE.swap(true, Ordering::SeqCst) {
                    return;
                }
                if let Some(state) = app.try_state::<BackendState>() {
                    append_log(
                        &sidecar_log_path(Path::new(&state.data_dir)),
                        "[shutdown] 应用退出，清理本地服务",
                    );
                    if let Ok(mut process) = state.process.lock() {
                        stop_backend(&state, &mut process);
                    }
                }
            }
        });
}
