# Design

Quarterdeck's interface since 2026-12-02: a Claude-style workspace in Quarterdeck green on cool stone neutrals. Direction "C" of three mockups the user reviewed.

## Layout

- Top-left toolbar, fixed: Hide/Show sidebar (⌘\\), Back (⌘[), Forward (⌘]). Same spot with the sidebar shown or hidden. The sidebar has no logo or name; its top row only keeps New session clear of the toolbar. Hidden on phones.
- Left sidebar, 264px by default, resizable from 200 to 420px by dragging its right edge (double-click resets): New session, the four views (Sessions, Collections, Stats, Stacks), then every live session in three groups: Needs you, Working, Done (first 30, "Show all" for the rest). A credits card sits above the footer (spend is kept when a session is deleted) (this month, today, last 7 days, 14-day bars; click opens Stats). Profile, Snapshot and Settings sit in the footer.
- Needs you is the first group whenever something waits: an amber block listing each session with its action (Blocked, Link lost, No output). With nothing waiting it is absent. It counts approvals, errors, link-lost sessions and working sessions with no output past the stall limit (`state/attention.js`).
- Done sorts by Recent (default), Folder or Status from its header; the same choice drives the home list. Sorted by folder, rows get folder subheads.
- Main column: the open session fills it. With nothing open it shows the current view. Home (Sessions) leads with Needs you cards, then the prompt box, filters, Working rows and Done rows. With a session maximised, the attention bar floats bottom-left.
- Session: title bar (status pill, title, actions as drawn icons), a quiet bar with New chat and the transcript/raw toggle, the transcript as one centred column (max 760px), the composer as a floating card at the bottom of that column.
- Right pane: three icons at the right end of the session title bar (Session info, Files, Shell) open one tool at a time; the lit icon closes it. Session info comes first: Environment (folder, branch, profile, model and effort), Context (meter, Compact), Session. Files lists one folder level with a breadcrumb. Shell is the per-folder terminal at full pane height, next to the transcript. 360px by default, resizable from 280 to 720px by dragging its left edge (double-click resets); it gives way so the transcript keeps 380px. It starts closed whenever a session opens; tool and width are kept per device. The title bar stretches over the pane and gets a hairline while it is open.
- Phone (max-width 768px): the sidebar becomes a drawer behind a sticky top bar (menu with a waiting-count badge, title, New session).
- Phone: the right pane is a bottom sheet (78% high) over a scrim, with its own Session / Files / Shell tabs; the title bar shows only the Session info icon.

Code: `frontend/src/components/Sidebar.jsx`, `frontend/src/components/RightPane.jsx`, `frontend/src/shell.css` (layout and restyle, loaded after `App.css`), tokens at the top of `frontend/src/App.css`.

## Words

One word per state everywhere it shows (pill, rows, home list, sidebar, wall): Working, Blocked (an approval waits, or the session failed), Link lost, No output, Done. Needs you is the group that holds Blocked, Link lost and No output. Control types read as where the session was started: Started here (managed), Started elsewhere (foreign, read only until taken over), Crew, Starting, Ended. The strings live in `utils.js` (`STATUS_CONFIG`, `CONTROL_NAMES`).

## Tokens

Defined once per theme in `App.css`; light follows the OS, `data-theme` on `<html>` forces either.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | #f7f7f4 | #17191c | page ground |
| `--side` | #efefea | #121417 | sidebar |
| `--surface` | #ffffff | #1f2225 | cards, composer, menus |
| `--gray-bg` | #efefeb | #26292d | quiet fills, user message bubble |
| `--hover` / `--selected` | ink at 4.5% / 7.5% | white at 4.5% / 8% | row states |
| `--border` / `--border-strong` | ink 11% / 19% | white 9% / 16% | hairlines, inputs |
| `--text-strong` / `--text` / `--text-dim` | #121417 / #2b2e33 / #686c73 | #f1f3f5 / #d2d5d9 / #9095a0 | titles / body / meta |
| `--accent` | #17803d | #3fbf6f | primary action, selection, running |
| `--yellow` | #a15c07 | #e3a63f | waiting for the user |
| `--red` | #c4321f | #f06a5c | errors, destructive |
| `--info` | #2f62c9 | #7ea6f2 | links, secondary data |

Older names (`--gray-bg`, `--accent-bg`, `--yellow-bg`, `--red-bg`, `--on-accent`) stay and follow the theme. Status colours in `utils.js` `STATUS_CONFIG` are token references, so inline styles follow the theme too.

## Type

- UI: system sans (`--font-ui`, SF Pro on macOS). One family for labels, body and data.
- Code, paths, tool names: `--font-mono` (SF Mono). Session names, card titles included, use the UI sans.
- Sizes come from six steps in `App.css`. Use the token, never a px value; `frontend/src/state/typescale.test.js` fails on a stray size.

  | Token | Desk | Phone (≤768px) | Use |
  |---|---|---|---|
  | `--fs-meta` | 12 | 13 | timestamps, counts, badges, tool lines |
  | `--fs-small` | 13 | 14 | secondary text, buttons, group heads |
  | `--fs-ui` | 14 | 15 | sidebar rows, controls, inputs |
  | `--fs-body` | 15 | 16 | body, session title |
  | `--fs-title` | 18 | 18 | wall tile names, panel titles |
  | `--fs-heading` | 22 | 22 | Settings heading, stat numbers |

- Outside the steps: chat text follows the user's S/M/L/XL setting (14/16/17.5/19px) through `--chat-font-size`, and markdown inside it uses em. Glyph-only marks (status dots, empty-state icons) keep their size. Phone text fields are 16px, because iOS zooms on focus of anything smaller. The terminal (xterm) keeps 13px.
- Where 30 chart labels no longer fit at 12px, they show on hover instead of shrinking.

## Shape and depth

- Radii: rows 8-9px, cards and panels 14px, composer and prompt box 18px, pills 999px.
- Shadows: `--shadow-sm` on resting cards, `--shadow-md` on the composer and prompt box, `--shadow-lg` on menus, the drawer and the maximised panel.

## Icons

Drawn SVG in `frontend/src/components/Icons.jsx`: 24-unit grid, round caps, 1.8 stroke, `currentColor`. Use these for new controls instead of Unicode glyphs.

## Motion

- 120-260ms, `--ease-out` (cubic-bezier(0.22, 1, 0.36, 1)).
- Status never moves. Running, waiting and error show as still dots with a soft ring in green, amber or red; finished rows show a grey dot. No spinners, pulses or breathing on status marks.
- Motion is for feedback on something the user just did: the chat thinking line, the command bar spinner, the mic, cursors.
- The drawer and the right-pane sheet slide in on phones. `prefers-reduced-motion` turns transitions off.

## Rules

- Colour only from tokens. New CSS goes in `shell.css` or uses the tokens in `App.css`; no new hex values.
- Accent marks primary action, selection and running state only. Amber marks what waits for the user.
- One composer per screen.
- Data meters (context use) fill in `--info`, turning amber at 50% and red at 75%; accent stays for action and running state.
