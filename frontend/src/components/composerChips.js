// Composer chips: the one-click prompts above the composer. Shared by the
// composer (DetailPanel) and its editor in Settings. Kept out of
// SettingsPanel.jsx so the composer does not pull all of Settings into the
// first bundle: Settings loads on demand.

export const DEFAULT_COMPOSER_CHIPS = [
  { label: "What's up?", mode: 'send', prompt: 'Where are we? Read the project docs and tell me what is done and what is next.' },
  { label: 'What next?', mode: 'send', prompt: 'What should we do next and why? Name one concrete task.' },
  { label: "What's blocked?", mode: 'send', prompt: 'What is currently blocked or waiting? Check the docs and any open steering tasks.' },
  { label: 'Refactor', mode: 'send', prompt: 'Read the code and name the refactor worth doing most — what is carrying too much, and what would you split out?' },
  { label: 'Write a task', mode: 'paste', prompt: 'Add a task: ' },
]

export const CHIP_MODES = ['send', 'paste']

export const validChip = (c) => c && typeof c.label === 'string' && c.label.trim()
  && typeof c.prompt === 'string' && CHIP_MODES.includes(c.mode)
