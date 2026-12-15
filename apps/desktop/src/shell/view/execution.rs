//! Observable Intelligence: Athelia's live execution surface for a session.
//!
//! Everything shown here comes from real transcript and run state:
//! - the Athelia state glyph reflects Idle / Processing / Executing / Waiting / Completed / Failed;
//! - the activity strip lists the latest turn's actual tool operations, their observed status,
//!   and durations only when both start and end timestamps exist in the transcript;
//! - the live stage under the strip follows the current operation with the real artifact it
//!   touches: the actual file content for reads, the real applied patch (or file content) for
//!   edits, and the actual command output for shell calls. It closes when the turn settles;
//! - operation history expands the same real operations, and follow mode only opens files that
//!   an actual read/edit touched, through the existing side-pane file infrastructure;
//! - no progress percentages, fabricated steps, reasoning text, or artificial delays are used.
//!
//! The strip sits under the session header and reserves a variable top inset in the timeline
//! (compact when Live activity is off) while its region rebuilds independently (1 Hz only while
//! an operation is live).

use crate::files::FilesHost as _;
use opencode_i18n::t;
use opencode_kit::model::{Message, Part, ToolPart, ToolStatus, Transcript};
use rune::{AnimRate, LoopSpec};
use serde_json::json;

use super::*;

/// Height reserved below the 48 pt header while detailed Live activity is present.
pub(super) const INSET: f32 = 104.0;
/// Height reserved when Live activity is off: essential status only.
pub(super) const COMPACT_INSET: f32 = 62.0;
const CARD_H: f32 = 74.0;
const COMPACT_CARD_H: f32 = 40.0;
const HISTORY_MAX_H: f32 = 210.0;
const STAGE_FILE_LINES: usize = 6;
const STAGE_DIFF_LINES: usize = 120;
const STAGE_SHELL_LINES: usize = 5;
const STAGE_OUTPUT_LIMIT: usize = 4096;

const GLOBAL: &str = "opencode.global.dat";
const VISIBILITY_KEY: &str = "athelia.execution.visibility";

const TITLE: TextStyle = TextStyle::new(13.0, 530.0).lh(18.0).tracking(-0.05);
const OP_FONT: TextStyle = TextStyle::new(12.0, 440.0).lh(16.0).tracking(-0.01);
const OP_ACTIVE: TextStyle = TextStyle::new(12.0, 530.0).lh(16.0).tracking(-0.01);
const META: TextStyle = TextStyle::new(11.0, 440.0)
    .lh(16.0)
    .tracking(0.02)
    .features("\"tnum\"");
const HISTORY_TITLE: TextStyle = TextStyle::new(12.0, 530.0).lh(16.0).tracking(-0.02);
const STAGE_PATH: TextStyle = TextStyle::new(12.0, 530.0).mono().lh(16.0);
const STAGE_CODE: TextStyle = TextStyle::new(11.5, 430.0).mono().lh(17.0);

/// Athelia's restrained intelligence mark: a fine ring, radial ticks, and a warm center point.
static ATHELIA_RING: Icon = Icon {
    name: "athelia-state-ring",
    view: 32.0,
    body: r##"<g fill="none" stroke="currentColor" stroke-linecap="round"><circle cx="16" cy="16" r="12" stroke-width="1" opacity="0.55"/><circle cx="16" cy="16" r="5.4" stroke-width="1" opacity="0.38"/><path d="M25.20 16.00L26.90 16.00M23.97 20.60L25.44 21.45M20.60 23.97L21.45 25.44M16.00 25.20L16.00 26.90M11.40 23.97L10.55 25.44M8.03 20.60L6.56 21.45M6.80 16.00L5.10 16.00M8.03 11.40L6.56 10.55M11.40 8.03L10.55 6.56M16.00 6.80L16.00 5.10M20.60 8.03L21.45 6.56M23.97 11.40L25.44 10.55" stroke-width="1.25" opacity="0.72"/></g>"##,
};

/// The brighter tick arc that turns slowly while Athelia is working (disabled for reduced motion).
static ATHELIA_ARC: Icon = Icon {
    name: "athelia-state-arc",
    view: 32.0,
    body: r##"<path d="M20.50 8.21L21.65 6.21M23.79 11.50L25.79 10.35M25.00 16.00L27.30 16.00M23.79 20.50L25.79 21.65M20.50 23.79L21.65 25.79" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>"##,
};

static ATHELIA_DOT: Icon = Icon {
    name: "athelia-state-dot",
    view: 32.0,
    body: r##"<circle cx="16" cy="16" r="2.35" fill="currentColor"/>"##,
};

static ATHELIA_DOT_SMALL: Icon = Icon {
    name: "athelia-state-dot-small",
    view: 32.0,
    body: r##"<circle cx="16" cy="16" r="1.6" fill="currentColor"/>"##,
};

static ATHELIA_CHECK: Icon = Icon {
    name: "athelia-state-check",
    view: 32.0,
    body: r##"<path d="M11.2 16.4L14.6 19.8L21.2 12.6" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>"##,
};

static ATHELIA_BANG: Icon = Icon {
    name: "athelia-state-error",
    view: 32.0,
    body: r##"<path d="M16 11.4L16 16.8" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><circle cx="16" cy="20.4" r="1.25" fill="currentColor"/>"##,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Visibility {
    pub live: bool,
    pub follow: bool,
    /// The active file is held while set; auto-follow will not replace the side tab.
    pub pinned: bool,
    /// The operation-history card below the strip is expanded.
    pub history: bool,
}

impl Default for Visibility {
    fn default() -> Self {
        Self::load()
    }
}

impl Visibility {
    fn load() -> Self {
        let value = crate::storage::json(GLOBAL, VISIBILITY_KEY);
        let live = value
            .as_ref()
            .and_then(|v| v["live"].as_bool())
            .unwrap_or(true);
        let follow = value
            .as_ref()
            .and_then(|v| v["follow"].as_bool())
            .unwrap_or(false);
        Self {
            live,
            follow,
            pinned: false,
            history: false,
        }
    }

    fn persist(self, s: &App) {
        if s.persists() {
            crate::storage::set_json(
                GLOBAL,
                VISIBILITY_KEY,
                &json!({ "live": self.live, "follow": self.follow }),
            );
        }
    }
}

/// Per-window guards: the operation last auto-followed into the side pane, and the last live
/// stage file request (ensure/reload) already issued.
#[derive(Default)]
pub(crate) struct FollowState {
    pub last: Option<String>,
    pub stage: Option<String>,
}

fn mutate_visibility(s: &mut App, f: impl FnOnce(&mut Visibility)) {
    let mut value = *s.execution_visibility;
    f(&mut value);
    *s.execution_visibility = value;
    value.persist(s);
}

fn toggle_live(s: &mut App, tx: &mut Tx) {
    mutate_visibility(s, |v| {
        v.live = !v.live;
        if !v.live {
            v.history = false;
        }
    });
    tx.instant();
}

fn toggle_follow(s: &mut App, tx: &mut Tx) {
    mutate_visibility(s, |v| {
        v.follow = !v.follow;
        v.pinned = false;
    });
    s.execution_follow.last = None;
    tx.instant();
}

fn toggle_pin(s: &mut App, tx: &mut Tx) {
    mutate_visibility(s, |v| v.pinned = !v.pinned);
    tx.instant();
}

fn toggle_history(s: &mut App, tx: &mut Tx) {
    mutate_visibility(s, |v| v.history = !v.history);
    tx.instant();
}

fn return_to_conversation(s: &mut App, tx: &mut Tx) {
    s.focus_composer(tx);
}

