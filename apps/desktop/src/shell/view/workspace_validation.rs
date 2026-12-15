//! Athelia workspace validation (ATH-ELIA-ARCH-01 / P0.1).
//!
//! Before the first prompt, the draft shows what the selected workspace actually is: canonical
//! root, Git repository/worktree/branch, uncommitted-change state (only inspected for a trusted
//! workspace), read/write capability, trust state, and toolchain/test-command candidates.
//! Validation never runs repository-defined scripts, hooks or setup commands: discovery is a
//! read-only file scan, and the hardened Git status probe disables fsmonitor/untracked cache
//! and hooks and is skipped entirely while the workspace is untrusted.

use std::cell::RefCell;
use std::fs::{self, OpenOptions};
use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use opencode_i18n::t;
use serde_json::json;

use super::*;

const GLOBAL: &str = "opencode.global.dat";
const TRUST_KEY: &str = "athelia.workspace.trust";
const PROBE_PREFIX: &str = ".athelia-ws-probe-";
const GIT_TIMEOUT: Duration = Duration::from_millis(1500);

const SECTION: TextStyle = TextStyle::new(10.5, 620.0).lh(14.0).tracking(0.08);
const BODY: TextStyle = TextStyle::new(11.5, 450.0).lh(16.0).tracking(-0.01);
const MONO: TextStyle = TextStyle::new(11.0, 440.0).mono().lh(16.0);
const CHIP: TextStyle = TextStyle::new(10.5, 570.0)
    .lh(14.0)
    .tracking(0.02)
    .features("\"tnum\"");

/// Persisted workspace trust list plus a per-window refresh nonce for re-running validation.
#[derive(Clone, Debug)]
pub(crate) struct WorkspaceState {
    pub trusted: Vec<String>,
    pub refresh: u64,
}

impl Default for WorkspaceState {
    fn default() -> Self {
        let mut trusted = Vec::new();
        if let Some(v) = crate::storage::json(GLOBAL, TRUST_KEY)
            && let Some(items) = v["trusted"].as_array()
        {
            for item in items.iter().filter_map(|x| x.as_str()) {
                if !item.is_empty() {
                    trusted.push(item.to_owned());
                }
            }
        }
        Self {
            trusted,
            refresh: 0,
        }
    }
}

impl WorkspaceState {
    fn is_trusted(&self, canonical: &str) -> bool {
        self.trusted
            .iter()
            .any(|root| opencode_kit::path::same(root, canonical))
    }

    fn persist(&self, s: &App) {
        if s.persists() {
            crate::storage::set_json(GLOBAL, TRUST_KEY, &json!({ "trusted": self.trusted }));
        }
        self.sync_runtime_trust();
    }

    /// Mirror the desktop trust list to the Athelia runtime's trust file so the engine-side
    /// runtime enforces the same trust decision. The runtime directory is `ATHELIA_RUNTIME_DIR`
    /// when set, otherwise `~/.athelia/runtime` (the runtime plugin's default).
    fn sync_runtime_trust(&self) {
        let dir = std::env::var_os("ATHELIA_RUNTIME_DIR")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .or_else(|| {
                std::env::var_os("USERPROFILE")
                    .or_else(|| std::env::var_os("HOME"))
                    .filter(|v| !v.is_empty())
                    .map(|home| PathBuf::from(home).join(".athelia").join("runtime"))
            });
        let Some(dir) = dir else { return };
        if fs::create_dir_all(&dir).is_err() {
            return;
        }
        let body = json!({ "trusted": self.trusted });
        let tmp = dir.join(format!("trust.json.{}.tmp", std::process::id()));
        if fs::write(&tmp, body.to_string()).is_ok() {
            let _ = fs::rename(&tmp, dir.join("trust.json"));
        }
    }
}

fn trust_workspace(s: &mut App, canonical: String, tx: &mut Tx) {
    let mut state = (*s.workspace_state).clone();
    if !state.is_trusted(&canonical) {
        state.trusted.push(canonical);
    }
    *s.workspace_state = state.clone();
    state.persist(s);
    tx.instant();
}

