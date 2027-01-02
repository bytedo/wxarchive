/**
 * 微信归档 v2 原生 Windows WebView2 桌面宿主（极致轻量版，纯 Win32 + COM + 官方 WebView2 ABI）：
 * - 编译产物约 250 KB，搭配微软官方签名 WebView2Loader.dll (195 KB) 与精简并发后台，
 *   整包免安装目录从 Electron 版 652 MB 降至约 32 MB（缩小 20 倍）；
 * - 使用 Windows Job Object (KILL_ON_JOB_CLOSE) 严格绑定后台子进程生命周期，杜绝孤儿进程；
 * - 一次性随机 boot_code 换取 HttpOnly + SameSite=Strict 同源会话 Cookie，前端全程不接触令牌；
 * - 支持 Win10/11 原生沉浸式深浅标题栏实时联动、原生 IFileOpenDialog 文件夹选择与端到端 --self-test。
 */
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#define NOMINMAX

#include <windows.h>
#include <dwmapi.h>
#include <objbase.h>
#include <objidl.h>
#include <shellapi.h>
#include <shlobj.h>
#include <shlwapi.h>
#include <shobjidl.h>

#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <string>
#include <vector>

#include "WebView2.h"

namespace {

constexpr wchar_t kWindowClassName[] = L"WeChatArchiveV2NativeWindow";
constexpr wchar_t kAppTitle[] = L"\u5fae\u4fe1\u5f52\u6863"; // 微信归档
constexpr wchar_t kSingleInstanceMutex[] = L"Local\\WeChatArchiveV2NativeHostSingleton";
constexpr DWORD kDwmDarkModeAttr = 20;
constexpr DWORD kDwmDarkModeAttrLegacy = 19;
constexpr UINT_PTR kSelfTestTimerId = 42;
constexpr UINT kSelfTestTimeoutMs = 45000;

using CreateWebView2EnvFn = HRESULT(STDAPICALLTYPE*)(
    PCWSTR browserExecutableFolder,
    PCWSTR userDataFolder,
    ICoreWebView2EnvironmentOptions* environmentOptions,
    ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler* environmentCreatedHandler);

// 轻量级通用 COM 回调包装器（零 WRL/ATL 依赖，完全兼容 MinGW-w64 与 MSVC）
template <typename Interface, typename... Args>
class ComCallback final : public Interface {
public:
    explicit ComCallback(std::function<HRESULT(Args...)> fn) : fn_(std::move(fn)) {}

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppvObject) override {
        if (!ppvObject) return E_POINTER;
        if (riid == IID_IUnknown) {
            *ppvObject = static_cast<IUnknown*>(this);
            AddRef();
            return S_OK;
        }
        *ppvObject = static_cast<Interface*>(this);
        AddRef();
        return S_OK;
    }

    ULONG STDMETHODCALLTYPE AddRef() override {
        return ++ref_count_;
    }

    ULONG STDMETHODCALLTYPE Release() override {
        ULONG remaining = --ref_count_;
        if (remaining == 0) delete this;
        return remaining;
    }

    HRESULT STDMETHODCALLTYPE Invoke(Args... args) override {
        return fn_(args...);
    }

private:
    std::atomic<ULONG> ref_count_{1};
    std::function<HRESULT(Args...)> fn_;
};

// UTF-8 与 UTF-16 互转辅助
std::wstring Utf8ToWide(const std::string& utf8) {
    if (utf8.empty()) return {};
    int needed = MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), nullptr, 0);
    if (needed <= 0) return {};
    std::wstring wide(static_cast<size_t>(needed), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), wide.data(), needed);
    return wide;
}

std::string WideToUtf8(const std::wstring& wide) {
    if (wide.empty()) return {};
    int needed = WideCharToMultiByte(CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return {};
    std::string utf8(static_cast<size_t>(needed), '\0');
    WideCharToMultiByte(CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), utf8.data(), needed, nullptr, nullptr);
    return utf8;
}

std::string JsonEscape(const std::string& input) {
    std::string out;
    out.reserve(input.size() + 16);
    for (unsigned char ch : input) {
        switch (ch) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (ch < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", ch);
                    out += buf;
                } else {
                    out.push_back(static_cast<char>(ch));
                }
        }
    }
    return out;
}

// 极简 JSON 字段提取器（用于解析后端握手行与前端受信任宿主桥消息）
bool ExtractJsonString(const std::string& json, const std::string& key, std::string& out) {
    const std::string needle = "\"" + key + "\"";
    size_t pos = json.find(needle);
    if (pos == std::string::npos) return false;
    pos = json.find(':', pos + needle.size());
    if (pos == std::string::npos) return false;
    ++pos;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t')) ++pos;
    if (pos >= json.size() || json[pos] != '"') return false;
    ++pos;
    std::string value;
    while (pos < json.size()) {
        char ch = json[pos++];
        if (ch == '"') {
            out = std::move(value);
            return true;
        }
        if (ch == '\\' && pos < json.size()) {
            char esc = json[pos++];
            switch (esc) {
                case '"': value.push_back('"'); break;
                case '\\': value.push_back('\\'); break;
                case '/': value.push_back('/'); break;
                case 'b': value.push_back('\b'); break;
                case 'f': value.push_back('\f'); break;
                case 'n': value.push_back('\n'); break;
                case 'r': value.push_back('\r'); break;
                case 't': value.push_back('\t'); break;
                case 'u':
                    if (pos + 4 <= json.size()) {
                        unsigned int cp = 0;
                        if (std::sscanf(json.substr(pos, 4).c_str(), "%4x", &cp) == 1) {
                            wchar_t wc = static_cast<wchar_t>(cp);
                            value += WideToUtf8(std::wstring(1, wc));
                        }
                        pos += 4;
                    }
                    break;
                default: value.push_back(esc); break;
            }
        } else {
            value.push_back(ch);
        }
    }
    return false;
}

bool ExtractJsonInt(const std::string& json, const std::string& key, int& out) {
    const std::string needle = "\"" + key + "\"";
    size_t pos = json.find(needle);
    if (pos == std::string::npos) return false;
    pos = json.find(':', pos + needle.size());
    if (pos == std::string::npos) return false;
    ++pos;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t')) ++pos;
    if (pos >= json.size()) return false;
    char* end_ptr = nullptr;
    long parsed = std::strtol(json.c_str() + pos, &end_ptr, 10);
    if (end_ptr == json.c_str() + pos) return false;
    out = static_cast<int>(parsed);
    return true;
}

bool ExtractJsonBool(const std::string& json, const std::string& key, bool& out) {
    const std::string needle = "\"" + key + "\"";
    size_t pos = json.find(needle);
    if (pos == std::string::npos) return false;
    pos = json.find(':', pos + needle.size());
    if (pos == std::string::npos) return false;
    ++pos;
    while (pos < json.size() && (json[pos] == ' ' || json[pos] == '\t')) ++pos;
    if (json.compare(pos, 4, "true") == 0) { out = true; return true; }
    if (json.compare(pos, 5, "false") == 0) { out = false; return true; }
    return false;
}

