---
version: 1
slug: "frontend-src-app-jsx"
primary_target: "frontend/src/App.jsx"
related_targets: ["frontend/src/components/DetailPanel.jsx","frontend/src/components/SettingsPanel.jsx"]
---

Scope: Quarterdeck app shell (sidebar, Active home, session detail with transcript and composer, Settings). Mode: Operate.

Audience and job: one developer running many kiro-cli sessions; see what needs them, answer, start new work, on Mac and phone.

## Direction contract

THESIS: a calm Claude-style workspace for many agents at once: sessions live in a left sidebar grouped by Needs you / Working / Recent, the selected session fills the rest as a centred transcript with a floating composer. Refuses the old dashboard header with stat pills and view tabs.

OWN-WORLD: cooler stone neutrals (light #f7f7f4 ground, #efefea sidebar; dark #17191c / #121417), ink text, Quarterdeck green accent (#17803d light, #3fbf6f dark) for primary action, selection and running; amber for waiting. System sans for UI, system serif only in the wordmark. Hairline borders, 8-10px radii on rows, 16px on composer and cards, soft two-layer shadow on the composer only. Drawn SVG icons, one stroke weight.

STORY: the user glances at the sidebar, sees the amber dot under Needs you, opens it, approves inline, types a reply in the composer.

FIRST VIEWPORT: sidebar 260px (brand, New session, nav, grouped session rows, profile and settings at bottom). Main: with no session, centred composer "What should the agent do?" then waiting/working cards and finished rows; with a session, title bar, transcript column max 760px, composer pinned at bottom.

FORM: direction C "Quarterdeck green" of three user-reviewed mockups (A Claude desktop, B Claude Code, C). No concept-seed roll: the user pinned "mostly Claude-like" and chose C from mockups.

FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance
