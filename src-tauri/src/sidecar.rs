// ── sidecar 生命周期（设计书 §7.1/§7.2）──
//
// 启动：生成 128-bit nonce → spawn 后端（stdin 首行传 `nonce parent_pid`，
//       环境变量 DISTILL_DESKTOP=1 / DISTILL_HANDSHAKE=握手文件路径）
//       → 轮询握手文件（≤30s，PyInstaller 冷启动典型 1~4s）
//       → 读 {port, pid, token} → GET /health 探活
//       → 主窗口导航 http://127.0.0.1:{port}/（后端注入 token，同源）→ 显示窗口
// 退出：POST /api/shutdown（Bearer token）→ 等待 ≤5s → 强杀 → 清理握手文件
// 兜底：Windows Job Object（KILL_ON_JOB_CLOSE）——壳以任何方式退出，
//       OS 自动回收后端，杜绝孤儿进程（参照 Memora 已验证实现）。

use std::io::{Read, Write};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use tauri::Manager;

use crate::launcher_log;

pub const BACKEND_IMAGE: &str = "distill-backend.exe";

/// 握手文件轮询上限（设计书 §7.1 写 10s；PyInstaller 冷启动 + 首次建库
/// 可能更久，放宽到 30s——超时仅提示，不阻断壳运行）。
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(30);
/// 优雅停机等待后端自行退出的上限，超时强杀。
const SHUTDOWN_WAIT: Duration = Duration::from_secs(5);

#[derive(serde::Deserialize, Clone)]
struct Handshake {
    port: u16,
    #[allow(dead_code)]
    pid: u32,
    token: String,
}

static HANDSHAKE_STATE: Mutex<Option<Handshake>> = Mutex::new(None);
static BACKEND_CHILD: Mutex<Option<Child>> = Mutex::new(None);

#[cfg(target_os = "windows")]
static BACKEND_JOB: Mutex<Option<isize>> = Mutex::new(None);

// ── 随机 nonce（128-bit）──

/// Windows 用 RtlGenRandom（advapi32 导出的 SystemFunction036，无需算法句柄；
/// 实测 BCryptGenRandom 传 NULL 句柄返回 STATUS_INVALID_HANDLE，故不用）。
/// 其余平台退化为时间^PID 混合（本地握手 nonce，威胁面极小，可接受）。
fn gen_nonce() -> String {
    #[cfg(target_os = "windows")]
    {
        #[link(name = "advapi32")]
        extern "system" {
            fn SystemFunction036(random_buffer: *mut u8, length: u32) -> i32;
        }
        let mut buf = [0u8; 16];
        unsafe {
            // BOOLEAN：非零 = 成功
            if SystemFunction036(buf.as_mut_ptr(), 16) != 0 {
                return buf.iter().map(|b| format!("{:02x}", b)).collect();
            }
        }
        launcher_log("警告: SystemFunction036 失败，nonce 退化为时间混合");
    }
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| u128::try_from(d.as_nanos()).unwrap_or(0))
        .unwrap_or(0);
    let mix = nanos ^ ((u128::from(std::process::id())) << 64);
    format!("{:032x}", mix)
}

fn handshake_path() -> std::path::PathBuf {
    std::env::temp_dir().join(format!("distill-handshake-{}.json", std::process::id()))
}

fn read_handshake(path: &std::path::Path) -> Option<Handshake> {
    let text = std::fs::read_to_string(path).ok()?;
    serde_json::from_str::<Handshake>(&text).ok()
}

// ── 裸 TCP HTTP（避免为探测/停机引入 HTTP 客户端依赖，手法同 Memora）──

fn http_raw(port: u16, request: &str, read_timeout: Duration) -> Option<String> {
    use std::net::TcpStream;
    let addr = format!("127.0.0.1:{}", port)
        .parse::<std::net::SocketAddr>()
        .ok()?;
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(500)).ok()?;
    let _ = stream.set_read_timeout(Some(read_timeout));
    if stream.write_all(request.as_bytes()).and_then(|_| stream.flush()).is_err() {
        return None;
    }
    // 响应可能分多个 TCP 片段到达，循环读到连接关闭/超时为止
    let mut buf: Vec<u8> = Vec::new();
    let mut tmp = [0u8; 4096];
    loop {
        match stream.read(&mut tmp) {
            Ok(0) => break,
            Ok(n) => {
                buf.extend_from_slice(&tmp[..n]);
                if buf.len() > 65_536 {
                    break;
                }
            }
            Err(_) => break,
        }
    }
    if buf.is_empty() {
        return None;
    }
    Some(String::from_utf8_lossy(&buf).into_owned())
}