// 命令行与目录路径工具
std::wstring GetExeDirectory() {
    wchar_t buf[32768];
    DWORD len = GetModuleFileNameW(nullptr, buf, static_cast<DWORD>(std::size(buf)));
    if (len == 0 || len >= std::size(buf)) return L".";
    std::wstring full(buf, len);
    size_t slash = full.find_last_of(L"\\/");
    return slash == std::wstring::npos ? L"." : full.substr(0, slash);
}

bool PathExists(const std::wstring& path) {
    return GetFileAttributesW(path.c_str()) != INVALID_FILE_ATTRIBUTES;
}

void EnsureDirectoryRecursive(const std::wstring& dir) {
    SHCreateDirectoryExW(nullptr, dir.c_str(), nullptr);
}

std::wstring QuoteArg(const std::wstring& arg) {
    std::wstring out = L"\"";
    for (wchar_t ch : arg) {
        if (ch == L'"') out += L"\\\"";
        else out.push_back(ch);
    }
    out.push_back(L'"');
    return out;
}

void WriteStdoutLine(const std::string& line) {
    HANDLE hOut = GetStdHandle(STD_OUTPUT_HANDLE);
    if (!hOut || hOut == INVALID_HANDLE_VALUE) return;
    std::string data = line + "\n";
    DWORD written = 0;
    WriteFile(hOut, data.data(), static_cast<DWORD>(data.size()), &written, nullptr);
}

struct AppConfig {
    bool demo = false;
    bool self_test = false;
    std::wstring data_dir;
    std::wstring cache_dir;
    std::wstring screenshot_path;
    std::wstring backend_override;
    std::wstring static_dir_override;
};

// 纯 Win32 轻量互斥锁（彻底避免链接 MinGW libwinpthread 动态库）
class Win32Mutex {
public:
    Win32Mutex() { InitializeCriticalSection(&cs_); }
    ~Win32Mutex() { DeleteCriticalSection(&cs_); }
    void Lock() { EnterCriticalSection(&cs_); }
    void Unlock() { LeaveCriticalSection(&cs_); }
private:
    CRITICAL_SECTION cs_{};
};

class Win32LockGuard {
public:
    explicit Win32LockGuard(Win32Mutex& m) : m_(m) { m_.Lock(); }
    ~Win32LockGuard() { m_.Unlock(); }
private:
    Win32Mutex& m_;
};

struct AppState {
    AppConfig config;
    std::wstring exe_dir;
    std::wstring user_data_dir;
    std::wstring log_path;
    Win32Mutex log_mutex;

    HANDLE job_handle = nullptr;
    HANDLE backend_process = nullptr;
    int backend_port = 0;
    std::string backend_token;
    std::string boot_code;

    HWND hwnd = nullptr;
    ICoreWebView2Environment* env = nullptr;
    ICoreWebView2Controller* controller = nullptr;
    ICoreWebView2* webview = nullptr;
    HMODULE loader_dll = nullptr;
    std::wstring pending_update_script;
    bool selftest_finished = false;
    int exit_code = 0;
};

AppState g_app;

void WriteLog(const std::string& level, const std::string& msg) {
    if (g_app.log_path.empty()) return;
    Win32LockGuard lock(g_app.log_mutex);
    HANDLE hFile = CreateFileW(g_app.log_path.c_str(), FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE,
                               nullptr, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (hFile == INVALID_HANDLE_VALUE) return;
    SYSTEMTIME st{};
    GetLocalTime(&st);
    char prefix[64];
    std::snprintf(prefix, sizeof(prefix), "[%04d-%02d-%02d %02d:%02d:%02d] [%s] ",
                  st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute, st.wSecond, level.c_str());
    std::string line = std::string(prefix) + msg + "\r\n";
    DWORD written = 0;
    WriteFile(hFile, line.data(), static_cast<DWORD>(line.size()), &written, nullptr);
    CloseHandle(hFile);
}

void ApplyTitlebarTheme(HWND hwnd, bool dark) {
    BOOL value = dark ? TRUE : FALSE;
    if (FAILED(DwmSetWindowAttribute(hwnd, kDwmDarkModeAttr, &value, sizeof(value)))) {
        DwmSetWindowAttribute(hwnd, kDwmDarkModeAttrLegacy, &value, sizeof(value));
    }
}

bool SystemPrefersDarkTheme() {
    DWORD value = 1;
    DWORD size = sizeof(value);
    if (RegGetValueW(HKEY_CURRENT_USER,
                     L"Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize",
                     L"AppsUseLightTheme", RRF_RT_REG_DWORD, nullptr, &value, &size) == ERROR_SUCCESS) {
        return value == 0;
    }
    return false;
}

void ShowFriendlyError(const std::wstring& title, const std::wstring& message) {
    WriteLog("ERROR", WideToUtf8(message));
    if (g_app.config.self_test) {
        WriteStdoutLine("{\"ok\":false,\"error\":\"" + JsonEscape(WideToUtf8(message)) + "\"}");
        return;
    }
    MessageBoxW(g_app.hwnd, message.c_str(), title.c_str(), MB_OK | MB_ICONERROR);
}

std::wstring PickDirectoryNative(HWND owner, const std::wstring& default_path) {
    IFileOpenDialog* dialog = nullptr;
    HRESULT hr = CoCreateInstance(CLSID_FileOpenDialog, nullptr, CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&dialog));
    if (FAILED(hr) || !dialog) return {};

    DWORD opts = 0;
    if (SUCCEEDED(dialog->GetOptions(&opts))) {
        dialog->SetOptions(opts | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST);
    }
    dialog->SetTitle(L"\u9009\u62e9\u5f52\u6863\u4fdd\u5b58\u76ee\u5f55"); // 选择归档保存目录

    if (!default_path.empty() && PathExists(default_path)) {
        IShellItem* initial = nullptr;
        if (SUCCEEDED(SHCreateItemFromParsingName(default_path.c_str(), nullptr, IID_PPV_ARGS(&initial))) && initial) {
            dialog->SetFolder(initial);
            initial->Release();
        }
    }

    std::wstring chosen;
    if (SUCCEEDED(dialog->Show(owner))) {
        IShellItem* result = nullptr;
        if (SUCCEEDED(dialog->GetResult(&result)) && result) {
            PWSTR raw = nullptr;
            if (SUCCEEDED(result->GetDisplayName(SIGDN_FILESYSPATH, &raw)) && raw) {
                chosen = raw;
                CoTaskMemFree(raw);
            }
            result->Release();
        }
    }
    dialog->Release();
    return chosen;
}

void ReplyToFrontend(int req_id, const std::string& raw_json_value) {
    if (!g_app.webview) return;
    std::string script = "window.__archiveV2Reply && window.__archiveV2Reply(" +
                         std::to_string(req_id) + "," + raw_json_value + ");";
    std::wstring wscript = Utf8ToWide(script);
    g_app.webview->ExecuteScript(wscript.c_str(), nullptr);
}

