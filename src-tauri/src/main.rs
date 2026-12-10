// 发布版在 Windows 上不额外弹出控制台窗口；此属性不可删除。
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

fn main() {
    dramatools_lib::run()
}
