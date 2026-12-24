use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, SyncSender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tauri::plugin::TauriPlugin;
use tauri::{AppHandle, Builder, Emitter, Manager, RunEvent, Runtime, Window, WindowEvent};
use tauri_plugin_shell::process::{CommandChild, CommandEvent};
use tauri_plugin_shell::ShellExt;

/// The one authority for the port the desktop app starts its Runtime on.
/// Loopback CSP admits every Host port through `http://127.0.0.1:*`.
const DESKTOP_RUNTIME_PORT: u16 = 8765;
const DESKTOP_RUNTIME_HOST: &str = "127.0.0.1";
const LOOPBACK_ORIGIN_PATTERN: &str = "http://127.0.0.1:*";
const HOST_SIDECAR_ENV: &str = "PERDURA_TAURI_HOST_SIDECAR";
const STATUS_EVENT: &str = "perdura://desktop-runtime-status";
const SYSTEM_PATH: &str = "/usr/bin:/bin:/usr/sbin:/sbin";
const APPLICATIONS_APP: &str = "/Applications/Perdura.app";
const TRANSLOCATION_COMPONENT: &str = "AppTranslocation";
const MAX_OUTPUT_LINES: usize = 400;
const STOP_GRACE: Duration = Duration::from_secs(10);
const ATTACH_INSPECTION_TIMEOUT: Duration = Duration::from_secs(10);
const SYSTEM_COMMAND_LIMIT: Duration = Duration::from_secs(60);
const SYSTEM_COMMAND_STOP_GRACE: Duration = Duration::from_secs(2);
const SYSTEM_COMMAND_POLL: Duration = Duration::from_millis(50);

fn runtime_origin() -> String {
    format!("http://{DESKTOP_RUNTIME_HOST}:{DESKTOP_RUNTIME_PORT}")
}

fn loopback_origin(port: u16) -> String {
    format!("http://{DESKTOP_RUNTIME_HOST}:{port}")
}

fn csp_admits_loopback(sources: &[String], port: u16) -> bool {
    let origin = loopback_origin(port);
    sources
        .iter()
        .any(|source| source == LOOPBACK_ORIGIN_PATTERN || source == &origin)
}

fn start_arguments() -> Vec<String> {
    vec![
        "start".into(),
        "--port".into(),
        DESKTOP_RUNTIME_PORT.to_string(),
        "--no-open".into(),
        // The Runtime's stdin is a pipe whose write end only this process
        // holds, so its end of file tells the Runtime this app is gone however
        // the app ended.
        "--stop-on-stdin-eof".into(),
    ]
}

#[derive(Debug, PartialEq, Eq)]
struct RuntimeLaunch {
    program: PathBuf,
    args: Vec<String>,
    inspection_args: Vec<String>,
    /// `None` keeps the caller's PATH; only the development launcher uses it.
    path: Option<String>,
}

/// The bundled Runtime: the app's own interpreter runs `perdura start`, and the
/// PATH names the bundle's uv and interpreter before the system directories, so
/// nothing on the user's machine is consulted.
fn bundled_runtime_launch(resource_dir: &Path) -> RuntimeLaunch {
    let runtime_root = resource_dir.join("runtime");
    let tools = runtime_root.join("bin");
    let interpreter_bin = runtime_root.join("python").join("bin");
    let mut args: Vec<String> = vec!["-m".into(), "perdura".into()];
    args.extend(start_arguments());
    RuntimeLaunch {
        program: interpreter_bin.join("python3"),
        args,
        inspection_args: vec!["-m".into(), "perdura.infra.runtime.running_host".into()],
        path: Some(format!(
            "{}:{}:{SYSTEM_PATH}",
            tools.display(),
            interpreter_bin.display()
        )),
    }
}

fn development_runtime_launch(program: PathBuf) -> RuntimeLaunch {
    RuntimeLaunch {
        program,
        args: start_arguments(),
        inspection_args: vec!["--inspect-running-host".into()],
        path: None,
    }
}

fn runtime_launch(resource_dir: &Path) -> RuntimeLaunch {
    if cfg!(debug_assertions) {
        if let Ok(program) = std::env::var(HOST_SIDECAR_ENV) {
            return development_runtime_launch(PathBuf::from(program));
        }
    }
    bundled_runtime_launch(resource_dir)
}

