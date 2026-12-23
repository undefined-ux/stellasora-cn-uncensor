use crate::{
    job::{Event, Job},
    patch::Patch,
    settings::{Concurrency, MAX_WORKERS},
};
use gpui::{Context, Div, FontWeight, PathPromptOptions, Window, div, prelude::*, px, rgb, white};
use gpui_component::{
    Disableable, Icon, IconName, Sizable,
    button::{Button, ButtonVariants},
    progress::Progress,
    slider::{Slider, SliderEvent, SliderState},
};
use std::{
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
};

pub const ACCENT: u32 = 0x5059df;
const INK: u32 = 0x182139;
const MUTED: u32 = 0x606b84;
const BORDER: u32 = 0xe1e5f0;

#[derive(Clone, Copy, Default, PartialEq)]
enum Phase {
    #[default]
    Idle,
    Search,
    Check,
    Download,
    Write,
}

pub struct Helper {
    concurrency: Concurrency,
    slider: gpui::Entity<SliderState>,
    save_failed: bool,
    phase: Phase,
    stop: Arc<AtomicBool>,
    candidates: Vec<PathBuf>,
    root: Option<PathBuf>,
    version: Option<(u64, String)>,
    patch: Option<Patch>,
    installed: Option<String>,
    pending: bool,
    ready: usize,
    message: String,
    error: bool,
    confirm: bool,
    paused: bool,
}

impl Helper {
    pub fn new(cx: &mut Context<Self>) -> Self {
        let concurrency = Concurrency::load();
        let slider = cx.new(|_| {
            SliderState::new()
                .min(1.)
                .max(MAX_WORKERS as f32)
                .step(1.)
                .default_value(concurrency.get() as f32)
        });
        cx.subscribe(&slider, |app, _, event: &SliderEvent, cx| {
            let (SliderEvent::Change(value) | SliderEvent::Release(value)) = event;
            app.concurrency.set(value.start().round() as usize);
            if matches!(event, SliderEvent::Release(_)) {
                app.save_failed = app.concurrency.save().is_err();
            }
            cx.notify();
        })
        .detach();
        let mut app = Self {
            concurrency,
            slider,
            save_failed: false,
            phase: Phase::Idle,
            stop: Arc::default(),
            candidates: Vec::new(),
            root: None,
            version: None,
            patch: None,
            installed: None,
            pending: false,
            ready: 0,
            message: String::new(),
            error: false,
            confirm: false,
            paused: false,
        };
        app.start(Job::Find, cx);
        app
    }

    pub fn writing(&self) -> bool {
        self.phase == Phase::Write
    }

    fn start(&mut self, job: Job, cx: &mut Context<Self>) {
        if self.phase != Phase::Idle {
            return;
        }
        self.confirm = false;
        self.error = false;
        self.paused = false;
        self.ready = 0;
        self.stop = Arc::default();
        if matches!(job, Job::Find | Job::Check(_)) {
            self.candidates.clear();
            self.root = None;
            self.version = None;
            self.patch = None;
            self.installed = None;
            self.pending = false;
        }
        let (phase, message) = match job {
            Job::Find => (Phase::Search, "正在检查各盘符的默认安装目录…"),
            Job::Check(_) => (Phase::Check, "正在读取游戏版本…"),
            Job::Install(..) => (Phase::Download, "正在核对本地资源…"),
            Job::Remove(_) => (Phase::Write, "正在移除补丁…"),
            Job::Recover(_) => (Phase::Write, "正在恢复上次写入…"),
        };
        self.phase = phase;
        self.message = message.into();
        cx.notify();
        let stop = self.stop.clone();
        let (tx, rx) = async_channel::unbounded();
        thread::spawn(move || job.run(&stop, tx));
        cx.spawn(async move |this, cx| {
            while let Ok(event) = rx.recv().await {
                let finished = matches!(event, Event::Finished(_));
                if this
                    .update(cx, |app, cx| {
                        app.receive(event);
                        cx.notify();
                    })
                    .is_err()
                    || finished
                {
                    return;
                }
            }
            let _ = this.update(cx, |app, cx| {
                app.phase = Phase::Idle;
                app.error = true;
                app.message = "操作意外中断，请重新检查。".into();
                cx.notify();
            });
        })
        .detach();
    }

