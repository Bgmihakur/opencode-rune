//! Observable Intelligence: Athelia's live execution surface for a session.
//!
//! Everything shown here comes from real transcript and run state:
//! - the Athelia state glyph reflects Idle / Processing / Executing / Waiting / Completed / Failed;
//! - the activity strip lists the latest turn's actual tool operations, their observed status,
//!   and durations only when both start and end timestamps exist in the transcript;
//! - no progress percentages, fabricated steps, reasoning text, or artificial delays are used.
//!
//! The strip sits under the session header and reserves a fixed top inset in the timeline while
//! its region rebuilds independently (1 Hz only while an operation is live).

use opencode_i18n::t;
use opencode_kit::model::{Message, Part, ToolStatus, Transcript};
use rune::{AnimRate, LoopSpec};

use super::*;

/// Height reserved below the 48 pt header while the execution strip is present.
pub(super) const INSET: f32 = 104.0;
const CARD_H: f32 = 74.0;

const TITLE: TextStyle = TextStyle::new(13.0, 530.0).lh(18.0).tracking(-0.05);
const OP_FONT: TextStyle = TextStyle::new(12.0, 440.0).lh(16.0).tracking(-0.01);
const OP_ACTIVE: TextStyle = TextStyle::new(12.0, 530.0).lh(16.0).tracking(-0.01);
const META: TextStyle = TextStyle::new(11.0, 440.0)
    .lh(16.0)
    .tracking(0.02)
    .features("\"tnum\"");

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

struct RawOp {
    label: String,
    status: ToolStatus,
    start: Option<i64>,
    step_completed: Option<i64>,
}

struct Op {
    label: String,
    status: ToolStatus,
    start: Option<i64>,
    end: Option<i64>,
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

fn tool_operation(tool: &opencode_kit::model::ToolPart) -> String {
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

fn turn_transcript<'a>(s: &'a App, session: &str) -> Option<&'a Transcript> {
    // Tracked read: the execution strip region subscribes to transcript updates so tool status
    // transitions (Pending -> Running -> Completed/Error) repaint immediately.
    s.transcripts.get(session)
}

/// Whether the latest turn of `session` contains real tool operations (so the strip has something
/// truthful to show and the timeline must reserve its inset).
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
    let mut raw: Vec<RawOp> = Vec::new();
    let mut turn_start: Option<i64> = user_start;
    let mut turn_end: Option<i64> = None;
    let mut last_open = false;
    let mut last_error = false;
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
            raw.push(RawOp {
                label: tool_operation(tool),
                status: tool.status.clone(),
                start: op_start,
                step_completed: completed,
            });
        }
    }
    let attention = s.family_requests(session).0.is_some();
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
    // Pair each operation's actual start timestamp with the next observed timestamp (next
    // operation's start or its assistant step's completion). Missing bounds stay unshown.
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
        });
    }
    let latest_running = ops.iter().rev().find(|o| o.status == ToolStatus::Running);
    let title = match state {
        ExecState::Waiting => t!("rune.athelia.execution.waiting").to_owned(),
        ExecState::Executing => latest_running
            .map(|o| o.label.clone())
            .unwrap_or_else(|| t!("rune.athelia.execution.executing").to_owned()),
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

fn op_chip(p: &Pal, op: &Op, index: usize, highlight: bool) -> El {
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
    row()
        .key(format!("exec-op-{index}"))
        .gap(5.0)
        .center_y()
        .shrink()
        .min_w(0.0)
        .child(op_mark(p, op, highlight))
        .child(
            text(op.label.clone())
                .font(if highlight { OP_ACTIVE } else { OP_FONT })
                .color(ink)
                .truncate(),
        )
        .children(duration.map(|d| text(d).font(META).color(p.faint).shrink()))
}

/// The pinned live execution strip, mounted under the session header when the latest turn has
/// real tool activity. Its `region_with` rebuilds independently from the timeline; active turns
/// subscribe to the 1 Hz clock for elapsed time only.
pub(super) fn overlay(s: &App, p: &Pal, session: &str) -> El {
    let root = col()
        .key(format!("execution-panel-{session}"))
        .pin(
            Some(0.0),
            Some(session_view::style::HEADER_H),
            Some(0.0),
            None,
        )
        .paint_order(2)
        .w_full()
        .h(INSET)
        .fill(p.bg_base)
        .items_center()
        .pt(8.0);
    let Some(view) = build_turn(s, session) else {
        return root;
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
        chips = chips.child(op_chip(p, op, idx, highlight));
    }
    let accessible = view
        .ops
        .iter()
        .map(|o| o.label.as_str())
        .collect::<Vec<_>>()
        .join(", ");
    let card = row()
        .key("execution-card")
        .role("status")
        .label(format!("{} — {}", view.title, accessible))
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
                        .gap(8.0)
                        .child(
                            text(view.title.clone())
                                .font(TITLE)
                                .color(p.text)
                                .truncate()
                                .grow(1.0)
                                .shrink()
                                .min_w(0.0),
                        )
                        .children(meta.map(|e| text(e).font(META).color(p.faint).shrink())),
                )
                .child(chips),
        );
    root.child(card)
}