// 后台进程启动与 Job Object 绑定（确保任何情况下不残留后台子进程）
bool StartBackendServer(std::wstring& error_out) {
    std::wstring backend_exe = g_app.config.backend_override.empty()
                                   ? (g_app.exe_dir + L"\\backend\\MomentsBackendServer.exe")
                                   : g_app.config.backend_override;
    std::wstring static_dir = g_app.config.static_dir_override.empty()
                                  ? (g_app.exe_dir + L"\\dist")
                                  : g_app.config.static_dir_override;
    if (!PathExists(backend_exe)) {
        error_out = L"\u672a\u627e\u5230\u968f\u5305\u540e\u53f0\u7a0b\u5e8f\uff1a" + backend_exe;
        return false;
    }
    if (!PathExists(static_dir + L"\\index.html")) {
        error_out = L"\u672a\u627e\u5230\u524d\u7aef\u9759\u6001\u8d44\u6e90\uff1a" + static_dir;
        return false;
    }

    std::wstring cache_dir = g_app.config.cache_dir.empty()
                                 ? (g_app.user_data_dir + L"\\database-cache")
                                 : g_app.config.cache_dir;
    std::wstring backend_data_dir = g_app.config.data_dir.empty()
                                        ? (g_app.user_data_dir + L"\\backend")
                                        : (g_app.config.data_dir + L"\\backend");
    EnsureDirectoryRecursive(cache_dir);
    EnsureDirectoryRecursive(backend_data_dir);

    std::wstring cmd = QuoteArg(backend_exe) +
                       L" --parent-pid " + std::to_wstring(GetCurrentProcessId()) +
                       L" --static-dir " + QuoteArg(static_dir) +
                       L" --app-dir " + QuoteArg(g_app.exe_dir) +
                       L" --cache-dir " + QuoteArg(cache_dir) +
                       L" --data-dir " + QuoteArg(backend_data_dir);
    if (g_app.config.demo) cmd += L" --demo";

    SECURITY_ATTRIBUTES sa{};
    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;

    HANDLE stdout_read = nullptr, stdout_write = nullptr;
    HANDLE stderr_read = nullptr, stderr_write = nullptr;
    if (!CreatePipe(&stdout_read, &stdout_write, &sa, 0) ||
        !CreatePipe(&stderr_read, &stderr_write, &sa, 0)) {
        error_out = L"\u521b\u5efa\u540e\u53f0\u901a\u4fe1\u7ba1\u9053\u5931\u8d25\u3002";
        return false;
    }
    SetHandleInformation(stdout_read, HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(stderr_read, HANDLE_FLAG_INHERIT, 0);

    g_app.job_handle = CreateJobObjectW(nullptr, nullptr);
    if (g_app.job_handle) {
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION info{};
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
        SetInformationJobObject(g_app.job_handle, JobObjectExtendedLimitInformation, &info, sizeof(info));
    }

    STARTUPINFOW si{};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;
    si.hStdInput = INVALID_HANDLE_VALUE;
    si.hStdOutput = stdout_write;
    si.hStdError = stderr_write;

    PROCESS_INFORMATION pi{};
    std::wstring backend_cwd = backend_exe.substr(0, backend_exe.find_last_of(L"\\/"));
    std::vector<wchar_t> mutable_cmd(cmd.begin(), cmd.end());
    mutable_cmd.push_back(L'\0');

    BOOL ok = CreateProcessW(
        nullptr, mutable_cmd.data(), nullptr, nullptr, TRUE,
        CREATE_NO_WINDOW | CREATE_SUSPENDED,
        nullptr, backend_cwd.c_str(), &si, &pi);

    CloseHandle(stdout_write);
    CloseHandle(stderr_write);

    if (!ok) {
        CloseHandle(stdout_read);
        CloseHandle(stderr_read);
        error_out = L"\u542f\u52a8\u5e76\u53d1\u540e\u53f0\u5931\u8d25\uff0c\u9519\u8bef\u7801\uff1a" + std::to_wstring(GetLastError());
        return false;
    }

    if (g_app.job_handle) {
        AssignProcessToJobObject(g_app.job_handle, pi.hProcess);
    }
    ResumeThread(pi.hThread);
    CloseHandle(pi.hThread);
    g_app.backend_process = pi.hProcess;

    // 使用纯 Win32 线程排空 stderr 与读取首行握手包，彻底消除对 libwinpthread-1.dll 的任何依赖
    struct StderrDrainCtx {
        HANDLE pipe;
    };
    auto* err_ctx = new StderrDrainCtx{stderr_read};
    HANDLE err_thread = CreateThread(
        nullptr, 0,
        [](LPVOID param) -> DWORD {
            auto* ctx = static_cast<StderrDrainCtx*>(param);
            HANDLE pipe = ctx->pipe;
            delete ctx;
            char buf[1024];
            DWORD n = 0;
            while (ReadFile(pipe, buf, sizeof(buf) - 1, &n, nullptr) && n > 0) {
                buf[n] = '\0';
                WriteLog("BACKEND_ERR", std::string(buf, n));
            }
            CloseHandle(pipe);
            return 0;
        },
        err_ctx, 0, nullptr);
    if (err_thread) {
        CloseHandle(err_thread);
    } else {
        delete err_ctx;
        CloseHandle(stderr_read);
    }

    struct HandshakeCtx {
        HANDLE pipe;
        HANDLE ready_event;
        Win32Mutex line_mutex;
        std::string line;
        std::atomic<bool> got_line{false};
        std::atomic<int> ref_count{2};

        void Release() {
            if (ref_count.fetch_sub(1) == 1) {
                if (ready_event) CloseHandle(ready_event);
                delete this;
            }
        }
    };

    auto* hs_ctx = new HandshakeCtx();
    hs_ctx->pipe = stdout_read;
    hs_ctx->ready_event = CreateEventW(nullptr, TRUE, FALSE, nullptr);

    HANDLE reader_thread = CreateThread(
        nullptr, 0,
        [](LPVOID param) -> DWORD {
            auto* ctx = static_cast<HandshakeCtx*>(param);
            char ch = 0;
            DWORD n = 0;
            std::string local_line;
            while (ReadFile(ctx->pipe, &ch, 1, &n, nullptr) && n == 1) {
                if (ch == '\n') {
                    {
                        Win32LockGuard guard(ctx->line_mutex);
                        ctx->line = std::move(local_line);
                    }
                    ctx->got_line.store(true);
                    if (ctx->ready_event) SetEvent(ctx->ready_event);
                    break;
                }
                if (ch != '\r' && local_line.size() < 8192) {
                    local_line.push_back(ch);
                }
            }
            // 继续排空后续 stdout 防止子进程背压阻塞
            char drain[512];
            while (ReadFile(ctx->pipe, drain, sizeof(drain), &n, nullptr) && n > 0) {}
            CloseHandle(ctx->pipe);
            ctx->Release();
            return 0;
        },
        hs_ctx, 0, nullptr);

    if (!reader_thread) {
        CloseHandle(stdout_read);
        hs_ctx->Release();
        hs_ctx->Release();
        TerminateProcess(g_app.backend_process, 1);
        error_out = L"\u521b\u5efa\u540e\u53f0\u63e1\u624b\u76d1\u542c\u7ebf\u7a0b\u5931\u8d25\u3002";
        return false;
    }

    const ULONGLONG deadline = GetTickCount64() + 15000;
    while (!hs_ctx->got_line.load() && GetTickCount64() < deadline) {
        HANDLE waits[2] = {hs_ctx->ready_event, g_app.backend_process};
        DWORD wr = WaitForMultipleObjects(hs_ctx->ready_event ? 2 : 1,
                                          hs_ctx->ready_event ? waits : &g_app.backend_process,
                                          FALSE, 40);
        if (hs_ctx->got_line.load()) break;
        if ((hs_ctx->ready_event && wr == WAIT_OBJECT_0 + 1) || (!hs_ctx->ready_event && wr == WAIT_OBJECT_0)) {
            break;
        }
    }

    if (!hs_ctx->got_line.load()) {
        TerminateProcess(g_app.backend_process, 1);
        WaitForSingleObject(reader_thread, 3000);
        CloseHandle(reader_thread);
        hs_ctx->Release();
        error_out = L"\u7b49\u5f85\u540e\u53f0\u5e76\u53d1\u670d\u52a1\u542f\u52a8\u63e1\u624b\u8d85\u65f6\u3002";
        return false;
    }

    std::string handshake_line;
    {
        Win32LockGuard guard(hs_ctx->line_mutex);
        handshake_line = hs_ctx->line;
    }
    CloseHandle(reader_thread);
    hs_ctx->Release();

    int port = 0;
    std::string token, boot_code;
    if (!ExtractJsonInt(handshake_line, "port", port) || port <= 0 ||
        !ExtractJsonString(handshake_line, "token", token) ||
        !ExtractJsonString(handshake_line, "boot_code", boot_code)) {
        error_out = L"\u540e\u53f0\u63e1\u624b\u6570\u636e\u683c\u5f0f\u5f02\u5e38\u3002";
        return false;
    }

    g_app.backend_port = port;
    g_app.backend_token = std::move(token);
    g_app.boot_code = std::move(boot_code);
    WriteLog("INFO", "Backend ready on port " + std::to_string(port));
    return true;
}

void HandleWebMessage(const std::string& raw_json) {
    std::string op;
    if (!ExtractJsonString(raw_json, "op", op)) return;
    int req_id = 0;
    ExtractJsonInt(raw_json, "id", req_id);

    if (op == "logError") {
        std::string msg;
        if (ExtractJsonString(raw_json, "message", msg) && !msg.empty()) {
            WriteLog("RENDERER_ERR", msg);
        }
        return;
    }

    if (op == "setTheme") {
        bool dark = false;
        if (ExtractJsonBool(raw_json, "dark", dark) && g_app.hwnd) {
            ApplyTitlebarTheme(g_app.hwnd, dark);
        }
        return;
    }

    if (op == "windowAction") {
        std::string action;
        if (ExtractJsonString(raw_json, "action", action) && g_app.hwnd) {
            if (action == "minimize") ShowWindow(g_app.hwnd, SW_MINIMIZE);
            else if (action == "toggleMaximize") {
                ShowWindow(g_app.hwnd, IsZoomed(g_app.hwnd) ? SW_RESTORE : SW_MAXIMIZE);
            } else if (action == "close") {
                PostMessageW(g_app.hwnd, WM_CLOSE, 0, 0);
            }
        }
        return;
    }

    if (op == "reloadApp") {
        if (g_app.webview) {
            g_app.webview->Reload();
        }
        return;
    }

    if (op == "quitForUpdate") {
        std::string script_utf8;
        if (ExtractJsonString(raw_json, "scriptPath", script_utf8) && !script_utf8.empty()) {
            std::wstring wscript = Utf8ToWide(script_utf8);
            // 仅允许执行本程序隔离数据目录下的 .ps1 更新脚本，禁止目录穿越
            wchar_t full_script[32768];
            wchar_t full_data[32768];
            DWORD n_s = GetFullPathNameW(wscript.c_str(), static_cast<DWORD>(std::size(full_script)), full_script, nullptr);
            DWORD n_d = GetFullPathNameW(g_app.user_data_dir.c_str(), static_cast<DWORD>(std::size(full_data)), full_data, nullptr);
            if (n_s > 0 && n_d > 0) {
                std::wstring norm_script(full_script, n_s);
                std::wstring norm_data(full_data, n_d);
                if (!norm_data.empty() && norm_data.back() != L'\\') norm_data.push_back(L'\\');
                const bool in_data_dir =
                    norm_script.size() > norm_data.size() &&
                    _wcsnicmp(norm_script.c_str(), norm_data.c_str(), norm_data.size()) == 0;
                const bool is_ps1 =
                    norm_script.size() > 4 &&
                    _wcsicmp(norm_script.c_str() + norm_script.size() - 4, L".ps1") == 0;
                if (in_data_dir && is_ps1 && PathExists(norm_script)) {
                    g_app.pending_update_script = norm_script;
                    WriteLog("INFO", "Accepted host-managed upgrade script: " + WideToUtf8(norm_script));
                } else {
                    WriteLog("ERROR", "Rejected untrusted upgrade script path");
                }
            }
        }
        WriteLog("INFO", "Quitting native host for full package upgrade");
        if (g_app.hwnd) {
            PostMessageW(g_app.hwnd, WM_CLOSE, 0, 0);
        }
        return;
    }

    if (op == "pickDirectory") {
        std::string default_path;
        ExtractJsonString(raw_json, "defaultPath", default_path);
        std::wstring picked = PickDirectoryNative(g_app.hwnd, Utf8ToWide(default_path));
        if (picked.empty()) {
            ReplyToFrontend(req_id, "null");
        } else {
            ReplyToFrontend(req_id, "\"" + JsonEscape(WideToUtf8(picked)) + "\"");
        }
        return;
    }

    if (op == "openPath") {
        std::string target;
        ExtractJsonString(raw_json, "path", target);
        std::wstring wtarget = Utf8ToWide(target);
        bool ok = false;
        if (!wtarget.empty() && PathExists(wtarget)) {
            HINSTANCE res = ShellExecuteW(g_app.hwnd, L"open", wtarget.c_str(), nullptr, nullptr, SW_SHOWNORMAL);
            ok = reinterpret_cast<INT_PTR>(res) > 32;
        }
        ReplyToFrontend(req_id, ok ? "true" : "false");
        return;
    }

    if (op == "openExternal") {
        std::string url;
        ExtractJsonString(raw_json, "url", url);
        if (url.rfind("https://", 0) == 0 || url.rfind("http://", 0) == 0) {
            std::wstring wurl = Utf8ToWide(url);
            ShellExecuteW(g_app.hwnd, L"open", wurl.c_str(), nullptr, nullptr, SW_SHOWNORMAL);
        }
        ReplyToFrontend(req_id, "true");
        return;
    }

    if (op == "selftestDone" && g_app.config.self_test && !g_app.selftest_finished) {
        g_app.selftest_finished = true;
        bool ok = false;
        ExtractJsonBool(raw_json, "ok", ok);
        std::string report_json;
        ExtractJsonString(raw_json, "report", report_json);
        if (report_json.empty()) report_json = raw_json;
        g_app.exit_code = ok ? 0 : 1;

        auto finish = [report_json]() {
            WriteStdoutLine(report_json);
            if (g_app.hwnd) PostMessageW(g_app.hwnd, WM_CLOSE, 0, 0);
        };

        if (ok && !g_app.config.screenshot_path.empty() && g_app.webview) {
            IStream* stream = nullptr;
            HRESULT hr = SHCreateStreamOnFileEx(
                g_app.config.screenshot_path.c_str(),
                STGM_CREATE | STGM_WRITE | STGM_SHARE_DENY_WRITE,
                FILE_ATTRIBUTE_NORMAL, TRUE, nullptr, &stream);
            if (SUCCEEDED(hr) && stream) {
                auto* cb = new ComCallback<ICoreWebView2CapturePreviewCompletedHandler, HRESULT>(
                    [stream, finish](HRESULT capture_hr) -> HRESULT {
                        stream->Commit(STGC_DEFAULT);
                        stream->Release();
                        if (FAILED(capture_hr)) g_app.exit_code = 1;
                        finish();
                        return S_OK;
                    });
                g_app.webview->CapturePreview(COREWEBVIEW2_CAPTURE_PREVIEW_IMAGE_FORMAT_PNG, stream, cb);
                cb->Release();
                return;
            }
        }
        finish();
    }
}

std::wstring BuildInitScript() {
    // 向页面文档首帧前注入最小原生桥（不泄露任何后端令牌）
    std::string script = R"JS(
(() => {
  if (window.__ARCHIVE_V2_WEBVIEW2__) return;
  let seq = 1;
  const pending = new Map();
  window.__archiveV2Reply = (id, value) => {
    const resolver = pending.get(id);
    if (resolver) { pending.delete(id); resolver(value); }
  };
  const callHost = (op, payload) => new Promise(resolve => {
    const id = seq++;
    pending.set(id, resolve);
    window.chrome.webview.postMessage(JSON.stringify({ op, id, ...payload }));
  });
  window.__ARCHIVE_V2_WEBVIEW2__ = {
    pickDirectory: defaultPath => callHost('pickDirectory', { defaultPath: defaultPath || '' }),
    openPath: path => callHost('openPath', { path: path || '' }),
    openExternal: url => callHost('openExternal', { url: url || '' }).then(() => undefined),
    setTheme: dark => window.chrome.webview.postMessage(JSON.stringify({ op: 'setTheme', dark: !!dark })),
    windowAction: action => window.chrome.webview.postMessage(JSON.stringify({ op: 'windowAction', action })),
    reloadApp: () => window.chrome.webview.postMessage(JSON.stringify({ op: 'reloadApp' })),
    quitForUpdate: scriptPath => window.chrome.webview.postMessage(JSON.stringify({ op: 'quitForUpdate', scriptPath: scriptPath || '' })),
    supportsHostManagedUpdate: true,
  };
  window.addEventListener('error', e => {
    try {
      window.chrome.webview.postMessage(JSON.stringify({ op: 'logError', message: String(e.message || e.error || 'window_error') }));
    } catch {}
  });
  window.addEventListener('unhandledrejection', e => {
    try {
      window.chrome.webview.postMessage(JSON.stringify({ op: 'logError', message: 'unhandledrejection: ' + String(e.reason || '') }));
    } catch {}
  });
})();
)JS";

    if (g_app.config.self_test) {
        // 自检模式：自动驱动 welcome -> moments -> chat -> overview 四视图与原生 PNG 二进制流校验
        script += R"JS(
(() => {
  const errors = [];
  window.addEventListener('error', e => errors.push(String(e.message || e.error || 'error')));
  window.addEventListener('unhandledrejection', e => errors.push(String(e.reason || 'rejection')));
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const waitFor = async (predicate, timeoutMs, label) => {
    const end = Date.now() + timeoutMs;
    while (Date.now() < end) {
      try { const v = predicate(); if (v) return v; } catch {}
      await sleep(120);
    }
    throw new Error('timeout:' + label);
  };
  window.addEventListener('load', async () => {
    const views = [];
    try {
      const enterBtn = await waitFor(() => {
        const btns = [...document.querySelectorAll('button')];
        return btns.find(b => b.textContent && b.textContent.includes('进入归档工作台') && !b.disabled);
      }, 15000, 'welcome_enter_button');
      views.push('welcome');
      enterBtn.click();

      await waitFor(() => {
        const root = document.getElementById('root');
        const imgs = [...document.querySelectorAll('img')].filter(i => i.src && i.src.includes('/api/binary/'));
        return root && root.innerHTML.length > 2000 && imgs.some(i => i.complete && i.naturalWidth > 0);
      }, 20000, 'moments_view_and_png');
      views.push('moments');

      const chatBtn = await waitFor(() => document.querySelector('button[aria-label="聊天记录"]'), 8000, 'chat_nav');
      chatBtn.click();
      await waitFor(() => {
        const text = document.body.innerText || '';
        return (text.includes('合成') && document.querySelectorAll('article').length > 0) ||
               text.includes('条消息');
      }, 15000, 'chat_view');
      await sleep(300);
      views.push('chat');

      const ovBtn = await waitFor(() => document.querySelector('button[aria-label="数据概览"]'), 8000, 'overview_nav');
      ovBtn.click();
      await waitFor(() => {
        const text = document.body.innerText || '';
        return text.includes('朋友圈') && text.includes('聊天') && document.getElementById('root').innerHTML.length > 2000;
      }, 15000, 'overview_view');
      views.push('overview');

      const momBtn = document.querySelector('button[aria-label="朋友圈"]');
      if (momBtn) { momBtn.click(); await sleep(500); }

      const rootLen = (document.getElementById('root') || {}).innerHTML?.length || 0;
      const report = {
        ok: errors.length === 0 && rootLen > 1000,
        host: 'webview2-native',
        demo: true,
        views_verified: views,
        title: document.title,
        root_len: rootLen,
        errors,
      };
      window.chrome.webview.postMessage(JSON.stringify({
        op: 'selftestDone',
        ok: report.ok,
        report: JSON.stringify(report),
      }));
    } catch (err) {
      const report = { ok: false, host: 'webview2-native', views_verified: views, error: String(err), errors };
      window.chrome.webview.postMessage(JSON.stringify({
        op: 'selftestDone',
        ok: false,
        report: JSON.stringify(report),
      }));
    }
  });
})();
)JS";
    }
    return Utf8ToWide(script);
}