fn revoke_workspace(s: &mut App, canonical: &str, tx: &mut Tx) {
    let mut state = (*s.workspace_state).clone();
    state
        .trusted
        .retain(|root| !opencode_kit::path::same(root, canonical));
    *s.workspace_state = state.clone();
    state.persist(s);
    tx.instant();
}

fn refresh_workspace(s: &mut App, tx: &mut Tx) {
    let mut state = (*s.workspace_state).clone();
    state.refresh = state.refresh.wrapping_add(1);
    *s.workspace_state = state;
    tx.instant();
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum WsStatus {
    Ready,
    NonGit,
    Missing,
    NotDirectory,
    Unreadable,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum GitChange {
    Clean,
    Dirty { changed: u32, untracked: u32 },
    Skipped,
    Timeout,
    Unavailable,
}

#[derive(Clone, Debug)]
struct GitInfo {
    root: String,
    branch: Option<String>,
    detached: Option<String>,
    worktree_main: Option<String>,
    changes: GitChange,
}

#[derive(Clone, Debug)]
struct WorkspaceReport {
    requested: String,
    canonical: Option<String>,
    status: WsStatus,
    error: Option<String>,
    read_only: bool,
    trusted: bool,
    git: Option<GitInfo>,
    languages: Vec<String>,
    tests: Vec<String>,
}

fn clean_canonical(path: &Path) -> String {
    let raw = path.to_string_lossy().into_owned();
    if let Some(rest) = raw.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{rest}")
    } else if let Some(rest) = raw.strip_prefix(r"\\?\") {
        rest.to_owned()
    } else {
        raw
    }
}

fn resolve_from(base: &Path, value: &str) -> Option<PathBuf> {
    let value = value.trim();
    if value.is_empty() {
        return None;
    }
    let p = Path::new(value);
    let joined = if p.is_absolute() {
        p.to_path_buf()
    } else {
        base.join(p)
    };
    Some(fs::canonicalize(&joined).unwrap_or(joined))
}

fn read_head(git_dir: &Path) -> (Option<String>, Option<String>) {
    let Ok(raw) = fs::read_to_string(git_dir.join("HEAD")) else {
        return (None, None);
    };
    let head = raw.trim();
    if let Some(name) = head.strip_prefix("ref: refs/heads/") {
        (Some(name.to_owned()), None)
    } else if let Some(name) = head.strip_prefix("ref: ") {
        (Some(name.to_owned()), None)
    } else if !head.is_empty() {
        (None, Some(head.chars().take(12).collect()))
    } else {
        (None, None)
    }
}

/// Pure filesystem Git discovery: repository root, linked-worktree main root, and HEAD branch.
fn detect_git(start: &Path) -> Option<GitInfo> {
    for ancestor in start.ancestors() {
        let dot_git = ancestor.join(".git");
        let Ok(meta) = fs::symlink_metadata(&dot_git) else {
            continue;
        };
        if meta.is_dir() {
            let git_dir = fs::canonicalize(&dot_git).unwrap_or(dot_git);
            let (branch, detached) = read_head(&git_dir);
            return Some(GitInfo {
                root: clean_canonical(ancestor),
                branch,
                detached,
                worktree_main: None,
                changes: GitChange::Skipped,
            });
        }
        if meta.is_file() {
            let raw = fs::read_to_string(&dot_git).ok()?;
            let gitdir = raw.lines().find_map(|line| {
                line.strip_prefix("gitdir:")
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
            })?;
            let git_dir = resolve_from(ancestor, gitdir)?;
            let (branch, detached) = read_head(&git_dir);
            let worktree_main = fs::read_to_string(git_dir.join("commondir"))
                .ok()
                .and_then(|line| resolve_from(&git_dir, line.trim()))
                .and_then(|common| {
                    let parent = if common
                        .file_name()
                        .is_some_and(|n| n.to_string_lossy() == ".git")
                    {
                        common.parent().map(Path::to_path_buf)
                    } else {
                        None
                    };
                    parent.map(|p| clean_canonical(&p))
                });
            return Some(GitInfo {
                root: clean_canonical(ancestor),
                branch,
                detached,
                worktree_main,
                changes: GitChange::Skipped,
            });
        }
    }
    None
}

/// Hardened read-only `git status --porcelain=v2 --branch`: repo hooks, fsmonitor and untracked
/// cache are disabled via command-line config (which outranks every config file), optional locks
/// are off, and the process is bounded by a timeout. User/system config is kept so line-ending
/// and ignore semantics match the user's normal Git; status never runs filters or external diff
/// drivers, so no repository-configured program is invoked.
fn git_changes(root: &str) -> GitChange {
    let mut cmd = Command::new("git");
    cmd.current_dir(root)
        .args([
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.hooksPath=",
            "status",
            "--porcelain=v2",
            "--branch",
            "--untracked-files=normal",
        ])
        .env("GIT_OPTIONAL_LOCKS", "0")
        .env("GIT_TERMINAL_PROMPT", "0")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        // A GUI process spawning a console-subsystem tool without CREATE_NO_WINDOW makes
        // Windows allocate a console (conhost) first, which can add seconds of latency and
        // blew the timeout in offline validation. CREATE_NO_WINDOW starts git directly.
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let mut child = match cmd.spawn() {
        Ok(child) => child,
        Err(_) => return GitChange::Unavailable,
    };
    let Some(mut pipe) = child.stdout.take() else {
        let _ = child.kill();
        let _ = child.wait();
        return GitChange::Unavailable;
    };
    // Drain stdout concurrently so a large status listing can never fill the pipe and
    // deadlock the child while we wait for exit, and so a timeout can still kill the child.
    let reader = std::thread::spawn(move || {
        use std::io::Read;
        let mut buf: Vec<u8> = Vec::new();
        let mut chunk = [0u8; 8192];
        loop {
            match pipe.read(&mut chunk) {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    if buf.len() < 256 * 1024 {
                        let take = n.min(256 * 1024 - buf.len());
                        buf.extend_from_slice(&chunk[..take]);
                    }
                }
            }
        }
        buf
    });
    let started = Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {
                if started.elapsed() > GIT_TIMEOUT {
                    let _ = child.kill();
                    let _ = child.wait();
                    return GitChange::Timeout;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return GitChange::Unavailable;
            }
        }
    };
    if !status.success() {
        return GitChange::Unavailable;
    }
    let stdout = reader.join().unwrap_or_default();
    let text = String::from_utf8_lossy(&stdout);
    let mut changed: u32 = 0;
    let mut untracked: u32 = 0;
    for line in text.lines() {
        if let Some(path) = line.strip_prefix("? ") {
            if !path.is_empty() {
                untracked = untracked.saturating_add(1);
            }
        } else if line.starts_with("1 ") || line.starts_with("2 ") || line.starts_with("u ") {
            changed = changed.saturating_add(1);
        }
    }
    if changed == 0 && untracked == 0 {
        GitChange::Clean
    } else {
        GitChange::Dirty { changed, untracked }
    }
}

