use super::home::list::is_automation;
use super::*;
use crate::pickers::{Kind, PickerHost as _};

/// Untracked inputs shared between `draft` and its nested `draft-composer` region.
pub(super) fn composer_stamp(s: &App, p: &Pal) -> u64 {
    use std::hash::{Hash, Hasher};
    let mut h = std::hash::DefaultHasher::new();
    let selection = s.selection();
    let recent: Vec<(String, i64, String, i64)> = s
        .home_roots(None)
        .filter(|ses| !is_automation(&ses.title))
        .take(4)
        .map(|ses| {
            (
                ses.id.to_string(),
                ses.updated,
                ses.title.to_string(),
                s.recent_page.active_ms(ses),
            )
        })
        .collect();
    (
        super::shell_region_stamp(p),
        session_view::style::dock_w().to_bits(),
        (s.narrow(), s.layout.narrow.sm()),
        crate::speech::listening(s),
        super::project_servers_stamp(),
        (
            crate::plugin_host::composer_surfaces_version(s),
            crate::plugin_host::ui::tooltip::slot_version_any(s, &["pill:"]),
            crate::plugin_host::services::composer_state::ghost_version(s),
        ),
        (
            s.kernel.slots.version(&crate::egg::EGG),
            s.kernel.slots.version(&crate::new_worktree::NEW_WORKTREE),
            super::draft_location::used_state(),
            s.draft_project()
                .is_some_and(|proj| opencode_kit::model::project_git(&proj.id)),
            s.draft_dir().to_owned(),
            (
                rune::Tracked::id(&s.workspace_state),
                rune::Tracked::version(&s.workspace_state),
            ),
        ),
        super::composer::selected_model_badge(s),
        // The Athelia homepage also reflects the real picker selection (execution strategy,
        // model/agent), workspace readiness and recent sessions.
        (
            selection.model.provider.as_str(),
            selection.model.id.as_str(),
            selection.model.variant.as_str(),
            selection.agent.as_str(),
            s.has_effort(),
            s.pickers().open() == Some(Kind::Effort),
        ),
        (s.live(), crate::launch::waiting(s)),
        recent,
        // Stamp `s.composer` via O(1) `(Tracked::id, Tracked::version)` (matching `composer.rs:141`).
        (
            rune::Tracked::id(&s.composer),
            rune::Tracked::version(&s.composer),
            super::composer::composer_launch_token(s),
        ),
    )
        .hash(&mut h);
    h.finish()
}

/// The new-session page: Athelia's typographic homepage, the real composer with compact
/// project/workspace context and execution strategy, contextual starters, and recent sessions.
pub(crate) fn draft_page(s: &App, p: &Pal, panel_sz: (f32, f32)) -> El {
    let (width, _panel_h) = panel_sz;
    // A server that refused our credentials or runs an incompatible version covers the draft
    // (`new-session/route.tsx:42-102`); one that's away leaves it mounted and editable.
    if let Route::Draft(id) = &*s.route
        && let Some(tab) = s.tab(id)
        && let Some(cover) = super::server_unavailable::cover(&tab.server)
    {
        return col()
            .key("draft")
            .transition(rune::Transition::none())
            .grow(1.0)
            .w_full()
            .child(super::server_unavailable::panel(
                p,
                cover,
                &tab.server,
                Some(id),
            ));
    }
    let content_w = (width - 48.0).clamp(280.0, athelia_home::CONTENT_W);
    let show_status = content_w > 620.0;
    let show_hints = content_w > 720.0;
    let after = crate::plugin_host::draft_composer_after_slots(s, p);
    let composer_block = rune::region_with(
        "draft-composer",
        (composer_stamp(s, p), show_status, show_hints),
        || {
            col()
                .key("draft-composer")
                .w_full()
                .max_w(athelia_home::CONTENT_W)
                .items_center()
                .child(composer(s, p).max_w(athelia_home::CONTENT_W))
                .child(super::draft_location::location(s, p, show_status).mt(4.0))
                .child(super::workspace_validation::card(s, p).mt(6.0))
                .child(athelia_home::strategy(s, p, show_hints).mt(8.0))
                .children((!after.is_empty()).then(|| {
                    col()
                        .key("plugin-draft-composer-after")
                        .w_full()
                        .mt(12.0)
                        .gap(8.0)
                        .children(after)
                }))
        },
    );
    let mut inner = col()
        .key("athelia-home-inner")
        .w_full()
        .max_w(athelia_home::CONTENT_W)
        .items_center()
        .child(athelia_home::hero(width, p))
        .child(composer_block.mt(20.0))
        .child(athelia_home::actions(p, content_w).mt(18.0))
        .children(athelia_home::recent(s, p).map(|recent| recent.mt(18.0)));
    if let Some(tip) = super::home::tip::new_session(s, p) {
        inner = inner.child(tip.mt(12.0));
    }
    let body = col()
        .key("athelia-home-scroll-content")
        .w_full()
        .items_center()
        .px(24.0)
        .pt(20.0)
        .pb(22.0)
        .child(inner);
    let viewport = col().w_full().grow(1.0).shrink().min_h(0.0);
    let page =
        session_view::scroller::scroller("athelia-home-scroll").build::<App>(p, viewport, body);
    // Keep the standard 48 pt draft header (drag region + collapsed sidebar control).
    col()
        .key("draft")
        .transition(rune::Transition::none())
        .grow(1.0)
        .w_full()
        .min_h(0.0)
        .child(
            row()
                .key("header")
                .h(48.0)
                .pl(14.0)
                .center_y()
                .window_drag()
                .child(collapsed_slot(s)),
        )
        .child(page)
}