/// Height the timeline must reserve for the strip: detailed or compact essential status.
pub(super) fn inset(s: &App) -> f32 {
    if rune::Tracked::untracked(&s.execution_visibility).live {
        INSET
    } else {
        COMPACT_INSET
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[allow(dead_code)]
pub(super) enum ExecState {
    Idle,
    Processing,
    Executing,
    Waiting,
    Completed,
    Failed,
}

impl ExecState {
    fn key(self) -> &'static str {
        match self {
            Self::Idle => "idle",
            Self::Processing => "processing",
            Self::Executing => "executing",
            Self::Waiting => "waiting",
            Self::Completed => "completed",
            Self::Failed => "failed",
        }
    }

    fn active(self) -> bool {
        matches!(self, Self::Processing | Self::Executing | Self::Waiting)
    }
}

/// The dynamic Athelia symbol. State changes are immediate and truthful; only the tick arc of
/// Processing/Executing turns, and only when reduced motion is off.
pub(super) fn glyph(state: ExecState, size: f32, reduced_motion: bool, p: &Pal) -> El {
    let ink = match state {
        ExecState::Idle => p.faint,
        ExecState::Processing | ExecState::Executing | ExecState::Completed => p.accent,
        ExecState::Waiting | ExecState::Failed => p.warning,
    };
    let mut mark = el()
        .key(format!("athelia-glyph-{}", state.key()))
        .size(size, size)
        .shrink()
        .child(icon(&ATHELIA_RING, size).absolute(0.0, 0.0).color(ink));
    match state {
        ExecState::Idle => {
            mark = mark.child(
                icon(&ATHELIA_DOT_SMALL, size)
                    .absolute(0.0, 0.0)
                    .color(p.faint),
            );
        }
        ExecState::Processing | ExecState::Executing => {
            let speed = if state == ExecState::Executing {
                2.2
            } else {
                1.35
            };
            let mut arc = icon(&ATHELIA_ARC, size).absolute(0.0, 0.0).color(ink);
            if !reduced_motion {
                arc = arc.looping(LoopSpec::rotation(speed).fps(AnimRate::DEFAULT_ICON_FPS));
            }
            mark = mark
                .child(arc)
                .child(icon(&ATHELIA_DOT, size).absolute(0.0, 0.0).color(ink));
        }
        ExecState::Waiting => {
            mark = mark.child(icon(&ATHELIA_DOT, size).absolute(0.0, 0.0).color(ink));
        }
        ExecState::Completed => {
            mark = mark.child(icon(&ATHELIA_CHECK, size).absolute(0.0, 0.0).color(ink));
        }
        ExecState::Failed => {
            mark = mark.child(icon(&ATHELIA_BANG, size).absolute(0.0, 0.0).color(ink));
        }
    }
    mark
}

#[derive(Clone, Debug)]
struct FollowTarget {
    op: String,
    path: String,
    lines: Option<(u32, u32)>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
enum StageKind {
    Read,
    Edit,
    Shell,
}

struct RawOp {
    label: String,
    status: ToolStatus,
    start: Option<i64>,
    step_completed: Option<i64>,
    follow: Option<FollowTarget>,
    tool: ToolPart,
}

struct Op {
    label: String,
    status: ToolStatus,
    start: Option<i64>,
    end: Option<i64>,
    follow: Option<FollowTarget>,
    tool: ToolPart,
}

struct TurnView {
    state: ExecState,
    title: String,
    ops: Vec<Op>,
    elapsed_ms: Option<i64>,
}

fn shorten(text: &str, max_chars: usize) -> String {
    let line = text.lines().next().unwrap_or("").trim();
    if line.is_empty() {
        return String::new();
    }
    if line.chars().count() <= max_chars {
        return line.to_owned();
    }
    let mut out: String = line.chars().take(max_chars.saturating_sub(1)).collect();
    out.push('…');
    out
}

fn clip_chars(text: &str, max_chars: usize) -> String {
    if text.chars().count() <= max_chars {
        return text.to_owned();
    }
    let mut out: String = text.chars().take(max_chars.saturating_sub(1)).collect();
    out.push('…');
    out
}

fn status_key(status: &ToolStatus) -> &'static str {
    match status {
        ToolStatus::Pending => "pending",
        ToolStatus::Running => "running",
        ToolStatus::Completed => "completed",
        ToolStatus::Error => "error",
    }
}

fn op_stage_kind(tool: &ToolPart) -> Option<StageKind> {
    match tool.name.as_str() {
        "read" => Some(StageKind::Read),
        "edit" | "write" | "multiedit" | "patch" | "apply_patch" => Some(StageKind::Edit),
        "shell" | "bash" => Some(StageKind::Shell),
        _ => None,
    }
}

fn tool_operation(tool: &ToolPart, awaiting_approval: bool) -> String {
    let name = tool.name.as_str();
    let raw_title = tool.title();
    let target = if raw_title.trim().is_empty() {
        shorten(name, 22)
    } else {
        shorten(&raw_title, 22)
    };
    let active = !matches!(tool.status, ToolStatus::Completed | ToolStatus::Error);
    match name {
        "read" => {
            if active {
                t!("rune.athelia.execution.proposed_read", target = target)
            } else {
                t!("rune.athelia.execution.read", target = target)
            }
        }
        "grep" | "glob" => {
            if active {
                t!("rune.athelia.execution.searching", target = target)
            } else {
                t!("rune.athelia.execution.search", target = target)
            }
        }
        "edit" | "write" | "multiedit" | "patch" | "apply_patch" | "notebook_edit" => {
            match tool.status {
                ToolStatus::Completed => t!("rune.athelia.execution.edited", target = target),
                ToolStatus::Error => t!("rune.athelia.execution.edit_failed", target = target),
                _ => t!("rune.athelia.execution.proposed_edit", target = target),
            }
        }
        "shell" | "bash" => match tool.status {
            ToolStatus::Completed => t!("rune.athelia.execution.ran", target = target),
            ToolStatus::Error => t!("rune.athelia.execution.command_failed", target = target),
            // A shell request held by a permission prompt has not started executing yet.
            _ if awaiting_approval => {
                t!("rune.athelia.execution.awaiting_approval", target = target)
            }
            _ => t!("rune.athelia.execution.running_command", target = target),
        },
        "task" | "subagent" => t!("rune.athelia.execution.started", target = target),
        "webfetch" => t!("rune.athelia.execution.fetched", target = target),
        _ => {
            let tool_name = opencode_kit::model::capitalize(name);
            t!(
                "rune.athelia.execution.tool",
                tool = tool_name,
                target = target
            )
        }
    }
}

fn follow_target(tool: &ToolPart, directory: &str) -> Option<FollowTarget> {
    let name = tool.name.as_str();
    if !matches!(name, "read" | "write" | "edit" | "multiedit") {
        return None;
    }
    let summary = tool.payload.summary();
    let raw = summary.input.raw_file_or_path()?;
    let path = crate::tool_open::relative(raw, directory)?;
    // Reads without an explicit offset still have a file target (their preview opens from the
    // top); only the jump range stays absent. Never drop the whole target on a missing offset.
    let lines = if name == "read" {
        summary.input.offset().map(|offset| {
            let start = offset.max(1) as u32;
            let limit = summary.input.limit().unwrap_or(1).max(1) as u32;
            (start, start.saturating_add(limit - 1))
        })
    } else {
        None
    };
    Some(FollowTarget {
        op: tool.id.to_string(),
        path,
        lines,
    })
}

fn open_follow(s: &mut App, session: &str, target: &FollowTarget, tx: &mut Tx) {
    // Existing files-panel infrastructure: it preserves an already-open buffer/unsaved edits,
    // keeps the conversation's focus (steal_focus=false) and does not scroll the conversation.
    s.open_workspace_file_for_session(session, &target.path, false, target.lines, false, tx);
}

fn turn_transcript<'a>(s: &'a App, session: &str) -> Option<&'a Transcript> {
    // Tracked read: the execution strip region subscribes to transcript updates so tool status
    // transitions (Pending -> Running -> Completed/Error) repaint immediately.
    s.transcripts.get(session)
}

