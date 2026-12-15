//! Athelia's new-session homepage presentation.
//!
//! This is the product-level landing surface shown on `Route::Draft`: a restrained typographic
//! identity, the real composer with compact project/workspace context, an execution-strategy
//! control backed by real model reasoning variants, contextual starters that prefill the
//! composer, and the most recent sessions for resuming work. The surrounding OpenCode engine,
//! session timeline, pickers and composer behaviour stay intact.

use super::*;
use crate::pickers::menu::{CloseReason, EntryFocus, Gesture};
use crate::pickers::{Kind, PickerHost as _};
use opencode_i18n::t;

/// Width shared by the composer, context row, starters and recent-session list.
pub(super) const CONTENT_W: f32 = 860.0;

const BRAND: rune::TextStyle = rune::TextStyle::new(11.0, 620.0).lh(16.0).tracking(0.36);
const HEADLINE: rune::TextStyle = rune::TextStyle::new(44.0, 600.0).lh(52.0).tracking(-1.6);
const HEADLINE_NARROW: rune::TextStyle = rune::TextStyle::new(32.0, 600.0).lh(38.0).tracking(-1.1);
const SUBLINE: rune::TextStyle = rune::TextStyle::new(16.0, 440.0).lh(24.0).tracking(-0.1);
const SECTION: rune::TextStyle = rune::TextStyle::new(12.0, 600.0).lh(16.0).tracking(0.06);
const CARD_TITLE: rune::TextStyle = rune::TextStyle::new(14.0, 560.0).lh(18.0).tracking(-0.08);
const CARD_DESC: rune::TextStyle = rune::TextStyle::new(12.0, 440.0).lh(17.0).tracking(-0.02);
const SMALL: rune::TextStyle = rune::TextStyle::new(12.0, 440.0).lh(16.0);
const SMALL_MED: rune::TextStyle = rune::TextStyle::new(12.0, 540.0).lh(16.0);
const STRATEGY: rune::TextStyle = rune::TextStyle::new(12.0, 520.0).lh(16.0).tracking(-0.02);

/// The typographic hero: small tracked wordmark, a single clear question and its promise.
pub(super) fn hero(width: f32, p: &Pal) -> El {
    let narrow = width > 0.0 && width < 640.0;
    let title_font = if narrow { HEADLINE_NARROW } else { HEADLINE };
    col()
        .key("athelia-hero")
        .w_full()
        .items_center()
        .gap(8.0)
        .child(
            row()
                .key("athelia-brand")
                .center_y()
                .gap(9.0)
                .child(
                    el().key("athelia-brand-mark")
                        .size(5.0, 5.0)
                        .radius(1.5)
                        .fill(p.accent),
                )
                .child(text("A T H E L I A").font(BRAND).color(p.accent)),
        )
        .child(
            text(t!("rune.athelia.headline"))
                .font(title_font)
                .color(p.text)
                .align(rune::Align::Center),
        )
        .child(
            text(t!("rune.athelia.subline"))
                .font(SUBLINE)
                .color(p.muted)
                .align(rune::Align::Center),
        )
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Strategy {
    Fast,
    Adaptive,
    Deep,
    Custom,
}

impl Strategy {
    const ALL: [Strategy; 4] = [
        Strategy::Fast,
        Strategy::Adaptive,
        Strategy::Deep,
        Strategy::Custom,
    ];

    fn key(self) -> &'static str {
        match self {
            Strategy::Fast => "fast",
            Strategy::Adaptive => "adaptive",
            Strategy::Deep => "deep",
            Strategy::Custom => "custom",
        }
    }

    fn label(self) -> String {
        match self {
            Strategy::Fast => t!("rune.athelia.strategy.fast").to_owned(),
            Strategy::Adaptive => t!("rune.athelia.strategy.adaptive").to_owned(),
            Strategy::Deep => t!("rune.athelia.strategy.deep").to_owned(),
            Strategy::Custom => t!("rune.athelia.strategy.custom").to_owned(),
        }
    }

    fn description(self) -> String {
        match self {
            Strategy::Fast => t!("rune.athelia.strategy.fast.desc").to_owned(),
            Strategy::Adaptive => t!("rune.athelia.strategy.adaptive.desc").to_owned(),
            Strategy::Deep => t!("rune.athelia.strategy.deep.desc").to_owned(),
            Strategy::Custom => t!("rune.athelia.strategy.custom.desc").to_owned(),
        }
    }
}

