//! Python 并发后台进程托管、Win32 原生 Job Object 生命周期绑定与首行握手。

use serde::{Deserialize, Serialize};
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BackendHandshake {
    pub ready: bool,
    pub host: String,
    pub port: u16,
    #[serde(skip_serializing)]
    pub token: String,
    pub demo: bool,
    pub app_name: String,
    pub version: String,
    pub protocol_version: u32,
}

pub struct BackendManager {
    pub info: BackendHandshake,
    child: Mutex<Option<Child>>,
    stopping: AtomicBool,
    #[cfg(windows)]
    _job_guard: Option<WinJobGuard>,
}

impl BackendManager {
    /// 启动本地 Python 并发后端服务并读取首行 JSON 握手信息。
    pub fn spawn(demo: bool, data_dir: Option<PathBuf>, cache_dir: Option<PathBuf>) -> Result<Arc<Self>, String> {
        let (program, mut args, cwd) = resolve_backend_program()?;
        args.push("--parent-pid".to_string());
        args.push(std::process::id().to_string());
        if demo {
            args.push("--demo".to_string());
        }
        if let Some(dir) = data_dir {
            args.push("--data-dir".to_string());
            args.push(dir.to_string_lossy().to_string());
        }
        if let Some(dir) = cache_dir {
            args.push("--cache-dir".to_string());
            args.push(dir.to_string_lossy().to_string());
        }

        let mut command = Command::new(&program);
        command
            .args(&args)
            .current_dir(&cwd)
            .env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());

        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            command.creation_flags(CREATE_NO_WINDOW);
        }

        let mut child = command
            .spawn()
            .map_err(|err| format!("无法启动 Python 后台服务（{}）：{err}", program.display()))?;

        #[cfg(windows)]
        let job_guard = WinJobGuard::bind_child(&child).ok();

        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "未能接管后台标准输出管道。".to_string())?;
        let mut reader = BufReader::new(stdout);
        let mut line = String::new();
        reader
            .read_line(&mut line)
            .map_err(|err| format!("读取后台启动握手失败：{err}"))?;

        let info: BackendHandshake = serde_json::from_str(line.trim())
            .map_err(|err| format!("后台握手数据格式无效：{err}"))?;
        if !info.ready || info.port == 0 || info.token.is_empty() {
            return Err("后台未能就绪，请检查 Python 运行环境。".to_string());
        }

        Ok(Arc::new(Self {
            info,
            child: Mutex::new(Some(child)),
            stopping: AtomicBool::new(false),
            #[cfg(windows)]
            _job_guard: job_guard,
        }))
    }

    /// 查询后台是否已开始关闭，供 SSE 监听线程及时退出。
    pub fn is_stopping(&self) -> bool {
        self.stopping.load(Ordering::Acquire)
    }

    /// 构造本机后台基础地址（仅限 127.0.0.1 回环）。
    pub fn base_url(&self) -> String {
        format!("http://{}:{}", self.info.host, self.info.port)
    }

    /// 优雅通知后台执行安全退出并在超时后回收进程。
    pub fn shutdown(&self) {
        if self.stopping.swap(true, Ordering::AcqRel) {
            return;
        }
        let url = format!("{}/api/rpc/shutdown", self.base_url());
        let agent = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(3))
            .build();
        let _ = agent
            .post(&url)
            .set("X-Archive-Token", &self.info.token)
            .set("Content-Type", "application/json")
            .send_string("{}");

        if let Ok(mut guard) = self.child.lock() {
            if let Some(mut child) = guard.take() {
                for _ in 0..30 {
                    if let Ok(Some(_)) = child.try_wait() {
                        return;
                    }
                    std::thread::sleep(Duration::from_millis(100));
                }
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }
}

impl Drop for BackendManager {
    fn drop(&mut self) {
        self.shutdown();
    }
}

/// 解析开发或打包模式下的后台可执行路径。
fn resolve_backend_program() -> Result<(PathBuf, Vec<String>, PathBuf), String> {
    if let Ok(explicit) = std::env::var("ARCHIVE_BACKEND_EXE") {
        let exe = PathBuf::from(explicit);
        if exe.is_file() {
            let cwd = exe.parent().unwrap_or_else(|| Path::new(".")).to_path_buf();
            return Ok((exe, Vec::new(), cwd));
        }
    }

    // 优先尝试打包资源目录 backend/MomentsBackendServer.exe
    if let Ok(current_exe) = std::env::current_exe() {
        if let Some(dir) = current_exe.parent() {
            let bundled = dir.join("backend").join("MomentsBackendServer.exe");
            if bundled.is_file() {
                return Ok((bundled, Vec::new(), dir.join("backend")));
            }
        }
    }

    // 回退至仓库源码开发模式：向上定位 backend/desktop_server.py 与 .venv
    let mut cursor = std::env::current_dir().map_err(|e| e.to_string())?;
    for _ in 0..5 {
        let script = cursor.join("backend").join("desktop_server.py");
        if script.is_file() {
            let venv_py = cursor.join(".venv").join("Scripts").join("python.exe");
            let python = if venv_py.is_file() {
                venv_py
            } else {
                PathBuf::from("python")
            };
            let args = vec![
                "-B".to_string(),
                "-u".to_string(),
                script.to_string_lossy().to_string(),
            ];
            return Ok((python, args, cursor));
        }
        if !cursor.pop() {
            break;
        }
    }
    Err("未找到 backend/desktop_server.py 或打包后的后台程序。".to_string())
}

/// Windows 原生 Job Object 包装：宿主退出或崩溃时内核自动清理后台进程树。
#[cfg(windows)]
struct WinJobGuard(windows_sys::Win32::Foundation::HANDLE);

#[cfg(windows)]
unsafe impl Send for WinJobGuard {}
#[cfg(windows)]
unsafe impl Sync for WinJobGuard {}

#[cfg(windows)]
impl WinJobGuard {
    fn bind_child(child: &Child) -> Result<Self, String> {
        use std::mem::size_of;
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
        use windows_sys::Win32::System::JobObjects::{
            AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
            SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };

        unsafe {
            let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if job.is_null() {
                return Err("创建 Windows Job Object 失败".to_string());
            }
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const _,
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if ok == 0 {
                CloseHandle(job);
                return Err("配置 Windows Job Object 失败".to_string());
            }
            let assigned = AssignProcessToJobObject(job, child.as_raw_handle() as HANDLE);
            if assigned == 0 {
                CloseHandle(job);
                return Err("绑定后台进程至 Job Object 失败".to_string());
            }
            Ok(Self(job))
        }
    }
}

#[cfg(windows)]
impl Drop for WinJobGuard {
    fn drop(&mut self) {
        unsafe {
            windows_sys::Win32::Foundation::CloseHandle(self.0);
        }
    }
}
