//! Where a new session starts, under the composer: compact project and worktree/branch
//! selectors with a truthful workspace-readiness status. The full directory stays available on
//! the project trigger's hover tooltip instead of dominating the page.

use std::cell::Cell;

use opencode_kit::model::project_git;
use opencode_kit::path;

use super::*;
use opencode_i18n::t;

/// The worktree onboarding's flag (Desktop's `workspace-onboarding`): once a worktree is
/// picked, the dot after `Local` goes for good.
/// Desktop's global `workspace-onboarding` key.
const ONBOARDING: &str = "workspace-onboarding";

thread_local! {
    static USED: Cell<Option<bool>> = const { Cell::new(None) };
}

/// Cached worktree-onboarding flag (`None` until first read), for `draft_region` inputs.
pub(in crate::shell::view) fn used_state() -> Option<bool> {
    USED.get()
}

/// The row: compact project and branch selectors at the start, workspace readiness at the end.
/// `show_status` hides the readiness label on narrow panels.
pub(in crate::shell::view) fn location(s: &App, p: &Pal, show_status: bool) -> El {
    let dir = s.draft_dir();
    let project = s.draft_project();
    let name = project_or_dir(project, dir);
    let button = trigger(p, "project", t!("session.new.project.trigger.tooltip"))
        .help(format!("{name}\n{dir}"))
        .help_keys(crate::keymap::Bind::SelectProject.keycaps())
        .h(36.0)
        .pl(10.0)
        .pr(12.0)
        .gap(8.0)
        .fill(p.layer2)
        .border(1.0, p.border)
        .hover(p.layer3)
        .press(p.pressed)
        .on_press(|s: &mut App, tx: &mut Tx| {
            tx.instant();
            s.open_project_switcher();
        })
        .child(crate::icons::badge(s, p, project, &name))
        .child(
            text(name.clone())
                .font(rune::TextStyle::new(13.5, 560.0).lh(18.0).tracking(-0.04))
                .color(p.text)
                .group_color(p.text)
                .truncate_fade(),
        )
        .child(icon(&ic::CHEVRON_DOWN, 14.0).color(p.icon));
    let server = crate::servers::runtime::active(s);
    let branch = s.sidebar_inbox.branches.get(server, dir);
    let settled = !s.live() || s.sidebar_inbox.branches.settled(server, dir);
    let branch = project
        .filter(|p| project_git(&p.id) || branch.is_some())
        .map(|project| {
            if s.draft_creates() {
                return crate::new_worktree::trigger(
                    s,
                    p,
                    branch.unwrap_or_else(|| t!("session.location.noBranch")),
                );
            }
            let label = s
                .draft_base()
                .or(branch)
                .or_else(|| settled.then(|| t!("session.location.noBranch")));
            let skeleton = label.is_none() && s.sidebar_inbox.branches.skeleton(server, dir);
            let a11y = label.unwrap_or_else(|| t!("session.location.worktree"));
            let id = project.id.clone();
            let onboarding = !used();
            let help = if !onboarding {
                t!("session.location.worktree").to_owned()
            } else {
                format!(
                    "{}\n{}\n{}",
                    t!("workspace.onboarding.title"),
                    t!("workspace.onboarding.description"),
                    t!("session.location.worktree")
                )
            };
            trigger(p, "location-branch", a11y)
                .busy(skeleton)
                .max_w(220.0)
                .help(help)
                .help_keys(crate::keymap::Bind::LocationSelect.keycaps())
                .hover(p.layer2)
                .press(p.pressed)
                .on_press(move |s: &mut App, tx: &mut Tx| {
                    s.open_project_worktrees(&id, tx);
                })
                .child(icon(&ic::BRANCH, 14.0).color(p.icon_muted))
                .children(label.map(|l| {
                    text(l.to_owned())
                        .dir(rune::Direction::Auto)
                        .font(UI)
                        .color(p.muted)
                        .group_color(p.text)
                        .truncate_fade()
                }))
                .children(skeleton.then(|| {
                    el().key("branch-skeleton")
                        .size(48.0, 8.0)
                        .radius(4.0)
                        .fill(p.layer2)
                        .a11y_hidden()
                }))
                .children(onboarding.then(|| {
                    el().key("workspace-onboarding-dot")
                        .size(6.0, 6.0)
                        .radius(3.0)
                        .fill(p.accent)
                }))
        });
    let (ready_color, ready_label) = if !s.live() {
        (p.faint, t!("rune.athelia.workspace.local").to_owned())
    } else if crate::launch::waiting(s) {
        (
            p.warning,
            t!("rune.athelia.workspace.connecting").to_owned(),
        )
    } else {
        let (label, color) = super::workspace_validation::location_summary(s, dir, p);
        (color, label)
    };
    row()
        .key("location")
        .w_full()
        .min_h(36.0)
        .gap(8.0)
        .center_y()
        .child(button)
        .children(branch)
        .child(spacer())
        .children(show_status.then(|| {
            row()
                .key("workspace-status")
                .center_y()
                .gap(7.0)
                .child(
                    el().key("athelia-ready-dot")
                        .size(6.0, 6.0)
                        .radius(3.0)
                        .fill(ready_color),
                )
                .child(text(ready_label).font(UI_SMALL).color(p.muted))
        }))
}

/// A compact picker pill in the context row.
fn trigger(p: &Pal, key: &str, label: &str) -> El {
    row()
        .key(key)
        .role("button")
        .label(label.to_owned())
        .focus_default(p)
        .h(32.0)
        .pl(8.0)
        .pr(10.0)
        .gap(7.0)
        .center_y()
        .radius(8.0)
        .fill(p.layer1)
        .border(1.0, p.border_muted)
        .shrink()
        .min_w(0.0)
}

/// Whether a worktree has been picked once, read the first time it's asked.
fn used() -> bool {
    USED.get().unwrap_or_else(|| {
        let used = crate::storage::json("opencode.global.dat", ONBOARDING)
            .is_some_and(|v| v["used"].as_bool() == Some(true));
        USED.set(Some(used));
        used
    })
}

/// A new session will run in `dir`: a worktree of its project ends the onboarding
/// (`view.tsx:84-90`).
pub(crate) fn picked(s: &App, dir: &str) {
    let Some(project) = s.project_at(dir) else {
        return;
    };
    if !s
        .project_worktrees(&project.id, &project.directory)
        .iter()
        .any(|w| path::trim(w) == path::trim(dir))
    {
        return;
    }
    mark_used(s);
}

/// A worktree, new or not, was picked: the onboarding's dot goes for good.
pub(crate) fn mark_used(s: &App) {
    if used() {
        return;
    }
    USED.set(Some(true));
    if s.persists() {
        crate::storage::set("opencode.global.dat", ONBOARDING, r#"{"used":true}"#.into());
    }
}