/// GET /health 探活（鉴权豁免端点）。
fn probe_health(port: u16) -> bool {
    let req = format!(
        "GET /health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    );
    http_raw(port, &req, Duration::from_millis(1000))
        .map(|r| r.starts_with("HTTP/1.1 200") || r.starts_with("HTTP/1.0 200"))
        .unwrap_or(false)
}

/// POST /api/shutdown（Bearer token；设计书 §7.1 优雅停机）。
fn post_shutdown(port: u16, token: &str) -> bool {
    let req = format!(
        "POST /api/shutdown HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\
         Authorization: Bearer {token}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    );
    http_raw(port, &req, Duration::from_millis(2000))
        .map(|r| r.starts_with("HTTP/1.1 200") || r.starts_with("HTTP/1.0 200"))
        .unwrap_or(false)
}

// ── Windows Job Object FFI（KILL_ON_JOB_CLOSE，零外部依赖）──

#[cfg(target_os = "windows")]
mod job_object {
    #![allow(dead_code)]
    use std::mem;

    const JOBOBJECT_EXTENDED_LIMIT_INFORMATION: u32 = 9;
    const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x0000_2000;
    const PROCESS_SET_QUOTA: u32 = 0x0100;
    const PROCESS_TERMINATE: u32 = 0x0001;

    #[repr(C)]
    #[derive(Default)]
    struct BasicLimitInformation {
        per_process_user_time_limit: i64,
        per_job_user_time_limit: i64,
        limit_flags: u32,
        minimum_working_set_size: usize,
        maximum_working_set_size: usize,
        active_process_limit: u32,
        affinity: usize,
        priority_class: i32,
        scheduling_class: u32,
    }

    #[repr(C)]
    #[derive(Default)]
    struct IoCounters {
        read_operation_count: u64,
        write_operation_count: u64,
        other_operation_count: u64,
        read_transfer_count: u64,
        write_transfer_count: u64,
        other_transfer_count: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct ExtendedLimitInformation {
        basic_limit_information: BasicLimitInformation,
        io_info: IoCounters,
        process_memory_limit: usize,
        job_memory_limit: usize,
        peak_process_memory_used: usize,
        peak_job_memory_used: usize,
    }

    #[link(name = "Kernel32")]
    extern "system" {
        fn CreateJobObjectW(
            job_attributes: *const std::ffi::c_void,
            name: *const u16,
        ) -> isize;
        fn SetInformationJobObject(
            job: isize,
            job_object_information_class: u32,
            job_information: *const std::ffi::c_void,
            job_information_length: u32,
        ) -> i32;
        fn AssignProcessToJobObject(job: isize, process: isize) -> i32;
        fn OpenProcess(desired_access: u32, inherit_handle: i32, process_id: u32) -> isize;
        fn CloseHandle(handle: isize) -> i32;
    }

    pub fn create_kill_on_close_job() -> Option<isize> {
        unsafe {
            let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if job == 0 {
                return None;
            }
            let mut info = ExtendedLimitInformation::default();
            info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                job,
                JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
                &info as *const ExtendedLimitInformation as *const std::ffi::c_void,
                mem::size_of::<ExtendedLimitInformation>() as u32,
            );
            if ok == 0 {
                CloseHandle(job);
                return None;
            }
            Some(job)
        }
    }

    pub fn assign_pid(job: isize, pid: u32) -> bool {
        unsafe {
            let proc = OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, 0, pid);
            if proc == 0 {
                return false;
            }
            let ok = AssignProcessToJobObject(job, proc) != 0;
            CloseHandle(proc);
            ok
        }
    }
}

#[cfg(target_os = "windows")]
fn attach_child_to_job(child: &Child) {
    let job = {
        let mut guard = BACKEND_JOB.lock().unwrap_or_else(|e| e.into_inner());
        if guard.is_none() {
            *guard = job_object::create_kill_on_close_job();
        }
        *guard
    };
    match job {
        Some(j) => {
            if job_object::assign_pid(j, child.id()) {
                launcher_log(&format!(
                    "后端进程 (PID {}) 已绑定 Job Object：本程序异常退出时 OS 将自动回收",
                    child.id()
                ));
            } else {
                launcher_log(&format!(
                    "警告: 后端进程 (PID {}) 绑定 Job Object 失败",
                    child.id()
                ));
            }
        }
        None => launcher_log("警告: Job Object 不可用，异常退出后无法自动回收孤儿子进程"),
    }
}

#[cfg(not(target_os = "windows"))]
fn attach_child_to_job(_child: &Child) {}

#[cfg(target_os = "windows")]
fn apply_no_window(cmd: &mut Command) {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    cmd.creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(target_os = "windows"))]
fn apply_no_window(_cmd: &mut Command) {}