/// macOS runs an app that still carries its download quarantine from a random,
/// read-only App Translocation path. A Task environment records its
/// interpreter's absolute path, so a Runtime started from there would build
/// environments that break once the path disappears.
fn is_translocated(bundle_path: &Path) -> bool {
    bundle_path
        .components()
        .any(|component| component.as_os_str() == TRANSLOCATION_COMPONENT)
}

fn selected_instance_root(home: &Path, configured: Option<&str>) -> PathBuf {
    match configured {
        None => home.join(".perdura"),
        Some("~") => home.to_path_buf(),
        Some(value) if value.starts_with("~/") => home.join(&value[2..]),
        Some(value) => PathBuf::from(value),
    }
}

fn desktop_instance_root() -> Option<PathBuf> {
    let home = std::env::var_os("HOME")?;
    let configured = std::env::var("PERDURA_INSTANCE_DIR").ok();
    Some(selected_instance_root(
        Path::new(&home),
        configured.as_deref(),
    ))
}

fn read_desktop_token_file(path: &Path) -> std::io::Result<String> {
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
    let mut file = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file()
        || metadata.uid() != unsafe { libc::getuid() }
        || metadata.permissions().mode() & 0o7777 != 0o600
        || metadata.nlink() != 1
    {
        return Err(std::io::Error::other(
            "The API credential must be an owner-only regular file.",
        ));
    }
    let mut token = String::new();
    Read::by_ref(&mut file)
        .take(128)
        .read_to_string(&mut token)?;
    if token.len() != 43
        || !token
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'-')
    {
        return Err(std::io::Error::other(
            "The API credential format is invalid.",
        ));
    }
    Ok(token)
}

#[tauri::command]
async fn desktop_api_token() -> Result<String, String> {
    let root = desktop_instance_root().ok_or("The desktop Instance location is unavailable.")?;
    tauri::async_runtime::spawn_blocking(move || {
        let path = root.join("_instance").join("api-token");
        let deadline = std::time::Instant::now() + STOP_GRACE;
        loop {
            match read_desktop_token_file(&path) {
                Ok(token) => return Ok(token),
                Err(error) if error.kind() == std::io::ErrorKind::NotFound && std::time::Instant::now() < deadline => std::thread::sleep(Duration::from_millis(50)),
                Err(_) => return Err("The desktop could not read its Instance API credential. Enter the operator token to connect.".into()),
            }
        }
    }).await.map_err(|_| "The desktop credential reader stopped.".to_string())?
}

fn inspect_running_host<R: Runtime>(
    app: &AppHandle<R>,
    launch: &RuntimeLaunch,
    product_version: &str,
    timeout: Duration,
) -> Result<Attachment, String> {
    let mut command = app
        .shell()
        .command(&launch.program)
        .args(&launch.inspection_args)
        .args(["--product-version", product_version]);
    if let Some(path) = &launch.path {
        command = command
            .env("PATH", path)
            .env("PYTHONDONTWRITEBYTECODE", "1");
    }
    let (mut events, child) = command
        .spawn()
        .map_err(|error| format!("failed to inspect the running Host: {error}"))?;
    let (sender, completion) = mpsc::sync_channel(1);
    tauri::async_runtime::spawn(async move {
        let mut output = Vec::new();
        let mut errors = Vec::new();
        while let Some(event) = events.recv().await {
            match event {
                CommandEvent::Stdout(line) => output.extend_from_slice(&line),
                CommandEvent::Stderr(line) => errors.extend_from_slice(&line),
                CommandEvent::Terminated(exit) => {
                    let result = if exit.code == Some(0) {
                        serde_json::from_slice(&output)
                            .map_err(|error| format!("invalid running Host decision: {error}"))
                    } else {
                        Err(format!(
                            "failed to inspect the running Host: {}",
                            String::from_utf8_lossy(&errors)
                        ))
                    };
                    let _ = sender.try_send(result);
                    return;
                }
                _ => {}
            }
        }
        let _ = sender.try_send(Err(
            "running Host inspection ended without an exit status".into()
        ));
    });
    match completion.recv_timeout(timeout) {
        Ok(result) => result,
        Err(error) => {
            let stopped = child.kill();
            let _ = completion.recv_timeout(STOP_GRACE);
            Err(format!(
                "running Host inspection did not complete: {error}; stop={stopped:?}"
            ))
        }
    }
}

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
struct RuntimeRefusal {
    kind: &'static str,
    command: &'static str,
}