/// Whether the latest turn of `session` contains something the strip should show.
pub(super) fn reserves(s: &App, session: &str) -> bool {
    let Some(t) = turn_transcript(s, session) else {
        return false;
    };
    let Some(start) = t
        .messages
        .iter()
        .rposition(|m| matches!(m, Message::User { .. }))
    else {
        return false;
    };
    let has_tools = t.messages[start + 1..].iter().any(|m| match m {
        Message::Assistant(a) => a.parts.iter().any(|part| matches!(part, Part::Tool(_))),
        _ => false,
    });
    // Show the strip immediately during an active turn (model processing before its first tool)
    // and keep it as a completed summary when the turn produced real tool operations.
    has_tools
        || s.family_requests(session).0.is_some()
        || s.session_busy(session)
        || s.session_executing(session)
}

fn build_turn(s: &App, session: &str) -> Option<TurnView> {
    let t = turn_transcript(s, session)?;
    let start = t
        .messages
        .iter()
        .rposition(|m| matches!(m, Message::User { .. }))?;
    let user_start = match &t.messages[start] {
        Message::User { id, .. } => opencode_kit::model::user_created(id),
        _ => None,
    };
    let directory = s
        .session_untracked(session)
        .map(|i| i.directory.as_str())
        .unwrap_or("")
        .to_owned();
    let mut raw: Vec<RawOp> = Vec::new();
    let mut turn_start: Option<i64> = user_start;
    let mut turn_end: Option<i64> = None;
    let mut last_open = false;
    let mut last_error = false;
    let attention = s.family_requests(session).0.is_some();
    for msg in &t.messages[start + 1..] {
        let Message::Assistant(a) = msg else { continue };
        if a.created > 0 {
            turn_start.get_or_insert(a.created);
        }
        let completed = a.completed.get();
        if let Some(c) = completed {
            turn_end = Some(c);
        }
        last_open = completed.is_none() && !a.has_error();
        last_error = a.has_error();
        for part in a.parts.iter() {
            let Part::Tool(tool) = part else { continue };
            let op_start = tool
                .payload
                .summary()
                .ran()
                .or((a.created > 0).then_some(a.created));
            let pending_op = matches!(tool.status, ToolStatus::Pending | ToolStatus::Running);
            raw.push(RawOp {
                label: tool_operation(tool, attention && pending_op),
                status: tool.status.clone(),
                start: op_start,
                step_completed: completed,
                follow: follow_target(tool, &directory),
                tool: (**tool).clone(),
            });
        }
    }
    let busy = s.session_busy(session) || s.session_executing(session);
    let has_running = raw.iter().any(|o| o.status == ToolStatus::Running);
    let state = if attention {
        ExecState::Waiting
    } else if has_running || (busy && raw.last().is_some_and(|o| o.status == ToolStatus::Pending)) {
        ExecState::Executing
    } else if busy {
        ExecState::Processing
    } else if last_error {
        ExecState::Failed
    } else if !last_open || turn_end.is_some() {
        ExecState::Completed
    } else {
        ExecState::Processing
    };
    if raw.is_empty() && !state.active() {
        return None;
    }
    let mut ops: Vec<Op> = Vec::with_capacity(raw.len());
    for i in 0..raw.len() {
        let next_start = raw.get(i + 1).and_then(|o| o.start);
        let end = match (raw[i].start, next_start, raw[i].step_completed) {
            (Some(s), Some(n), _) if n >= s => Some(n),
            (Some(s), _, Some(c)) if c >= s => Some(c),
            _ => None,
        };
        ops.push(Op {
            label: raw[i].label.clone(),
            status: raw[i].status.clone(),
            start: raw[i].start,
            end,
            follow: raw[i].follow.clone(),
            tool: raw[i].tool.clone(),
        });
    }
    let title = match state {
        ExecState::Waiting => t!("rune.athelia.execution.waiting").to_owned(),
        ExecState::Executing => t!("rune.athelia.execution.executing").to_owned(),
        ExecState::Processing => t!("rune.athelia.execution.processing").to_owned(),
        ExecState::Failed => t!("rune.athelia.execution.failed").to_owned(),
        ExecState::Completed => {
            let duration = turn_start.zip(turn_end).map(|(s, e)| (e - s).max(0));
            match duration {
                Some(ms) if ms >= 100 => t!(
                    "rune.athelia.execution.completed",
                    duration = format_duration(ms)
                ),
                _ => t!("rune.athelia.execution.completed_summary").to_owned(),
            }
        }
        ExecState::Idle => t!("rune.athelia.execution.live").to_owned(),
    };
    // Live elapsed time uses the 1 Hz tracked clock only while work is actually ongoing, keeping
    // an idle/completed strip completely free of timer wakes.
    let live_now = if state.active() {
        Some(s.now_second_ms())
    } else {
        None
    };
    let elapsed_ms = turn_start.and_then(|s| {
        let end = if state.active() {
            live_now
        } else {
            turn_end.or_else(|| ops.iter().rev().find_map(|o| o.end))
        };
        end.map(|e| (e - s).max(0))
    });
    Some(TurnView {
        state,
        title,
        ops,
        elapsed_ms,
    })
}

fn format_duration(ms: i64) -> String {
    let ms = ms.max(0);
    if ms < 10_000 {
        format!("{:.1}s", ms as f64 / 1000.0)
    } else if ms < 60_000 {
        format!("{}s", (ms as f64 / 1000.0).round() as i64)
    } else {
        format!("{}m {}s", ms / 60_000, (ms % 60_000) / 1000)
    }
}

fn op_mark(p: &Pal, op: &Op, active: bool) -> El {
    match op.status {
        ToolStatus::Completed => icon(&ic::CHECK, 11.0)
            .color(if active { p.accent } else { p.icon_muted })
            .shrink(),
        ToolStatus::Running => el()
            .key("dot")
            .size(5.0, 5.0)
            .radius(2.5)
            .fill(p.accent)
            .shrink(),
        ToolStatus::Pending => el()
            .key("dot")
            .size(5.0, 5.0)
            .radius(2.5)
            .border(1.25, if active { p.warning } else { p.icon_muted })
            .shrink(),
        ToolStatus::Error => icon(&ic::WARNING, 11.0).color(p.warning).shrink(),
    }
}

fn op_chip(p: &Pal, session: &str, op: &Op, index: usize, highlight: bool) -> El {
    let ink = if highlight {
        p.text
    } else if op.status == ToolStatus::Error {
        p.warning
    } else {
        p.muted
    };
    let duration = op
        .start
        .zip(op.end)
        .map(|(s, e)| e - s)
        .filter(|ms| *ms >= 50)
        .map(format_duration);
    let mut chip = row()
        .key(format!("exec-op-{index}"))
        .gap(5.0)
        .center_y()
        .shrink()
        .min_w(0.0);
    if let Some(target) = &op.follow {
        let sid = session.to_owned();
        let target = target.clone();
        chip = chip
            .role("button")
            .label(op.label.clone())
            .help(t!(
                "rune.athelia.execution.open_evidence",
                target = target.path.clone()
            ))
            .focusable(true)
            .h(20.0)
            .px(3.0)
            .radius(4.0)
            .focus_inset(p)
            .hover(p.hover)
            .press(p.pressed)
            .on_press(move |s: &mut App, tx: &mut Tx| open_follow(s, &sid, &target, tx));
    }
    chip = chip.child(op_mark(p, op, highlight)).child(
        text(op.label.clone())
            .font(if highlight { OP_ACTIVE } else { OP_FONT })
            .color(ink)
            .truncate(),
    );
    chip.children(duration.map(|d| text(d).font(META).color(p.faint).shrink()))
}

fn control_button(
    p: &Pal,
    key: &str,
    glyph: &'static Icon,
    label: String,
    help: String,
    active: bool,
) -> El {
    let mut button = row()
        .key(key)
        .role("button")
        .label(label)
        .help(help)
        .focusable(true)
        .h(24.0)
        .px(5.0)
        .center_y()
        .radius(6.0)
        .hover_motion(INSTANT, INSTANT)
        .focus_inset(p)
        .child(icon(glyph, 14.0).color(if active { p.accent } else { p.icon_muted }));
    if active {
        button = button.fill(p.layer2);
    } else {
        button = button.hover(p.hover).press(p.pressed);
    }
    button
}