/// Capability probe: create and immediately remove a uniquely named temp file in the workspace.
fn probe_writable(root: &str) -> bool {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let name = format!("{PROBE_PREFIX}{}-{nanos}.tmp", std::process::id());
    let path = Path::new(root).join(name);
    match OpenOptions::new().write(true).create_new(true).open(&path) {
        Ok(file) => {
            drop(file);
            let _ = fs::remove_file(&path);
            true
        }
        Err(_) => false,
    }
}

/// Read-only filename/manifest discovery for languages and test-command candidates. Nothing
/// here executes a repository script, binary or package-manager command.
fn discover(root: &str) -> (Vec<String>, Vec<String>) {
    let dir = Path::new(root);
    let has = |name: &str| dir.join(name).exists();
    let mut languages: Vec<String> = Vec::new();
    let mut tests: Vec<String> = Vec::new();
    let py = has("pyproject.toml")
        || has("requirements.txt")
        || has("setup.py")
        || has("setup.cfg")
        || has("pytest.ini")
        || has("tox.ini")
        || dir.join("tests").is_dir();
    if py {
        languages.push("Python".to_owned());
        if has("pytest.ini") || has("tox.ini") || has("pyproject.toml") {
            tests.push("python -m pytest".to_owned());
        } else if dir.join("tests").is_dir() {
            tests.push("python -m unittest discover -s tests".to_owned());
        }
    }
    if has("package.json") {
        languages.push(if has("tsconfig.json") {
            "TypeScript".to_owned()
        } else {
            "JavaScript".to_owned()
        });
        if let Ok(raw) = fs::read_to_string(dir.join("package.json"))
            && let Ok(v) = serde_json::from_str::<serde_json::Value>(&raw)
            && v["scripts"]["test"]
                .as_str()
                .is_some_and(|s| !s.trim().is_empty())
        {
            tests.push("npm test".to_owned());
        }
    }
    if has("Cargo.toml") {
        languages.push("Rust".to_owned());
        tests.push("cargo test".to_owned());
    }
    if has("go.mod") {
        languages.push("Go".to_owned());
        tests.push("go test ./...".to_owned());
    }
    if has("Gemfile") {
        languages.push("Ruby".to_owned());
        if has(".rspec") || dir.join("spec").is_dir() {
            tests.push("bundle exec rspec".to_owned());
        }
    }
    if has("pom.xml") || has("build.gradle") || has("build.gradle.kts") {
        languages.push("Java/Kotlin".to_owned());
    }
    if languages.is_empty() {
        languages.push("Unknown".to_owned());
    }
    (languages, tests)
}