#[derive(Debug, Deserialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Attachment {
    Absent,
    Mismatch,
    Attach { origin: String },
}

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
struct RuntimeExit {
    code: Option<i32>,
    signal: Option<i32>,
}

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
struct RuntimeOutputLine {
    stream: &'static str,
    message: String,
}

#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
struct RuntimeStatus {
    refusal: Option<RuntimeRefusal>,
    exit: Option<RuntimeExit>,
    output: Vec<RuntimeOutputLine>,
    #[serde(skip_serializing_if = "Option::is_none")]
    attached_origin: Option<String>,
}

impl RuntimeStatus {
    fn push_output(&mut self, stream: &'static str, bytes: &[u8]) {
        let message = String::from_utf8_lossy(bytes).trim_end().to_string();
        self.output.push(RuntimeOutputLine { stream, message });
        if self.output.len() > MAX_OUTPUT_LINES {
            let excess = self.output.len() - MAX_OUTPUT_LINES;
            self.output.drain(..excess);
        }
    }
}

#[derive(Default)]
struct DesktopRuntime {
    child: Mutex<Option<CommandChild>>,
    status: Mutex<RuntimeStatus>,
    exited: Mutex<Option<Receiver<()>>>,
    /// Set while the app quits. The quit handler blocks the main thread until
    /// the Runtime exits, and an emit cannot complete meanwhile; the task that
    /// drains the Runtime's output must keep draining, or the Runtime blocks
    /// writing its shutdown log and never exits.
    stopping: AtomicBool,
}

impl DesktopRuntime {
    fn begin_stopping(&self) {
        self.stopping.store(true, Ordering::SeqCst);
    }

    fn update<R: Runtime>(&self, app: &AppHandle<R>, change: impl FnOnce(&mut RuntimeStatus)) {
        let snapshot = {
            let mut status = self
                .status
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            change(&mut status);
            status.clone()
        };
        if !self.stopping.load(Ordering::SeqCst) {
            let _ = app.emit(STATUS_EVENT, snapshot);
        }
    }
}

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum NotificationSettingsOutcome {
    Opened,
    Unsupported,
    Failed,
}

#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
struct NotificationSettingsNavigation {
    outcome: NotificationSettingsOutcome,
}

struct NotificationSettingsOpener {
    available: bool,
    open: Arc<dyn Fn() -> Result<NotificationSettingsOutcome, String> + Send + Sync>,
}

fn native_notification_settings_available() -> bool {
    cfg!(target_os = "macos") && Path::new("/System/Applications/System Settings.app").is_dir()
}

#[cfg(target_os = "macos")]
fn open_platform_notification_settings() -> Result<NotificationSettingsOutcome, String> {
    // The Notifications extension declares this legacy identifier and allows
    // the System Settings URL scheme. Selection of Perdura remains explicit.
    if !native_notification_settings_available() {
        return Ok(NotificationSettingsOutcome::Unsupported);
    }
    run_system_command(
        Command::new("/usr/bin/open")
            .arg("x-apple.systempreferences:com.apple.preference.notifications"),
        SYSTEM_COMMAND_LIMIT,
    )?;
    Ok(NotificationSettingsOutcome::Opened)
}

#[cfg(not(target_os = "macos"))]
fn open_platform_notification_settings() -> Result<NotificationSettingsOutcome, String> {
    Ok(NotificationSettingsOutcome::Unsupported)
}

#[tauri::command]
fn notification_settings_available(opener: tauri::State<'_, NotificationSettingsOpener>) -> bool {
    opener.available
}

#[tauri::command]
async fn open_app_notification_settings(
    opener: tauri::State<'_, NotificationSettingsOpener>,
) -> Result<NotificationSettingsNavigation, String> {
    if !opener.available {
        return Ok(NotificationSettingsNavigation {
            outcome: NotificationSettingsOutcome::Unsupported,
        });
    }
    let open = Arc::clone(&opener.open);
    let outcome = match tauri::async_runtime::spawn_blocking(move || open()).await {
        Ok(Ok(outcome)) => outcome,
        _ => NotificationSettingsOutcome::Failed,
    };
    Ok(NotificationSettingsNavigation { outcome })
}

#[tauri::command]
fn desktop_runtime_status(state: tauri::State<'_, DesktopRuntime>) -> RuntimeStatus {
    state
        .status
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .clone()
}