fn follow_button(p: &Pal, following: bool) -> El {
    let label = if following {
        t!("rune.athelia.execution.following").to_owned()
    } else {
        t!("rune.athelia.execution.follow").to_owned()
    };
    let mut button = row()
        .key("exec-follow")
        .role("button")
        .label(label.clone())
        .help(t!("rune.athelia.execution.follow_help"))
        .focusable(true)
        .h(24.0)
        .px(6.0)
        .gap(4.0)
        .center_y()
        .radius(6.0)
        .hover_motion(INSTANT, INSTANT)
        .focus_inset(p)
        .child(el().size(5.0, 5.0).radius(2.5).fill(if following {
            p.accent
        } else {
            p.icon_faint
        }))
        .child(
            text(label)
                .font(META)
                .color(if following { p.accent } else { p.muted }),
        )
        .on_press(|s: &mut App, tx: &mut Tx| toggle_follow(s, tx));
    if following {
        button = button.fill(p.layer2);
    } else {
        button = button.hover(p.hover).press(p.pressed);
    }
    button
}

fn controls(s: &App, p: &Pal) -> El {
    let following = s.execution_visibility.follow;
    let pinned = s.execution_visibility.pinned;
    let history = s.execution_visibility.history;
    let mut c = row().key("exec-controls").gap(3.0).center_y().shrink();
    c = c.child(
        control_button(
            p,
            "exec-live",
            &ic::OUTLINE_EYE,
            t!("rune.athelia.execution.hide").to_owned(),
            t!("rune.athelia.execution.hide_help").to_owned(),
            true,
        )
        .on_press(|s: &mut App, tx: &mut Tx| toggle_live(s, tx)),
    );
    c = c.child(follow_button(p, following));
    if following {
        c = c.child(
            control_button(
                p,
                "exec-pin",
                &ic::LOCK,
                t!("rune.athelia.execution.pin").to_owned(),
                if pinned {
                    t!("rune.athelia.execution.unpin_help").to_owned()
                } else {
                    t!("rune.athelia.execution.pin_help").to_owned()
                },
                pinned,
            )
            .on_press(|s: &mut App, tx: &mut Tx| toggle_pin(s, tx)),
        );
        c = c.child(
            control_button(
                p,
                "exec-return",
                &ic::ARROW_LEFT,
                t!("rune.athelia.execution.conversation").to_owned(),
                t!("rune.athelia.execution.conversation_help").to_owned(),
                false,
            )
            .on_press(|s: &mut App, tx: &mut Tx| return_to_conversation(s, tx)),
        );
    }
    c.child(
        control_button(
            p,
            "exec-history",
            &ic::BULLET_LIST,
            t!("rune.athelia.execution.history").to_owned(),
            if history {
                t!("rune.athelia.execution.history_close").to_owned()
            } else {
                t!("rune.athelia.execution.history_open").to_owned()
            },
            history,
        )
        .on_press(|s: &mut App, tx: &mut Tx| toggle_history(s, tx)),
    )
}

fn history_card(s: &App, p: &Pal, session: &str, view: &TurnView) -> El {
    let mut rows = col().key("exec-history-rows").w_full().gap(1.0);
    for (index, op) in view.ops.iter().enumerate() {
        let duration = op
            .start
            .zip(op.end)
            .map(|(s, e)| e - s)
            .filter(|ms| *ms >= 50)
            .map(format_duration);
        let mut row_el = row()
            .key(format!("exec-history-{index}"))
            .w_full()
            .h(28.0)
            .px(4.0)
            .gap(8.0)
            .center_y()
            .radius(5.0);
        if let Some(target) = &op.follow {
            let sid = session.to_owned();
            let target = target.clone();
            row_el = row_el
                .role("button")
                .label(op.label.clone())
                .help(t!(
                    "rune.athelia.execution.open_evidence",
                    target = target.path.clone()
                ))
                .focusable(true)
                .hover(p.hover)
                .press(p.pressed)
                .focus_inset(p)
                .on_press(move |s: &mut App, tx: &mut Tx| open_follow(s, &sid, &target, tx));
        }
        row_el = row_el
            .child(op_mark(p, op, false))
            .child(
                text(op.label.clone())
                    .font(OP_FONT)
                    .color(p.text)
                    .truncate()
                    .grow(1.0)
                    .shrink()
                    .min_w(0.0),
            )
            .children(duration.map(|d| text(d).font(META).color(p.faint).shrink()));
        rows = rows.child(row_el);
    }
    let list = session_view::scroller::scroller("execution-history-scroll").build::<App>(
        p,
        col().w_full().max_h(HISTORY_MAX_H).shrink().min_h(0.0),
        rows,
    );
    col()
        .key("execution-history")
        .w_full()
        .max_w(720.0)
        .padding(12.0)
        .gap(6.0)
        .radius(12.0)
        .fill(p.layer1)
        .border(1.0, p.border_muted)
        .box_shadow(Pal::ring_out(p.ring))
        .child(
            row()
                .key("exec-history-head")
                .w_full()
                .center_y()
                .gap(8.0)
                .child(
                    text(t!("rune.athelia.execution.operations_title"))
                        .font(HISTORY_TITLE)
                        .color(p.text)
                        .grow(1.0),
                )
                .child(
                    control_button(
                        p,
                        "exec-history-close",
                        &ic::CLOSE,
                        t!("rune.athelia.execution.history_close").to_owned(),
                        t!("rune.athelia.execution.history_close").to_owned(),
                        false,
                    )
                    .on_press(|s: &mut App, tx: &mut Tx| toggle_history(s, tx)),
                ),
        )
        .child(list)
}

fn latest_follow(view: &TurnView) -> Option<FollowTarget> {
    view.ops.iter().rev().find_map(|op| match op.status {
        ToolStatus::Running | ToolStatus::Completed => op.follow.clone(),
        _ => None,
    })
}