/// 子进程是否已退出（启动即崩时快速失败，不空等握手超时）。
fn child_exited() -> bool {
    let mut guard = BACKEND_CHILD.lock().unwrap_or_else(|e| e.into_inner());
    match guard.as_mut() {
        Some(child) => matches!(child.try_wait(), Ok(Some(_))),
        None => true,
    }
}

// ── 启动 ──

/// 仅显示主窗口（后端缺失/超时等错误路径：空界面好过黑屏）。
fn show_window(app: &tauri::AppHandle) {
    let Some(window) = app.get_webview_window("main") else {
        launcher_log("警告: 未找到主窗口");
        return;
    };
    let _ = window.show();
    let _ = window.set_focus();
}

/// 主窗口导航到后端承载页面（含 token 注入）并显示。
fn navigate_and_show(app: &tauri::AppHandle, port: u16) {
    let Some(window) = app.get_webview_window("main") else {
        launcher_log("警告: 未找到主窗口，跳过导航");
        return;
    };
    match format!("http://127.0.0.1:{}/", port).parse::<tauri::Url>() {
        Ok(url) => match window.navigate(url) {
            Ok(()) => launcher_log(&format!(
                "主窗口已导航到后端承载页面（含 token 注入）: http://127.0.0.1:{}/",
                port
            )),
            Err(e) => launcher_log(&format!("警告: 导航到后端页面失败: {}", e)),
        },
        Err(e) => launcher_log(&format!("警告: 后端 URL 解析失败: {}", e)),
    }
    let _ = window.show();
    let _ = window.set_focus();
}

/// 拉起后端并等待就绪（发布模式，由 setup 放后台线程调用）。
pub fn launch(app: &tauri::AppHandle) {
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|p| p.to_path_buf()))
        .unwrap_or_default();

    let backend_paths = [
        // bundle.resources 映射产物（设计书 §13：PyInstaller onedir → resources/sidecar）
        exe_dir.join("distill-backend").join(BACKEND_IMAGE),
        exe_dir.join(BACKEND_IMAGE),
    ];

    let Some(backend) = backend_paths.iter().find(|p| p.exists()) else {
        launcher_log("后端 exe 未找到，已尝试以下路径:");
        for path in &backend_paths {
            launcher_log(&format!("  - {}", path.display()));
        }
        // 无后端也要显示窗口（空界面好过黑屏），并告知用户
        show_window(app);
        crate::notify_user(
            app,
            "后端服务程序缺失，无法启动蒸馏收集器。请重新安装应用。",
        );
        return;
    };

    let nonce = gen_nonce();
    let hs_path = handshake_path();
    let _ = std::fs::remove_file(&hs_path); // 清理上次异常退出的残留

    let mut cmd = Command::new(backend);
    // 桌面模式：强制 Bearer token 鉴权（backend/app/api/_auth_required 判定）
    cmd.env("DISTILL_DESKTOP", "1");
    cmd.env("DISTILL_HANDSHAKE", &hs_path);
    cmd.stdin(Stdio::piped());
    cmd.stdout(Stdio::null());
    cmd.stderr(Stdio::null());
    // 固定工作目录为后端所在目录（PyInstaller onedir 相对资源解析）
    if let Some(parent) = backend.parent() {
        cmd.current_dir(parent);
    }
    apply_no_window(&mut cmd);

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            launcher_log(&format!("后端启动失败: {} (路径: {})", e, backend.display()));
            show_window(app);
            crate::notify_user(app, &format!("后端服务启动失败：{}", e));
            return;
        }
    };

    // stdin 首行：`nonce parent_pid`（设计书 §7.1；后端读完即开始服务）
    if let Some(mut stdin) = child.stdin.take() {
        let line = format!("{} {}\n", nonce, std::process::id());
        let _ = stdin.write_all(line.as_bytes());
        let _ = stdin.flush();
        // drop → EOF：后端 _read_stdin_handshake 已取到首行
    }

    let child_pid = child.id();
    attach_child_to_job(&child);
    {
        // 锁毒化处理：互斥锁只保护本进程自有状态，毒化也写回子进程句柄
        let mut guard = BACKEND_CHILD.lock().unwrap_or_else(|e| e.into_inner());
        *guard = Some(child);
    }
    launcher_log(&format!(
        "后端已拉起: {} (PID {})，等待握手文件…",
        backend.display(),
        child_pid
    ));

    // 轮询握手文件 → 校验 pid 与探活 → 导航
    let mut crashed = false;
    let deadline = Instant::now() + HANDSHAKE_TIMEOUT;
    while Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(300));
        // 后端启动即崩（如冻结包缺模块）：快速失败，不等满超时
        if child_exited() {
            crashed = true;
            break;
        }
        let Some(hs) = read_handshake(&hs_path) else {
            continue;
        };
        if hs.pid != child_pid {
            // 握手文件属于别的进程（理论上已删除重建不会发生）——等下一轮
            continue;
        }
        // 后端先 bind+listen 再写文件、后进入 uvicorn 服务循环：
        // 探活可能短暂失败，循环重试即可
        if !probe_health(hs.port) {
            continue;
        }
        launcher_log(&format!(
            "握手成功: port={} pid={}，导航主窗口",
            hs.port, hs.pid
        ));
        {
            let mut guard = HANDSHAKE_STATE.lock().unwrap_or_else(|e| e.into_inner());
            *guard = Some(hs.clone());
        }
        navigate_and_show(app, hs.port);
        return;
    }

    if crashed {
        launcher_log("警告: 后端进程启动后退出（崩溃），握手未完成");
    } else {
        launcher_log("警告: 30s 内后端未就绪（握手超时）");
    }
    show_window(app);
    crate::notify_user(
        app,
        if crashed {
            "后端服务启动失败（程序崩溃），请尝试重启应用；\
             详情见 %LOCALAPPDATA%\\DistillCollector\\logs\\launcher.log"
        } else {
            "后端服务未能就绪，界面可能不可用。请尝试重启应用；\
             详情见 %LOCALAPPDATA%\\DistillCollector\\logs\\launcher.log"
        },
    );
}

