"""Quarterdeck promo: narration. Cue ids are referenced by scenes.js."""
import re

VOICES = {"N": "af_heart"}
SPEAKER = {"N": ""}

SCENES = [
 ("hook", [
   ("h1", "N", "Four Kiro agents are running in four projects."),
   ("h2", "N", "One of them is waiting for you. Which one?"),
 ]),
 ("intro", [
   ("i1", "N", "Quarterdeck is a control surface for Kiro CLI on your Mac."),
   ("i2", "N", "Every session, from every project, in one window."),
 ]),
 ("needs", [
   ("n1", "N", "What needs you comes first."),
   ("n2", "N", "Blocked tool calls, errors and stalled runs sit at the top of the sidebar."),
 ]),
 ("gate", [
   ("g1", "N", "Turn on the approval gate, and a hook holds each tool call before it runs."),
   ("g2", "N", "You see the exact command. Allow it, or deny it."),
   ("g3", "N", "The agent waits for an exit code. It cannot talk its way past."),
 ]),
 ("phone", [
   ("p1", "N", "Away from your desk? Open the same page on your phone over Tailscale,"),
   ("p2", "N", "and answer from there."),
 ]),
 ("chat", [
   ("c1", "N", "Open a session to read the transcript and reply in the composer."),
 ]),
 ("models", [
   ("m1", "N", "Set a model per folder. New sessions in that folder start with it."),
   ("m2", "N", "The composer shows the model of each session. One click switches it."),
 ]),
 ("stats", [
   ("s1", "N", "Stats shows what you spend."),
   ("s2", "N", "Credits per day, per project, and per model."),
 ]),
 ("organise", [
   ("o1", "N", "Group sessions into collections."),
   ("o2", "N", "Queue follow-up tasks on a stack."),
   ("o3", "N", "Ask a side chat about a session without touching its context."),
 ]),
 ("calm", [
   ("k1", "N", "Script runs and Quarterdeck's own helper sessions stay out of your lists."),
   ("k2", "N", "Light and dark follow your Mac."),
 ]),
 ("outro", [
   ("x1", "N", "Quarterdeck."),
   ("x2", "N", "Every Kiro session, one calm control surface."),
 ]),
]

SAY = [(r"\bKiro\b", "Keero"), (r"\bCLI\b", "C L I"), (r"Quarterdeck's", "Quarter-deck's"), (r"Quarterdeck", "Quarter-deck")]

def say(t):
    for a, b in SAY:
        t = re.sub(a, b, t)
    return t