    fn receive(&mut self, event: Event) {
        match event {
            Event::Candidates(paths) => self.candidates = paths,
            Event::Selected(dir) => {
                self.root = Some(dir);
                self.phase = Phase::Check;
            }
            Event::Version(cn, client) => self.version = Some((cn, client)),
            Event::Status(installed, pending) => {
                self.installed = installed;
                self.pending = pending;
            }
            Event::Patch(patch) => self.patch = Some(patch),
            Event::Message(text) => self.message = text,
            Event::Progress(n) => self.ready = self.ready.max(n),
            Event::Writing => {
                self.phase = Phase::Write;
                self.paused = false;
            }
            Event::Finished(result) => {
                let phase = self.phase;
                self.phase = Phase::Idle;
                self.paused &= phase == Phase::Download;
                self.message = match result {
                    Ok(s) => s,
                    Err(_) if phase == Phase::Check && self.stop.load(Ordering::Relaxed) => {
                        "已取消检查。".into()
                    }
                    Err(_) if self.paused => "已暂停，继续安装时会复用已校验的资源。".into(),
                    Err(e) => {
                        self.error = true;
                        format!("{e:#}")
                    }
                };
            }
        }
    }

    fn browse(&mut self, cx: &mut Context<Self>) {
        let answer = cx.prompt_for_paths(PathPromptOptions {
            files: false,
            directories: true,
            multiple: false,
            prompt: Some("选择包含 xtlr.exe 的文件夹".into()),
        });
        cx.spawn(async move |this, cx| {
            let result = answer.await;
            let _ = this.update(cx, |app, cx| match result {
                Ok(Ok(Some(mut paths))) if !paths.is_empty() => {
                    app.start(Job::Check(paths.remove(0)), cx)
                }
                Ok(Err(e)) => {
                    app.message = e.to_string();
                    app.error = true;
                    cx.notify();
                }
                _ => (),
            });
        })
        .detach();
    }

    fn location(&self, cx: &mut Context<Self>) -> Div {
        let busy = self.phase != Phase::Idle;
        let path = self
            .root
            .as_ref()
            .map(|p| p.display().to_string())
            .unwrap_or_else(|| {
                if busy {
                    "正在查找 xtlr.exe".into()
                } else {
                    "请选择包含 xtlr.exe 的目录".into()
                }
            });
        let mut panel = card().child(
            row()
                .justify_between()
                .child(
                    row()
                        .child(Icon::new(IconName::FolderOpen).text_color(rgb(ACCENT)))
                        .child(title("游戏目录")),
                )
                .child(
                    row()
                        .child(
                            Button::new("find")
                                .ghost()
                                .small()
                                .label("重新查找")
                                .disabled(busy)
                                .on_click(cx.listener(|app, _, _, cx| app.start(Job::Find, cx))),
                        )
                        .child(
                            Button::new("browse")
                                .small()
                                .label("手动选择")
                                .disabled(busy)
                                .on_click(cx.listener(|app, _, _, cx| app.browse(cx))),
                        ),
                ),
        );
        if self.candidates.is_empty() {
            panel = panel.child(div().text_color(rgb(MUTED)).child(path));
        } else {
            panel = panel.child(div().text_color(rgb(ACCENT)).child(self.message.clone()));
            for (i, path) in self.candidates.iter().enumerate() {
                let path = path.clone();
                panel = panel.child(
                    row()
                        .py_2()
                        .border_t_1()
                        .border_color(rgb(BORDER))
                        .child(div().flex_1().min_w_0().child(path.display().to_string()))
                        .child(
                            Button::new(("choose", i))
                                .label("选择此目录")
                                .small()
                                .on_click(cx.listener(move |app, _, _, cx| {
                                    app.start(Job::Check(path.clone()), cx)
                                })),
                        ),
                );
            }
        }
        panel
    }

    fn adjust(&mut self, n: usize, window: &mut Window, cx: &mut Context<Self>) {
        self.concurrency.set(n);
        self.slider.update(cx, |state, cx| {
            state.set_value(self.concurrency.get() as f32, window, cx)
        });
        self.save_failed = self.concurrency.save().is_err();
        cx.notify();
    }

    fn concurrency_control(&self, cx: &mut Context<Self>) -> Div {
        let n = self.concurrency.get();
        row()
            .pt_3()
            .border_t_1()
            .border_color(rgb(BORDER))
            .gap_3()
            .child("下载并发数")
            .child(
                div()
                    .text_sm()
                    .text_color(rgb(MUTED))
                    .child(format!("1–{MAX_WORKERS}")),
            )
            .child(
                div().flex_1().px_2().child(
                    Slider::new(&self.slider)
                        .horizontal()
                        .accessibility_label("下载并发数"),
                ),
            )
            .child(
                Button::new("less")
                    .small()
                    .icon(IconName::Minus)
                    .disabled(n <= 1)
                    .on_click(cx.listener(|app, _, window, cx| {
                        app.adjust(app.concurrency.get() - 1, window, cx)
                    })),
            )
            .child(
                div()
                    .w(px(28.))
                    .text_center()
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(rgb(ACCENT))
                    .child(n.to_string()),
            )
            .child(
                Button::new("more")
                    .small()
                    .icon(IconName::Plus)
                    .disabled(n >= MAX_WORKERS)
                    .on_click(cx.listener(|app, _, window, cx| {
                        app.adjust(app.concurrency.get() + 1, window, cx)
                    })),
            )
    }