fn build_report(requested: &str, state: &WorkspaceState) -> WorkspaceReport {
    let mut report = WorkspaceReport {
        requested: requested.to_owned(),
        canonical: None,
        status: WsStatus::Unreadable,
        error: None,
        read_only: false,
        trusted: false,
        git: None,
        languages: Vec::new(),
        tests: Vec::new(),
    };
    let path = Path::new(requested);
    if requested.trim().is_empty() {
        report.status = WsStatus::Missing;
        report.error = Some("No workspace folder selected".to_owned());
        return report;
    }
    let meta = match fs::metadata(path) {
        Ok(meta) => meta,
        Err(e) if e.kind() == ErrorKind::NotFound => {
            report.status = WsStatus::Missing;
            report.error = Some(e.to_string());
            return report;
        }
        Err(e) => {
            report.status = WsStatus::Unreadable;
            report.error = Some(e.to_string());
            return report;
        }
    };
    if !meta.is_dir() {
        report.status = WsStatus::NotDirectory;
        report.error = Some("Selected path is not a directory".to_owned());
        return report;
    }
    let canonical = match fs::canonicalize(path) {
        Ok(p) => clean_canonical(&p),
        Err(e) => {
            report.status = WsStatus::Unreadable;
            report.error = Some(e.to_string());
            return report;
        }
    };
    if fs::read_dir(&canonical).is_err() {
        report.status = WsStatus::Unreadable;
        report.canonical = Some(canonical);
        report.error = Some("Workspace folder cannot be read".to_owned());
        return report;
    }
    let trusted = state.is_trusted(&canonical);
    let read_only = !probe_writable(&canonical);
    let (languages, tests) = discover(&canonical);
    let git = detect_git(Path::new(&canonical)).map(|mut info| {
        info.changes = if trusted {
            git_changes(&info.root)
        } else {
            GitChange::Skipped
        };
        info
    });
    report.status = if git.is_some() {
        WsStatus::Ready
    } else {
        WsStatus::NonGit
    };
    report.canonical = Some(canonical);
    report.trusted = trusted;
    report.read_only = read_only;
    report.git = git;
    report.languages = languages;
    report.tests = tests;
    report
}

struct CacheEntry {
    key: String,
    report: WorkspaceReport,
}

thread_local! {
    static CACHE: RefCell<Option<CacheEntry>> = const { RefCell::new(None) };
}

fn workspace_report(s: &App, dir: &str) -> WorkspaceReport {
    let state = (*s.workspace_state).clone();
    let key = format!(
        "{dir}\u{1f}{}\u{1f}{}",
        state.refresh,
        state.trusted.join("\u{1e}")
    );
    CACHE.with(|cell| {
        {
            let cached = cell.borrow();
            if let Some(entry) = cached.as_ref()
                && entry.key == key
            {
                return entry.report.clone();
            }
        }
        let computed = build_report(dir, &state);
        *cell.borrow_mut() = Some(CacheEntry {
            key,
            report: computed.clone(),
        });
        computed
    })
}

