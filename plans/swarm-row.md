# Swarm row, model-callable control, and the panel tabs

Move the swarm features of the-index into sentinel-swarm, so the-index can drop them.

## 1. Swarm row above the prompt

- `hooks/register.tsx` draws its own `AbovePrompt` row when the repo has
  `.sentinel-swarm/`: `⌬ SWARM <open tasks>`, green while a run is active.
- Pressing `⌬ SWARM` opens the side panel.
- Active run: Pause and Stop. Paused or stopped run: Resume and Stop. No live run: none.
- Stop takes two presses.
- The row uses `Box`, `Text`, and `Button` alone, so it draws on the desktop app too.
- The row reads the panel snapshot, not the server's health: the server exits on a paused
  run.

## 2. Ask the agent to stop it

- The mod registers `swarm_control({action, reason})`, which runs the same code as
  `/swarm-pause`, `/swarm-stop`, and `/swarm-resume`.
- The mod runs it only in a turn the user started (`composer` or `bridge` prompt origin)
  and never for a subagent. The ledger CLI bypasses the role shell gates, so without this
  an agent could resume a run the user paused.
- The role templates list the tool.

## 3. Task lists in the panel

- `panel.py` reads each agent's Claude task list from `<config>/tasks/<session id>/`.
- A Tasks tab groups them under `⌬ Swarm run N`, as the-index's Task List pane does.

## 4. Settings tab

- `ledger.py settings` reads and writes models and effort per role and the parallelism
  cap in `.claude/sentinel-swarm.local.md`, keeping its comments. The Oracle's model also
  goes to its role file.
- The tab says when a change takes effect.

## Not in this work

- Removing the swarm code from the-index. It waits until a release with this plan's work
  is installed and checked live. Until then both rows show.
- `swarm_status` and `open_panel` stay: the released the-index calls them.
- Releasing.