    fn details(&self, cx: &mut Context<Self>) -> Div {
        let version = self.version.as_ref();
        let count = self.patch.as_ref().map_or(0, |p| p.files.len());
        let checked = self.installed.is_some()
            && self.installed.as_ref() == self.patch.as_ref().map(|p| &p.release);
        let release = self
            .patch
            .as_ref()
            .map(|p| p.release.to_owned())
            .unwrap_or_else(|| "尚未获取".into());
        let size = self.patch.as_ref().map(|p| {
            let bytes: u64 = p.files.iter().map(|f| f.size).sum();
            format!("{:.1} MiB", bytes as f64 / 1048576.)
        });
        let mut panel = card()
            .child(
                row()
                    .justify_between()
                    .child(
                        row()
                            .child(Icon::new(IconName::HardDrive).text_color(rgb(ACCENT)))
                            .child(title("补丁信息")),
                    )
                    .child(
                        Button::new("check")
                            .ghost()
                            .small()
                            .icon(IconName::RefreshCw)
                            .label("检查更新")
                            .disabled(self.phase != Phase::Idle || self.root.is_none())
                            .on_click(cx.listener(|app, _, _, cx| {
                                if let Some(root) = &app.root {
                                    app.start(Job::Check(root.clone()), cx)
                                }
                            })),
                    ),
            )
            .child(
                row()
                    .py_1()
                    .child(metric("补丁版本", Some(release)))
                    .child(metric("国服资源版本", version.map(|v| v.0.to_string())))
                    .child(metric("客户端", version.map(|v| v.1.clone())))
                    .child(metric("资源总量", size)),
            );
        let percent = if checked && self.phase == Phase::Idle {
            100.
        } else {
            100. * self.ready as f32 / count.max(1) as f32
        };
        let progress = match self.phase {
            Phase::Download => format!("已就绪  {} / {count}", self.ready),
            Phase::Write => "请勿关闭助手或启动游戏".into(),
            _ if count > 0 => format!("{count} 个资源"),
            _ => "CNB / patch".into(),
        };
        let status = self
            .installed
            .as_ref()
            .map(|v| format!("已安装  {v}"))
            .unwrap_or_else(|| "暂无助手安装记录".into());
        panel = panel
            .child(
                Progress::new("progress")
                    .value(percent)
                    .color(rgb(ACCENT))
                    .loading(matches!(
                        self.phase,
                        Phase::Search | Phase::Check | Phase::Write
                    )),
            )
            .child(
                row()
                    .justify_between()
                    .text_sm()
                    .text_color(rgb(MUTED))
                    .child(status)
                    .child(progress),
            )
            .child(self.concurrency_control(cx))
            .when(self.save_failed, |panel| {
                panel.child(
                    div()
                        .text_sm()
                        .text_color(rgb(0xb63838))
                        .child("并发数已生效，但无法保存。请检查本地应用数据目录的写入权限。"),
                )
            });
        panel
    }