/// Honest readiness summary for the location row; the detailed card explains the facts.
pub(crate) fn location_summary(s: &App, dir: &str, p: &Pal) -> (String, rune::Color) {
    let r = workspace_report(s, dir);
    match r.status {
        WsStatus::Missing => (
            t!("rune.athelia.workspace_check.missing").to_owned(),
            p.danger,
        ),
        WsStatus::NotDirectory => (
            t!("rune.athelia.workspace_check.not_dir").to_owned(),
            p.danger,
        ),
        WsStatus::Unreadable => (
            t!("rune.athelia.workspace_check.unreadable").to_owned(),
            p.warning,
        ),
        WsStatus::Ready | WsStatus::NonGit => {
            if r.read_only {
                (
                    t!("rune.athelia.workspace_check.read_only").to_owned(),
                    p.warning,
                )
            } else if !r.trusted {
                (
                    t!("rune.athelia.workspace_check.preview").to_owned(),
                    p.muted,
                )
            } else if r.status == WsStatus::NonGit {
                (
                    t!("rune.athelia.workspace_check.ready_non_git").to_owned(),
                    p.accent,
                )
            } else {
                (
                    t!("rune.athelia.workspace_check.workspace_ready").to_owned(),
                    p.success,
                )
            }
        }
    }
}

fn tag(p: &Pal, key: &str, label: &str, color: rune::Color) -> El {
    row()
        .key(key)
        .h(18.0)
        .px(7.0)
        .gap(5.0)
        .center_y()
        .radius(9.0)
        .fill(color.alpha(0.10))
        .border(0.5, color.alpha(0.24))
        .child(el().key("dot").size(4.5, 4.5).radius(2.25).fill(color))
        .child(text(label.to_owned()).font(CHIP).color(color))
}

fn button(
    p: &Pal,
    key: &str,
    label: String,
    glyph: Option<&'static Icon>,
    color: rune::Color,
    filled: bool,
) -> El {
    let mut b = row()
        .key(key)
        .role("button")
        .label(label.clone())
        .focusable(true)
        .h(24.0)
        .px(8.0)
        .gap(5.0)
        .center_y()
        .radius(6.0)
        .focus_inset(p)
        .hover_motion(INSTANT, INSTANT);
    if filled {
        b = b
            .fill(color.alpha(0.12))
            .border(0.5, color.alpha(0.32))
            .hover(color.alpha(0.18))
            .press(color.alpha(0.24));
    } else {
        b = b.hover(p.hover).press(p.pressed);
    }
    if let Some(glyph) = glyph {
        b = b.child(icon(glyph, 13.0).color(color).shrink());
    }
    b.child(text(label).font(CHIP).color(color))
}

fn icon_button(p: &Pal, key: &str, help: String) -> El {
    row()
        .key(key)
        .role("button")
        .label(help.clone())
        .help(help)
        .focusable(true)
        .size(24.0, 24.0)
        .center()
        .radius(6.0)
        .focus_inset(p)
        .hover(p.hover)
        .press(p.pressed)
        .child(icon(&ic::REFRESH, 13.0).color(p.icon_muted))
}