fn wait_at_most(child: &mut Child, limit: Duration) -> Result<Option<ExitStatus>, String> {
    let deadline = Instant::now() + limit;
    loop {
        if let Some(status) = child.try_wait().map_err(|error| error.to_string())? {
            return Ok(Some(status));
        }
        if Instant::now() >= deadline {
            return Ok(None);
        }
        std::thread::sleep(SYSTEM_COMMAND_POLL);
    }
}

/// Run one system command to its end. At the limit it is asked to stop and
/// then killed, so it cannot hold its caller.
fn run_system_command(command: &mut Command, limit: Duration) -> Result<(), String> {
    let program = command.get_program().to_string_lossy().into_owned();
    let mut child = command.spawn().map_err(|error| error.to_string())?;
    if let Some(status) = wait_at_most(&mut child, limit)? {
        return if status.success() {
            Ok(())
        } else {
            Err(format!("{program} failed: {status}"))
        };
    }
    // SAFETY: the child was not collected yet, so its id still names it.
    unsafe { libc::kill(child.id() as libc::pid_t, libc::SIGTERM) };
    if wait_at_most(&mut child, SYSTEM_COMMAND_STOP_GRACE)?.is_none() {
        child.kill().map_err(|error| error.to_string())?;
        wait_at_most(&mut child, SYSTEM_COMMAND_STOP_GRACE)?;
    }
    Err(format!(
        "{program} did not finish within {} s and was stopped",
        limit.as_secs()
    ))
}

/// Why the app may still not be opened. The page states it in the person's
/// language; `detail` is the system's own text.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum AllowOpeningFailure {
    NotInApplications,
    CommandFailed { detail: String },
}

fn clear_quarantine_of(app: &Path) -> Result<(), AllowOpeningFailure> {
    if !app.exists() {
        return Err(AllowOpeningFailure::NotInApplications);
    }
    run_system_command(
        Command::new("/usr/bin/xattr")
            .args(["-dr", "com.apple.quarantine"])
            .arg(app),
        SYSTEM_COMMAND_LIMIT,
    )
    .map_err(|detail| AllowOpeningFailure::CommandFailed { detail })
}

/// Async so that the commands do not hold the window's thread.
#[tauri::command]
async fn clear_download_quarantine() -> Result<(), AllowOpeningFailure> {
    tauri::async_runtime::spawn_blocking(|| {
        let path = Path::new(APPLICATIONS_APP);
        clear_quarantine_of(path)?;
        let _ = run_system_command(
            Command::new("/usr/bin/open").arg(path),
            SYSTEM_COMMAND_LIMIT,
        );
        std::process::exit(0);
    })
    .await
    .map_err(|error| AllowOpeningFailure::CommandFailed {
        detail: error.to_string(),
    })?
}

fn start_runtime<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    let state = app.state::<DesktopRuntime>();
    let resource_dir = app
        .path()
        .resource_dir()
        .map_err(|error| format!("failed to resolve the app's resource directory: {error}"))?;
    if is_translocated(&resource_dir) {
        state.update(app, |status| {
            status.refusal = Some(RuntimeRefusal {
                kind: "translocated",
                command: "",
            });
        });
        return Ok(());
    }

    let product_version = app.package_info().version.to_string();
    let launch = runtime_launch(&resource_dir);
    match inspect_running_host(app, &launch, &product_version, ATTACH_INSPECTION_TIMEOUT)? {
        Attachment::Mismatch => {
            state.update(app, |status| {
                status.refusal = Some(RuntimeRefusal {
                    kind: "version_mismatch",
                    command: "",
                })
            });
            return Ok(());
        }
        Attachment::Attach { origin } => {
            state.update(app, |status| {
                status.attached_origin = Some(origin);
            });
            return Ok(());
        }
        Attachment::Absent => {}
    }

    let mut command = app.shell().command(&launch.program).args(&launch.args);
    if let Some(path) = &launch.path {
        command = command
            .env("PATH", path)
            .env("PYTHONDONTWRITEBYTECODE", "1");
    }
    let (mut events, child) = command.spawn().map_err(|error| {
        format!(
            "failed to start the Perdura Runtime at {}: {error}",
            launch.program.display()
        )
    })?;
    let (exited_sender, exited_receiver): (SyncSender<()>, Receiver<()>) = mpsc::sync_channel(1);
    *state
        .child
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(child);
    *state
        .exited
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(exited_receiver);

    let app_handle = app.clone();
    tauri::async_runtime::spawn(async move {
        while let Some(event) = events.recv().await {
            let state = app_handle.state::<DesktopRuntime>();
            match event {
                CommandEvent::Stdout(line) => {
                    state.update(&app_handle, |status| status.push_output("stdout", &line));
                }
                CommandEvent::Stderr(line) => {
                    state.update(&app_handle, |status| status.push_output("stderr", &line));
                }
                CommandEvent::Terminated(payload) => {
                    state.update(&app_handle, |status| {
                        status.exit = Some(RuntimeExit {
                            code: payload.code,
                            signal: payload.signal,
                        });
                    });
                    let _ = exited_sender.try_send(());
                }
                _ => {}
            }
        }
    });
    Ok(())
}

