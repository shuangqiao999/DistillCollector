#![cfg_attr(
    all(not(debug_assertions), target_os = "windows"),
    windows_subsystem = "windows"
)]
// DistillCollector 桌面壳（设计书 §7，参照 Memora 已验证架构）：
// - 拉起随包 PyInstaller 后端（sidecar，CREATE_NO_WINDOW 无黑窗）
// - 128-bit nonce 经 stdin 首行传入 + 握手文件轮询（§7.1/§7.2）
// - Windows Job Object：壳异常退出时 OS 自动回收后端，杜绝孤儿进程
// - 单实例 + 系统托盘（关闭窗口最小化到托盘，托盘菜单退出）
// - 退出：POST /api/shutdown 优雅停机 → 超时强杀（§7.1）
// - 启动诊断日志：%LOCALAPPDATA%\DistillCollector\logs\launcher.log

mod sidecar;

use tauri::Manager;

// ── 启动器诊断日志（release 无控制台，eprintln 无处可去，一律落盘）──
fn launcher_log(line: &str) {
    eprintln!("[DistillCollector] {}", line);
    let local = match std::env::var("LOCALAPPDATA") {
        Ok(v) if !v.is_empty() => v,
        _ => return,
    };
    let dir = std::path::PathBuf::from(local)
        .join("DistillCollector")
        .join("logs");
    if std::fs::create_dir_all(&dir).is_err() {
        return;
    }
    use std::io::Write;
    let path = dir.join("launcher.log");
    // 简单轮转：超过 1MB 改名 launcher.log.1（覆盖旧备份）后重开新文件
    if let Ok(meta) = std::fs::metadata(&path) {
        if meta.len() > 1024 * 1024 {
            let _ = std::fs::rename(&path, dir.join("launcher.log.1"));
        }
    }
    if let Ok(mut f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
    {
        let _ = writeln!(f, "{}", line);
    }
}

/// 托盘气泡通知（启动期关键异常的用户可见化）。通知失败静默容忍。
fn notify_user(app: &tauri::AppHandle, body: &str) {
    use tauri_plugin_notification::NotificationExt;
    let _ = app
        .notification()
        .builder()
        .title("DistillCollector · 蒸馏数据收集器")
        .body(body)
        .show();
}

fn setup_tray(app: &tauri::App) -> Result<(), Box<dyn std::error::Error>> {
    use tauri::menu::{Menu, MenuItem};
    use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};

    let show = MenuItem::with_id(app, "show", "显示窗口", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show, &quit])?;

    // 图标缺失时降级为默认图标，不中断启动
    let icon = app.default_window_icon().cloned();
    if icon.is_none() {
        launcher_log("警告: 窗口图标缺失，托盘将使用默认图标");
    }

    let mut builder = TrayIconBuilder::with_id("main_tray")
        .tooltip("DistillCollector · 蒸馏数据收集器（数据仅存储在本机）")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app_handle, event| match event.id.as_ref() {
            "quit" => {
                // 优雅停机（含等待与强杀兜底）放后台线程，避免阻塞托盘事件循环
                let handle = app_handle.clone();
                std::thread::spawn(move || {
                    sidecar::graceful_shutdown();
                    handle.exit(0);
                });
            }
            "show" => {
                if let Some(w) = app_handle.get_webview_window("main") {
                    let _ = w.show();
                    let _ = w.unminimize();
                    let _ = w.set_focus();
                }
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                let app = tray.app_handle();
                if let Some(w) = app.get_webview_window("main") {
                    let _ = w.show();
                    let _ = w.unminimize();
                    let _ = w.set_focus();
                }
            }
        });

    if let Some(img) = icon {
        builder = builder.icon(img);
    }
    builder.build(app)?;

    Ok(())
}

fn main() {
    launcher_log(&format!(
        "DistillCollector 桌面壳启动 (v{})",
        env!("CARGO_PKG_VERSION")
    ));

    tauri::Builder::default()
        // 单实例：防止多开写同一 SQLite（设计书 §7.3）；重复启动聚焦已有窗口
        .plugin(tauri_plugin_single_instance::init(|app_handle, _args, _cwd| {
            launcher_log("检测到重复启动：新实例已关闭，聚焦现有窗口");
            if let Some(w) = app_handle.get_webview_window("main") {
                let _ = w.show();
                let _ = w.unminimize();
                let _ = w.set_focus();
            }
        }))
        .plugin(tauri_plugin_notification::init())
        // 点击关闭 → 最小化到托盘（托盘菜单可退出）
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .setup(|app| {
            let handle = app.handle().clone();
            if cfg!(debug_assertions) {
                // 开发模式：devUrl 由 vite 承载、后端手动启动（8710，鉴权豁免），
                // 壳不接管 sidecar 生命周期（对齐 Memora 决策）。窗口立即可见。
                launcher_log("开发模式：不接管 sidecar，窗口直接显示（vite devUrl）");
                if let Some(w) = handle.get_webview_window("main") {
                    let _ = w.show();
                }
            } else {
                // 发布模式：窗口保持隐藏（visible=false），待后端就绪导航后显示，
                // 避免内嵌前端页（无 token 注入）短暂闪现 401 错误界面。
                // sidecar 拉起含握手轮询等同步 I/O，放后台线程不阻塞 setup。
                std::thread::spawn(move || sidecar::launch(&handle));
            }
            // 托盘初始化失败只记日志，不中断应用启动
            if let Err(e) = setup_tray(app) {
                launcher_log(&format!("警告: 托盘初始化失败（不影响主功能）: {}", e));
                notify_user(
                    app.handle(),
                    "系统托盘初始化失败：关闭窗口将最小化但无托盘图标可退出，\
                     如需退出请通过任务管理器结束 DistillCollector 进程",
                );
            }
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