fn git_summary(p: &Pal, report: &WorkspaceReport) -> (String, rune::Color) {
    let Some(git) = &report.git else {
        return (
            t!("rune.athelia.workspace_check.non_git").to_owned(),
            p.muted,
        );
    };
    let mut parts: Vec<String> = Vec::new();
    if let Some(main) = &git.worktree_main {
        parts.push(t!(
            "rune.athelia.workspace_check.worktree",
            main = opencode_kit::path::basename(main).to_owned()
        ));
    }
    if let Some(branch) = &git.branch {
        parts.push(t!(
            "rune.athelia.workspace_check.branch",
            branch = branch.clone()
        ));
    } else if let Some(head) = &git.detached {
        parts.push(t!(
            "rune.athelia.workspace_check.detached",
            head = head.clone()
        ));
    }
    let changes = match &git.changes {
        GitChange::Clean => t!("rune.athelia.workspace_check.clean").to_owned(),
        GitChange::Dirty { changed, untracked } => t!(
            "rune.athelia.workspace_check.dirty",
            changed = *changed,
            untracked = *untracked
        ),
        GitChange::Skipped => t!("rune.athelia.workspace_check.changes_unknown").to_owned(),
        GitChange::Timeout => t!("rune.athelia.workspace_check.changes_timeout").to_owned(),
        GitChange::Unavailable => t!("rune.athelia.workspace_check.changes_unavailable").to_owned(),
    };
    parts.push(changes);
    let color = if matches!(git.changes, GitChange::Dirty { .. }) {
        p.warning
    } else {
        p.muted
    };
    (format!("Git · {}", parts.join(" · ")), color)
}