/// Ask the Runtime to stop so it releases the instance lock and its children,
/// and wait for its exit a bounded time before killing it.
fn stop_runtime<R: Runtime>(app: &AppHandle<R>) {
    let state = app.state::<DesktopRuntime>();
    let Some(child) = state
        .child
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .take()
    else {
        return;
    };
    let exited = state
        .exited
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .take();
    state.begin_stopping();
    let pid = child.pid() as libc::pid_t;
    // SAFETY: `pid` is the id of the child this app spawned and still owns.
    let signalled = unsafe { libc::kill(pid, libc::SIGTERM) } == 0;
    let stopped = signalled
        && exited
            .map(|receiver| receiver.recv_timeout(STOP_GRACE).is_ok())
            .unwrap_or(false);
    if !stopped {
        let _ = child.kill();
    }
}

/// On macOS a quit (Cmd+Q, the Dock, or an Apple Event) arrives as `Exit`
/// without an `ExitRequested` first, so both stop the Runtime; `stop_runtime`
/// acts once.
fn stops_runtime(event: &RunEvent) -> bool {
    matches!(event, RunEvent::ExitRequested { .. } | RunEvent::Exit)
}

/// Closing the window hides it: work belongs to the process, so only the process
/// exiting stops the Runtime. Activating the app shows the window again.
fn keep_running_on_close<R: Runtime>(window: &Window<R>, event: &WindowEvent) {
    if let WindowEvent::CloseRequested { api, .. } = event {
        api.prevent_close();
        let _ = window.hide();
    }
}

#[cfg(target_os = "macos")]
fn show_main_window<R: Runtime>(app: &AppHandle<R>) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn desktop_globals_plugin<R: Runtime>() -> TauriPlugin<R> {
    let origin =
        serde_json::to_string(&runtime_origin()).expect("a string always serializes to JSON");
    tauri::plugin::Builder::new("perdura-desktop")
        .js_init_script(format!(
            "window.__PERDURA_DESKTOP__ = {{ runtimeOrigin: {origin} }};"
        ))
        .build()
}

fn register_desktop_runtime<R: Runtime>(
    builder: Builder<R>,
    notification_settings: NotificationSettingsOpener,
) -> Builder<R> {
    builder
        .plugin(desktop_globals_plugin())
        .manage(DesktopRuntime::default())
        .manage(notification_settings)
        .invoke_handler(tauri::generate_handler![
            desktop_runtime_status,
            desktop_api_token,
            clear_download_quarantine,
            open_app_notification_settings,
            notification_settings_available
        ])
}

fn main() {
    let builder = Builder::default()
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_shell::init());
    register_desktop_runtime(
        builder,
        NotificationSettingsOpener {
            available: native_notification_settings_available(),
            open: Arc::new(open_platform_notification_settings),
        },
    )
    .on_window_event(keep_running_on_close)
    .setup(|app| {
        start_runtime(app.handle()).map_err(std::io::Error::other)?;
        Ok(())
    })
    .build(tauri::generate_context!())
    .expect("error while building the Perdura desktop shell")
    .run(|app, event| {
        if stops_runtime(&event) {
            stop_runtime(app);
        }
        #[cfg(target_os = "macos")]
        if let RunEvent::Reopen { .. } = event {
            show_main_window(app);
        }
    });
}

#[cfg(test)]
mod tests {
    use std::path::{Path, PathBuf};
    use std::sync::atomic::Ordering;
    use std::sync::Arc;

