// 防止 Windows 发布版弹出控制台黑窗
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

fn main() {
    wxarchive_lib::run()
}