/// The workspace-check card shown under the homepage location row.
pub(crate) fn card(s: &App, p: &Pal) -> El {
    let dir = s.draft_dir().to_owned();
    let report = workspace_report(s, &dir);
    let canonical = report.canonical.clone();
    let (ready_label, ready_color) = match report.status {
        WsStatus::Missing => (
            t!("rune.athelia.workspace_check.missing").to_owned(),
            p.danger,
        ),
        WsStatus::NotDirectory => (
            t!("rune.athelia.workspace_check.not_dir").to_owned(),
            p.danger,
        ),
        WsStatus::Unreadable => (
            t!("rune.athelia.workspace_check.unreadable").to_owned(),
            p.warning,
        ),
        WsStatus::Ready | WsStatus::NonGit => {
            if report.read_only {
                (
                    t!("rune.athelia.workspace_check.read_only").to_owned(),
                    p.warning,
                )
            } else if !report.trusted {
                (
                    t!("rune.athelia.workspace_check.preview").to_owned(),
                    p.warning,
                )
            } else if report.status == WsStatus::NonGit {
                (
                    t!("rune.athelia.workspace_check.non_git").to_owned(),
                    p.muted,
                )
            } else {
                (
                    t!("rune.athelia.workspace_check.ready").to_owned(),
                    p.accent,
                )
            }
        }
    };
    let mut head = row()
        .key("ws-head")
        .w_full()
        .gap(8.0)
        .center_y()
        .shrink()
        .child(
            text(t!("rune.athelia.workspace_check.title"))
                .font(SECTION)
                .color(p.muted)
                .shrink(),
        )
        .child(tag(p, "ws-ready-tag", &ready_label, ready_color))
        .child(spacer());
    let valid_workspace = matches!(report.status, WsStatus::Ready | WsStatus::NonGit);
    if valid_workspace {
        if report.trusted {
            if let Some(canonical) = canonical.clone() {
                head = head.child(
                    button(
                        p,
                        "ws-revoke",
                        t!("rune.athelia.workspace_check.revoke").to_owned(),
                        Some(&ic::LOCK),
                        p.muted,
                        false,
                    )
                    .help(t!("rune.athelia.workspace_check.trust_help"))
                    .on_press(move |s: &mut App, tx: &mut Tx| revoke_workspace(s, &canonical, tx)),
                );
            }
        } else if let Some(canonical) = canonical.clone() {
            head = head.child(
                button(
                    p,
                    "ws-trust",
                    t!("rune.athelia.workspace_check.trust").to_owned(),
                    Some(&ic::LOCK),
                    p.accent,
                    true,
                )
                .help(t!("rune.athelia.workspace_check.trust_help"))
                .on_press(move |s: &mut App, tx: &mut Tx| {
                    trust_workspace(s, canonical.clone(), tx)
                }),
            );
        }
        head = head.child(
            icon_button(
                p,
                "ws-refresh",
                t!("rune.athelia.workspace_check.refresh").to_owned(),
            )
            .on_press(|s: &mut App, tx: &mut Tx| refresh_workspace(s, tx)),
        );
    } else {
        head = head
            .child(
                button(
                    p,
                    "ws-choose",
                    t!("rune.athelia.workspace_check.choose").to_owned(),
                    Some(&ic::FOLDER),
                    p.accent,
                    true,
                )
                .help(t!("rune.athelia.workspace_check.missing_help"))
                .on_press(|s: &mut App, tx: &mut Tx| s.open_project_dialog(tx)),
            )
            .child(
                icon_button(
                    p,
                    "ws-refresh",
                    t!("rune.athelia.workspace_check.refresh").to_owned(),
                )
                .on_press(|s: &mut App, tx: &mut Tx| refresh_workspace(s, tx)),
            );
    }
    let mut card = col()
        .key("workspace-check")
        .w_full()
        .px(12.0)
        .pt(8.0)
        .pb(8.0)
        .gap(5.0)
        .radius(10.0)
        .fill(p.layer1.alpha(0.72))
        .border(1.0, p.border_muted)
        .shrink()
        .child(head);
    if !valid_workspace {
        let help = match report.status {
            WsStatus::Missing | WsStatus::NotDirectory => {
                t!("rune.athelia.workspace_check.missing_help").to_owned()
            }
            _ => t!("rune.athelia.workspace_check.unreadable_help").to_owned(),
        };
        card = card
            .child(
                text(
                    canonical
                        .clone()
                        .unwrap_or_else(|| report.requested.clone()),
                )
                .font(MONO)
                .color(p.muted)
                .truncate(),
            )
            .child(text(help).font(BODY).color(p.muted).truncate());
        return card;
    }
    let path = canonical
        .clone()
        .unwrap_or_else(|| report.requested.clone());
    let (git_text, git_color) = git_summary(p, &report);
    let access = if report.read_only {
        t!("rune.athelia.workspace_check.read_only").to_owned()
    } else {
        t!("rune.athelia.workspace_check.readwrite").to_owned()
    };
    let trust_label = if report.trusted {
        t!("rune.athelia.workspace_check.trusted").to_owned()
    } else {
        t!("rune.athelia.workspace_check.untrusted").to_owned()
    };
    let access_color = if report.read_only { p.warning } else { p.muted };
    let trust_color = if report.trusted { p.accent } else { p.warning };
    card = card
        .child(
            row()
                .key("ws-path-row")
                .w_full()
                .gap(8.0)
                .center_y()
                .shrink()
                .child(
                    text(path.clone())
                        .font(MONO)
                        .color(p.text.alpha(0.90))
                        .truncate()
                        .grow(1.0)
                        .shrink()
                        .min_w(0.0)
                        .help(path.clone()),
                )
                .child(tag(p, "ws-access-tag", &access, access_color))
                .child(tag(p, "ws-trust-tag", &trust_label, trust_color)),
        )
        .child(
            row()
                .key("ws-facts-row")
                .w_full()
                .gap(10.0)
                .center_y()
                .shrink()
                .child(
                    text(git_text)
                        .font(BODY)
                        .color(git_color)
                        .truncate()
                        .shrink()
                        .min_w(0.0),
                )
                .child(spacer())
                .child(
                    text(t!(
                        "rune.athelia.workspace_check.detected",
                        list = report.languages.join(", ")
                    ))
                    .font(BODY)
                    .color(p.muted)
                    .truncate()
                    .shrink(),
                ),
        )
        .child({
            let tests = if report.tests.is_empty() {
                t!("rune.athelia.workspace_check.no_tests").to_owned()
            } else {
                t!(
                    "rune.athelia.workspace_check.test_candidate",
                    command = report.tests.join(" · ")
                )
            };
            let hint = if report.read_only {
                t!("rune.athelia.workspace_check.readonly_help").to_owned()
            } else if report.status == WsStatus::NonGit {
                format!(
                    "{} · {}",
                    t!("rune.athelia.workspace_check.non_git_help"),
                    tests
                )
            } else {
                tests
            };
            row()
                .key("ws-hint-row")
                .w_full()
                .gap(8.0)
                .center_y()
                .shrink()
                .child(
                    text(hint)
                        .font(BODY)
                        .color(p.faint)
                        .truncate()
                        .grow(1.0)
                        .shrink()
                        .min_w(0.0),
                )
        });
    card
}
