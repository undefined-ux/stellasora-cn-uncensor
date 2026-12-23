#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod discovery;
mod download;
mod install;
mod job;
mod patch;
mod settings;
mod ui;

use gpui::TaskExt;
use gpui::{App, AppContext, Bounds, TitlebarOptions, WindowBounds, WindowOptions, px, size};
use gpui_component::{Root, Theme};

// GPUI embeds its own asInvoker manifest. Request UAC once before opening
// the window, preserving GPUI's DPI and common-controls settings.
fn ensure_admin() -> bool {
    use std::{
        env,
        os::windows::ffi::OsStrExt,
        ptr::{null, null_mut},
    };
    use windows_sys::{
        Win32::UI::{
            Shell::{IsUserAnAdmin, ShellExecuteW},
            WindowsAndMessaging::{MB_ICONERROR, MessageBoxW, SW_SHOWNORMAL},
        },
        core::w,
    };
    // SAFETY: All strings are NUL-terminated and valid throughout the calls.
    // Only relaunch this executable, never a path selected during discovery.
    unsafe {
        if IsUserAnAdmin() != 0 {
            return true;
        }
        if !env::args_os().any(|arg| arg == "--elevated")
            && let Ok(exe) = env::current_exe()
        {
            let path: Vec<_> = exe.as_os_str().encode_wide().chain([0]).collect();
            let result = ShellExecuteW(
                null_mut(),
                w!("runas"),
                path.as_ptr(),
                w!("--elevated"),
                null(),
                SW_SHOWNORMAL,
            );
            if result as isize > 32 {
                return false;
            }
        }
        MessageBoxW(
            null_mut(),
            w!("未获得管理员权限，助手已停止，未修改游戏文件。"),
            w!("星塔补丁助手"),
            MB_ICONERROR,
        );
    }
    false
}

fn main() {
    if !ensure_admin() {
        return;
    }
    gpui_platform::application()
        .with_assets(gpui_kit_assets::Assets)
        .run(|cx: &mut App| {
            gpui_component::init(cx);
            gpui_component::set_locale("zh-CN");
            let theme = Theme::global_mut(cx);
            theme.font_family = "Microsoft YaHei UI".into();
            theme.colors.primary = gpui::rgb(ui::ACCENT).into();
            theme.colors.primary_hover = gpui::rgb(0x414acb).into();
            theme.colors.primary_active = gpui::rgb(0x343ca8).into();
            theme.colors.primary_foreground = gpui::white();
            cx.on_window_closed(|cx, _| {
                if cx.windows().is_empty() {
                    cx.quit()
                }
            })
            .detach();
            let bounds = Bounds::centered(None, size(px(706.), px(602.)), cx);
            let options = WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(bounds)),
                window_min_size: Some(size(px(590.), px(460.))),
                titlebar: Some(TitlebarOptions {
                    title: Some("星塔补丁助手".into()),
                    ..Default::default()
                }),
                ..Default::default()
            };
            cx.open_window(options, |window, cx| {
                let app = cx.new(ui::Helper::new);
                let handle = app.downgrade();
                window.on_window_should_close(cx, move |_, cx| {
                    handle
                        .read_with(cx, |app, _| !app.writing())
                        .unwrap_or(true)
                });
                cx.activate(true);
                cx.new(|cx| Root::new(app, window, cx))
            })
            .detach_and_log_err(cx);
        });
}