// ── 退出 ──

/// 优雅停机：POST /api/shutdown → 等待自退（≤5s）→ 强杀兜底 → 清理握手文件。
/// 托盘「退出」菜单调用（后台线程）；异常退出由 Job Object 兜底回收。
pub fn graceful_shutdown() {
    let hs = {
        let guard = HANDSHAKE_STATE.lock().unwrap_or_else(|e| e.into_inner());
        guard.clone()
    };
    if let Some(hs) = hs {
        launcher_log(&format!(
            "优雅停机: POST /api/shutdown (port {})",
            hs.port
        ));
        if post_shutdown(hs.port, &hs.token) {
            launcher_log("优雅停机请求已被接受");
        } else {
            launcher_log("警告: 优雅停机请求未获响应，将走强杀兜底");
        }
    }

    // 等待后端自行退出
    let deadline = Instant::now() + SHUTDOWN_WAIT;
    loop {
        let exited = {
            let mut guard = BACKEND_CHILD.lock().unwrap_or_else(|e| e.into_inner());
            match guard.as_mut() {
                Some(child) => match child.try_wait() {
                    Ok(Some(_)) => {
                        *guard = None;
                        true
                    }
                    Ok(None) => false,
                    Err(_) => {
                        *guard = None;
                        true
                    }
                },
                None => true,
            }
        };
        if exited || Instant::now() >= deadline {
            break;
        }
        std::thread::sleep(Duration::from_millis(200));
    }
    kill_backend();
    let _ = std::fs::remove_file(handshake_path());
}

/// 强杀后端进程（优雅停机超时兜底）。
fn kill_backend() {
    let mut guard = BACKEND_CHILD.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(ref mut child) = *guard {
        let _ = child.kill();
        let _ = child.wait();
    }
    *guard = None;
}

#[cfg(test)]
mod tests {
    use super::gen_nonce;

    /// nonce 必须是 32 位十六进制（128-bit）且每次不同——防回归到
    /// 弱随机（曾实测 BCryptGenRandom(NULL) 失败静默退化为时间混合）。
    #[test]
    fn nonce_is_128_bit_hex_and_varies() {
        let a = gen_nonce();
        let b = gen_nonce();
        assert_eq!(a.len(), 32);
        assert!(a.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(a, b, "两次 nonce 相同——随机源退化");
    }
}