void ResizeWebView() {
    if (!g_app.controller || !g_app.hwnd) return;
    RECT bounds{};
    GetClientRect(g_app.hwnd, &bounds);
    g_app.controller->put_Bounds(bounds);
}

void ApplyControllerBackgroundColor(ICoreWebView2Controller* ctrl, bool dark) {
    if (!ctrl) return;
    ICoreWebView2Controller2* ctrl2 = nullptr;
    if (SUCCEEDED(ctrl->QueryInterface(IID_ICoreWebView2Controller2, reinterpret_cast<void**>(&ctrl2))) && ctrl2) {
        COREWEBVIEW2_COLOR bg = dark ? COREWEBVIEW2_COLOR{255, 18, 19, 22} : COREWEBVIEW2_COLOR{255, 247, 247, 248};
        ctrl2->put_DefaultBackgroundColor(bg);
        ctrl2->Release();
    }
}

void InitWebView2() {
    WriteLog("INFO", "InitWebView2 start");
    std::wstring loader_path = g_app.exe_dir + L"\\WebView2Loader.dll";
    g_app.loader_dll = LoadLibraryW(loader_path.c_str());
    if (!g_app.loader_dll) {
        g_app.loader_dll = LoadLibraryW(L"WebView2Loader.dll");
    }
    if (!g_app.loader_dll) {
        ShowFriendlyError(kAppTitle, L"\u7f3a\u5c11\u5b98\u65b9 WebView2Loader.dll\uff0c\u8bf7\u91cd\u65b0\u89e3\u538b\u5b8c\u6574\u7a0b\u5e8f\u5305\u3002");
        g_app.exit_code = 1;
        PostMessageW(g_app.hwnd, WM_CLOSE, 0, 0);
        return;
    }

    auto raw_proc = reinterpret_cast<void*>(
        GetProcAddress(g_app.loader_dll, "CreateCoreWebView2EnvironmentWithOptions"));
    auto create_env = reinterpret_cast<CreateWebView2EnvFn>(raw_proc);
    if (!create_env) {
        ShowFriendlyError(kAppTitle, L"WebView2Loader.dll \u63a5\u53e3\u5f02\u5e38\u3002");
        g_app.exit_code = 1;
        PostMessageW(g_app.hwnd, WM_CLOSE, 0, 0);
        return;
    }

    std::wstring wv_user_data = g_app.user_data_dir + L"\\webview2-profile";
    EnsureDirectoryRecursive(wv_user_data);

    auto* env_cb = new ComCallback<ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler, HRESULT, ICoreWebView2Environment*>(
        [](HRESULT hr, ICoreWebView2Environment* env) -> HRESULT {
            WriteLog("INFO", "WebView2 environment callback hr=" + std::to_string(static_cast<long>(hr)));
            if (FAILED(hr) || !env) {
                ShowFriendlyError(
                    kAppTitle,
                    L"\u672a\u68c0\u6d4b\u5230 Microsoft Edge WebView2 \u8fd0\u884c\u65f6\u3002\n"
                    L"\u8bf7\u5b89\u88c5\u5fae\u8f6f\u5b98\u65b9 Edge WebView2 Runtime\uff0c\u6216\u6539\u7528\u72ec\u7acb\u4fbf\u643a\u7248\u3002");
                g_app.exit_code = 1;
                PostMessageW(g_app.hwnd, WM_CLOSE, 0, 0);
                return S_OK;
            }
            g_app.env = env;
            env->AddRef();

            auto* ctrl_cb = new ComCallback<ICoreWebView2CreateCoreWebView2ControllerCompletedHandler, HRESULT, ICoreWebView2Controller*>(
                [](HRESULT ctrl_hr, ICoreWebView2Controller* ctrl) -> HRESULT {
                    WriteLog("INFO", "WebView2 controller callback hr=" + std::to_string(static_cast<long>(ctrl_hr)));
                    if (FAILED(ctrl_hr) || !ctrl) {
                        ShowFriendlyError(kAppTitle, L"\u521d\u59cb\u5316 WebView2 \u7a97\u53e3\u63a7\u5236\u5668\u5931\u8d25\u3002");
                        g_app.exit_code = 1;
                        PostMessageW(g_app.hwnd, WM_CLOSE, 0, 0);
                        return S_OK;
                    }
                    g_app.controller = ctrl;
                    ctrl->AddRef();
                    ctrl->get_CoreWebView2(&g_app.webview);

                    // 显式开启 WebView2 合成层可见性、同步主题底色并设置完整客户区 Bounds（根治隐藏创建白屏）
                    ApplyControllerBackgroundColor(ctrl, SystemPrefersDarkTheme());
                    ctrl->put_IsVisible(TRUE);
                    ResizeWebView();

                    RECT bounds{};
                    GetClientRect(g_app.hwnd, &bounds);
                    WriteLog("INFO", "Controller visible=TRUE bounds=" +
                             std::to_string(bounds.right - bounds.left) + "x" +
                             std::to_string(bounds.bottom - bounds.top));

                    if (g_app.webview) {
                        ICoreWebView2Settings* settings = nullptr;
                        if (SUCCEEDED(g_app.webview->get_Settings(&settings)) && settings) {
                            settings->put_IsStatusBarEnabled(FALSE);
                            settings->put_AreDefaultContextMenusEnabled(TRUE);
                            settings->put_AreDevToolsEnabled(TRUE);
                            settings->put_IsZoomControlEnabled(FALSE);
                            settings->Release();
                        }

                        // 记录导航结果与渲染进程异常，便于真机排查
                        EventRegistrationToken nav_done_token{};
                        auto* nav_done_cb = new ComCallback<ICoreWebView2NavigationCompletedEventHandler, ICoreWebView2*, ICoreWebView2NavigationCompletedEventArgs*>(
                            [](ICoreWebView2*, ICoreWebView2NavigationCompletedEventArgs* args) -> HRESULT {
                                BOOL ok = FALSE;
                                COREWEBVIEW2_WEB_ERROR_STATUS status = COREWEBVIEW2_WEB_ERROR_STATUS_UNKNOWN;
                                args->get_IsSuccess(&ok);
                                args->get_WebErrorStatus(&status);
                                WriteLog(ok ? "INFO" : "ERROR",
                                         "NavigationCompleted ok=" + std::string(ok ? "true" : "false") +
                                         " webErrorStatus=" + std::to_string(static_cast<int>(status)));
                                if (g_app.controller) {
                                    g_app.controller->put_IsVisible(TRUE);
                                    ResizeWebView();
                                }
                                return S_OK;
                            });
                        g_app.webview->add_NavigationCompleted(nav_done_cb, &nav_done_token);
                        nav_done_cb->Release();

                        EventRegistrationToken crash_token{};
                        auto* crash_cb = new ComCallback<ICoreWebView2ProcessFailedEventHandler, ICoreWebView2*, ICoreWebView2ProcessFailedEventArgs*>(
                            [](ICoreWebView2*, ICoreWebView2ProcessFailedEventArgs* args) -> HRESULT {
                                COREWEBVIEW2_PROCESS_FAILED_KIND kind = COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED;
                                args->get_ProcessFailedKind(&kind);
                                WriteLog("ERROR", "WebView2 ProcessFailed kind=" + std::to_string(static_cast<int>(kind)));
                                return S_OK;
                            });
                        g_app.webview->add_ProcessFailed(crash_cb, &crash_token);
                        crash_cb->Release();

                        // 绑定 WebMessage 接收器处理前端原生桥调用
                        EventRegistrationToken msg_token{};
                        auto* msg_cb = new ComCallback<ICoreWebView2WebMessageReceivedEventHandler, ICoreWebView2*, ICoreWebView2WebMessageReceivedEventArgs*>(
                            [](ICoreWebView2*, ICoreWebView2WebMessageReceivedEventArgs* args) -> HRESULT {
                                LPWSTR raw = nullptr;
                                if (SUCCEEDED(args->TryGetWebMessageAsString(&raw)) && raw) {
                                    HandleWebMessage(WideToUtf8(raw));
                                    CoTaskMemFree(raw);
                                }
                                return S_OK;
                            });
                        g_app.webview->add_WebMessageReceived(msg_cb, &msg_token);
                        msg_cb->Release();

                        // 拦截外部新窗口跳转，仅允许安全 http/https 交由系统浏览器打开
                        EventRegistrationToken nw_token{};
                        auto* nw_cb = new ComCallback<ICoreWebView2NewWindowRequestedEventHandler, ICoreWebView2*, ICoreWebView2NewWindowRequestedEventArgs*>(
                            [](ICoreWebView2*, ICoreWebView2NewWindowRequestedEventArgs* args) -> HRESULT {
                                args->put_Handled(TRUE);
                                LPWSTR uri = nullptr;
                                if (SUCCEEDED(args->get_Uri(&uri)) && uri) {
                                    std::wstring wuri(uri);
                                    CoTaskMemFree(uri);
                                    if (wuri.rfind(L"https://", 0) == 0 || wuri.rfind(L"http://", 0) == 0) {
                                        ShellExecuteW(g_app.hwnd, L"open", wuri.c_str(), nullptr, nullptr, SW_SHOWNORMAL);
                                    }
                                }
                                return S_OK;
                            });
                        g_app.webview->add_NewWindowRequested(nw_cb, &nw_token);
                        nw_cb->Release();

                        // 在首帧文档创建前注入原生宿主桥，再导航至一次性 boot 入口换取 HttpOnly Cookie
                        std::wstring init_script = BuildInitScript();
                        auto* nav_cb = new ComCallback<ICoreWebView2AddScriptToExecuteOnDocumentCreatedCompletedHandler, HRESULT, PCWSTR>(
                            [](HRESULT script_hr, PCWSTR) -> HRESULT {
                                WriteLog("INFO", "InitScript registered hr=" + std::to_string(static_cast<long>(script_hr)));
                                std::wstring boot_url = L"http://127.0.0.1:" + std::to_wstring(g_app.backend_port) +
                                                        L"/?boot=" + Utf8ToWide(g_app.boot_code);
                                HRESULT nav_hr = g_app.webview->Navigate(boot_url.c_str());
                                WriteLog("INFO", "Navigate invoked hr=" + std::to_string(static_cast<long>(nav_hr)));
                                if (g_app.controller) {
                                    g_app.controller->put_IsVisible(TRUE);
                                    ResizeWebView();
                                    if (!g_app.config.self_test) {
                                        g_app.controller->MoveFocus(COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC);
                                    }
                                }
                                return S_OK;
                            });
                        g_app.webview->AddScriptToExecuteOnDocumentCreated(init_script.c_str(), nav_cb);
                        nav_cb->Release();
                    }
                    return S_OK;
                });

            env->CreateCoreWebView2Controller(g_app.hwnd, ctrl_cb);
            ctrl_cb->Release();
            return S_OK;
        });

    HRESULT hr = create_env(nullptr, wv_user_data.c_str(), nullptr, env_cb);
    env_cb->Release();
    if (FAILED(hr)) {
        ShowFriendlyError(kAppTitle, L"\u521b\u5efa WebView2 \u73af\u5883\u5931\u8d25\u3002");
        g_app.exit_code = 1;
        PostMessageW(g_app.hwnd, WM_CLOSE, 0, 0);
    }
}