    fn actions(&self, cx: &mut Context<Self>) -> Div {
        let mut actions = row().justify_end();
        if matches!(self.phase, Phase::Download | Phase::Search | Phase::Check) {
            let label = match self.phase {
                Phase::Download => "暂停下载",
                Phase::Search => "停止搜索",
                _ => "取消检查",
            };
            return actions.child(
                Button::new("stop")
                    .label(label)
                    .disabled(self.paused)
                    .on_click(cx.listener(|app, _, _, cx| {
                        app.stop.store(true, Ordering::Relaxed);
                        app.paused = true;
                        app.message = "正在等待当前请求结束…".into();
                        cx.notify();
                    })),
            );
        }
        if self.pending {
            return actions.child(
                Button::new("recover")
                    .primary()
                    .label("恢复上次写入")
                    .disabled(self.writing())
                    .on_click(cx.listener(|app, _, _, cx| {
                        if let Some(root) = &app.root {
                            app.start(Job::Recover(root.clone()), cx)
                        }
                    })),
            );
        }
        if self.installed.is_some() {
            actions = actions.child(
                Button::new("remove")
                    .ghost()
                    .disabled(self.writing())
                    .label(if self.confirm {
                        "取消"
                    } else {
                        "移除补丁"
                    })
                    .on_click(cx.listener(|app, _, _, cx| {
                        app.confirm = !app.confirm;
                        cx.notify();
                    })),
            );
        }
        if self.confirm {
            return actions.child(Button::new("confirm").danger().label("确认移除").on_click(
                cx.listener(|app, _, _, cx| {
                    if let Some(root) = &app.root {
                        app.start(Job::Remove(root.clone()), cx)
                    }
                }),
            ));
        }
        let label = if self.writing() {
            "正在写入…"
        } else if self.paused {
            "继续安装"
        } else if self
            .patch
            .as_ref()
            .is_some_and(|p| Some(&p.release) == self.installed.as_ref())
        {
            "校验并修复"
        } else {
            "下载并安装"
        };
        actions.child(
            Button::new("apply")
                .primary()
                .large()
                .w(px(156.))
                .icon(IconName::ArrowDown)
                .label(label)
                .disabled(self.patch.is_none() || self.writing())
                .on_click(cx.listener(|app, _, _, cx| {
                    if let (Some(root), Some(patch)) = (&app.root, &app.patch) {
                        app.start(
                            Job::Install(root.clone(), patch.clone(), app.concurrency.clone()),
                            cx,
                        );
                    }
                })),
        )
    }
}

fn row() -> Div {
    div().flex().items_center().gap_2()
}
fn title(s: &'static str) -> Div {
    div()
        .font_weight(FontWeight::SEMIBOLD)
        .text_size(px(16.))
        .child(s)
}
fn card() -> Div {
    div()
        .flex()
        .flex_col()
        .flex_none()
        .gap_3()
        .p_5()
        .rounded_xl()
        .bg(white())
        .border_1()
        .border_color(rgb(BORDER))
}
fn metric(label: &'static str, value: Option<String>) -> Div {
    div()
        .flex_1()
        .flex()
        .flex_col()
        .gap_1()
        .child(div().text_color(rgb(MUTED)).text_size(px(13.)).child(label))
        .child(
            div()
                .font_weight(FontWeight::SEMIBOLD)
                .text_size(px(17.))
                .child(value.unwrap_or_else(|| "—".into())),
        )
}

impl Render for Helper {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let header = row()
            .gap_3()
            .pb_1()
            .child(
                row()
                    .justify_center()
                    .size(px(42.))
                    .bg(rgb(ACCENT))
                    .rounded_xl()
                    .child(Icon::new(IconName::Star).size(px(25.)).text_color(white())),
            )
            .child(
                div()
                    .text_size(px(24.))
                    .font_weight(FontWeight::BOLD)
                    .child("星塔补丁助手"),
            )
            .child(div().flex_1())
            .child(
                div()
                    .text_sm()
                    .text_color(rgb(MUTED))
                    .child("国服 Windows  ·  CNB"),
            );
        let mut page = div()
            .id("main")
            .size_full()
            .overflow_y_scroll()
            .bg(rgb(0xf4f6fb))
            .text_color(rgb(INK))
            .text_size(px(14.))
            .child(
                div()
                    .p_6()
                    .flex()
                    .flex_col()
                    .gap_4()
                    .child(header)
                    .child(self.location(cx))
                    .when(self.candidates.is_empty(), |page| {
                        page.child(self.details(cx))
                    }),
            );
        if self.candidates.is_empty() {
            let color = if self.error { 0xb63838 } else { MUTED };
            let message = if self.confirm {
                "将还原助手修改的资源与配置，并保留外部改动。".into()
            } else {
                self.message.clone()
            };
            page = page.child(
                div()
                    .px_6()
                    .pb_5()
                    .flex()
                    .flex_col()
                    .gap_4()
                    .child(
                        row()
                            .text_color(rgb(color))
                            .child(Icon::new(if self.error {
                                IconName::CircleAlert
                            } else {
                                IconName::Info
                            }))
                            .child(div().flex_1().min_w_0().child(message)),
                    )
                    .child(
                        row()
                            .justify_between()
                            .child(
                                div()
                                    .flex_1()
                                    .text_sm()
                                    .text_color(rgb(MUTED))
                                    .child("安装前请退出游戏，助手将合并 client_config.ini。"),
                            )
                            .child(self.actions(cx)),
                    ),
            );
        }
        page
    }
}