    use super::{
        bundled_runtime_launch, csp_admits_loopback, development_runtime_launch,
        inspect_running_host, is_translocated, register_desktop_runtime, runtime_origin,
        stops_runtime, Attachment, DesktopRuntime, NotificationSettingsOpener,
        NotificationSettingsOutcome, RuntimeStatus, DESKTOP_RUNTIME_PORT, LOOPBACK_ORIGIN_PATTERN,
        MAX_OUTPUT_LINES,
    };
    use tauri::test::{get_ipc_response, mock_builder, mock_context, noop_assets, INVOKE_KEY};
    use tauri::Manager;

    const TAURI_CONFIG: &str = include_str!("../tauri.conf.json");

    fn csp_sources(directive: &str) -> Vec<String> {
        let config: serde_json::Value =
            serde_json::from_str(TAURI_CONFIG).expect("tauri.conf.json is JSON");
        config["app"]["security"]["csp"][directive]
            .as_str()
            .unwrap_or_else(|| panic!("CSP directive {directive} is declared"))
            .split_whitespace()
            .map(str::to_string)
            .collect()
    }

    #[test]
    fn the_csp_admits_the_origin_the_runtime_is_started_on() {
        for directive in ["connect-src", "frame-src", "img-src"] {
            let sources = csp_sources(directive);
            assert!(
                sources
                    .iter()
                    .any(|source| source == LOOPBACK_ORIGIN_PATTERN),
                "{directive} must name {LOOPBACK_ORIGIN_PATTERN}"
            );
            assert!(
                csp_admits_loopback(&sources, DESKTOP_RUNTIME_PORT),
                "{directive} must admit {}",
                runtime_origin()
            );
            assert!(
                csp_admits_loopback(&sources, 8540),
                "{directive} must admit a non-default attached Host port"
            );
            assert!(sources.iter().any(|source| source == "https://*.ts.net"));
        }
    }

    #[test]
    fn the_bundled_runtime_runs_perdura_start_from_the_bundle_interpreter() {
        let resources = Path::new("/Applications/Perdura.app/Contents/Resources");
        let launch = bundled_runtime_launch(resources);

        assert_eq!(launch.program, resources.join("runtime/python/bin/python3"));
        assert_eq!(
            launch.args,
            vec![
                "-m",
                "perdura",
                "start",
                "--port",
                "8765",
                "--no-open",
                "--stop-on-stdin-eof",
            ]
        );
        assert_eq!(
            launch.path.as_deref(),
            Some(
                "/Applications/Perdura.app/Contents/Resources/runtime/bin:\
                 /Applications/Perdura.app/Contents/Resources/runtime/python/bin:\
                 /usr/bin:/bin:/usr/sbin:/sbin"
            )
        );
    }

    #[test]
    fn the_development_launcher_receives_the_same_start_arguments() {
        let bundled = bundled_runtime_launch(Path::new("/r"));
        let development = development_runtime_launch(PathBuf::from("/dev/perdura"));

        assert_eq!(development.args, bundled.args[2..].to_vec());
        assert_eq!(development.path, None);
    }

    #[test]
    fn desktop_instance_selection_follows_the_runtime_environment() {
        let home = Path::new("/owner");
        assert_eq!(
            super::selected_instance_root(home, None),
            PathBuf::from("/owner/.perdura")
        );
        assert_eq!(
            super::selected_instance_root(home, Some("~/work-instance")),
            PathBuf::from("/owner/work-instance")
        );
        assert_eq!(
            super::selected_instance_root(home, Some("/temporary/instance")),
            PathBuf::from("/temporary/instance")
        );
    }