LRESULT CALLBACK WindowProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    switch (msg) {
        case WM_SIZE:
            ResizeWebView();
            return 0;
        case WM_SHOWWINDOW:
            if (g_app.controller) {
                g_app.controller->put_IsVisible(wParam ? TRUE : FALSE);
                if (wParam) ResizeWebView();
            }
            return DefWindowProcW(hwnd, msg, wParam, lParam);
        case WM_SETFOCUS:
            if (g_app.controller) {
                g_app.controller->MoveFocus(COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC);
            }
            return 0;
        case WM_DPICHANGED: {
            const auto* suggested = reinterpret_cast<const RECT*>(lParam);
            if (suggested) {
                SetWindowPos(hwnd, nullptr, suggested->left, suggested->top,
                             suggested->right - suggested->left,
                             suggested->bottom - suggested->top,
                             SWP_NOZORDER | SWP_NOACTIVATE);
                ResizeWebView();
            }
            return 0;
        }
        case WM_GETMINMAXINFO: {
            auto* mmi = reinterpret_cast<MINMAXINFO*>(lParam);
            UINT dpi = GetDpiForWindow(hwnd);
            if (!dpi) dpi = 96;
            mmi->ptMinTrackSize.x = MulDiv(960, static_cast<int>(dpi), 96);
            mmi->ptMinTrackSize.y = MulDiv(640, static_cast<int>(dpi), 96);
            return 0;
        }
        case WM_TIMER:
            if (wParam == kSelfTestTimerId && g_app.config.self_test && !g_app.selftest_finished) {
                g_app.selftest_finished = true;
                g_app.exit_code = 1;
                WriteStdoutLine("{\"ok\":false,\"host\":\"webview2-native\",\"error\":\"selftest_timeout\"}");
                PostMessageW(hwnd, WM_CLOSE, 0, 0);
            }
            return 0;
        case WM_DESTROY:
            KillTimer(hwnd, kSelfTestTimerId);
            if (g_app.controller) { g_app.controller->Close(); g_app.controller->Release(); g_app.controller = nullptr; }
            if (g_app.webview) { g_app.webview->Release(); g_app.webview = nullptr; }
            if (g_app.env) { g_app.env->Release(); g_app.env = nullptr; }
            PostQuitMessage(g_app.exit_code);
            return 0;
        default:
            return DefWindowProcW(hwnd, msg, wParam, lParam);
    }
}