/// Maps the real selected reasoning variant to a product-level strategy. No routing is
/// pretended: Adaptive is the model's default/inherited effort, Fast the lowest named effort,
/// Deep the highest, and anything else (or an open effort menu) is Custom.
fn current_strategy(s: &App) -> Strategy {
    if !s.has_effort() {
        return Strategy::Adaptive;
    }
    if s.pickers().open() == Some(Kind::Effort) {
        return Strategy::Custom;
    }
    match s.selection().model.variant.as_str() {
        "" | "default" | "medium" => Strategy::Adaptive,
        "minimal" | "low" => Strategy::Fast,
        "high" | "xhigh" | "max" => Strategy::Deep,
        _ => Strategy::Custom,
    }
}

fn variants_of(s: &App) -> Vec<String> {
    let selected = s.selection();
    let model = selected.model;
    s.pickers()
        .catalog
        .models
        .iter()
        .find(|m| m.id() == model.id && m.provider() == model.provider)
        .map(|m| m.variants.iter().cloned().collect())
        .unwrap_or_default()
}

fn target_variant(s: &App, strategy: Strategy) -> Option<String> {
    let variants = variants_of(s);
    let pick = |names: &[&str]| {
        names
            .iter()
            .find(|name| variants.iter().any(|v| v == **name))
            .map(|name| (*name).to_owned())
    };
    match strategy {
        Strategy::Fast => pick(&["minimal", "low", "fast"]),
        Strategy::Adaptive => Some("default".to_owned()),
        Strategy::Deep => pick(&["high", "xhigh", "max", "deep"]),
        Strategy::Custom => None,
    }
}

fn apply_strategy(s: &mut App, strategy: Strategy, tx: &mut Tx) {
    if strategy == Strategy::Custom {
        s.open_picker_with(Kind::Effort, Gesture::Keyboard(EntryFocus::First), tx);
        tx.settle();
        return;
    }
    let Some(variant) = target_variant(s, strategy) else {
        return;
    };
    if s.apply_selection_for(Kind::Effort, &variant) {
        s.close_picker_with(CloseReason::Picked, tx);
        tx.settle();
    }
}

fn strategy_button(s: &App, p: &Pal, strategy: Strategy, active: bool, enabled: bool) -> El {
    let label = strategy.label();
    let description = strategy.description();
    let mut button = row()
        .key(format!("athelia-strategy-{}", strategy.key()))
        .role("button")
        .label(label.clone())
        .focusable(true)
        .h(30.0)
        .px(12.0)
        .gap(6.0)
        .center_y()
        .radius(8.0)
        .focus_inset(p)
        .help(description)
        .child(
            text(label)
                .font(if active { SMALL_MED } else { STRATEGY })
                .color(if active { p.text } else { p.muted }),
        );
    if active {
        button = button
            .fill(p.layer2)
            .border(1.0, p.accent.alpha(0.45))
            .child(el().key("dot").size(4.0, 4.0).radius(2.0).fill(p.accent));
    } else {
        button = button
            .border(1.0, p.border_muted)
            .hover(p.layer1)
            .press(p.pressed);
    }
    if enabled {
        button.on_press(move |s: &mut App, tx: &mut Tx| apply_strategy(s, strategy, tx))
    } else {
        button.disabled(true).opacity(0.62)
    }
}

