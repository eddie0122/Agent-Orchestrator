# aaagent

Chat with Claude Opus in your terminal. Opus plans; a reviewer checks each round (Opus itself by default, or a separate model you can set); cheaper opencode workers implement and fix, and aaagent commits approved tasks itself.

## Contents

- [Why aaagent](#why-aaagent)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start in VS Code](#quick-start-in-vs-code)
- [Quick start in the terminal (TUI / CLI)](#quick-start-in-the-terminal-tui--cli)
- [Everyday tips](#everyday-tips)
- [Architecture](#architecture)
- [Reference](#reference)
- [Development](#development)

## Why aaagent

Most AI coding tools run one model for everything. aaagent splits the work by price: an expensive model thinks, cheap models type, and code — not prompts — enforces the rules.

### Lower cost

- **The expensive model only plans and reviews.** Claude Opus reads the code and writes a short plan; the token-heavy part — editing files, running tests, fixing failures — runs on cheap OpenCode Go models (DeepSeek, GLM, Kimi …). Most of the tokens go to the cheapest model.
- **Flat subscriptions, not per-token API bills.** The planner uses your Claude subscription through Claude Code, the workers your OpenCode Go subscription. No API keys, no surprise invoice.
- **Pick the price of every role.** Planner, reviewer and each worker slot have their own model and thinking level (`aaagent model`, `aaagent thinking`). Use a cheap model as reviewer, or let the planner review in the chat (the default, no extra job).
- **No tokens spent on chores.** aaagent commits approved tasks itself from the report's commit message (no commit job); an optional deterministic check (`[check]`) runs the tests after each round, and with `on_fail = "fix"` a failing round goes straight back to the worker without paying for a review.
- **Fewer repeated mistakes.** `.aaagent/lessons.md` collects what reviewers caught and is sent with every job, so the same bug is not paid for twice.
- **Bounded spending per task.** A task gets at most `max_review_rounds` (default 3) rounds before aaagent stops and asks you.

### Better throughput

- **Parallel workers.** Any number of worker slots (`aaagent workers add`); tasks that declare disjoint `files:` run at the same time, each on a free worker.
- **Isolated worktrees.** With `[parallel] isolation = "worktree"` every task works in its own git worktree, so parallel tasks never see each other's half-written code, and commits are applied to the branch one at a time.
- **Parallel reviews.** `[reviewer] parallel = N` (up to 8) reviews several tasks at once.
- **Runs in the background.** Dispatches and workers are detached daemons: close VS Code, the chat or the SSH session and the work keeps going; reopen and follow it again.
- **Self-healing loop.** A failed job is retried on the fallback worker, a task that keeps failing review moves to the fallback worker, and a wrong plan (`plan_problem`) comes back to the planner instead of being worked around.

### Better quality and safety

- **Independent review.** The reviewer does not trust the worker's report: it re-runs the validation and the full test suite and checks every "Done when" item.
- **Integration check before a pull request** (`[integration] command`).
- **Rules enforced by code, not prompts.** The planner cannot edit project files, workers cannot commit or push, nothing is pushed until you say yes, and an optional OS sandbox confines worker and reviewer jobs (bubblewrap on Linux for opencode jobs; Claude jobs use Claude Code's own sandbox).
- **Works the way you do.** VS Code sidebar or terminal dashboard, branch-per-session and pull requests, or No Git mode for folders that must not be a repository.

### Compared with a single-agent tool

| | single agent on one model | aaagent |
|---|---|---|
| who writes the code | the same expensive model | cheap worker models |
| billing | per token or one plan's limit | two flat subscriptions, split by role |
| review | the agent checks itself | a separate reviewer re-runs the tests |
| parallel work | one conversation at a time | several tasks on several workers, isolated worktrees |
| closing the editor | stops the work | work continues in the background |
| guard rails | prompt instructions | hooks, permission rules, optional OS sandbox |

## How it works

```
you ──chat──► Opus (Claude Code, Pro subscription): the planner
                 │ 1. investigates, writes  .aaagent/tasks/001-x/plan.md
                 │ 2. aaagent dispatch 001  (a background driver runs the loop)
                 │      ├─► worker implements          → report-1.md
                 │      ├─► reviewer reviews           → review-1.md  (approved / changes_requested / plan_problem)
                 │      └─► worker fixes → reviewer …  (repeats until approved or max_review_rounds, default 3)
                 │ 3. checks the result, aaagent dispatch 001 ──► commits the task itself
                 ▼
              tells you what changed and the commit hash
```

The loop runs in a detached background driver; `aaagent dispatch` in the chat only follows it (see Background work). Without a reviewer model the planner writes each review itself and dispatches every round (see Who reviews).

The planner is Claude Opus by default and can run on an opencode model ([opencode as the planner](#opencode-as-the-planner)) or a Google Antigravity model ([Antigravity as the planner](#antigravity-as-the-planner)) instead.

## Requirements

- Linux with bash, or macOS with zsh or bash (tmux is installed with apt on Linux, or with Homebrew on macOS when available)
- Windows 10/11 with Python 3.11+ and Git for Windows (Git Bash is needed for Claude Code's hooks); there are no tmux panes and no OS sandbox on native Windows, so workers run in the background
- Python 3.11+
- git and curl
- the coding assistants you choose: Claude Code (`claude`, Claude subscription), Google Antigravity CLI (`agy`, https://antigravity.google/docs/cli/, Antigravity account) and Opencode (`opencode`, OpenCode Go subscription or another opencode provider); `install.sh` can install any of them
- `opencode` is needed only when a role uses an opencode model; a fresh config generated for only Claude or Google Antigravity does not use opencode models
- optional: VS Code (local or Remote-SSH)
- optional: `gh` (GitHub CLI, logged in) for pull requests
- optional: `bubblewrap` + `socat` for the sandbox on Linux with opencode jobs; on macOS bubblewrap is Linux-only, so use Claude workers or leave the sandbox off (Claude jobs use Claude Code's own sandbox)

## Install

```bash
# Option A: git clone
git clone https://github.com/eddie0122/Agent-Orchestrator.git
cd Agent-Orchestrator
./install.sh

# Option B: curl (no git history; download the source, then run the installer)
curl -fsSL https://github.com/eddie0122/Agent-Orchestrator/archive/refs/heads/main.tar.gz | tar xz
cd Agent-Orchestrator-main
./install.sh
```

Open a new terminal (or source your shell rc file: `~/.bashrc` on Linux, `~/.zshrc` or `~/.bash_profile` on macOS) and check with `aaagent doctor`.

- **Keep the folder.** The installed `aaagent` command and agents are links into it — move or delete it and they break; re-run `./install.sh` after moving.
- **Run `install.sh` from the folder** (`./install.sh`). `curl … | bash` of the script alone does not work, because it locates itself and links the checkout's files into `~/.local/bin` and `~/.config/opencode/agents/`.

The installer first asks which coding assistants to set up — Claude (`claude`), Google Antigravity (`agy`) and Opencode (`opencode`) — with checkboxes, installs only the ones you choose if they are missing, then offers a login for each of them that you can skip on its own. A fresh config matches your choice: the planner and workers use models from the assistants you selected, so choosing only Claude or Google Antigravity does not need opencode models. An existing `~/.config/aaagent/config.toml` is never changed.

The installer is safe to re-run. Flags: `--assistants LIST` (`claude,google,opencode`, `all` or `none`) picks the assistants without the checkboxes, `--no-login` skips the login prompts (the commands to run later are still printed), `--no-tmux` skips installing tmux, and `--no-vscode` skips the VSCode extension. It:

- checks python 3.11+ and git
- installs the selected assistants if they are missing, and offers a login for each one
- installs tmux with apt on Linux (asks for your sudo password) or `brew install tmux` on macOS when Homebrew is present (skip with `--no-tmux`; workers then run in the background)
- registers the `aaagent-worker`, `aaagent-committer` and `aaagent-reviewer` agents in `~/.config/opencode/agents/` when opencode is selected or installed
- links `aaagent` into `~/.local/bin` and adds it to PATH in `~/.bashrc` (Linux), `~/.zshrc` (macOS zsh) or `~/.bash_profile` (macOS bash)
- writes a config matching your selection if there is none yet
- builds and installs the VSCode extension (skip it with `--no-vscode`; on macOS the VS Code app bundle's `code` CLI is found automatically)
- runs `aaagent doctor`

It also cleans up an install from before the rename (the `aa` command, `aa-*` agents, `~/.config/auto-agent/`).

`./uninstall.sh` removes the links and the VSCode extension (including from the macOS app bundle's `code` CLI). It leaves your config and logins alone.

### Windows

On Windows 10/11, install Python 3.11+ and Git for Windows (https://git-scm.com/download/win — Git Bash is required because Claude Code runs its hooks through it), then in PowerShell:

```powershell
git clone https://github.com/eddie0122/Agent-Orchestrator.git
cd Agent-Orchestrator
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

`install.ps1` asks the same way which coding assistants to set up — Claude, Google Antigravity (`agy`) and Opencode — installs only the ones you choose if they are missing, offers a login for each that you can skip, and writes a matching config if none exists (an existing config is never changed). Flags: `-Assistants "claude,google,opencode"` (also `all` or `none`; quote the list in PowerShell) to choose without the prompt, `-SkipLogin` to skip the login prompts, and `-NoVscode` to skip the VSCode extension, for example `powershell -ExecutionPolicy Bypass -File .\install.ps1 -Assistants "claude,opencode" -SkipLogin -NoVscode`. Open a new terminal and check with `aaagent doctor`. The script checks Python 3.11+ and git, installs the selected assistants, copies the opencode worker agents into `%USERPROFILE%\.config\opencode\agents\` when opencode is selected or installed, writes `%USERPROFILE%\.local\bin\aaagent.cmd` (which calls `python -X utf8 <repo>\bin\aaagent`), adds that folder to the user PATH, builds and installs the VSCode extension, and runs `aaagent doctor`. Keep the checkout folder: `aaagent.cmd` points into it.

With npm present, Opencode is installed with `npm install -g @opencode/cli`; without npm the script prints that command so you can install it yourself (then run `opencode auth login`).

To update, run `git pull` in the checkout and run `powershell -ExecutionPolicy Bypass -File .\install.ps1` again. `powershell -ExecutionPolicy Bypass -File .\uninstall.ps1` removes the launcher, the copied agents and the VSCode extension; it leaves your config (`%USERPROFILE%\.config\aaagent`), the user PATH entry and your logins alone.

### Notes for Windows

- No tmux: workers run in the background. Follow them in the VSCode sidebar, with `aaagent logs -f <worker>`, or run `aaagent ui` in a second terminal after `python -m pip install windows-curses`.
- No OS sandbox on native Windows, for opencode jobs or for Claude jobs (Claude Code's sandbox needs macOS, Linux or WSL2), so leave `[workers] sandbox = "off"`, or use WSL2 when you need the sandbox.
- `[parallel] links` creates symlinks, which need Developer Mode on Windows; without it a warning is printed and the link is skipped.
- WSL works as Linux: install there with `./install.sh`.
- Native Windows support is new: it is covered by automated tests (see Development) but has had no daily use yet; please report bugs.

### Update

Pull the latest code and re-run the installer (it rebuilds and reinstalls the VS Code extension):

```bash
cd Agent-Orchestrator
git pull
./install.sh
```

## Quick start in VS Code

1. Install (above). In VS Code run **Developer: Reload Window** once (command palette, Ctrl+Shift+P / ⌘⇧P). Works on a local machine and over Remote-SSH.
2. Open your project folder (**File → Open Folder…**). A git repository is best; in any other folder aaagent offers `git init` or No Git mode.
3. Click the **aaagent** icon in the activity bar (the left edge). The sidebar shows Planner, Reviewer, Workers, Sessions and Tasks.
4. Click **New Session**. The planner chat opens in an editor tab and the workers start.
5. Type what you want in plain words, e.g. `add a /health endpoint with a test`, and press Enter.
6. Watch it work: the planner writes a plan, a worker implements it, it is reviewed and fixed, then committed. **Tasks** shows each stage; expand a task to read `plan.md`, reports and reviews, or click **Changes** for the diff. A notification tells you when a task is committed or needs a decision.
7. Answer the planner when it asks something (for example whether to open a pull request).
8. To attach a screenshot, use **Attach Image…** in the Sessions view (paste with Ctrl+V/⌘V, or Shift-drop a file).

Tip: you can close VS Code at any time — running work continues; reopen and the sidebar shows where it is.

### The sidebar

**New Session** closes the open chat and starts a fresh one; **Restore Previous Session…** reopens an earlier one, and **Open Chat** is in the Sessions view's `…` menu. The Opus chat opens as an editor tab (or in the panel when `aaagent.chatLocation` is `panel`). Workers are started as background daemons with `aaagent workers start`; each worker (and the reviewer, when a model reviews) gets a terminal that only follows that job's log — closing the terminal or VS Code stops nothing.

The sidebar follows along:

- **Planner**: the chat's Claude model and thinking level. Click the model to change it.
- **Reviewer**: who reviews each round — the planner (the chat) itself, or any Claude/opencode model. Click **Change Reviewer…** to switch, and while a model reviews, its thinking level, output terminal and **Stop Reviewer** are here too. The **Review rounds** node reads `max N per task`; click it to change N.
- **Workers**: who is running what. A running worker shows its task, round (`r1/3`), elapsed time and step count; its tooltip has the last action, tokens and queue. After three minutes without output it gets a warning icon and `quiet Nm`. Add a worker with **+** (**Add Worker…**), and right-click a worker to change its model or thinking level, use it as the default, or remove it. Inline buttons show a worker's output or stop it.
- **Sessions**: each Opus chat session, newest first, with the tasks it created. Expand one to see its tasks; the ↻ button on a session reopens it, and right-click → **Delete Session…** (or the trash button) deletes a session that is not the open chat. **New Session**, **Restore Previous Session…**, **Ask Opus…** and **Attach Image…** are in its title bar.
- **Tasks**: all tasks, newest first, with the current stage (planning, implementing, in review, committed…). A task whose driver is running shows `in background` (or `· bg` while a job runs), and one queued behind a busy worker reads `queued for worker1 (busy with 051)`. Expand a task to open its `plan.md`, `report-N.md` and `review-N.md`, or **Changes** for the diff.
- The **status bar** shows what is happening now. A notification appears when a task is committed or needs your decision.

### Other commands and settings

Other handy commands:

- **Select Model…**/**Select Thinking Level…** (Workers view `…` menu, or the command palette): change the planner's, the reviewer's or a worker's model or thinking level, from a list or typed, for all projects or just this one. Each job's own view has a direct button for it (**Change Planner Model…**, **Change Reviewer Thinking Level…**, or right-click a worker → **Change Model…**/**Change Thinking Level…**).
- **Change Reviewer…** (Reviewer view title): choose who reviews each round: the planner (the chat) or any Claude/opencode model, from a list or typed, for all projects or just this one.
- **Change Review Rounds…** (Reviewer view title, or click **Review rounds**): set how many implement/fix rounds a task gets before aaagent stops and asks you (1–50, default 3).
- **Start Workers** (Workers view title): start the worker daemons; this also opens a log terminal for each one.
- **Add Worker…** (Workers view title): pick or type a model for a new worker; it starts the daemon and opens its log terminal at once.
- **Remove Worker…** and **Use as Default Worker** (right-click a worker): remove a worker (after a confirmation; its config and terminal go, its tasks keep their history) or make it the default implementer.
- **Send Selection to Chat** (editor right-click): adds an `@file#L10-20` reference to the chat input.
- **Attach Image…** (Sessions view title): paste a screenshot (Ctrl+V / ⌘V), hold **Shift** and drop image files, or click **Choose files…**. The image is saved to `.aaagent/attachments/` and its `@`-mention is typed into the chat input, ready for you to add text and press Enter. This works over Remote-SSH too: the files are read on your machine and sent to the server. Dropping a file on the chat terminal (hold Shift) also works over Remote-SSH, Windows PCs included: the path from your computer is detected and aaagent copies the file to the server. Any file type up to 5 MB; images are validated as PNG, JPEG, GIF or WebP.
- **Attach to aaagent Chat** (Explorer or editor tab right-click on an image): types that image's `@`-mention into the chat input.
- **Show Task Changes**, **Abandon Task…**, **Stop All Workers**, **Check Installation**, **Open Configuration**.

Settings: `aaagent.chatLocation` (`editor` or `panel`), `aaagent.notifications` (`all`, `important`, `off`), `aaagent.finishedTasksShown`, `aaagent.path`.

## Quick start in the terminal (TUI / CLI)

```bash
cd ~/my-project          # your project (a git repository is best)
aaagent                  # open the chat (+ the dashboard when tmux is installed)
aaagent "add a /health endpoint with a test"   # or open it with a first request
aaagent -c               # later: reopen this project's last chat
```

1. `cd` into the project and run `aaagent`.
2. With tmux you get one window: chat left, dashboard right (click a pane or `Ctrl-b o` to switch; without tmux run `aaagent ui` in a second terminal).
3. Type your request in the chat and press Enter.
4. Watch the dashboard: use `↑`/`↓` to move, `enter` to open a task's plan/report/review, `d` for its diff, `?` for all keys, `q` to close a view.
5. Answer the planner's questions in the chat.
6. Quit the chat when done — only idle workers stop, running work continues (`aaagent status` shows it, `aaagent wait <task>` follows it).

With tmux installed, `aaagent` opens one window: the Opus chat on the left and the dashboard on the right. Click a pane, or press `Ctrl-b o`, to move between them. Workers run as background daemons either way; without tmux, run `aaagent ui` in another terminal for the dashboard. Quitting the chat runs `aaagent stop --idle`, so only idle workers stop; running jobs and dispatches keep going.

```
┌ Opus chat ──────────────┬ aaagent · my-project ────────────────────────┐
│                         │ PLANNER                                      │
│ > add a /health endpoint│  planner                         opus · high │
│                         │ REVIEWER                                     │
│                         │  reviewer                 planner (the chat) │
│                         │  review rounds                max 3 per task │
│                         │ WORKERS                                      │
│                         │  worker1              implementing 003 r2/3… │
│                         │    ↳ edit app.py                      5s ago │
│                         │  worker2              waiting for a plan · … │
│                         │  sandbox                                 off │
│                         │  + add worker                                │
│                         │ SESSIONS                                     │
│                         │  ▾ add a /health endpoint     open · 2 tasks │
│                         │    003 add health     fixing r2/3 · worker1… │
│                         │    002 fix login           committed a1b2c3d │
│                         │ TASKS                                        │
│                         │  ▾ 003 add health     fixing r2/3 · worker1… │
│                         │    plan.md                                   │
│                         │    report-1.md                          done │
│                         │    review-1.md             changes requested │
│                         │  ▸ 002 fix login           committed a1b2c3d │
│                         │ ── worker1 output (following) · implementing…│
│                         │     edit  app.py                             │
└─────────────────────────┴──────────────────────────────────────────────┘
```

A running worker row shows the task, round (`r1/3`), elapsed time and step count; the `↳` line under it is its last action and how long ago that was. After three minutes without output the row becomes a `quiet` warning. The lower pane's header repeats a running worker's summary, and a task whose job is still queued behind another task on a busy worker reads `queued for worker1 (busy with 051)`.

### Dashboard keys

| key | does |
|---|---|
| `↑` `↓` / `j` `k` | move |
| `enter` | task: show or hide its plan, reports and reviews · session: show its tasks · a session's task: jump to it in TASKS · file: read it · worker: show its output · reviewer: show its output (or, while the planner reviews, choose its model) · review rounds: change the limit · sandbox: turn it on or off · `+ add worker`: add one |
| `d` | the selected task's diff (also from a session's task) |
| `l` | choose whose output the bottom pane shows (a worker's or the reviewer's; default: whoever is working) |
| `m` | change a model: the selected row's (planner, reviewer or worker), or pick which one; type a name if it is not listed |
| `t` | the same for a thinking level (the reviewer has one only while a model reviews) |
| `v` | choose who reviews each round: the planner (the chat) or a model (Claude or opencode); type a name if it is not listed |
| `L` | change how many review rounds a task gets before aaagent asks you (1–50, from 1–10 or typed) |
| `S` | turn the OS sandbox for worker and reviewer jobs on or off (on Linux it needs bubblewrap; bubblewrap is Linux-only for opencode jobs, while Claude jobs use Claude Code's own sandbox) |
| `B` | git branch mode: current branch, new branch, or new branch + pull request (see Branches and pull requests) |
| `+` | add a worker, after picking its model |
| `-` | remove the selected worker, after a y/n question |
| `a` | abandon the selected task, after a y/n question |
| `o` | open the selected session in the chat pane, after a y/n question (shown for a session row in aaagent's tmux layout) |
| `x` | delete the selected session and its conversation, after a y/n question |
| `N` | start a new session (closes this chat; shown in aaagent's tmux layout) |
| `R` | restore an earlier session, picked from a list (shown in aaagent's tmux layout) |
| `K` | kill every aaagent process of this project: chat, workers, reviewer and running jobs, after a y/n question |
| `?` | all keys · `q` closes a view, or quits the dashboard |

**SESSIONS** lists the chat sessions newest first, the open one marked `open`, with the tasks each one created. `enter` on a session shows those tasks; `enter` on one of them jumps to it in TASKS, so its plan, reports, reviews and diff are there too. `N` starts a new session, `R` picks an earlier one from a list, and `o` reopens the one that is selected.

The dashboard beeps and says so in its bottom line when a task is committed or needs you.

`K` (or `aaagent kill` in any terminal) is the emergency stop: it kills the chat, the workers, the reviewer, their running jobs and background dispatches, and closes aaagent's tmux window. Queued jobs and task statuses stay as they are, so `aaagent dispatch` can pick them up again later; `aaagent kill --dry-run` only lists what it would kill.

## Everyday tips

- Talk normally: questions get a direct answer, change requests go through the pipeline as tasks.
- You can steer at any point ("use worker2 for this", "stop after the plan", "split it into two tasks").
- `aaagent -c` reopens the last chat.
- Closing the editor or chat does not stop running work: `aaagent status` shows progress and `aaagent wait <task>` follows it.
- Emergency stop: `aaagent kill` in any terminal, or `K` in the dashboard.
- Task numbers can be short: `aaagent diff 3` means `003-…`.

## Architecture

```
 you ── VS Code sidebar / terminal dashboard (aaagent ui)
  │
  ▼ chat
 Planner (Claude Code: Opus, or an opencode model)        may edit only .aaagent/
  │ writes .aaagent/tasks/<n>/plan.md, runs `aaagent dispatch <n>`
  ▼
 Dispatch driver (detached background process)
  │ queues jobs in .aaagent/queue/<worker>/ and follows them
  ├──► Worker daemons worker1…N (opencode or headless Claude Code)
  │       implement / fix in the task's worktree → report-N.md
  ├──► Check command (optional, deterministic tests)  → check-N.md
  ├──► Reviewer daemon (a model, or the planner itself) → review-N.md
  ▼
 Commit (aaagent itself) → session branch → `aaagent pr` → pull request
```

| component | what it is | where |
|---|---|---|
| planner chat | the Claude Code (or opencode) chat and its guard hooks | `lib/aaagent/session.py`, `prompts/orchestrator*.md`, `claude/hooks/` |
| `aaagent` CLI | the commands you type | `bin/aaagent`, `lib/aaagent/cli.py` |
| dispatch driver | runs and follows the task loop in the background | `lib/aaagent/driver.py`, `dispatch.py`, `tasks.py` |
| worker and reviewer daemons | the jobs and the file queue | `lib/aaagent/worker.py`, `backends.py`, agents in `opencode/agents/` |
| git layer | worktrees, session branches, pull requests, the No Git shadow repo | `worktrees.py`, `branching.py`, `gitutil.py` |
| dashboard | the terminal dashboard | `tui.py`, `status.py` |
| VS Code extension | the sidebar, commands and notifications | `vscode/` |
| config | defaults, user config and per-project overrides | `config.default.toml`, `~/.config/aaagent/config.toml`, `<project>/.aaagent/config.toml` |

Everything is Python standard library plus the opencode and claude CLIs; all state is plain files under `.aaagent/`.

### The task loop

1. **Plan** — the planner reads the code and writes `.aaagent/tasks/<n>/plan.md`.
2. **Dispatch** — `aaagent dispatch <n>` starts the detached driver.
3. **Implement** — a worker implements the plan and writes `report-1.md`.
4. **Optional check** — a deterministic `[check]` command runs the tests after each round.
5. **Review** — the reviewer re-runs the validation and the full test suite and writes `review-1.md`.
6. **Fix** — a rejected round goes back to the worker; this repeats until approval or `max_review_rounds`.
7. **Commit** — aaagent commits the approved task with the report's `## Commit message`.
8. **Branch / PR** — with a session branch, `aaagent pr` pushes it and opens a pull request.

### Files in a project

```
.aaagent/                       (listed in .git/info/exclude, never committed)
  config.toml       this project's config overrides
  lessons.md        project lessons, appended to implement, fix and review prompts
  tasks/003-add-shout-function/
    plan.md  report-1.md  review-1.md  state.json
    check-N.md  driver.json  driver.lock
    logs/    raw worker transcripts (jsonl), driver.log and job results
  queue/<worker>/   pending and running jobs
  results/          finished job results
  workers/          worker pids and logs
    activity/       live activity (last action, steps, tokens) of running jobs
  worktrees/        per-task git worktrees ([parallel] isolation = "worktree")
  attachments/      images from `aaagent attach`
  fetch/            image copy requests between the chat and VSCode
  shadow.git/       aaagent's own git history in No Git mode
  active-tasks.json which tasks are running in this working tree now
  active-tasks.lock serializes task starts in this working tree
  batch.json        the open session branch and the tasks that share it
  batches/          every finished branch, with its commits and pull request
  chat.json         the last chat's session id, for `aaagent -c`
  sessions.json     the chat sessions and the tasks each one created
  opencode-chat/    an opencode planner's `opencode.json` and orchestrator agent file
  new-chat-pending.json  a pr-auto pull request is open; the chat restarts
  chat-pane         the tmux pane of the chat, for `aaagent attach`
  run-orchestrator.sh    the tmux chat pane's script (claude, then stop --idle)
```

### Source layout

| path | role |
|---|---|
| `lib/aaagent/cli.py` | commands |
| `lib/aaagent/config.py` | config loading: defaults, user config, project config |
| `lib/aaagent/models.py` | model, reviewer, worker add/remove and review-round changes (`aaagent model`, `reviewer`, `workers`, `review-rounds`, `thinking`) |
| `lib/aaagent/attach.py` | `aaagent attach`: copy images and mention them in the chat |
| `lib/aaagent/session.py` | launches Claude or opencode and the workers (tmux or background), chat restore |
| `lib/aaagent/chat_idle.py` | the detached watcher that restarts an opencode chat after `aaagent pr` (pr-auto) |
| `lib/aaagent/sessions.py` | the chat sessions: history, and which session created each task |
| `lib/aaagent/tui.py` | the terminal dashboard (`aaagent ui`) |
| `lib/aaagent/status.py` | status data and the dashboard's view logic |
| `lib/aaagent/worker.py` | worker daemon and file queue |
| `lib/aaagent/killer.py` | `aaagent kill`: finds and kills the project's aaagent processes |
| `lib/aaagent/backends.py` | worker backends: opencode and headless Claude Code |
| `lib/aaagent/dispatch.py` | queues phases, waits, falls back, checks results |
| `lib/aaagent/driver.py` | the background dispatch driver: start, follow and finish a detached run |
| `lib/aaagent/tasks.py` | task files and the rules for the next phase |
| `lib/aaagent/worktrees.py` | per-task git worktrees: create, sync files, merge, remove |
| `lib/aaagent/branching.py` | session branches, pull requests, integration check |
| `lib/aaagent/gitutil.py` | git helpers, No Git shadow repository |
| `vscode/extension.js` | VSCode extension: commands, refresh, notifications |
| `vscode/src/` | tree views, terminals, diff view, and the pure UI logic (`model.js`) |
| `prompts/` | `orchestrator.md` with its conditional additions (`orchestrator-worker-review.md`, `orchestrator-no-git.md`, `orchestrator-worktree.md`, `orchestrator-opencode.md`) and the four worker prompts (`worker-implement.md`, `worker-fix.md`, `worker-review.md`, `worker-commit.md`) |
| `opencode/agents/` | worker agent definitions and permissions |
| `claude/hooks/guard_edit.py` | blocks Opus edits outside `.aaagent/` |
| `claude/hooks/guard_worker.py` | keeps Claude workers away from secrets and the planner's files |
| `claude/hooks/record_session.py` | records the chat's session id for `aaagent -c` |
| `claude/hooks/local_images.py` | copies images from the user's computer that a prompt mentions (VSCode; also behind `aaagent fetch-local`) |
| `claude/hooks/chat_stop.py` | Stop hook: replaces the chat after `aaagent pr` in pr-auto mode |
| `claude/hooks/chat_restart.py` | restarts the tmux chat, run detached by chat_stop |

## Reference

### Workers

Workers (OpenCode Go subscription) are generic slots: `worker1`, `worker2`, `worker3`, … — any number of them, each running any model. You add and remove them with `aaagent workers add|remove`. The starting set:

| worker | model | role |
|---|---|---|
| worker1 | `opencode-go/deepseek-v4.1-flash` | default implementer |
| worker2 | `opencode-go/glm-5.3-flash` | takes over when worker1 fails or keeps failing review; can be chosen per task |

#### Adding and removing workers

`aaagent workers` lists every worker with its model and role. `aaagent workers add <model>` adds the next free slot (`worker3`, …) with that model, `aaagent workers remove <name>` removes one (not while it has a queued or running job), and `aaagent workers default <name>` / `aaagent workers fallback <name>` choose who implements by default and who takes over on failure — add `--project` to keep the change in this project's config. On a terminal, `workers add` without a model shows a pick list. The two default workers above are only a starting set: once your config defines any worker of its own, they are replaced by it, and `workers add` writes them out first so they cannot vanish by accident. Configs that still name workers `deepseek`/`glm` are renamed to `worker1`/`worker2` automatically.

### Claude as a worker

A worker runs on opencode when its model id has a slash (`provider/model`) and on headless Claude Code (`claude -p`) when it is a Claude model name, so `aaagent model worker2 sonnet` moves that worker to Claude. Say it explicitly with `backend = "opencode"` or `backend = "claude"` in the worker's config:

```toml
[workers.claude]
model = "sonnet"      # thinking = "high" sets claude --effort
```

Claude workers use the same Claude subscription and usage limit as the chat. `workers.claude_bin` points them at another binary; empty means the chat's.

The Claude names offered in the pickers are the aliases (`opus`, `sonnet`, `haiku`, `fable`) plus the models in Claude Code's own cached catalog (`~/.claude/cache/model-catalog`, or `$CLAUDE_CONFIG_DIR/cache/model-catalog`), so new models show up after Claude Code refreshes it; without a readable cache a built-in list is used. Any other model name can still be typed.

### Antigravity (Gemini) models

A worker, the reviewer or the planner runs on Google Antigravity when its model id is `antigravity/<slug>` (a bare `gemini-…` id also selects this backend). Run `agy models` to see the slugs, then set a worker or the reviewer like any other model:

```bash
aaagent model worker1 antigravity/gemini-4-neon-high
aaagent reviewer antigravity/gemini-4-neon-high
```

`[workers] agy_bin` points aaagent at the `agy` binary; empty means auto-detect (PATH and common install locations). A thinking level is passed as `agy --effort`, and usage counts against your Antigravity plan. aaagent only runs the official `agy` command: it never reads, copies or reuses your Antigravity login.

### Who reviews

By default the planner reviews every round itself: you run `aaagent dispatch` for the implement/fix round, read the report, write `review-N.md`, and dispatch again. Give the reviewer its own model and one dispatch does the whole loop by itself:

```toml
[reviewer]
model = "sonnet"          # a Claude model name runs on headless Claude Code
# model = "opencode-go/glm-5.3-flash"   # an opencode id (provider/model) runs on opencode
# model = "antigravity/gemini-4-neon-high"   # an Antigravity (Gemini) model runs on agy
# thinking = "high"       # claude --effort, agy --effort, or the opencode model variant
# parallel = 2            # reviews at the same time (1–8), useful with parallel tasks
# model = "planner"       # the default: the chat (the planner) reviews each round itself
```

The reviewer is a role of its own, with its own model, thinking level, queue, daemon and log (`.aaagent/workers/reviewer.log`, `aaagent logs reviewer`) — never one of the worker slots. Like a worker, it runs on headless Claude Code when its model is a Claude name, on opencode when the id is `provider/model`, and on Antigravity when it is `antigravity/<slug>` or `gemini-…`.

`aaagent reviewer sonnet` sets it (add `--project` to write this project's config only), `aaagent reviewer opencode-go/glm-5.3-flash --thinking high` sets model and level, `aaagent reviewer worker2` copies worker2's model and thinking into `[reviewer]` (a snapshot: changing worker2 later does not change the reviewer), `aaagent reviewer planner` gives the job back to the chat, and `aaagent reviewer` shows the current one. `aaagent model reviewer <model>` and `aaagent thinking reviewer <level>` work too. In the dashboard press `v`, in VSCode run **Change Reviewer…** in the Reviewer view (a typed model id sets it directly). An old `[flow] reviewer = "<worker>"` is still honoured until you set the reviewer again, which clears that key in the written file.

With a reviewer model, `aaagent dispatch <task>` runs implement → review → fix → review … and returns when the reviewer approved, when the review round limit is reached, or when a job failed. A reviewer that finds the plan itself wrong writes `verdict: plan_problem`: the loop stops, the chat revises `plan.md`, and the next dispatch runs a fix round against the revised plan (it refuses until the plan has changed). The reviewer job cannot change any file but its `review-N.md`. The commit still needs one more `aaagent dispatch` by the planner, which is the final gate: it can overrule the approval by rewriting the review. If the reviewer fails (or writes no valid verdict) it is retried once on the reviewer itself; if that fails too, the round comes back to the chat to review itself.

`aaagent review-rounds N` (1–50, default 3) changes how many implement/fix rounds a task gets before aaagent stops and asks you; `aaagent review-rounds` shows it. Add `--project` to write this project's config only, or press `L` in the dashboard / click **Review rounds** in VSCode's Reviewer view. The limit applies to the next dispatch of every task.

With `[reviewer] parallel = N` (1–8, default 1) the reviewer daemon runs up to N reviews at the same time, so the reviews of several parallel tasks do not wait for each other; its output lines are prefixed with the task number. Workers always run one job at a time.

### What workers and reviewers are told

- **Check the plan against the code first.** A worker reads the plan, then every file and symbol it names, and records in its report where the plan and the code disagree.
- **Run the full test suite at the end**, not only the plan's own commands, and fix what its change broke. If the same check still fails after three different attempts, it stops and reports `status: partial`.
- **Report status** is `done` (implemented, validation passes), `partial` (part of it; the failing check and the attempts are named) or `blocked` (it could not proceed; the plan is wrong).
- **The report ends with `## Commit message`:** a conventional-commit subject line (`type(scope): summary`, imperative, at most 72 characters), an empty line, then short `- ` bullets saying what changed and why. aaagent uses it to commit the approved task itself; without a valid one a commit job does it instead.
- **Plan template sections:** Goal, Context, Changes, Steps, Interfaces, Pitfalls, Validation (the full suite last), Done when, Out of scope.
- **The reviewer does not trust the report.** It re-runs the plan's validation and the full test suite itself, checks every "Done when" criterion, and looks for bugs and scope creep. From round 2 on it stays consistent: it only repeats items still unaddressed, failures introduced since the last round, or serious bugs it missed before.
- **`plan_problem`** is for a plan that is itself wrong — impossible or contradictory, or its `files:`/Out of scope rule forbids the only correct fix. The reviewer then says exactly what the planner must change instead of asking the worker for a workaround.

### Project lessons

The chat keeps `.aaagent/lessons.md`: one line per mistake reviewers caught that is likely to recur, project conventions, the right test command. aaagent appends this file to every implement, fix and review prompt (up to 6000 characters), so workers and reviewers learn from earlier tasks. Edit it by hand too; delete it to turn the feature off.

### Integration check

Each task is reviewed on its own. To catch problems that only show when the tasks of a branch are
combined, set a command that checks the whole project:

```toml
[integration]
command = "python3 -m unittest discover -s tests -q"
timeout_minutes = 20
```

aaagent runs it after the last task on the branch is committed. When it fails, the chat is told not
to open the pull request and plans a fix task instead; the check runs again after that task.
`aaagent pr` and `aaagent branch-done` also run it when it has not passed for the current commit, and
refuse while it fails. Empty (the default) turns the check off. It runs only with a session branch
(`branch_mode` `branch`, `pr` or `pr-auto`).

### Check after each round

The reviewer is told to run the tests itself, which costs it time on every round. A deterministic
check does it instead, right after each implement or fix round and before the review:

```toml
[check]
command = "python3 -m unittest discover -s tests -q"   # "" = the [integration] command
enabled = true
on_fail = "review"                                     # or "fix"
timeout_minutes = 0                                    # 0 = the [integration] timeout
```

aaagent runs the command in the task's own tree, saves the result to
`.aaagent/tasks/<task>/check-N.md` and passes it to the reviewer. With `on_fail = "fix"` a
failing check rejects the round at once (aaagent writes `review-N.md` itself with
`changes_requested`) and the next round is a fix, without spending a review job; a report with
`status: blocked` always goes to a reviewer. With the default `on_fail = "review"` the review
runs as usual and only warns the planner when an approved round's check failed. On empty
commands (the default) dispatch behaves exactly as before. When several tasks share one working
tree the check is skipped, because it would see their changes too.

### opencode as the planner

The planner runs on Claude Code when `[orchestrator] model` is a Claude model name (`opus`, `sonnet`, …) and on opencode when it is an opencode id with a slash. Switch with:

```toml
[orchestrator]
model = "opencode-go/deepseek-v4.1-flash"
```

or `aaagent model planner opencode-go/deepseek-v4.1-flash`; `aaagent model --list planner` lists the Claude names, then the opencode models. The chat that opens is opencode's own interactive screen, in the same place the Claude chat opens (a tmux pane, a plain terminal, or the VS Code chat terminal). aaagent writes `.aaagent/opencode-chat/` first: `opencode.json` with `default_agent` and `model`, and `agents/aaagent-orchestrator.md` with the orchestrator prompt and its permission rules. It starts `opencode --standalone` with `OPENCODE_CONFIG_DIR` pointing there.

Sessions work the same: aaagent picks the opencode session id itself (`ses_aaagent…`) and records it in `.aaagent/chat.json` and `.aaagent/sessions.json` with `backend: "opencode"`; `aaagent -c` and `aaagent --session <id>` resume it, and a Claude session is never resumed on opencode or the other way round. The dashboard planner row reads `<model> · opencode`, and VS Code's Planner view shows `opencode` as the description with `runs on: opencode` (or `runs on: Claude Code`) in the tooltip.

opencode's shell tool has no background mode, so the chat dispatches with `aaagent dispatch <task> --timeout 100` and keeps following with `aaagent wait <task> --timeout 100`. `--timeout N` stops following after N seconds with exit code 124; the background driver keeps running. After `aaagent pr` in `pr-auto` mode an opencode chat restarts too: a detached watcher (`lib/aaagent/chat_idle.py`) polls `opencode session export` until the reply has finished, then hands over to the same restart step as Claude's Stop hook; it gives up after 30 minutes and drops the request, logging to `.aaagent/workers/chat-restart.log`.

`[orchestrator] thinking`, `claude_bin` and `extra_args` are Claude Code only, and an opencode chat has no question dialog (the planner asks in plain text). Images work through the read tool (see Images). In VS Code, **Apply to Current Chat** after a planner model change is offered only when both the old and the new model run on Claude Code.

### Antigravity as the planner

Set `aaagent model planner antigravity/<slug>` (or `[orchestrator] model` in Configuration) to run the planner chat on Google Antigravity; `agy models` lists the slugs. The chat opens `agy` interactively in the same place the Claude chat opens (a tmux pane, a plain terminal, or the VS Code chat terminal). If `[orchestrator] thinking` is set, it is passed as `agy --effort`.

aaagent writes a per-project custom agent to `~/.gemini/config/agents/aaagent-<project>-<hash>/` (`agent.md` and `hooks.json`) instead of inside the project: custom agents inside a project require workspace trust. The generated agent lists its tools (`read_file, write_file, edit_file, run_command, search_web`), because `agy` gives a custom agent without that list no edit or command tools (checked with agy 1.6.3). A PreToolUse hook and `--settings` permission rules keep the planner's edits inside `.aaagent/` and deny the git commands that workers need to run themselves. The chat is recorded in `.aaagent/chat.json` and `.aaagent/sessions.json` with `backend: "antigravity"`, and `aaagent -c` or `aaagent --session <id>` resumes the Antigravity conversation; `aaagent sessions delete` only forgets the aaagent session and keeps the Antigravity conversation. Removing that generated agent folder is safe while no Antigravity chat for this project is open — the next chat writes it again.

This integration was built from Google's `agy` documentation and tested against a stand-in for `agy`; the generated agent's tool list was checked with a real `agy` 1.6.3. Please report problems with a real `agy`, especially other versions.

### Sessions

Each `aaagent` starts a new chat session, and a session can create many tasks: `aaagent status` shows each task's session, and `aaagent sessions` lists the sessions with the tasks they created. `aaagent --session <id>` reopens one (the id, or a unique prefix of it, is in that list); `aaagent -c` reopens the last one for this project, and `/resume` inside the chat lists older ones. aaagent remembers its own chats in `.aaagent/sessions.json` (and the last one in `.aaagent/chat.json`), so `-c` never picks up an unrelated Claude Code conversation from the same folder. An opencode chat is recorded and resumed the same way, and a session is never resumed across backends. When a new chat starts while tasks are unfinished, Opus is told about them and asks you whether to continue.

`aaagent sessions delete <id>` (an id or id prefix; several ids allowed) removes a session from the list and deletes its Claude Code conversation too, so the list does not grow forever; `--keep-conversation` only forgets the session and leaves the conversation on disk. `aaagent sessions delete --gone` clears every session whose conversation is already gone. The current chat's session needs `--force` (close the chat first), and the tasks a session created stay.

To start a fresh conversation in the middle of things, press `N` in the dashboard (in the tmux layout) or type `/clear` in the chat; quitting and running `aaagent` again does the same.

Just talk to Opus. Questions get a direct answer; change requests go through the pipeline. You can steer at any point ("use worker2 for this", "stop after the plan", "split it into two tasks").

### Commands

Opus runs these itself. They are also useful for you:

| command | what it does |
|---|---|
| `aaagent ui [--snapshot]` | the dashboard, in any terminal (`--snapshot` prints the list as plain text) |
| `aaagent status [--all] [--json]` | workers and tasks, with each task's next step |
| `aaagent sessions [--all]` | this project's chat sessions, with the tasks each created |
| `aaagent sessions delete <id>… [--gone] [--keep-conversation] [--force]` | delete chat sessions (and their conversations) |
| `aaagent diff <task> [--stat]` | everything changed since the task started |
| `aaagent logs <worker> [-f] [-n N]` | worker output (`-f` follows, `-n` sets the last N lines, default 60) |
| `aaagent attach <file\|-> […] [--name NAME] [--no-send]` | copy images into `.aaagent/attachments/` and add them to the chat |
| `aaagent fetch-local <text…>` | copy files that the text mentions from your computer into `.aaagent/attachments/` through the VS Code extension (used by an opencode planner; Claude chats do this in a hook) |
| `aaagent new "<title>"` | create a task folder with a plan template |
| `aaagent workers` | list the workers (name, model, role); `--json` for machines |
| `aaagent workers add [<model>] [--thinking LEVEL]` | add the next free worker slot (pick from a list on a terminal) |
| `aaagent workers remove <name>` | remove a worker (not while it has queued or running jobs) |
| `aaagent workers default\|fallback <name>` | choose the default implementer and the fallback |
| `aaagent workers start [<name>…]` | start worker daemons (all, or just the named ones) |
| `aaagent dispatch <task> [--worker worker2] [--force] [--timeout N]` | run the next phase in a background driver (implement / fix / commit; with a reviewer model the whole implement → review → fix loop) and follow its output; `--foreground` runs it here, `--timeout N` stops following after N seconds with exit code 124 (the driver keeps running) |
| `aaagent wait <task> [--timeout N]` | follow a running dispatch again; otherwise wait for a running job; `--timeout N` stops following after N seconds with exit code 124 |
| `aaagent abandon <task>` | drop a task (its uncommitted changes stay; a worktree task keeps its worktree) |
| `aaagent stop [<name>…] [--idle]` | stop workers (all, or just named ones; `--idle` stops only those with no running or queued job) |
| `aaagent kill [--dry-run]` | kill every aaagent process of this project: the chat, workers, reviewer, running jobs and dispatches; closes aaagent's tmux window (dashboard key `K`) |
| `aaagent model [<target> [<model>]]` | show, list (`--list`), pick or set the planner, reviewer and worker models |
| `aaagent thinking [<target> [<level>]]` | show, list (`--list`), pick or set the planner, reviewer and worker thinking levels |
| `aaagent reviewer [<model\|planner\|worker>] [--thinking LEVEL]` | show or set who reviews each round: a model with its own job, or planner (the chat); a worker name copies its model |
| `aaagent review-rounds [N] [--project] [--json]` | show or set how many implement/fix rounds a task gets before aaagent stops and asks you (1–50) |
| `aaagent sandbox [on\|off] [--project] [--json]` | show or turn the OS sandbox for worker and reviewer jobs on or off (needs bubblewrap and socat on Linux; on macOS bubblewrap is Linux-only, so use Claude workers or leave it off — Claude jobs use Claude Code's own sandbox) |
| `aaagent branch-mode [current\|branch\|pr\|pr-auto\|none] [--json]` | show or set where tasks commit: the current branch, a new branch per chat session, that plus a pull request, that without asking and with a chat restart, or no git at all |
| `aaagent pr` | finish the open branch: push it, open its pull request and switch back to the base branch (or retry the last failed one) |
| `aaagent merge [--squash\|--rebase] [--force]` | merge the last pull request, fast-forward the base branch and delete the branch locally and on origin |
| `aaagent branch-done` | finish the open branch without pushing and switch back to the base branch |
| `aaagent -c` | reopen this project's last chat (also `--continue` / `--resume`) |
| `aaagent --no-tmux` | start without tmux; workers run in the background (`--no-workers` opens only the chat) |
| `aaagent --model <name>` | start the chat with another planner model for this chat only |
| `aaagent --session <id>` | reopen a chat session (an id or id prefix from `aaagent sessions`) |
| `aaagent doctor` | check the installation |
| `aaagent version` | print the version |

Task numbers can be short: `aaagent diff 3` means `003-…`.

### Parallel tasks

Several tasks can run at the same time in one working tree when their plans declare disjoint files. A plan's frontmatter lists everything the task may change:

```markdown
---
task: 020-move-the-health-check
worker:            # optional
files: lib/aaagent/health.py, tests/test_health.py, docs/
---
```

- Entries are repo-relative. `dir/` means everything below that directory; `*`, `?` and `[` make a glob (`lib/aaagent/*.py`). Absolute paths, `..` and `.aaagent/` are refused.
- `aaagent dispatch` lets a task start only when no other active task's `files:` overlap its own. Overlapping tasks, or a task without `files:` while another is active, are refused with a message that names the other task. A task without `files:` keeps the old behaviour: it needs the working tree to itself.
- Disjoint tasks go to different workers when one is free: if the default worker is busy with another task, dispatch picks the first idle worker. Fix rounds stay on the task's own worker.
- `aaagent diff`, the review prompt and the commit (aaagent's own, or the fallback job) only look at the task's declared files, and a round that changes files outside them is reported as a warning (the reviewer decides what to do).
- Commits never run at the same time: a task waits while another task is committing, so the shared git index is never touched by two workers at once.
- Your own uncommitted changes are still kept out of the commits; they are refreshed when the task is first dispatched.

With `[parallel] isolation = "worktree"`, each task also gets its own git worktree (`.aaagent/worktrees/<task>`, branch `aaagent/<task>`): its implement, fix and review jobs run there, so the tasks' tests never see each other's half-written code. aaagent copies the plan, reports and reviews in and out. After approval aaagent commits in the worktree itself (a commit job only as the fallback), and aaagent applies the commit to the session branch (fast-forward, or cherry-pick when other tasks were committed meanwhile), then removes the worktree and its branch. If that fails, for example because your own uncommitted changes are in the way, the task stops with its worktree kept, and the next `aaagent dispatch` retries only the merge. `[parallel] links` (a virtualenv, `node_modules`, `.env`) are linked into each new worktree, and `[parallel] setup` (for example `npm ci`) runs once in it. Worktrees need git and `track_agent_dir = false`; otherwise tasks use the shared tree.

### Branches and pull requests

By default tasks commit on the branch that is checked out. `[git] branch_mode` changes that:

| mode | where the work lands |
|---|---|
| `current` | the branch that is checked out (the default) |
| `branch` | one new branch per chat session (`feat/…`, `fix/…`); every task in the session commits on it |
| `pr` | like `branch`, and the branch becomes one pull request when you say yes |
| `pr-auto` | like `pr`, but the planner opens the pull request without asking and the chat restarts afterwards with a summary of it |

A **session branch** starts at the first `aaagent dispatch` of a chat while no branch is open. Every task dispatched while it is open joins it with its own commit — also tasks dispatched later, after a pause with no active task — so one chat's work lands on one branch instead of a branch and a pull request per group of tasks. Tasks that run in parallel (disjoint `files:`) therefore share one branch too.

The branch name comes from the first plan's `branch:` frontmatter when it has one, otherwise from the task's title: a leading `fix`, `bug`, `bugfix`, `hotfix`, `docs`, `doc`, `refactor`, `test`, `tests`, `chore`, `feat` or `feature` word becomes the prefix (`021-fix-login-crash` → `fix/login-crash`), anything else is `feat/` (`022-branch-mode-tui` → `feat/branch-mode-tui`). A name that is already taken gets `-2`, `-3`, … appended. Later plans' `branch:` is ignored while the branch is open.

When the last active task on the branch is committed, aaagent prints that the tasks are done and tells the planner to **ask you**; nothing is pushed yet. The branch stays open until the planner runs one of these after your yes:

- `aaagent pr` pushes the branch to `origin`, opens one pull request with `gh` (its body lists every commit and task on the branch), and switches the checkout back to the base branch.
- `aaagent branch-done` switches the checkout back to the base branch; nothing is pushed.

Both refuse while a task is still active. On no, keep working: new tasks join the open branch, and the question comes again when they are done. An idle branch with no commits at all (for example its only task was abandoned) closes itself, returns to the base branch and is deleted.

- `aaagent merge` merges the last pull request on GitHub (a merge commit by default; `--squash` or `--rebase` for another method), fast-forwards the base branch, and deletes the branch locally and on origin. It refuses a draft, local commits that are not in the pull request, and failed or still-running checks unless `--force` is given; it is safe to rerun after a partial failure, and it never deletes a branch whose tip is not the pull request's head.

`aaagent branch-mode` shows the mode with the current branch and the open branch, `aaagent branch-mode branch` (or `current`, `pr`, `pr-auto`, `none`) sets it in this project's config, and `aaagent branch-mode --json` prints it for machines. Switching the mode while a branch is open changes which command the planner asks you about at its end.

In `pr` mode, `gh` (the GitHub CLI) must be installed and logged in, and `origin` must be a GitHub repository. A push or pull request failure never fails the commit: it is recorded in `.aaagent/batches/` and printed, and `aaagent pr` retries it (also for a branch that was finished in `branch` mode and never pushed).

In `pr-auto` mode the planner never asks: once every task it planned for your request is committed, it runs `aaagent pr` by itself. The pull request is pushed and opened exactly as in `pr` mode, and the checkout returns to the base branch. aaagent then leaves `.aaagent/new-chat-pending.json`, and the chat is replaced by a fresh one that opens with a short summary of the pull request, so your next request starts cleanly on the base branch. If the push or the pull request fails, the same thing happens, and the new chat offers to retry with `aaagent pr`.

### No Git

Use No Git when the folder cannot or must not be a git repository: a shared or synced folder, a checkout managed by another tool, or a project whose git history aaagent must never touch.

Choose it in the start-up prompt (in a folder that is not a repository, `aaagent` offers `git init` or No Git), with `aaagent branch-mode none`, or with `[git] branch_mode = "none"` in the project's config.

In No Git mode aaagent keeps its own hidden repository in `.aaagent/shadow.git`, with the project folder as its work tree and the project's `.gitignore` files honoured. `git status`, `git diff` and `git log` — in the chat and in the workers — read that history, so diffs and reviews work as usual. An approved task becomes a checkpoint commit there instead of a worker commit job (there is no commit job at all); the planner reports the checkpoint id instead of a commit hash. There are no branches, no pull requests and no pushes, and a real repository in the folder is never touched.

The `git` program is still required: aaagent runs it against the shadow repository.

Switching to or from `none` is refused while tasks are active or a branch is open, and leaving `none` needs a real repository in the folder. After switching the mode, restart the chat so its own git commands follow the new one.

### Images

The chat runs on the machine where aaagent runs, so an image has to be on that machine first: copy it with `scp`, or drag it into VSCode's Explorer. Then run `aaagent attach shot.png`; it types `@.aaagent/attachments/…` into the chat, and Opus reads the image. You can also type `@path/to/image.png` in the chat yourself. A path from another computer (for example `/Users/me/Downloads/band.jpg` or `C:\Users\me\Downloads\band.jpg` over Remote-SSH) is not a file on the server, so Opus cannot open it: it tells you to attach the image instead, and in VSCode dropping it on the chat with Shift copies it for you. That Shift-drop works for any file up to 5 MB, not only images, and Windows paths are understood. On a desktop Linux session, `xclip -selection clipboard -t image/png -o | aaagent attach -` attaches the clipboard. On macOS, `screencapture -i shot.png && aaagent attach shot.png` takes a screenshot (drag to select an area, or press Space for a window) and attaches it. Attachments live in `.aaagent/attachments/`: they are never committed, and you can delete them at any time. An opencode planner gets images the same way (`aaagent attach`, VS Code Attach Image / Shift-drop): it opens each mentioned image with its read tool, so the planner model must accept images (for example `opencode-go/deepseek-v4.1-flash` or `opencode-go/hy4`); a text-only model says it cannot see the image. For a path from the user's computer, the opencode planner runs `aaagent fetch-local`, which does what the Claude hook does.

### Background work

`aaagent dispatch <task>` starts a detached driver that runs the loop. The command in your
chat only follows its output; a second dispatch of a task whose driver is already running
attaches to that run and follows it too (its own `--worker` and `--force` are ignored).
Workers are detached daemons, so closing VS Code, the chat or the `aaagent ui` dashboard
does not stop a running job or dispatch. A chat started from a terminal (tmux, or the
no-tmux path) runs `aaagent stop --idle` when it closes, which stops only idle workers.
The VS Code chat starts with `aaagent start --no-workers` and has no such close handler:
closing it, or VS Code itself, leaves every worker running. Reopening the chat,
`aaagent status` or the VSCode sidebar shows the progress; `aaagent wait <task>` follows
a running dispatch again, and `aaagent logs -f <worker>` follows a worker's output.
`aaagent stop` (and **Stop All Workers** in VSCode) stops workers, including busy ones;
`aaagent kill` is the emergency stop that kills everything, including background
dispatches. An approved task still waits for the planner's go in the next chat before it is
committed.

### Safety rules

Code enforces these; they are not just prompt instructions:

- **Opus cannot edit project files.** A hook blocks its edit tools outside `.aaagent/`, and its shell denies `git commit`, `git push`, `git reset`, `git rebase`, `git clean`, `git stash`, `git checkout` and `git switch` (and `git init` in No Git mode). For an opencode planner the same limits come from opencode permission rules in the generated `.aaagent/opencode-chat/agents/aaagent-orchestrator.md`.
- **Implementing workers cannot commit.** `aaagent-worker` denies `git commit/push/reset/rebase/clean/stash/checkout/switch`, `sudo`, destructive `docker` commands, files outside the project, `.env` files, and edits to plans and reviews.
- **The commit step happens only after approval.** `aaagent dispatch` commits when the latest review says `verdict: approved`: aaagent itself, with the `## Commit message` from the report, or the `aaagent-committer` job as the fallback (no message, `direct_commit = false`, or git failed). Repo commit hooks run. The `aaagent-committer` agent cannot edit files and can only run git status/diff/log/add/commit; `--amend` and `add -A`/`add .` are denied.
- **Nothing is pushed until you say yes.** Only `aaagent pr` pushes a branch to `origin` and opens its pull request, and only `aaagent merge` merges the pull request on GitHub, syncs the base branch and deletes the branch locally and on origin; `aaagent branch-done` finishes the branch without touching the network, and nothing else does either. Everything else is up to you.
- **Parallel tasks only with disjoint `files:`.** Several tasks may be active in one working tree, but only when every plan declares the files it may change and those lists do not overlap; anything else keeps the working tree to one task. With `[parallel] isolation = "worktree"` each task also gets its own git worktree, and its commit is applied to the branch only after approval.
- **Your own uncommitted changes stay out of the commit.** Files that were already modified when a task started are listed and excluded from its commit.
- **Integration check before a pull request.** With `[integration] command` set, `aaagent pr` and `aaagent branch-done` refuse while it fails for the current commit.
- **Optional OS sandbox.** With `[workers] sandbox = "on"`, worker jobs and a model reviewer's review jobs run inside a sandbox: writes go only to the task's worktree, its git folder and the configured caches (`sandbox_writable`); `plan.md`, reviews, `.aaagent/config.toml` and `lessons.md` are read-only (review jobs cannot change `plan.md` or `report-*.md`); `.env` files are hidden. opencode jobs keep network access; Claude jobs' Bash reaches only `sandbox_allowed_domains`. Hiding `.env` conflicts with `[parallel] links` that include `.env`, so set `sandbox_hide = []` if the tests need it. The commit job, the automatic check command and the planner chat (and so planner reviews) are not sandboxed. Sandboxed opencode jobs run with `--standalone`, so their tools run inside the sandbox instead of in opencode's shared background service; they therefore start a private opencode server per job, which is slightly slower. It needs `sudo apt-get install bubblewrap socat` on Linux. bubblewrap is Linux-only for opencode jobs; on macOS use Claude workers or leave the sandbox off, and Claude jobs use Claude Code's own sandbox. Turn it on or off with `aaagent sandbox on|off`, `S` in the dashboard, or **Change Sandbox…** in VSCode.
- **Escalation:** a failed implement/fix job is retried once on the fallback worker; a failed review is retried once on the reviewer itself, then the round goes back to the planner. After `fallback_after_failed_reviews` rejected reviews in a row (default 2) the task moves to the fallback worker. After `max_review_rounds` rounds without approval (default 3; change it with `aaagent review-rounds`) Opus stops and asks you. A reviewer that finds the plan itself wrong (`plan_problem`) stops the loop instead: the planner revises `plan.md`, the next dispatch is a fix round on the same worker, and plan_problem rounds do not count toward the fallback worker.

Without the sandbox these are permission rules, not a sandbox. Workers run as your user, so treat this like giving a junior developer a shell on the machine.

### Configuration

Put overrides in `~/.config/aaagent/config.toml`, or in `<project>/.aaagent/config.toml` for one project. All options and their defaults are in [config.default.toml](config.default.toml). `aaagent model`, `aaagent thinking` and `aaagent review-rounds` edit these files for you: `aaagent model planner sonnet`, `aaagent thinking planner xhigh`, `aaagent review-rounds 5`, and `--project` for the project config.

```toml
[orchestrator]
model = "opus"                    # a Claude model name runs on Claude Code, an opencode id (provider/model) on opencode, antigravity/<slug> or gemini-… on Antigravity
claude_bin = ""                   # Claude Code only: path to the claude binary; empty = auto-detect (PATH and common install locations, including Homebrew on macOS)
thinking = "high"                 # Claude Code (claude --effort) and Antigravity (agy --effort): low, medium, high, xhigh or max; empty = the default
extra_args = []                   # Claude Code only: any other claude arguments (an --effort here wins over `thinking`)

[workers]
opencode_bin = ""                 # path to opencode; empty = auto-detect (PATH and common install locations, including Homebrew on macOS)
claude_bin = ""                   # path to claude for Claude workers; empty = the chat's
agy_bin = ""                      # path to agy for Antigravity workers and reviewer; empty = auto-detect
sandbox = "off"                   # "on" = an OS sandbox for worker and reviewer jobs (opencode: bubblewrap, Linux-only; Claude: Claude Code's own sandbox)
sandbox_writable = ["~/.cache", "~/.npm"]   # extra dirs a sandboxed worker may write
sandbox_hide = [".env", ".env.*"]           # project files a sandboxed worker cannot read (.env.example stays)
sandbox_allowed_domains = []                # hosts Claude jobs' Bash may reach

[workers.worker1]
model = "opencode-go/deepseek-v4-pro"   # swap a model
thinking = "high"                 # opencode model variant, e.g. low | high | max; empty = the model's default

[workers.worker3]                 # add a worker
model = "opencode-go/kimi-k3"

[reviewer]
model = "planner"                 # or a Claude model name, opencode id or antigravity/<slug> for a reviewer job
thinking = ""                     # claude --effort, agy --effort or the opencode variant; empty = default
parallel = 1                      # reviews at the same time (1–8); raise it for parallel tasks

[flow]
default_worker = "worker1"
fallback_worker = "worker2"
max_review_rounds = 3                # 1–50; change with `aaagent review-rounds N`
fallback_after_failed_reviews = 2
job_timeout_minutes = 30

[git]
commit_trailer = ""               # e.g. "Co-Authored-By: aaagent <noreply@example.invalid>"
track_agent_dir = false           # false = .aaagent/ is git-excluded; true = not excluded, so you can commit it yourself (aaagent's task commits never include it; worktrees need false)
direct_commit = true              # aaagent commits approved tasks itself with the report's `## Commit message`; false = a worker commit job
branch_mode = "current"           # current = the checked-out branch; branch = a branch per chat session; pr = that + push and pull request when you say yes; pr-auto = that without asking, then the chat restarts; none = No Git, aaagent keeps its own history in .aaagent/shadow.git

[parallel]
isolation = "shared"              # "worktree" = each task in its own git worktree
dir = ".aaagent/worktrees"        # where worktrees go (relative to the project)
links = []                        # e.g. [".venv", "node_modules"] linked into each worktree
setup = ""                        # e.g. "npm ci", run once in each new worktree

[integration]
command = ""                      # e.g. "python3 -m unittest discover -s tests -q"
timeout_minutes = 20

[check]
command = ""                      # after every implement/fix round; "" = the [integration] command
enabled = true                    # false = off even when a command is set
on_fail = "review"                # "fix" = reject the round without a review job
timeout_minutes = 0               # 0 = the [integration] timeout
```

`opencode models` lists the model ids you can use. CLI `aaagent workers add` only edits the worker list: the new worker shows up in the dashboard, and its daemon starts with its first job, with `aaagent workers start`, or the next time a chat starts workers (a terminal `aaagent`, or VS Code's **Start Workers** or a new chat). A CLI-added worker gets its VS Code log terminal only when the extension next starts workers, not when it is added; **Add Worker…** in VS Code starts the daemon and opens the log terminal at once. CLI `aaagent workers remove` edits the worker list and also stops that worker's daemon.

## Development

```bash
python3 -m unittest discover -s tests -q   # fake opencode, claude and gh; no quota spent
node --test vscode/test/*.test.js          # extension logic + activate() against a stub vscode
python3 vscode/build_vsix.py               # → vscode/dist/local.aaagent-<version>.vsix
```

`AAAGENT_POLL_SECONDS` shortens the daemon and dispatch polling interval and is meant for tests. The same test commands run on Linux and macOS. On macOS, aaagent also finds `opencode` and `claude` in common install locations (`~/.opencode/bin`, `~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`) when launched from an editor with a minimal PATH.

GitHub Actions runs the tests in `.github/workflows/tests.yml` on Linux, macOS and Windows (Python 3.11 and 3.13). Linux and macOS run the full Python suite, all Node tests and the extension build; Windows runs `test_compat`, `test_windows_runtime`, `test_windows_install`, `test_windows_smoke`, `test_installer`, `node --test vscode/test/cli.test.js`, the extension build, a CLI smoke test and `install.ps1` twice with `-Assistants none -SkipLogin -NoVscode`, because many Python tests start fake tools as shebang scripts, which Windows cannot execute.