    #[test]
    fn desktop_credential_reader_accepts_only_owner_only_token_files() {
        use std::os::unix::fs::{symlink, PermissionsExt};
        let unique = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        let directory = std::env::temp_dir().join(format!(
            "perdura-desktop-token-{}-{unique}",
            std::process::id()
        ));
        std::fs::create_dir(&directory).expect("temporary directory");
        let path = directory.join("api-token");
        let token = "A".repeat(43);
        std::fs::write(&path, &token).expect("temporary token");
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
            .expect("owner mode");
        assert_eq!(super::read_desktop_token_file(&path).expect("token"), token);
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644))
            .expect("public mode");
        assert!(super::read_desktop_token_file(&path).is_err());
        let link = directory.join("token-link");
        symlink(&path, &link).expect("temporary link");
        assert!(super::read_desktop_token_file(&link).is_err());
        std::fs::remove_dir_all(directory).expect("release temporary files");
    }

    #[test]
    fn the_native_shell_reads_the_runtime_authority_for_an_isolated_instance() {
        let root = std::env::temp_dir().join(format!(
            "perdura-native-inspect-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("clock")
                .as_nanos()
        ));
        std::fs::create_dir(&root).expect("isolated instance parent");
        let instance = root.join("instance");
        let mut launch = development_runtime_launch(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../scripts/dev-runtime.sh"),
        );
        launch
            .inspection_args
            .extend(["--instance".to_string(), instance.display().to_string()]);
        let app = mock_builder()
            .plugin(tauri_plugin_shell::init())
            .build(mock_context(noop_assets()))
            .expect("mock app builds");
        let decision = inspect_running_host(
            app.handle(),
            &launch,
            "new",
            super::ATTACH_INSPECTION_TIMEOUT,
        );
        std::fs::remove_dir(&root).expect("inspection created no instance state");
        assert_eq!(decision, Ok(Attachment::Absent));
    }

    #[test]
    fn a_stalled_inspection_is_stopped_through_its_owned_process() {
        let launch = super::RuntimeLaunch {
            program: PathBuf::from("/bin/sh"),
            args: vec![],
            inspection_args: vec!["-c".into(), "read marker".into()],
            path: None,
        };
        let app = mock_builder()
            .plugin(tauri_plugin_shell::init())
            .build(mock_context(noop_assets()))
            .expect("mock app builds");
        let result = inspect_running_host(app.handle(), &launch, "new", std::time::Duration::ZERO);
        assert!(result
            .expect_err("stalled inspection must fail")
            .starts_with("running Host inspection did not complete:"));
    }

    #[test]
    fn a_system_command_that_ignores_the_request_to_stop_is_killed() {
        let error = super::run_system_command(
            std::process::Command::new("/bin/sh").args(["-c", "trap '' TERM; exec sleep 600"]),
            std::time::Duration::from_secs(1),
        )
        .expect_err("a command that never ends must fail");
        assert_eq!(error, "/bin/sh did not finish within 1 s and was stopped");
    }

    #[test]
    fn a_system_command_reports_its_own_failure() {
        let mut fails = std::process::Command::new("/bin/sh");
        fails.args(["-c", "exit 3"]);
        let error = super::run_system_command(&mut fails, super::SYSTEM_COMMAND_LIMIT)
            .expect_err("a failed command must fail");
        assert!(error.starts_with("/bin/sh failed:"), "{error}");
        assert!(super::run_system_command(
            &mut std::process::Command::new("/usr/bin/true"),
            super::SYSTEM_COMMAND_LIMIT
        )
        .is_ok());
    }

    #[test]
    fn an_app_outside_applications_is_named_as_the_reason() {
        let failure = super::clear_quarantine_of(Path::new("/nonexistent/Perdura.app"))
            .expect_err("an app that is not there cannot be allowed");
        assert_eq!(
            serde_json::to_value(failure).expect("a failure serializes"),
            serde_json::json!({ "kind": "not_in_applications" })
        );
    }

    #[test]
    fn a_translocated_bundle_is_recognised() {
        assert!(is_translocated(Path::new(
            "/private/var/folders/ab/T/AppTranslocation/0A1B/d/Perdura.app/Contents/Resources"
        )));
        assert!(!is_translocated(Path::new(
            "/Applications/Perdura.app/Contents/Resources"
        )));
    }

    #[test]
    fn a_stopping_runtime_updates_its_status_without_emitting() {
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::Arc;
        use tauri::Listener;

        let app = register_desktop_runtime(
            mock_builder(),
            NotificationSettingsOpener {
                available: false,
                open: Arc::new(|| Ok(NotificationSettingsOutcome::Unsupported)),
            },
        )
        .build(mock_context(noop_assets()))
        .expect("mock app builds");
        let handle = app.handle().clone();
        let emitted = Arc::new(AtomicUsize::new(0));
        let counter = emitted.clone();
        handle.listen(super::STATUS_EVENT, move |_| {
            counter.fetch_add(1, Ordering::SeqCst);
        });
        let state = handle.state::<DesktopRuntime>();

        state.update(&handle, |status| status.push_output("stderr", b"before"));
        state.begin_stopping();
        state.update(&handle, |status| status.push_output("stderr", b"after"));

        assert_eq!(emitted.load(Ordering::SeqCst), 1);
        assert_eq!(state.status.lock().expect("status lock").output.len(), 2);
    }

    #[test]
    fn quitting_the_app_stops_its_runtime() {
        assert!(stops_runtime(&tauri::RunEvent::Exit));
        assert!(!stops_runtime(&tauri::RunEvent::Ready));
    }

    #[test]
    fn runtime_output_keeps_only_the_latest_lines() {
        let mut status = RuntimeStatus::default();
        for index in 0..(MAX_OUTPUT_LINES + 5) {
            status.push_output("stderr", format!("line {index}\n").as_bytes());
        }

        assert_eq!(status.output.len(), MAX_OUTPUT_LINES);
        assert_eq!(
            status.output.last().map(|line| line.message.as_str()),
            Some(format!("line {}", MAX_OUTPUT_LINES + 4).as_str())
        );
    }

    fn invoke_with_opener(
        cmd: &str,
        body: serde_json::Value,
        open: Arc<dyn Fn() -> Result<NotificationSettingsOutcome, String> + Send + Sync>,
        available: bool,
    ) -> Result<serde_json::Value, serde_json::Value> {
        let app = register_desktop_runtime(
            mock_builder(),
            NotificationSettingsOpener { available, open },
        )
        .build(mock_context(noop_assets()))
        .expect("mock app builds");
        let webview = tauri::WebviewWindowBuilder::new(&app, "main", Default::default())
            .build()
            .expect("mock webview builds");
        get_ipc_response(
            &webview,
            tauri::webview::InvokeRequest {
                cmd: cmd.into(),
                callback: tauri::ipc::CallbackFn(0),
                error: tauri::ipc::CallbackFn(1),
                url: "tauri://localhost".parse().expect("static URL parses"),
                body: tauri::ipc::InvokeBody::Json(body),
                headers: Default::default(),
                invoke_key: INVOKE_KEY.to_string(),
            },
        )
        .map(|body| body.deserialize::<serde_json::Value>().expect("JSON body"))
    }

    fn invoke(cmd: &str) -> Result<serde_json::Value, serde_json::Value> {
        invoke_with_opener(
            cmd,
            serde_json::Value::Null,
            Arc::new(|| Ok(NotificationSettingsOutcome::Unsupported)),
            false,
        )
    }

    #[test]
    fn the_webview_reads_the_runtime_status_and_nothing_that_updates_the_app() {
        assert_eq!(
            invoke("desktop_runtime_status"),
            Ok(serde_json::json!({ "refusal": null, "exit": null, "output": [] }))
        );
        for command in ["check_app_update", "install_app_update", "restart_app"] {
            assert!(invoke(command).is_err(), "{command} must not be callable");
        }
    }

    #[test]
    fn the_webview_opens_notification_settings_only_through_the_fixed_command() {
        let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let observed = Arc::clone(&calls);
        let open: Arc<dyn Fn() -> Result<NotificationSettingsOutcome, String> + Send + Sync> =
            Arc::new(move || {
                observed.fetch_add(1, Ordering::SeqCst);
                Ok(NotificationSettingsOutcome::Opened)
            });
        assert_eq!(
            invoke_with_opener(
                "open_app_notification_settings",
                serde_json::Value::Null,
                Arc::clone(&open),
                true,
            ),
            Ok(serde_json::json!({ "outcome": "opened" }))
        );
        assert_eq!(
            invoke_with_opener(
                "open_app_notification_settings",
                serde_json::json!({ "url": "https://example.invalid/settings", "package": "com.example.other" }),
                open,
                true,
            ),
            Ok(serde_json::json!({ "outcome": "opened" }))
        );
        assert_eq!(calls.load(Ordering::SeqCst), 2);
        assert_eq!(
            invoke_with_opener(
                "notification_settings_available",
                serde_json::Value::Null,
                Arc::new(|| unreachable!("reading capability cannot launch settings")),
                true
            ),
            Ok(serde_json::json!(true))
        );
        assert_eq!(
            invoke("notification_settings_available"),
            Ok(serde_json::json!(false))
        );
        for command in ["plugin:shell|open", "plugin:notification-settings|open"] {
            assert!(invoke(command).is_err(), "{command} must not be callable");
        }
    }

    #[test]
    fn notification_settings_launch_failure_reaches_the_webview() {
        assert_eq!(
            invoke_with_opener(
                "open_app_notification_settings",
                serde_json::Value::Null,
                Arc::new(|| Err("launch refused".into())),
                true,
            ),
            Ok(serde_json::json!({ "outcome": "failed" }))
        );
    }
}