/// The execution-strategy control under the composer. When the selected model has no effort
/// variants it truthfully shows a static Adaptive chip instead of offering non-functional
/// options.
pub(super) fn strategy(s: &App, p: &Pal, show_hint: bool) -> El {
    let has_effort = s.has_effort();
    let current = current_strategy(s);
    let mut segments = row()
        .key("athelia-strategy-segments")
        .center_y()
        .gap(4.0);
    if has_effort {
        for value in Strategy::ALL {
            segments = segments.child(strategy_button(s, p, value, value == current, true));
        }
    } else {
        segments = segments.child(
            row()
                .key("athelia-strategy-model-decided")
                .h(30.0)
                .px(12.0)
                .gap(6.0)
                .center_y()
                .radius(8.0)
                .fill(p.layer2)
                .border(1.0, p.accent.alpha(0.45))
                .child(el().size(4.0, 4.0).radius(2.0).fill(p.accent))
                .child(
                    text(t!("rune.athelia.strategy.adaptive"))
                        .font(SMALL_MED)
                        .color(p.text),
                ),
        );
    }
    let description = if has_effort {
        current.description()
    } else {
        t!("rune.athelia.strategy.auto.desc").to_owned()
    };
    let mut control = col()
        .key("athelia-strategy")
        .w_full()
        .items_center()
        .gap(8.0)
        .child(
            row()
                .key("athelia-strategy-row")
                .center_y()
                .justify_center()
                .gap(10.0)
                .child(
                    text(t!("rune.athelia.strategy.label"))
                        .font(SECTION)
                        .color(p.faint),
                )
                .child(segments),
        );
    if show_hint {
        control = control.child(
            text(description)
                .font(CARD_DESC)
                .color(p.faint)
                .align(rune::Align::Center),
        );
    }
    control
}

fn prefill(s: &mut App, tx: &mut Tx, prompt: &str) {
    let end = s.composer.text.len();
    s.composer.set_selection(end, end);
    s.composer.insert(prompt);
    s.composer.focused = true;
    tx.focus("prompt", tx.focus_visible());
    tx.settle();
}

fn action_card(
    p: &Pal,
    key: &'static str,
    title: String,
    description: String,
    glyph: &'static Icon,
    prompt: &'static str,
    width: f32,
) -> El {
    let label = format!("{title} — {description}");
    row()
        .key(format!("athelia-action-{key}"))
        .role("button")
        .label(label)
        .focusable(true)
        .w(width)
        .h(86.0)
        .padding(12.0)
        .gap(10.0)
        .center_y()
        .radius(12.0)
        .fill(p.layer1)
        .border(1.0, p.border_muted)
        .hover(p.layer2)
        .press(p.pressed)
        .focus_inset(p)
        .help(title.clone())
        .on_press(move |s: &mut App, tx: &mut Tx| prefill(s, tx, prompt))
        .child(
            el().key("glyph-box")
                .size(30.0, 30.0)
                .shrink()
                .radius(8.0)
                .fill(p.accent.alpha(0.12))
                .center()
                .child(icon(glyph, 16.0).color(p.accent)),
        )
        .child(
            col()
                .key("copy")
                .grow(1.0)
                .shrink()
                .min_w(0.0)
                .gap(3.0)
                .child(text(title).font(CARD_TITLE).color(p.text).truncate())
                .child(text(description).font(CARD_DESC).color(p.muted).wrap()),
        )
}

