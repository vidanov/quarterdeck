# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

The UI is a React page served by the local FastAPI backend and shown in a pywebview (WebKit) window on macOS. The same page is reached from a phone browser over Tailscale.

## Users

One primary user: a developer who runs many Kiro CLI agent sessions at once across several projects, often while in a call or away from the keyboard. The job is to see which session needs them, answer it (approve a tool call, reply, resume), and start new work, from the Mac or from the phone.

## Product Purpose

Quarterdeck is a control surface for Kiro CLI sessions. It watches `~/.kiro/sessions/cli/`, shows every live and recent session, lets the user read the transcript, type into a session, approve or deny gated tool calls, and launch new sessions. Success: nothing that needs the user waits unseen, and answering takes one click or one message.

## Positioning

It runs the agents the user already uses (kiro-cli in tmux or over ACP) and adds the missing layer around them: an approval gate the agent cannot talk past, a phone view, and one place to see all sessions across projects.

## Operating Context

- Desktop: a pywebview window beside the terminal and call apps, glanced at between other work.
- Phone: Safari over Tailscale, used to approve or answer while away.
- Sessions come in states, shown as Working, Blocked (awaiting approval or error), Link lost, No output and Done. Control types, shown as where a session was started: Started here (managed), Started elsewhere (foreign), Crew, Starting.
- Secondary views: Collections (archive, snapshots, favourites, projects), Stats, Stacks, Settings (profiles, secrets, deny rules, devices, appearance).

## Capabilities and Constraints

- Stack: Python 3.14 FastAPI backend, React 19 plain JSX (no TypeScript), Vite. No new dependencies without a strong reason.
- Light and dark themes: OS preference plus a manual override via `data-theme` on `<html>`.
- Must work at phone width.
- Fonts: no bundled web fonts today; system stacks only.

## Brand Commitments

- Name: Quarterdeck. App icon at `frontend/public/icon-32.png`.
- Visual reference the user chose on 2026-12-02: "Mostly Claude-like" (claude.ai / Claude desktop), with a left sidebar holding the sessions and the detail view filling the rest.

## Product Principles

1. What needs the user comes first: waiting sessions and approvals are never below the fold.
2. One place to type: one composer at a time, always obvious where input goes.
3. Calm by default: running sessions do not shout; colour is reserved for state that asks for action.
4. Same surface on desk and phone.
