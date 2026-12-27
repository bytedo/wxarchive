//! 微信归档 v2 Tauri 2 主模块：
//! - 托管 Python 并发后端；
//! - 注册 ``archive-media://`` 异步二进制流协议，自动注入本机鉴权令牌，前端零 Token 泄露；
//! - 建立单条 Rust SSE 订阅线程，向前端广播实时任务事件。

mod backend;

use backend::{BackendHandshake, BackendManager};
use serde_json::Value;
use std::io::{BufRead, BufReader, Read};
use std::sync::Arc;
use std::time::Duration;
use tauri::{Emitter, State};

struct AppState {
    backend: Arc<BackendManager>,
    rpc_agent: ureq::Agent,
}

/// 返回后台基础描述（不含鉴权令牌）。
#[tauri::command]
fn backend_info(state: State<'_, AppState>) -> BackendHandshake {
    state.backend.info.clone()
}

/// 代理前端 JSON RPC 请求至本机 Python 并发服务，复用共享 HTTP 连接池并自动注入内部令牌。
#[tauri::command]
async fn backend_rpc(
    state: State<'_, AppState>,
    method: String,
    params: Value,
) -> Result<Value, String> {
    if !method
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '_')
        || method.is_empty()
    {
        return Err("非法的后台方法名称。".to_string());
    }
    let backend = Arc::clone(&state.backend);
    let agent = state.rpc_agent.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let url = format!("{}/api/rpc/{}", backend.base_url(), method);
        let response = agent
            .post(&url)
            .set("X-Archive-Token", &backend.info.token)
            .set("Content-Type", "application/json")
            .send_json(params)
            .map_err(|err| format!("后台通信失败：{err}"))?;
        response
            .into_json::<Value>()
            .map_err(|err| format!("解析后台响应失败：{err}"))
    })
    .await
    .map_err(|err| format!("后台任务调度异常：{err}"))?
}

/// 在后台独立线程持续消费 Python SSE 事件流，并通过 Tauri 事件推送给渲染页。
fn spawn_sse_bridge(app: tauri::AppHandle, backend: Arc<BackendManager>) {
    std::thread::spawn(move || {
        let url = format!("{}/api/events", backend.base_url());
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(5))
            .build();

        while !backend.is_stopping() {
            let response = match agent
                .get(&url)
                .set("X-Archive-Token", &backend.info.token)
                .call()
            {
                Ok(resp) => resp,
                Err(_) => {
                    std::thread::sleep(Duration::from_millis(600));
                    continue;
                }
            };
            let reader = BufReader::new(response.into_reader());
            for line_result in reader.lines() {
                if backend.is_stopping() {
                    return;
                }
                let Ok(line) = line_result else {
                    break;
                };
                if let Some(raw_json) = line.strip_prefix("data: ") {
                    if let Ok(value) = serde_json::from_str::<Value>(raw_json) {
                        if value.get("event").is_some() {
                            let _ = app.emit("backend-event", value);
                        }
                    }
                }
            }
            if !backend.is_stopping() {
                std::thread::sleep(Duration::from_millis(500));
            }
        }
    });
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let args: Vec<String> = std::env::args().collect();
    let demo = args.iter().any(|item| item == "--demo")
        || std::env::var("ARCHIVE_DEMO").is_ok_and(|v| v == "1" || v == "true");

    let backend = BackendManager::spawn(demo, None, None)
        .expect("启动微信归档 Python 并发后台失败");
    let rpc_agent = ureq::AgentBuilder::new()
        .timeout(Duration::from_secs(60))
        .build();
    let media_agent = ureq::AgentBuilder::new()
        .timeout(Duration::from_secs(30))
        .build();
    let media_backend = Arc::clone(&backend);
    let sse_backend = Arc::clone(&backend);
    let exit_backend = Arc::clone(&backend);

    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .manage(AppState { backend, rpc_agent })
        .register_asynchronous_uri_scheme_protocol("archive-media", move |_ctx, request, responder| {
            let backend = Arc::clone(&media_backend);
            let agent = media_agent.clone();
            std::thread::spawn(move || {
                let uri = request.uri();
                let path = uri.path();
                if !matches!(path, "/chat-avatar" | "/chat-media" | "/moments-asset") {
                    let resp = tauri::http::Response::builder()
                        .status(404)
                        .body(Vec::new())
                        .unwrap();
                    responder.respond(resp);
                    return;
                }
                let query = uri.query().map(|q| format!("?{q}")).unwrap_or_default();
                let target_url = format!("{}/api/binary{}{}", backend.base_url(), path, query);

                let mut req = agent
                    .get(&target_url)
                    .set("X-Archive-Token", &backend.info.token);
                if let Some(etag) = request
                    .headers()
                    .get("if-none-match")
                    .and_then(|v| v.to_str().ok())
                {
                    req = req.set("If-None-Match", etag);
                }

                let mut builder = tauri::http::Response::builder();
                match req.call() {
                    Ok(upstream) => {
                        let status = upstream.status();
                        builder = builder.status(status);
                        for name in [
                            "Content-Type",
                            "Cache-Control",
                            "ETag",
                            "X-Media-Width",
                            "X-Media-Height",
                            "X-Media-Source",
                            "X-Media-Animated",
                            "X-Media-Can-Remote",
                        ] {
                            if let Some(val) = upstream.header(name) {
                                builder = builder.header(name, val);
                            }
                        }
                        let mut bytes = Vec::new();
                        let _ = upstream.into_reader().read_to_end(&mut bytes);
                        responder.respond(builder.body(bytes).unwrap());
                    }
                    Err(ureq::Error::Status(code, upstream)) => {
                        builder = builder.status(code);
                        for name in ["Content-Type", "X-Media-Can-Remote", "ETag", "Cache-Control"] {
                            if let Some(val) = upstream.header(name) {
                                builder = builder.header(name, val);
                            }
                        }
                        let mut bytes = Vec::new();
                        let _ = upstream.into_reader().read_to_end(&mut bytes);
                        responder.respond(builder.body(bytes).unwrap());
                    }
                    Err(_) => {
                        let resp = tauri::http::Response::builder()
                            .status(502)
                            .body(Vec::new())
                            .unwrap();
                        responder.respond(resp);
                    }
                }
            });
        })
        .invoke_handler(tauri::generate_handler![backend_info, backend_rpc])
        .setup(move |app| {
            spawn_sse_bridge(app.handle().clone(), sse_backend);
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("构建 Tauri 应用失败")
        .run(move |_app_handle, event| {
            if let tauri::RunEvent::Exit = event {
                exit_backend.shutdown();
            }
        });
}