void ParseCliArgs() {
    int argc = 0;
    LPWSTR* argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (!argv) return;
    for (int i = 1; i < argc; ++i) {
        std::wstring arg = argv[i];
        auto next_val = [&]() -> std::wstring {
            return (i + 1 < argc) ? std::wstring(argv[++i]) : std::wstring();
        };
        if (arg == L"--demo") g_app.config.demo = true;
        else if (arg == L"--self-test") g_app.config.self_test = true;
        else if (arg == L"--data-dir") g_app.config.data_dir = next_val();
        else if (arg == L"--cache-dir") g_app.config.cache_dir = next_val();
        else if (arg == L"--screenshot") g_app.config.screenshot_path = next_val();
        else if (arg == L"--backend") g_app.config.backend_override = next_val();
        else if (arg == L"--static-dir") g_app.config.static_dir_override = next_val();
    }
    LocalFree(argv);
}

} // namespace

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE, PWSTR, int) {
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);

    ParseCliArgs();
    g_app.exe_dir = GetExeDirectory();

    // 初始化隔离数据目录与运行日志
    if (!g_app.config.data_dir.empty()) {
        g_app.user_data_dir = g_app.config.data_dir;
    } else if (g_app.config.self_test) {
        wchar_t tmp[MAX_PATH];
        GetTempPathW(MAX_PATH, tmp);
        g_app.user_data_dir = std::wstring(tmp) + L"wechat-archive-v2-wv2-selftest-" + std::to_wstring(GetCurrentProcessId());
    } else {
        PWSTR appdata = nullptr;
        if (SUCCEEDED(SHGetKnownFolderPath(FOLDERID_RoamingAppData, 0, nullptr, &appdata)) && appdata) {
            g_app.user_data_dir = std::wstring(appdata) + L"\\" + kAppTitle +
                                  (g_app.config.demo ? L"\\desktop-v2-demo" : L"\\desktop-v2");
            CoTaskMemFree(appdata);
        } else {
            g_app.user_data_dir = g_app.exe_dir + L"\\data";
        }
    }
    EnsureDirectoryRecursive(g_app.user_data_dir);
    g_app.log_path = g_app.user_data_dir + L"\\native-runtime.log";

    // 单实例保护（自检模式跳过）
    HANDLE single_mutex = nullptr;
    if (!g_app.config.self_test) {
        single_mutex = CreateMutexW(nullptr, FALSE, kSingleInstanceMutex);
        if (single_mutex && GetLastError() == ERROR_ALREADY_EXISTS) {
            HWND existing = FindWindowW(kWindowClassName, nullptr);
            if (existing) {
                if (IsIconic(existing)) ShowWindow(existing, SW_RESTORE);
                SetForegroundWindow(existing);
            }
            CloseHandle(single_mutex);
            CoUninitialize();
            return 0;
        }
    }

    SetEnvironmentVariableW(L"PYTHONUTF8", L"1");
    SetEnvironmentVariableW(L"PYTHONIOENCODING", L"utf-8");
    SetEnvironmentVariableW(L"PYTHONDONTWRITEBYTECODE", L"1");

    std::wstring backend_error;
    if (!StartBackendServer(backend_error)) {
        ShowFriendlyError(kAppTitle, backend_error);
        if (single_mutex) CloseHandle(single_mutex);
        CoUninitialize();
        return 1;
    }

    WNDCLASSEXW wc{};
    wc.cbSize = sizeof(wc);
    wc.lpfnWndProc = WindowProc;
    wc.hInstance = hInstance;
    wc.lpszClassName = kWindowClassName;
    wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    wc.hIcon = LoadIconW(hInstance, L"IDI_APP_ICON");
    wc.hIconSm = wc.hIcon;
    bool initial_dark = SystemPrefersDarkTheme();
    wc.hbrBackground = CreateSolidBrush(initial_dark ? RGB(18, 19, 22) : RGB(247, 247, 248));
    RegisterClassExW(&wc);

    // 按主屏当前 DPI 换算 1280×840 逻辑尺寸，保证 125%/150%/200% 高分屏下视图比例与 Electron 一致
    HDC screen_dc = GetDC(nullptr);
    int dpi = screen_dc ? GetDeviceCaps(screen_dc, LOGPIXELSX) : 96;
    if (screen_dc) ReleaseDC(nullptr, screen_dc);
    if (dpi < 96) dpi = 96;

    RECT work_area{};
    SystemParametersInfoW(SPI_GETWORKAREA, 0, &work_area, 0);
    int work_w = std::max(960, static_cast<int>(work_area.right - work_area.left));
    int work_h = std::max(640, static_cast<int>(work_area.bottom - work_area.top));
    int width = std::min(MulDiv(1280, dpi, 96), MulDiv(work_w, 94, 100));
    int height = std::min(MulDiv(840, dpi, 96), MulDiv(work_h, 92, 100));
    int pos_x = g_app.config.self_test ? -3200 : work_area.left + std::max(0, (work_w - width) / 2);
    int pos_y = g_app.config.self_test ? -3200 : work_area.top + std::max(0, (work_h - height) / 2);

    std::wstring window_title = g_app.config.demo ? (std::wstring(kAppTitle) + L" \u00b7 \u6f14\u793a\u6a21\u5f0f") : kAppTitle;
    g_app.hwnd = CreateWindowExW(
        0, kWindowClassName, window_title.c_str(), WS_OVERLAPPEDWINDOW,
        pos_x, pos_y, width, height, nullptr, nullptr, hInstance, nullptr);

    if (!g_app.hwnd) {
        ShowFriendlyError(kAppTitle, L"\u521b\u5efa\u5e94\u7528\u4e3b\u7a97\u53e3\u5931\u8d25\u3002");
        if (g_app.job_handle) CloseHandle(g_app.job_handle);
        if (single_mutex) CloseHandle(single_mutex);
        CoUninitialize();
        return 1;
    }

    ApplyTitlebarTheme(g_app.hwnd, initial_dark);
    if (g_app.config.self_test) {
        // WebView2 CapturePreview 需要窗口处于逻辑可见态，移至屏外不打扰用户桌面
        ShowWindow(g_app.hwnd, SW_SHOWNOACTIVATE);
        SetTimer(g_app.hwnd, kSelfTestTimerId, kSelfTestTimeoutMs, nullptr);
    } else {
        // 必须在 CreateCoreWebView2Controller 之前显示主窗口，避免 WebView2 将初始 IsVisible 设为 FALSE 导致白屏
        ShowWindow(g_app.hwnd, SW_SHOW);
        UpdateWindow(g_app.hwnd);
    }

    InitWebView2();

    MSG msg{};
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }

    // 销毁 Job Object 自动优雅回收全部后台进程，并等待后台退出释放文件占用锁
    if (g_app.job_handle) { CloseHandle(g_app.job_handle); g_app.job_handle = nullptr; }
    if (g_app.backend_process) {
        WaitForSingleObject(g_app.backend_process, 3000);
        CloseHandle(g_app.backend_process);
        g_app.backend_process = nullptr;
    }
    if (g_app.loader_dll) { FreeLibrary(g_app.loader_dll); g_app.loader_dll = nullptr; }
    if (single_mutex) { CloseHandle(single_mutex); single_mutex = nullptr; }

    // 必须在释放后台进程、WebView2Loader.dll 与单实例互斥锁之后，由脱离 Job Object 的宿主独立拉起更新器脚本
    if (!g_app.pending_update_script.empty() && PathExists(g_app.pending_update_script)) {
        wchar_t sys_dir[MAX_PATH];
        UINT sys_len = GetSystemDirectoryW(sys_dir, MAX_PATH);
        std::wstring ps_exe = (sys_len > 0 && sys_len < MAX_PATH)
                                  ? (std::wstring(sys_dir, sys_len) + L"\\WindowsPowerShell\\v1.0\\powershell.exe")
                                  : L"powershell.exe";
        std::wstring cmd = QuoteArg(ps_exe) +
                           L" -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File " +
                           QuoteArg(g_app.pending_update_script);
        std::vector<wchar_t> mutable_cmd(cmd.begin(), cmd.end());
        mutable_cmd.push_back(L'\0');

        STARTUPINFOW si{};
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESHOWWINDOW;
        si.wShowWindow = SW_HIDE;
        PROCESS_INFORMATION pi{};
        // 严禁将 CREATE_NO_WINDOW 与 DETACHED_PROCESS 组合，否则 Windows PowerShell 5.1 会不执行脚本直接静默退出
        BOOL launched = CreateProcessW(
            nullptr, mutable_cmd.data(), nullptr, nullptr, FALSE,
            CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            nullptr, nullptr, &si, &pi);
        if (launched) {
            WriteLog("INFO", "Launched detached PowerShell updater pid=" + std::to_string(pi.dwProcessId));
            CloseHandle(pi.hThread);
            CloseHandle(pi.hProcess);
        } else {
            WriteLog("ERROR", "Failed to launch updater script, err=" + std::to_string(GetLastError()));
        }
    }

    CoUninitialize();
    return static_cast<int>(msg.wParam);
}