/// The operation whose real artifact the live stage should show right now.
///
/// While an operation is active it drives the stage (edits and shell commands open at once; a
/// read opens when its reading is done). Between operations the last completed stageable result
/// stays visible while the turn is still running, and the stage closes as soon as the turn
/// settles. No timers or fabricated dwell times are involved.
fn stage_op(view: &TurnView) -> Option<(usize, &Op, StageKind)> {
    if !matches!(
        view.state,
        ExecState::Processing | ExecState::Executing | ExecState::Waiting
    ) {
        return None;
    }
    if let Some((idx, op)) = view
        .ops
        .iter()
        .enumerate()
        .rev()
        .find(|(_, o)| matches!(o.status, ToolStatus::Pending | ToolStatus::Running))
    {
        let kind = op_stage_kind(&op.tool)?;
        // A read's file preview opens once the reading is done; while it runs the stage closes.
        if kind == StageKind::Read {
            return None;
        }
        return Some((idx, op, kind));
    }
    let (idx, op) = view
        .ops
        .iter()
        .enumerate()
        .rev()
        .find(|(_, o)| o.status == ToolStatus::Completed && op_stage_kind(&o.tool).is_some())?;
    Some((idx, op, op_stage_kind(&op.tool)?))
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum DiffKind {
    Context,
    Added,
    Removed,
}

struct DiffPreview {
    lines: Vec<(DiffKind, Option<u32>, String)>,
    added: usize,
    removed: usize,
    total_lines: usize,
    partial: bool,
}

/// Parses every file and every hunk of a real unified patch from edit/write metadata. Up to
/// `max_lines` changed/context lines are returned; `partial` is true when the patch continues
/// beyond that preview so the UI can disclose that it is showing only part of the diff.
fn diff_preview(patch: &str, max_lines: usize) -> Option<DiffPreview> {
    let mut all: Vec<(DiffKind, Option<u32>, String)> = Vec::new();
    let mut new_no: u32 = 0;
    let mut in_hunk = false;
    let mut added = 0usize;
    let mut removed = 0usize;
    for raw in patch.lines() {
        let line = raw.trim_end_matches('\r');
        if line.starts_with("Index: ") || line.starts_with("diff --git ") {
            in_hunk = false;
            continue;
        }
        if line.starts_with("@@ ") {
            let plus = line
                .split('+')
                .nth(1)
                .and_then(|rest| rest.split(|c: char| c == ',' || c == ' ').next())
                .and_then(|s| s.parse::<u32>().ok())
                .unwrap_or(1);
            new_no = plus;
            in_hunk = true;
            continue;
        }
        if !in_hunk {
            continue;
        }
        if line.starts_with("@@") {
            in_hunk = false;
            continue;
        }
        if line.starts_with('\\') {
            // "\ No newline at end of file"
            continue;
        }
        let (kind, body) = if let Some(t) = line.strip_prefix('+') {
            (DiffKind::Added, t)
        } else if let Some(t) = line.strip_prefix('-') {
            (DiffKind::Removed, t)
        } else if let Some(t) = line.strip_prefix(' ') {
            (DiffKind::Context, t)
        } else if line.is_empty() {
            (DiffKind::Context, "")
        } else {
            continue;
        };
        let (number, added_inc, removed_inc) = match kind {
            DiffKind::Added => {
                let n = new_no;
                new_no = new_no.saturating_add(1);
                (Some(n), 1, 0)
            }
            DiffKind::Removed => (None, 0, 1),
            DiffKind::Context => {
                let n = new_no;
                new_no = new_no.saturating_add(1);
                (Some(n), 0, 0)
            }
        };
        added += added_inc;
        removed += removed_inc;
        all.push((kind, number, clip_chars(&body.replace('\t', "    "), 140)));
    }
    if !all.iter().any(|(kind, _, _)| *kind != DiffKind::Context) {
        return None;
    }
    let total_lines = all.len();
    let mut lines = all;
    let partial = if lines.len() > max_lines {
        lines.truncate(max_lines);
        true
    } else {
        let first_change = lines
            .iter()
            .position(|(kind, _, _)| *kind != DiffKind::Context)
            .unwrap_or(0);
        let start = first_change.saturating_sub(2);
        if start > 0 {
            lines.drain(0..start);
        }
        false
    };
    if lines.is_empty() {
        return None;
    }
    Some(DiffPreview {
        lines,
        added,
        removed,
        total_lines,
        partial,
    })
}

/// All file patches carried by an edit/write tool payload, in order (multiple files included).
fn all_file_patches(tool: &ToolPart) -> String {
    let count = tool.payload.summary().files().len().max(1);
    let mut out: Vec<String> = Vec::new();
    for i in 0..count {
        if let Some(p) = tool.payload.file_patch(i)
            && !p.trim().is_empty()
        {
            out.push(p);
        }
    }
    if out.is_empty()
        && let Some(p) = tool.payload.file_patch(0)
    {
        out.push(p);
    }
    out.join("\n")
}

/// Parses the recorded result text of a completed `read` tool call into a settled, historical
/// preview (the content as it was read at operation time, independent of later file changes).
fn parse_read_output(text: &str) -> Option<FilePreview> {
    let mut lines: Vec<(u32, String)> = Vec::new();
    let mut header_end: Option<u32> = None;
    for raw in text.lines() {
        let line = raw.trim_end_matches('\r');
        if line.starts_with("Read file ") {
            if let Some(idx) = line.rfind("lines ") {
                let mut parts = line[idx + 6..].split('-');
                let start = parts.next().and_then(|s| s.trim().parse::<u32>().ok());
                let end = parts.next().and_then(|s| s.trim().parse::<u32>().ok());
                if let (Some(_), Some(b)) = (start, end) {
                    header_end = Some(b);
                }
            }
            continue;
        }
        let Some(colon) = line.find(": ") else {
            continue;
        };
        let (num_part, rest) = line.split_at(colon);
        if let Ok(n) = num_part.trim().parse::<u32>() {
            let content = rest.strip_prefix(": ").unwrap_or("");
            lines.push((n, clip_chars(&content.replace('\t', "    "), 140)));
        }
    }
    if lines.is_empty() {
        return None;
    }
    let start = lines.first().map(|(n, _)| *n).unwrap_or(1);
    let end = lines.last().map(|(n, _)| *n).unwrap_or(start);
    let total = header_end.unwrap_or(end).max(end) as usize;
    Some(FilePreview::Text {
        lines,
        total,
        start,
        end,
        focus: None,
    })
}

fn historical_read_preview(op: &Op) -> Option<FilePreview> {
    let text = op.tool.payload.output(&op.status)?;
    let Some(FilePreview::Text { lines, total, .. }) = parse_read_output(&text) else {
        return None;
    };
    let hint = op
        .follow
        .as_ref()
        .and_then(|f| f.lines.map(|(a, _)| a))
        .unwrap_or(1)
        .max(1);
    let start_idx = lines.iter().position(|(n, _)| *n >= hint).unwrap_or(0);
    let shown: Vec<(u32, String)> = lines
        .into_iter()
        .skip(start_idx)
        .take(STAGE_FILE_LINES)
        .collect();
    if shown.is_empty() {
        return None;
    }
    let start = shown.first().map(|(n, _)| *n).unwrap_or(1);
    let end = shown.last().map(|(n, _)| *n).unwrap_or(start);
    Some(FilePreview::Text {
        lines: shown,
        total,
        start,
        end,
        focus: None,
    })
}

fn edit_focus_string(tool: &ToolPart, prefer_new: bool) -> Option<String> {
    let input = tool.payload.input();
    let pick = |keys: &[&str]| -> Option<String> {
        keys.iter().find_map(|k| {
            input
                .get(*k)
                .and_then(|v| v.as_str())
                .filter(|s| !s.trim().is_empty())
                .map(str::to_owned)
        })
    };
    let old = pick(&["oldString", "old_string", "oldText"]);
    let new = pick(&["newString", "new_string", "newText", "content"]);
    if prefer_new { new.or(old) } else { old.or(new) }
}

enum FilePreview {
    Loading,
    Text {
        lines: Vec<(u32, String)>,
        total: usize,
        start: u32,
        end: u32,
        focus: Option<u32>,
    },
    Empty,
    Binary,
    Missing,
    Failed,
}

#[allow(clippy::too_many_arguments)]
fn file_preview(
    s: &App,
    session: &str,
    path: &str,
    hint_start: Option<u32>,
    focus: Option<&str>,
    max_lines: usize,
) -> FilePreview {
    // Tracked read of the existing files engine: when the file's read lands (or an edit's forced
    // refresh returns), the execution panel rebuilds with the new real content.
    let Some(ws) = s.files().sessions.get(session) else {
        return FilePreview::Loading;
    };
    let Some(doc) = ws.docs.get(path) else {
        return FilePreview::Loading;
    };
    let content = doc.content();
    if content.is_loading() {
        return FilePreview::Loading;
    }
    if content.is_binary() {
        return FilePreview::Binary;
    }
    if content.is_missing() {
        return FilePreview::Missing;
    }
    if content.is_failed() {
        return FilePreview::Failed;
    }
    if !content.is_text() {
        return FilePreview::Failed;
    }
    let text = doc.text();
    if text.is_empty() {
        return FilePreview::Empty;
    }
    let all: Vec<&str> = text.lines().collect();
    let total = all.len();
    if total == 0 {
        return FilePreview::Empty;
    }
    let mut start = hint_start.map(|n| n.max(1) as usize).unwrap_or(1);
    let mut focus_line = None;
    if let Some(needle) = focus {
        let first = needle
            .lines()
            .map(str::trim_end)
            .find(|l| !l.trim().is_empty());
        if let Some(first) = first
            && let Some(pos) = all
                .iter()
                .position(|l| l.trim_end() == first || l.trim() == first.trim())
        {
            focus_line = Some((pos + 1) as u32);
            // Keep one real context line above the changed area when possible.
            start = pos.max(1);
        }
    }
    let start_idx = start.saturating_sub(1).min(total.saturating_sub(1));
    let start_no = (start_idx + 1) as u32;
    let mut lines = Vec::new();
    for (i, line) in all.iter().skip(start_idx).take(max_lines).enumerate() {
        let number = start_no + i as u32;
        lines.push((number, clip_chars(&line.replace('\t', "    "), 140)));
    }
    let end_no = lines.last().map(|(n, _)| *n).unwrap_or(start_no);
    FilePreview::Text {
        lines,
        total,
        start: start_no,
        end: end_no,
        focus: focus_line,
    }
}

fn stage_chip(p: &Pal, label: String, color: rune::Color) -> El {
    row()
        .key("stage-chip")
        .h(18.0)
        .px(6.0)
        .center_y()
        .radius(5.0)
        .fill(color.alpha(0.12))
        .child(text(label).font(META).color(color))
}

fn stage_card(op: &Op, p: &Pal, header: El, body: El) -> El {
    col()
        .key(format!("execution-stage-{}", op.tool.id))
        .w_full()
        .max_w(720.0)
        .pt(9.0)
        .pb(9.0)
        .gap(6.0)
        .radius(12.0)
        .fill(p.layer1.alpha(0.88))
        .border(1.0, p.border_muted)
        .box_shadow(Pal::ring_out(p.ring))
        .child(header)
        .child(body)
}

fn file_line_row(p: &Pal, key: String, number: u32, line: &str, highlight: bool) -> El {
    let mut row_el = row()
        .key(key)
        .w_full()
        .h(17.0)
        .px(6.0)
        .gap(8.0)
        .center_y()
        .radius(4.0);
    if highlight {
        row_el = row_el.fill(p.accent.alpha(0.12));
    }
    row_el
        .child(
            text(format!("{number:>4}"))
                .font(STAGE_CODE)
                .color(if highlight { p.muted } else { p.faint })
                .shrink(),
        )
        .child(
            text(line.to_owned())
                .font(STAGE_CODE)
                .color(p.text)
                .truncate()
                .grow(1.0)
                .shrink()
                .min_w(0.0),
        )
}

fn diff_line_row(p: &Pal, key: String, kind: DiffKind, number: Option<u32>, line: &str) -> El {
    let (fill, marker_color, text_color) = match kind {
        DiffKind::Added => (Some(p.accent.alpha(0.14)), p.accent, p.text),
        DiffKind::Removed => (Some(p.danger.alpha(0.12)), p.danger, p.muted),
        DiffKind::Context => (None, p.faint, p.muted),
    };
    let marker = match kind {
        DiffKind::Added => "+",
        DiffKind::Removed => "-",
        DiffKind::Context => " ",
    };
    let num = number
        .map(|n| format!("{n:>4}"))
        .unwrap_or_else(|| "    ".to_owned());
    let mut row_el = row()
        .key(key)
        .w_full()
        .h(17.0)
        .px(6.0)
        .gap(6.0)
        .center_y()
        .radius(4.0);
    if let Some(fill) = fill {
        row_el = row_el.fill(fill);
    }
    row_el
        .child(text(marker).font(STAGE_CODE).color(marker_color).shrink())
        .child(
            text(num)
                .font(STAGE_CODE)
                .color(if kind == DiffKind::Added {
                    p.muted
                } else {
                    p.faint
                })
                .shrink(),
        )
        .child(
            text(line.to_owned())
                .font(STAGE_CODE)
                .color(text_color)
                .truncate()
                .grow(1.0)
                .shrink()
                .min_w(0.0),
        )
}

fn file_stage(
    s: &App,
    p: &Pal,
    session: &str,
    op: &Op,
    kind: StageKind,
    waiting: bool,
) -> Option<El> {
    let path = op.follow.as_ref()?.path.clone();
    let (chip_label, chip_color) = match (kind, &op.status) {
        (StageKind::Read, _) => (t!("rune.athelia.execution.stage.read").to_owned(), p.accent),
        (StageKind::Edit, ToolStatus::Pending) => (
            t!("rune.athelia.execution.stage.proposed").to_owned(),
            p.warning,
        ),
        // While a permission request holds the edit, the tool is reported running; label it
        // honestly as the proposed edit that is still waiting for approval.
        (StageKind::Edit, ToolStatus::Running) if waiting => (
            t!("rune.athelia.execution.stage.proposed").to_owned(),
            p.warning,
        ),
        (StageKind::Edit, ToolStatus::Running) => (
            t!("rune.athelia.execution.stage.editing").to_owned(),
            p.accent,
        ),
        (StageKind::Edit, ToolStatus::Completed) => (
            t!("rune.athelia.execution.stage.edited").to_owned(),
            p.accent,
        ),
        (StageKind::Edit, ToolStatus::Error) => (
            t!("rune.athelia.execution.stage.failed").to_owned(),
            p.warning,
        ),
        _ => (String::new(), p.muted),
    };
    let mut meta_items: Vec<El> = Vec::new();
    let mut body = col().key("stage-body").w_full().px(6.0).gap(1.0).shrink();
    let completed_edit = kind == StageKind::Edit && op.status == ToolStatus::Completed;
    let completed_read = kind == StageKind::Read && op.status == ToolStatus::Completed;
    let mut rendered = false;
    if completed_edit {
        let patch = all_file_patches(&op.tool);
        if let Some(diff) = diff_preview(&patch, STAGE_DIFF_LINES) {
            rendered = true;
            let files = op.tool.payload.summary().files();
            let (added, removed) = if files.is_empty() {
                (diff.added as u64, diff.removed as u64)
            } else {
                (
                    files.iter().map(|f| f.additions).sum::<u64>(),
                    files.iter().map(|f| f.deletions).sum::<u64>(),
                )
            };
            meta_items.push(
                text(format!("+{added} -{removed}"))
                    .font(META)
                    .color(p.muted)
                    .shrink(),
            );
            if diff.partial {
                meta_items.push(
                    text(t!(
                        "rune.athelia.execution.stage.diff_partial",
                        shown = diff.lines.len(),
                        total = diff.total_lines
                    ))
                    .font(META)
                    .color(p.warning)
                    .shrink(),
                );
            }
            let mut rows: Vec<El> = Vec::with_capacity(diff.lines.len());
            for (i, (diff_kind, number, content)) in diff.lines.iter().enumerate() {
                rows.push(diff_line_row(
                    p,
                    format!("stage-diff-{i}"),
                    *diff_kind,
                    *number,
                    content,
                ));
            }
            // Keep the stage card compact: long diffs scroll inside the card (full diff access)
            // instead of growing past the viewport and hiding the totals/partial badge.
            if rows.len() > 12 {
                let inner = col()
                    .key("stage-diff-body")
                    .w_full()
                    .gap(1.0)
                    .children(rows);
                let scrolled = session_view::scroller::scroller("stage-diff-scroll").build::<App>(
                    p,
                    col().w_full().max_h(238.0).shrink().min_h(0.0),
                    inner,
                );
                body = body.child(scrolled);
            } else {
                for row_el in rows {
                    body = body.child(row_el);
                }
            }
        }
    }
    // Completed reads show the content recorded with the operation (historical evidence),
    // independent of any later edits to the workspace file.
    if !rendered
        && completed_read
        && let Some(FilePreview::Text {
            lines,
            total,
            start,
            end,
            focus,
        }) = historical_read_preview(op)
    {
        rendered = true;
        meta_items.push(
            text(t!(
                "rune.athelia.execution.stage.lines",
                start = start,
                end = end,
                total = total
            ))
            .font(META)
            .color(p.muted)
            .shrink(),
        );
        for (number, content) in lines {
            let highlight = focus == Some(number);
            body = body.child(file_line_row(
                p,
                format!("stage-line-{number}"),
                number,
                &content,
                highlight,
            ));
        }
    }
    if !rendered {
        // Live workspace document fallback (proposed edits, or when a completed operation's
        // recorded output cannot be parsed). Label it as the current file so it is never
        // mistaken for historical evidence.
        if kind == StageKind::Edit || completed_read {
            meta_items.push(
                text(t!("rune.athelia.execution.stage.current_file"))
                    .font(META)
                    .color(p.muted)
                    .shrink(),
            );
        }
        let focus = if kind == StageKind::Edit {
            edit_focus_string(&op.tool, completed_edit)
        } else {
            None
        };
        let hint = op.follow.as_ref().and_then(|f| f.lines.map(|(a, _)| a));
        match file_preview(s, session, &path, hint, focus.as_deref(), STAGE_FILE_LINES) {
            FilePreview::Loading => {
                body = body.child(
                    text(t!(
                        "rune.athelia.execution.stage.loading",
                        target = path.clone()
                    ))
                    .font(META)
                    .color(p.muted)
                    .px(6.0)
                    .py(3.0),
                );
            }
            FilePreview::Empty => {
                body = body.child(
                    text(t!("rune.athelia.execution.stage.empty"))
                        .font(META)
                        .color(p.muted)
                        .px(6.0)
                        .py(3.0),
                );
            }
            FilePreview::Binary => {
                body = body.child(
                    text(t!("rune.athelia.execution.stage.binary"))
                        .font(META)
                        .color(p.muted)
                        .px(6.0)
                        .py(3.0),
                );
            }
            FilePreview::Missing => {
                body = body.child(
                    text(t!("rune.athelia.execution.stage.missing"))
                        .font(META)
                        .color(p.muted)
                        .px(6.0)
                        .py(3.0),
                );
            }
            FilePreview::Failed => {
                body = body.child(
                    text(t!("rune.athelia.execution.stage.unavailable"))
                        .font(META)
                        .color(p.muted)
                        .px(6.0)
                        .py(3.0),
                );
            }
            FilePreview::Text {
                lines,
                total,
                start,
                end,
                focus,
            } => {
                meta_items.push(
                    text(t!(
                        "rune.athelia.execution.stage.lines",
                        start = start,
                        end = end,
                        total = total
                    ))
                    .font(META)
                    .color(p.muted)
                    .shrink(),
                );
                for (number, content) in lines {
                    let highlight = focus == Some(number);
                    body = body.child(file_line_row(
                        p,
                        format!("stage-line-{number}"),
                        number,
                        &content,
                        highlight,
                    ));
                }
            }
        }
    }
    let header = row()
        .key("stage-head")
        .w_full()
        .px(12.0)
        .gap(8.0)
        .center_y()
        .shrink()
        .child(icon(&ic::FILE_DOCUMENT, 13.0).color(p.icon_muted).shrink())
        .child(
            text(path)
                .font(STAGE_PATH)
                .color(p.text)
                .truncate()
                .grow(1.0)
                .shrink()
                .min_w(0.0),
        )
        .children(meta_items)
        .child(stage_chip(p, chip_label, chip_color));
    Some(stage_card(op, p, header, body))
}

fn shell_stage(p: &Pal, op: &Op, waiting: bool) -> El {
    let summary = op.tool.payload.summary();
    let command = summary
        .input
        .command()
        .map(str::to_owned)
        .or_else(|| summary.command().map(str::to_owned))
        .unwrap_or_else(|| op.label.clone());
    let completed = op.status == ToolStatus::Completed;
    let failed = op.status == ToolStatus::Error;
    let pending_approval =
        waiting && matches!(op.status, ToolStatus::Pending | ToolStatus::Running);
    let (chip_label, chip_color) = if completed {
        match summary.exit() {
            Some(0) => (
                t!("rune.athelia.execution.stage.exit", code = 0).to_owned(),
                p.success,
            ),
            Some(code) => (
                t!("rune.athelia.execution.stage.exit", code = code).to_owned(),
                p.warning,
            ),
            None => (t!("rune.athelia.execution.stage.done").to_owned(), p.muted),
        }
    } else if failed {
        (
            t!("rune.athelia.execution.stage.failed").to_owned(),
            p.warning,
        )
    } else if pending_approval {
        (
            t!("rune.athelia.execution.stage.awaiting_approval").to_owned(),
            p.warning,
        )
    } else {
        (
            t!("rune.athelia.execution.stage.running").to_owned(),
            p.accent,
        )
    };
    // Genuine tail of the real output: failure messages at the end of long output stay visible.
    let raw = op
        .tool
        .payload
        .output_suffix(&op.status, STAGE_OUTPUT_LIMIT)
        .map(|c| c.into_owned())
        .unwrap_or_default();
    let truncated = op.tool.payload.output_len(&op.status) > STAGE_OUTPUT_LIMIT;
    let normalized = raw.replace('\r', "");
    let mut lines: Vec<String> = normalized
        .split('\n')
        .map(|l| clip_chars(&l.replace('\t', "    "), 140))
        .collect();
    while lines.last().is_some_and(|l| l.trim().is_empty()) {
        lines.pop();
    }
    if lines.len() > STAGE_SHELL_LINES {
        lines = lines.split_off(lines.len() - STAGE_SHELL_LINES);
    }
    let mut body = col().key("stage-body").w_full().px(12.0).gap(1.0).shrink();
    if lines.is_empty() {
        body = body.child(
            text(t!("rune.athelia.execution.stage.no_output"))
                .font(STAGE_CODE)
                .color(p.faint),
        );
    } else {
        if truncated {
            body = body.child(
                text(t!("rune.athelia.execution.stage.truncated_earlier"))
                    .font(META)
                    .color(p.faint),
            );
        }
        for (i, line) in lines.iter().enumerate() {
            body = body.child(
                text(line.clone())
                    .key(format!("stage-out-{i}"))
                    .font(STAGE_CODE)
                    .color(if failed {
                        p.warning
                    } else {
                        p.text.alpha(0.88)
                    })
                    .truncate(),
            );
        }
    }
    let header = row()
        .key("stage-head")
        .w_full()
        .px(12.0)
        .gap(8.0)
        .center_y()
        .shrink()
        .child(icon(&ic::TERMINAL, 13.0).color(p.icon_muted).shrink())
        .child(
            text(format!("$ {command}"))
                .font(STAGE_PATH)
                .color(p.text)
                .truncate()
                .grow(1.0)
                .shrink()
                .min_w(0.0),
        )
        .child(stage_chip(p, chip_label, chip_color));
    stage_card(op, p, header, body)
}

fn stage_request(session: &str, op: &Op, kind: StageKind) -> Option<(String, String, bool, bool)> {
    let path = op.follow.as_ref()?.path.clone();
    let key = format!(
        "{session}:{}:{}:{:x}",
        op.tool.id,
        status_key(&op.status),
        op.tool.payload.summary().metadata_hash
    );
    // Read previews render the content recorded with the read operation itself, so they no
    // longer depend on fetching the current workspace document.
    let force =
        kind == StageKind::Edit && matches!(op.status, ToolStatus::Running | ToolStatus::Completed);
    let ensure = kind == StageKind::Edit && op.status == ToolStatus::Pending;
    Some((key, path, force, ensure))
}

/// The live work stage rendered inline inside the running turn's tail (below the work steps,
/// above the Working status). It follows the current operation's real artifact: read previews
/// open when the read lands, edits show the proposed/real file and applied patch, and shell
/// calls show the real command and output. The next operation replaces it; the settled turn
/// closes it automatically.
pub(super) fn inline_stage(s: &App, p: &Pal, session: &str) -> Option<El> {
    let vis = *rune::Tracked::untracked(&s.execution_visibility);
    // Live activity off -> no stage; expanded operation history is an overlay under the strip,
    // so the inline stage steps aside while it is open instead of colliding beneath it.
    if !vis.live || vis.history {
        return None;
    }
    let view = build_turn(s, session)?;
    let (_, op, kind) = stage_op(&view)?;
    let waiting = view.state == ExecState::Waiting;
    let stage = match kind {
        StageKind::Shell => shell_stage(p, op, waiting),
        StageKind::Read | StageKind::Edit => file_stage(s, p, session, op, kind, waiting)?,
    };
    let stage_req = stage_request(session, op, kind);
    let sid = session.to_owned();
    Some(stage.on_layout_tx(move |s: &mut App, _rect, _tx: &mut Tx| {
        if let Some((key, path, force, ensure)) = &stage_req
            && s.execution_follow.stage.as_deref() != Some(key.as_str())
        {
            s.execution_follow.stage = Some(key.clone());
            if *force {
                crate::files::read_file(s, &sid, path, true);
            } else if *ensure {
                s.ensure_file_loaded(&sid, path);
            }
        }
    }))
}

/// Memo stamp for the inline live stage: refreshes the timeline area when the selected stage
/// operation/state changes (so read previews open when the read lands and each tool swap mounts
/// its own card) or when the shown session's file documents load/refresh.
pub(super) fn inline_stage_stamp(s: &App, session: &str) -> u64 {
    use std::hash::{DefaultHasher, Hash, Hasher};
    let vis = *rune::Tracked::untracked(&s.execution_visibility);
    let docs = s
        .files_untracked()
        .sessions
        .get(session)
        .map(|ws| ws.docs_rev)
        .unwrap_or(0);
    let Some(view) = build_turn(s, session) else {
        return docs ^ u64::from(vis.live);
    };
    let state_tag = match view.state {
        ExecState::Idle => 0u8,
        ExecState::Processing => 1,
        ExecState::Executing => 2,
        ExecState::Waiting => 3,
        ExecState::Completed => 4,
        ExecState::Failed => 5,
    };
    let selected = (vis.live && !vis.history)
        .then(|| stage_op(&view))
        .flatten();
    let mut h = DefaultHasher::new();
    (state_tag, vis.live, vis.history, docs).hash(&mut h);
    if let Some((idx, op, kind)) = selected {
        (
            idx,
            op.tool.id.as_ref(),
            status_key(&op.status),
            op.tool.payload.summary().metadata_hash,
            kind,
        )
            .hash(&mut h);
    }
    h.finish()
}

/// The pinned live execution strip, mounted under the session header when the latest turn has
/// real tool activity. Its `region_with` rebuilds independently from the timeline; active turns
/// subscribe to the 1 Hz clock for elapsed time only.
pub(super) fn overlay(s: &App, p: &Pal, session: &str) -> El {
    let live = s.execution_visibility.live;
    let inset = inset(s);
    let mut root = col()
        .key(format!("execution-panel-{session}"))
        .pin(
            Some(0.0),
            Some(session_view::style::HEADER_H),
            Some(0.0),
            None,
        )
        .paint_order(2)
        .w_full()
        .items_center();
    let Some(view) = build_turn(s, session) else {
        return root.child(
            col()
                .key("execution-strip-mask")
                .w_full()
                .h(inset)
                .fill(p.bg_base),
        );
    };
    let reduced = session_view::TimelineHost::reduced_motion(s);
    let elapsed = view.elapsed_ms.map(format_duration);
    let meta = if view.state.active() {
        elapsed
    } else {
        Some(t!(
            "rune.athelia.execution.operations",
            count = view.ops.len()
        ))
    };
    let strip = if live {
        let shown_ops: Vec<(usize, &Op)> = view
            .ops
            .iter()
            .enumerate()
            .skip(view.ops.len().saturating_sub(3))
            .collect();
        let earlier = view.ops.len().saturating_sub(shown_ops.len());
        let last_idx = view.ops.len().saturating_sub(1);
        let active_status = view.state.active();
        let mut chips = row()
            .key("exec-ops")
            .gap(7.0)
            .center_y()
            .w_full()
            .min_w(0.0)
            .clip_x();
        if earlier > 0 {
            chips = chips.child(
                text(t!("rune.athelia.execution.earlier", count = earlier))
                    .font(META)
                    .color(p.faint)
                    .shrink(),
            );
        }
        for (pos, &(idx, op)) in shown_ops.iter().enumerate() {
            if earlier > 0 || pos > 0 {
                chips = chips.child(icon(&ic::CHEVRON_RIGHT, 11.0).color(p.icon_faint).shrink());
            }
            let highlight = idx == last_idx
                && (active_status
                    || matches!(
                        op.status,
                        ToolStatus::Running | ToolStatus::Pending | ToolStatus::Error
                    ));
            chips = chips.child(op_chip(p, session, op, idx, highlight));
        }
        let accessible = view
            .ops
            .iter()
            .map(|o| o.label.as_str())
            .collect::<Vec<_>>()
            .join(", ");
        row()
            .key("execution-card")
            .role("status")
            .label(format!("{} - {}", view.title, accessible))
            .w_full()
            .max_w(720.0)
            .h(CARD_H)
            .px(14.0)
            .py(10.0)
            .gap(12.0)
            .center_y()
            .radius(12.0)
            .fill(p.layer1)
            .border(1.0, p.border_muted)
            .box_shadow(Pal::ring_out(p.ring))
            .child(glyph(view.state, 30.0, reduced, p))
            .child(
                col()
                    .key("exec-copy")
                    .grow(1.0)
                    .shrink()
                    .min_w(0.0)
                    .gap(5.0)
                    .child(
                        row()
                            .key("exec-head")
                            .w_full()
                            .center_y()
                            .gap(5.0)
                            .child(
                                text(view.title.clone())
                                    .font(TITLE)
                                    .color(p.text)
                                    .truncate()
                                    .grow(1.0)
                                    .shrink()
                                    .min_w(0.0),
                            )
                            .children(meta.map(|e| text(e).font(META).color(p.faint).shrink()))
                            .child(controls(s, p)),
                    )
                    .child(chips),
            )
    } else {
        row()
            .key("execution-card-compact")
            .role("status")
            .label(view.title.clone())
            .w_full()
            .max_w(720.0)
            .h(COMPACT_CARD_H)
            .px(14.0)
            .py(6.0)
            .gap(10.0)
            .center_y()
            .radius(10.0)
            .fill(p.layer1)
            .border(1.0, p.border_muted)
            .box_shadow(Pal::ring_out(p.ring))
            .child(glyph(view.state, 22.0, reduced, p))
            .child(
                text(view.title.clone())
                    .font(TITLE)
                    .color(p.text)
                    .truncate()
                    .grow(1.0)
                    .shrink()
                    .min_w(0.0),
            )
            .children(meta.map(|e| text(e).font(META).color(p.faint).shrink()))
            .child(
                control_button(
                    p,
                    "exec-live-show",
                    &ic::OUTLINE_EYE_SLASH,
                    t!("rune.athelia.execution.show").to_owned(),
                    t!("rune.athelia.execution.show_help").to_owned(),
                    false,
                )
                .on_press(|s: &mut App, tx: &mut Tx| toggle_live(s, tx)),
            )
    };
    // Only the strip area paints the opaque timeline mask. The live work stage renders inline
    // inside the running turn's tail in the conversation (see `inline_stage`), not under the strip.
    let strip_h = if live { CARD_H } else { COMPACT_CARD_H };
    let strip_pb = (inset - 8.0 - strip_h).max(6.0);
    let strip_wrap = col()
        .key("execution-strip-wrap")
        .w_full()
        .items_center()
        .fill(p.bg_base)
        .pt(8.0)
        .pb(strip_pb)
        .child(strip);
    root = root.child(strip_wrap);
    if live && s.execution_visibility.history {
        root = root.child(history_card(s, p, session, &view).mt(6.0));
    }
    let follow = latest_follow(&view);
    let follow_session = session.to_owned();
    root = root.on_layout_tx(move |s: &mut App, _rect, tx: &mut Tx| {
        if !s.execution_visibility.follow || s.execution_visibility.pinned {
            return;
        }
        let Some(target) = follow.as_ref() else {
            return;
        };
        if s.active_session_id() != Some(follow_session.as_str()) {
            return;
        }
        if s.execution_follow.last.as_deref() == Some(target.op.as_str()) {
            return;
        }
        s.execution_follow.last = Some(target.op.clone());
        open_follow(s, &follow_session, target, tx);
    });
    root
}