fn action_row(
    p: &Pal,
    width: f32,
    items: &[(&'static str, String, String, &'static Icon, &'static str)],
) -> El {
    let gap = 10.0;
    let card_w = ((width - gap * (items.len().saturating_sub(1) as f32))
        / items.len().max(1) as f32)
        .max(120.0);
    let mut row = row().key("athelia-actions-row").w_full().gap(gap);
    for (key, title, description, glyph, prompt) in items {
        row = row.child(action_card(
            p,
            *key,
            title.clone(),
            description.clone(),
            *glyph,
            *prompt,
            card_w,
        ));
    }
    row
}

/// Four contextual starters. They prefill the real composer (never auto-send) and adapt their
/// grid to the available width.
pub(super) fn actions(p: &Pal, width: f32) -> El {
    let items: [(&'static str, String, String, &'static Icon, &'static str); 4] = [
        (
            "build",
            t!("rune.athelia.actions.build").to_owned(),
            t!("rune.athelia.actions.build.desc").to_owned(),
            &ic::EDIT,
            t!("rune.athelia.actions.build.prompt"),
        ),
        (
            "explore",
            t!("rune.athelia.actions.explore").to_owned(),
            t!("rune.athelia.actions.explore.desc").to_owned(),
            &ic::MAGNIFYING_GLASS,
            t!("rune.athelia.actions.explore.prompt"),
        ),
        (
            "investigate",
            t!("rune.athelia.actions.investigate").to_owned(),
            t!("rune.athelia.actions.investigate.desc").to_owned(),
            &ic::FLASK,
            t!("rune.athelia.actions.investigate.prompt"),
        ),
        (
            "research",
            t!("rune.athelia.actions.research").to_owned(),
            t!("rune.athelia.actions.research.desc").to_owned(),
            &ic::OUTLINE_BRAIN,
            t!("rune.athelia.actions.research.prompt"),
        ),
    ];
    let cols = if width >= 820.0 {
        4
    } else if width >= 520.0 {
        2
    } else {
        1
    };
    let mut grid = col()
        .key("athelia-actions")
        .w_full()
        .max_w(CONTENT_W)
        .gap(10.0);
    for chunk in items.chunks(cols) {
        grid = grid.child(action_row(p, width.min(CONTENT_W), chunk));
    }
    grid
}

fn recent_row(s: &App, p: &Pal, ses: &SessionInfo) -> El {
    let id = ses.id.to_string();
    let raw = ses.title.trim();
    let title = if raw.is_empty() {
        t!("rune.athelia.untitled").to_owned()
    } else {
        raw.to_owned()
    };
    let project = s.project_for_session(ses);
    let project_name = project_or_dir(project, &ses.directory);
    let when = crate::switcher::relative_time(s.now_minute_ms(), s.recent_page.active_ms(ses));
    let label = format!("{title} — {project_name}, {when}");
    row()
        .key(format!("athelia-recent-{id}"))
        .role("button")
        .label(label)
        .focusable(true)
        .w_full()
        .h(46.0)
        .px(12.0)
        .gap(10.0)
        .center_y()
        .radius(10.0)
        .fill(p.layer1)
        .border(1.0, p.border_muted)
        .hover(p.layer2)
        .press(p.pressed)
        .focus_inset(p)
        .on_press(move |s: &mut App, tx: &mut Tx| s.open(&id, tx))
        .child(crate::icons::badge(s, p, project, &project_name))
        .child(
            col()
                .key("copy")
                .grow(1.0)
                .shrink()
                .min_w(0.0)
                .gap(1.0)
                .child(
                    text(title)
                        .font(UI_MED)
                        .color(p.text)
                        .truncate()
                        .dir(rune::Direction::Auto),
                )
                .child(
                    text(project_name)
                        .font(SMALL)
                        .color(p.muted)
                        .truncate()
                        .dir(rune::Direction::Auto),
                ),
        )
        .child(text(when).font(SMALL).color(p.faint).shrink())
}

/// "Continue working": resume one of the three most recent real sessions, or jump to the
/// searchable session home.
pub(super) fn recent(s: &App, p: &Pal) -> El {
    let rows: Vec<&SessionInfo> = s
        .home_roots(None)
        .filter(|ses| !is_automation(&ses.title))
        .take(3)
        .collect();
    let all = row()
        .key("athelia-all-sessions")
        .role("button")
        .label_static(t!("rune.athelia.allSessions"))
        .focusable(true)
        .h(24.0)
        .px(8.0)
        .gap(4.0)
        .center_y()
        .radius(6.0)
        .focus_inset(p)
        .hover(p.layer1)
        .press(p.pressed)
        .on_press(|s: &mut App, tx: &mut Tx| s.go_home(tx))
        .child(
            text(t!("rune.athelia.allSessions"))
                .font(SMALL_MED)
                .color(p.muted),
        )
        .child(icon(&ic::CHEVRON_RIGHT, 14.0).color(p.icon_muted));
    let mut section = col()
        .key("athelia-recent")
        .w_full()
        .max_w(CONTENT_W)
        .gap(10.0)
        .child(
            row()
                .key("athelia-recent-head")
                .w_full()
                .center_y()
                .justify_between()
                .child(
                    text(t!("rune.athelia.continue"))
                        .font(SECTION)
                        .color(p.muted),
                )
                .child(all),
        );
    if rows.is_empty() {
        section = section.child(
            col()
                .key("athelia-recent-empty")
                .w_full()
                .h(52.0)
                .justify_center()
                .px(16.0)
                .radius(10.0)
                .border(1.0, p.border_muted)
                .child(
                    text(t!("rune.athelia.noSessions"))
                        .font(SMALL)
                        .color(p.faint),
                ),
        );
    } else {
        for ses in rows {
            section = section.child(recent_row(s, p, ses));
        }
    }
    section
}
