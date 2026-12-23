"use strict";
// Pure logic: turns `aaagent status --json` into what the UI shows. No `vscode` import,
// so it can be unit-tested with plain node.

const fs = require("fs");
const path = require("path");

const FINAL = new Set(["committed", "abandoned"]);

const PHASE_VERB = { implement: "implementing", fix: "fixing", review: "reviewing", commit: "committing" };
const QUIET_WARN_SECONDS = 180;

/** A relative time like `45s`, `4m12s` or `1h05m` (rounded down; negative is `0s`). */
function duration(s) {
  const secs = Math.max(0, Number(s) || 0);
  if (secs < 60) return `${Math.floor(secs)}s`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m${String(Math.floor(secs % 60)).padStart(2, "0")}s`;
  return `${Math.floor(mins / 60)}h${String(mins % 60).padStart(2, "0")}m`;
}

/** The coarse age used in the `quiet 4m` warning. */
function quietDuration(s) {
  const mins = Math.floor(Math.max(0, Number(s) || 0) / 60);
  return mins >= 60 ? `${Math.floor(mins / 60)}h${String(mins % 60).padStart(2, "0")}m` : `${mins}m`;
}

function taskTitle(id) {
  const s = String(id == null ? "" : id);
  const dash = s.indexOf("-");
  return dash >= 0 ? s.slice(dash + 1).replace(/-/g, " ") : s;
}

function compactTokens(n) {
  const v = Number(n) || 0;
  return v >= 1000 ? `${(v / 1000).toFixed(1)}k` : String(v);
}

function clock(seconds) {
  const v = Number(seconds);
  return Number.isFinite(v) && v > 0 ? new Date(v * 1000).toTimeString().slice(0, 8) : "";
}

function quietOf(w) {
  const act = w && w.activity;
  const q = act ? Number(act.quiet) : NaN;
  return Number.isFinite(q) && q >= QUIET_WARN_SECONDS ? q : null;
}

/** Detailed tooltip lines for a running job, shared by the Workers and Reviewer views. */
function activityLines(act, job, queued) {
  if (!act || !job) return [];
  const lines = [`task: ${[String(job.task || "").split("-")[0], act.task_title || taskTitle(job.task)]
    .filter(Boolean).join(" ")}`];
  lines.push(`phase: ${job.phase} · round ${job.round} of max ${act.max_rounds || 3}`);
  lines.push(`running for ${duration(act.elapsed)} (since ${clock(act.started)})`);
  const tokens = act.tokens || {};
  const steps = act.steps === undefined || act.steps === null ? null : act.steps;
  // A claimed job whose activity file is missing has no step count (or tokens): do not
  // invent "steps: ?" for it.
  if (steps !== null) {
    lines.push(`steps: ${steps} · tokens: ${compactTokens(tokens.input)} in / ${compactTokens(tokens.output)} out`);
  } else if (act.tokens) {
    lines.push(`tokens: ${compactTokens(tokens.input)} in / ${compactTokens(tokens.output)} out`);
  }
  if (act.last_action) {
    const age = act.quiet === undefined || act.quiet === null ? "" : ` (${duration(act.quiet)} ago)`;
    lines.push(`last: ${act.last_action}${age}`);
  }
  if (queued) lines.push(`queued after this: ${queued}`);
  return lines;
}

function isFinal(task) {
  return FINAL.has(task.status);
}

/** Tasks to show: all unfinished ones plus the most recent finished ones, newest first. */
function visibleTasks(tasks, keepFinished = 10) {
  const sorted = [...(tasks || [])].sort((a, b) => b.number - a.number);
  let finished = 0;
  return sorted.filter((t) => {
    if (!isFinal(t)) return true;
    finished += 1;
    return finished <= keepFinished;
  });
}

function short(text, max = 80) {
  const s = String(text || "").replace(/\s+/g, " ").trim();
  return s.length <= max ? s : s.slice(0, max - 1) + "…";
}

/** What a task is doing right now, in a few words. */
function taskSummary(task) {
  const text = taskSummaryBase(task);
  if (!task.background) return text;
  // A live driver is worth showing even between jobs (e.g. while a check runs).
  const running = task.status === "running" || task.status === "retrying";
  return `${text} · ${running ? "bg" : "in background"}`;
}

function taskSummaryBase(task) {
  if (task.status === "running" || task.status === "retrying") {
    if (task.waiting) {
      let text = `queued for ${task.waiting.worker || "?"}`;
      if (task.waiting.behind) text += ` (busy with ${String(task.waiting.behind).split("-")[0]})`;
      return text;
    }
    const job = task.job || {};
    let text = PHASE_VERB[job.phase] || "working";
    if (job.round !== undefined && job.round !== null && task.max_rounds) {
      text += ` r${job.round}/${task.max_rounds}`;
    }
    const parts = [text, job.worker || task.worker || "?"];
    if (task.activity && task.activity.elapsed !== undefined && task.activity.elapsed !== null) {
      parts.push(duration(task.activity.elapsed));
    }
    return parts.join(" · ");
  }
  if (task.attention === "failed") return "failed: needs you";
  if (task.attention) return `${task.attention}: needs you`;
  switch (task.status) {
    case "committed":
      return task.commit ? `committed ${task.commit.slice(0, 7)}` : "committed";
    case "abandoned":
      return "abandoned";
    case "planning":
      return task.plan_written ? "plan ready" : "planning";
    case "awaiting_review":
      return `in review (round ${task.round})`;
    default:
      break;
  }
  if (task.next) {
    if (task.next.phase === "commit") return "approved, ready to commit";
    if (task.next.phase === "fix") return `changes requested (round ${task.round})`;
    return `ready: ${task.next.phase}`;
  }
  return task.status;
}

/** Codicon id and optional theme colour for a task. */
function taskIcon(task) {
  if (task.status === "running" || task.status === "retrying") return { id: "sync~spin" };
  if (task.attention) return { id: "warning", color: "problemsWarningIcon.foreground" };
  if (task.status === "committed") return { id: "pass-filled", color: "testing.iconPassed" };
  if (task.status === "abandoned") return { id: "circle-slash" };
  if (task.status === "awaiting_review") return { id: "eye" };
  if (task.next && task.next.phase === "commit") return { id: "check" };
  if (task.next && task.next.phase === "fix") return { id: "edit" };
  return { id: "note" };
}

/** A timestamp in milliseconds from an ISO string (Python writes `+0100`; JS wants `+01:00`). */
function parseWhen(iso) {
  if (iso instanceof Date) return iso.getTime();
  if (typeof iso === "number") return iso;
  const s = String(iso == null ? "" : iso).trim();
  if (!s) return NaN;
  return Date.parse(s.replace(/([+-]\d{2})(\d{2})$/, "$1:$2"));
}

/** "just now", "5 min ago", "3 h ago", "2 days ago", else `YYYY-MM-DD`. Invalid → "". */
function ago(iso, now = Date.now()) {
  const when = parseWhen(iso);
  if (!Number.isFinite(when)) return "";
  const secs = Math.max(0, now - when) / 1000;
  if (secs < 60) return "just now";
  const mins = Math.round(secs / 60);
  if (mins < 60) return `${mins} min ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours} h ago`;
  const days = Math.round(hours / 24);
  if (days < 7) return `${days} day${days === 1 ? "" : "s"} ago`;
  const d = new Date(when);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/** How many tasks a session created, as `"1 task"`, `"3 tasks"` or `""`. */
function taskCount(tasks) {
  const n = (tasks || []).length;
  if (!n) return "";
  return `${n} ${n === 1 ? "task" : "tasks"}`;
}

/** A chat session: an Opus conversation and the tasks it created. */
function sessionItem(session, { open = false } = {}) {
  const ids = session.tasks || [];
  const description = [open ? "open" : ago(session.last_active), taskCount(ids)];
  if (!session.available) description.push("gone");
  const title = session.title || "(no messages yet)";
  const lines = [title, `id: ${session.id}`, `started: ${session.started || ""}`,
    `last active: ${session.last_active || ""}`];
  if (ids.length) lines.push(`tasks: ${ids.join(", ")}`);
  return {
    id: `session:${session.id}`,
    label: title,
    description: description.filter(Boolean).join(" · "),
    tooltip: lines.join("\n"),
    icon: open ? { id: "comment-discussion", color: "testing.iconPassed" }
      : session.available ? { id: "history" } : { id: "circle-slash" },
    contextValue: open ? "session.open" : session.available ? "session.available" : "session.gone",
  };
}

/** Quick-pick entries for Restore Previous Session: every reopenable session but the open one. */
function sessionChoices(sessions, openId) {
  return (sessions || [])
    .filter((s) => s.available && s.id !== openId)
    .map((s) => ({
      label: s.title || "(no messages yet)",
      description: [ago(s.last_active), taskCount(s.tasks)].filter(Boolean).join(" · "),
      detail: s.short || String(s.id).slice(0, 8),
      session: s,
    }));
}

function taskItem(task) {
  const lines = [`${task.id}`, `status: ${task.status}`];
  if (task.session) lines.push(`session: ${String(task.session).slice(0, 8)}`);
  if (task.worker) lines.push(`worker: ${task.worker}`);
  if (task.background && task.background.pid) {
    lines.push(`running in the background (pid ${task.background.pid})`);
  }
  if (task.verdict) lines.push(`last review: ${task.verdict}`);
  if (task.next) lines.push(`next: ${task.next.phase} round ${task.next.round} → ${task.next.worker}`);
  else if (task.blocked && !isFinal(task)) lines.push(`waiting: ${task.blocked}`);
  if (task.commit) lines.push(`commit: ${task.commit}`);
  return {
    id: `task:${task.id}`,
    label: `${String(task.number).padStart(3, "0")} ${task.title}`,
    description: taskSummary(task),
    tooltip: lines.join("\n"),
    icon: taskIcon(task),
    contextValue: isFinal(task) ? "task.final" : "task.active",
  };
}

function fileItem(task, file) {
  let description = "";
  let icon = { id: "file" };
  if (file.kind === "plan") {
    icon = { id: "list-ordered" };
    if (!task.plan_written) description = "being written";
  } else if (file.kind === "report") {
    icon = { id: "output" };
    description = file.status || "";
  } else if (file.kind === "review") {
    const approved = file.verdict === "approved";
    icon = approved ? { id: "pass", color: "testing.iconPassed" } : { id: "comment-discussion" };
    description = file.verdict ? file.verdict.replace("_", " ") : "no verdict";
  }
  return { id: `file:${task.id}:${file.name}`, label: file.name, description, icon, path: file.path,
    contextValue: `file.${file.kind}` };
}

/** The Planner view's node: the chat's model, backend and thinking level. */
function plannerItem(planner) {
  const p = planner || {};
  const name = p.model || "planner";
  const model = String(p.model || "");
  const backend = p.backend || (model.startsWith("antigravity/") || model.startsWith("gemini-")
    ? "antigravity" : model.includes("/") ? "opencode" : "claude");
  if (backend === "antigravity") {
    return {
      id: "planner",
      label: name,
      description: `antigravity${p.thinking ? ` · ${p.thinking}` : ""}`,
      tooltip: `Planner (the chat): ${name}\nruns on: Antigravity\nthinking: ${p.thinking || "default"}`,
      icon: { id: "sparkle" },
      contextValue: "planner",
    };
  }
  const opencode = p.backend ? p.backend === "opencode" : model.includes("/");
  if (opencode) {
    return {
      id: "planner",
      label: name,
      description: "opencode",
      tooltip: `Planner (the chat): ${name}\nruns on: opencode\nthinking: not used on opencode`,
      icon: { id: "sparkle" },
      contextValue: "planner",
    };
  }
  return {
    id: "planner",
    label: name,
    description: p.thinking || "default thinking",
    tooltip: `Planner (the chat): ${name}\nruns on: Claude Code\nthinking: ${p.thinking || "default"}`,
    icon: { id: "sparkle" },
    contextValue: "planner",
  };
}

const BRANCH_MODES = [
  { mode: "current", label: "Current branch", detail: "Commit on the checked-out branch" },
  { mode: "branch", label: "New branch", detail: "One branch per chat session; the planner asks before finishing it" },
  { mode: "pr", label: "New branch + pull request", detail: "One branch per chat session; the planner asks before opening the PR" },
  { mode: "pr-auto", label: "New branch + pull request (auto)", detail: "One branch per chat session; the planner opens the PR itself when your request is done, then the chat restarts" },
  { mode: "none", label: "No Git", detail: "No repository needed; aaagent keeps its own history in .aaagent/shadow.git" },
];

/** The Planner view's second node: where tasks commit (`[git] branch_mode`). */
function gitItem(git) {
  const g = git || {};
  const entry = BRANCH_MODES.find((m) => m.mode === g.mode) || BRANCH_MODES[0];
  if (entry.mode === "none") {
    return {
      id: "git",
      label: `Git: ${entry.label}`,
      description: "own history",
      tooltip: [entry.detail, "Click to change"].join("\n"),
      icon: { id: "circle-slash" },
      contextValue: "git",
    };
  }
  const batch = g.batch || null;
  const last = g.last_pr || null;
  const branch = g.branch || "";
  const commits = batch ? Number(batch.commits || 0) : 0;
  const idle = !!(batch && batch.idle && commits > 0);
  let description = branch ? `on ${branch}` : "detached HEAD";
  if (batch) description += ` (from ${batch.base})`;
  if (idle) {
    if (entry.mode === "pr") description += " · waiting: PR?";
    else if (entry.mode === "pr-auto") description += " · auto PR pending";
    else description += " · waiting: finish?";
  }
  const lines = [entry.detail, `branch: ${branch || "detached HEAD"}`];
  if (batch) {
    lines.push(`batch: ${batch.branch} from ${batch.base}`);
    if (batch.commits !== undefined && batch.commits !== null) lines.push(`commits: ${batch.commits}`);
    const tasks = batch.tasks || [];
    if (tasks.length) lines.push(`tasks: ${tasks.join(", ")}`);
    if (idle) {
      if (entry.mode === "pr") {
        lines.push(`all tasks done (${commits} commits): the planner asks whether to open the pull request`);
      } else if (entry.mode === "pr-auto") {
        lines.push(`all tasks done (${commits} commits): the planner opens the pull request when your request is done, then the chat restarts`);
      } else {
        lines.push(`all tasks done (${commits} commits): the planner asks whether to finish the branch`);
      }
    }
  }
  if (last && last.url) lines.push(`pull request: ${last.url}`);
  if (last && last.error) lines.push(`PR failed: ${last.error} — run aaagent pr`);
  lines.push("Click to change");
  const failed = !!(last && last.error);
  return {
    id: "git",
    label: `Git: ${entry.label}`,
    description,
    tooltip: lines.join("\n"),
    icon: failed && !batch
      ? { id: "warning", color: "problemsWarningIcon.foreground" }
      : entry.mode === "pr" || entry.mode === "pr-auto" ? { id: "git-pull-request" } : { id: "git-branch" },
    contextValue: "git",
  };
}

/** Quick-pick entries for Select Git Branch Mode…: the five modes, the active one marked. */
function branchModeChoices(currentMode) {
  return BRANCH_MODES.map((m) => (m.mode === currentMode
    ? { label: m.label, description: "current", detail: m.detail, mode: m.mode }
    : { label: m.label, detail: m.detail, mode: m.mode }));
}

/** Whether the chat (the planner) reviews each round itself. */
function plannerReviews(data) {
  if (!data) return true;
  if (data.reviewer === "orchestrator") return true;
  const review = data.review;
  if (!review) return true;
  return !!review.planner_reviews;
}

/** The Reviewer view's node: "the chat", or the reviewer job and what it is doing. */
function reviewerItem(data) {
  if (plannerReviews(data)) {
    return {
      id: "reviewer",
      label: "Planner (the chat)",
      description: "reviews each round in the chat",
      tooltip: "The planner reviews each round itself.\nChange Reviewer… picks a Claude, opencode or Antigravity model instead.",
      icon: { id: "comment-discussion" },
      contextValue: "reviewer.planner",
    };
  }
  const review = data.review || {};
  const act = review.activity && typeof review.activity === "object" ? review.activity : null;
  const quiet = quietOf(review);
  const parts = [];
  let icon;
  if (review.state === "running" && review.job) {
    let text = `${PHASE_VERB[review.job.phase] || review.job.phase} ${String(review.job.task || "").split("-")[0]} r${review.job.round}`;
    if (act && act.max_rounds) text += `/${act.max_rounds}`;
    if (act && act.elapsed !== undefined && act.elapsed !== null) text += ` · ${duration(act.elapsed)}`;
    if (act && act.steps !== undefined && act.steps !== null) text += ` · ${act.steps} steps`;
    parts.push(text);
    if (act && review.model) parts.push(shortModel(review.model));
    icon = quiet !== null ? { id: "warning", color: "problemsWarningIcon.foreground" } : { id: "sync~spin" };
  } else if (review.state === "idle") {
    parts.push("waiting for a round");
    icon = { id: "circle-filled", color: "testing.iconPassed" };
  } else {
    parts.push("stopped");
    icon = { id: "circle-outline" };
  }
  if (review.thinking) parts.push(review.thinking);
  if (review.queued) parts.push(`${review.queued} queued`);
  if (quiet !== null) parts.push(`quiet ${quietDuration(quiet)}`);
  const lines = [`reviewer: ${review.model || "?"}`];
  if (review.backend) lines.push(`backend: ${review.backend}`);
  lines.push(review.thinking ? `thinking: ${review.thinking}` : "thinking: default");
  lines.push(...activityLines(act, review.job, review.queued));
  lines.push(review.pid ? `pid ${review.pid}` : "not running");
  return {
    id: "reviewer",
    label: shortModel(review.model),
    description: parts.join(" · "),
    tooltip: lines.join("\n"),
    icon,
    contextValue: `reviewer.model.${review.state || "stopped"}`,
  };
}

/** The Reviewer view's second node: how many rounds a task gets before aaagent asks. */
function reviewRoundsItem(data) {
  const flow = (data && data.flow) || {};
  const n = Number.isFinite(flow.max_review_rounds) ? flow.max_review_rounds : 3;
  return {
    id: "review-rounds",
    label: "Review rounds",
    description: `max ${n} per task`,
    tooltip: "How many implement/fix rounds a task gets without approval before aaagent stops and asks you.\nClick to change",
    icon: { id: "history" },
    contextValue: "reviewRounds",
  };
}

/** Quick-pick entries for Change Review Rounds…: 1–10, then typing a number. */
function reviewRoundsChoices(current) {
  const now = Number(current);
  const out = [];
  for (let i = 1; i <= 10; i++) {
    out.push({ label: String(i), description: i === now ? "current" : "", value: i });
  }
  out.push({ label: "Type a number…", value: null, custom: true });
  return out;
}

/** A whole number from 1 to 50 for `aaagent review-rounds`, or null when text is invalid. */
function parseReviewRounds(text) {
  const s = String(text == null ? "" : text).trim();
  if (!/^\d+$/.test(s)) return null;
  const n = Number(s);
  return n >= 1 && n <= 50 ? n : null;
}

/** The Workers view's last node: whether worker and reviewer jobs run in an OS sandbox. */
function sandboxItem(data) {
  const sandbox = (data && data.sandbox) || {};
  const on = sandbox.mode === "on";
  const missing = on && sandbox.bwrap === false;
  const lines = [
    "OS sandbox for worker and reviewer jobs: writes only to the task's worktree; plan, reviews and config read-only; .env hidden. " +
      "Needs bubblewrap (and socat for Claude jobs).",
  ];
  if (missing) lines.push("bwrap is not installed: sudo apt-get install bubblewrap socat");
  lines.push("Click to change");
  return {
    id: "sandbox",
    label: "Sandbox",
    description: missing ? "on · bwrap missing" : on ? "on" : "off",
    tooltip: lines.join("\n"),
    icon: !on ? { id: "circle-slash" }
      : missing ? { id: "warning", color: "problemsWarningIcon.foreground" } : { id: "shield" },
    contextValue: "sandbox",
  };
}

/** Quick-pick entries for Change Sandbox…: on or off, the active one marked. */
function sandboxChoices(current) {
  const on = current === "on";
  return [
    { label: "On", value: "on", description: on ? "current" : "OS sandbox for worker and reviewer jobs (bubblewrap)" },
    { label: "Off", value: "off", description: on ? "permission rules only" : "current" },
  ];
}

/** `aaagent model --json` → the quick-pick list of things whose model can be changed. */
function modelTargets(info) {
  const planner = (info && info.planner) || {};
  const reviewer = (info && info.reviewer) || {};
  const workers = (info && info.workers) || {};
  const out = [{ label: "Planner (Claude)", description: planner.model, target: "planner" }];
  out.push({
    label: "Reviewer",
    description: reviewer.model && reviewer.model !== "planner" ? reviewer.model : "planner (the chat)",
    target: "reviewer",
  });
  for (const [name, w] of Object.entries(workers)) {
    out.push({ label: `Worker: ${name}`, description: w.model, target: name });
  }
  return out;
}

/** Model ids without the provider prefix: `opencode-go/kimi-k3` → `kimi-k3`. */
function shortModel(id) {
  const s = String(id || "");
  const slash = s.lastIndexOf("/");
  return slash >= 0 ? s.slice(slash + 1) : s;
}

/** Quick-pick entries for a target's models: a "type a name" entry, then current first. */
function modelChoices(info, target) {
  const planner = (info && info.planner) || {};
  const reviewer = (info && info.reviewer) || {};
  const workers = (info && info.workers) || {};
  let current;
  let list;
  if (target === "planner") {
    current = planner.model;
    list = planner.choices || [];
  } else if (target === "reviewer") {
    current = reviewer.model;
    list = reviewer.choices || [];
  } else {
    current = (workers[target] || {}).model;
    list = (info && info.worker_choices) || [];
  }
  const names = [];
  for (const name of list) if (name && !names.includes(name)) names.push(name);
  if (current) {
    const i = names.indexOf(current);
    if (i >= 0) names.splice(i, 1);
    names.unshift(current);
  }
  const entries = names.map((name) => (name === current
    ? { label: name, model: name, description: "current" }
    : { label: name, model: name }));
  return [{ label: "$(edit) Type a model name…", typed: true }, ...entries];
}

/** `aaagent thinking --json` → the quick-pick list of things whose thinking level can be changed. */
function thinkingTargets(info) {
  const planner = (info && info.planner) || {};
  const reviewer = (info && info.reviewer) || {};
  const workers = (info && info.workers) || {};
  const out = [{ label: "Planner (Claude)", description: `${planner.thinking || "default"} · ${planner.model}`,
    target: "planner" }];
  if (reviewer.model && reviewer.model !== "planner") {
    out.push({ label: "Reviewer", description: `${reviewer.thinking || "default"} · ${reviewer.model}`,
      target: "reviewer" });
  }
  for (const [name, w] of Object.entries(workers)) {
    out.push({ label: `Worker: ${name}`, description: `${w.thinking || "default"} · ${w.model}`, target: name });
  }
  return out;
}

/** Quick-pick entries for a target's thinking levels: Default, then the choices. */
function thinkingChoices(info, target) {
  const planner = (info && info.planner) || {};
  const reviewer = (info && info.reviewer) || {};
  const workers = (info && info.workers) || {};
  let entry;
  if (target === "planner") entry = planner;
  else if (target === "reviewer") entry = reviewer;
  else entry = workers[target] || {};
  const current = entry.thinking || "";
  const entries = (entry.choices || [])
    .filter((level) => level)
    .map((level) => (level === current
      ? { label: level, description: "current", level }
      : { label: level, level }));
  return [{ label: "Default", description: "the model's own setting", level: "default" }, ...entries];
}

/** Quick-pick entries for Change Reviewer…: the planner, typing, then the models. */
function reviewerChoices(info) {
  const reviewer = (info && info.reviewer) || {};
  const current = reviewer.model || "planner";
  const out = [{
    label: "Planner (the chat)",
    description: current === "planner" ? "current" : "the chat reviews each round",
    reviewer: "planner",
  }, { label: "$(edit) Type a model name…", typed: true }];
  const names = [];
  for (const name of reviewer.choices || []) {
    if (!name || name === "planner" || names.includes(name)) continue;
    names.push(name);
  }
  if (current !== "planner") {
    const i = names.indexOf(current);
    if (i >= 0) names.splice(i, 1);
    names.unshift(current);
  }
  for (const name of names) {
    out.push(name === current
      ? { label: name, reviewer: name, description: "current" }
      : { label: name, reviewer: name });
  }
  return out;
}

/** Quick-pick entries for Add Worker…: typing first, then the models a new worker could run. */
function addWorkerChoices(info) {
  return [
    { label: "$(edit) Type a model name…", typed: true },
    ...((info && info.worker_choices) || []).map((m) => ({ label: m, model: m })),
  ];
}

/** The Workers view description: which worker is the default and which the fallback. */
function workersDescription(data) {
  const workers = (data && data.workers) || [];
  if (!workers.length) return undefined;
  const def = workers.find((w) => w.default) || workers[0];
  const fallback = workers.find((w) => w.fallback);
  return fallback ? `default: ${def.name} · fallback: ${fallback.name}` : `default: ${def.name}`;
}

function workerItem(w) {
  const act = w.activity && typeof w.activity === "object" ? w.activity : null;
  const quiet = quietOf(w);
  const parts = [];
  let icon;
  if (w.state === "running" && w.job) {
    let text = `${PHASE_VERB[w.job.phase] || w.job.phase} ${String(w.job.task || "").split("-")[0]} r${w.job.round}`;
    if (act && act.max_rounds) text += `/${act.max_rounds}`;
    if (act && act.elapsed !== undefined && act.elapsed !== null) text += ` · ${duration(act.elapsed)}`;
    if (act && act.steps !== undefined && act.steps !== null) text += ` · ${act.steps} steps`;
    parts.push(text);
    icon = quiet !== null ? { id: "warning", color: "problemsWarningIcon.foreground" } : { id: "sync~spin" };
  } else if (w.state === "idle") {
    parts.push("waiting for a plan");
    icon = { id: "circle-filled", color: "testing.iconPassed" };
  } else {
    parts.push("stopped");
    icon = { id: "circle-outline" };
  }
  if (parts[0] !== "stopped" && w.model) {
    parts.push(shortModel(w.model));
    if (w.thinking) parts.push(w.thinking);
  }
  if (w.queued) parts.push(`${w.queued} queued`);
  if (w.default) parts.push("default");
  else if (w.fallback) parts.push("fallback");
  if (quiet !== null) parts.push(`quiet ${quietDuration(quiet)}`);
  const lines = [`${w.name}: ${w.model}`];
  if (w.thinking) lines.push(`thinking: ${w.thinking}`);
  lines.push(...activityLines(act, w.job, w.queued));
  lines.push(w.pid ? `pid ${w.pid}` : "not running");
  return {
    id: `worker:${w.name}`,
    label: w.name,
    description: parts.join(" · "),
    tooltip: lines.join("\n"),
    icon,
    contextValue: `worker.${w.state}${w.default ? ".default" : ""}`,
  };
}

/** Status bar text: the most important thing going on. */
function statusBar(data) {
  if (!data) return { text: "$(hubot) aaagent", tooltip: "aaagent: not available here" };
  const tasks = data.tasks || [];
  const running = tasks.find((t) => t.status === "running" || t.status === "retrying");
  const needs = tasks.find((t) => t.attention && !isFinal(t));
  const activeIds = (Array.isArray(data.active_tasks) && data.active_tasks.length)
    ? data.active_tasks
    : (data.active_task ? [data.active_task] : []);
  const active = tasks.find((t) => activeIds.includes(t.id));
  let text = "$(hubot) aaagent";
  if (running) {
    text = `$(sync~spin) aaagent: ${String(running.number).padStart(3, "0")} ${taskSummary(running)}`;
  } else if (needs) {
    text = `$(warning) aaagent: ${String(needs.number).padStart(3, "0")} needs you`;
  } else if (active) {
    text = `$(hubot) aaagent: ${String(active.number).padStart(3, "0")} ${taskSummary(active)}`;
  }
  const up = (data.workers || []).filter((w) => w.state !== "stopped").map((w) => w.name);
  const planner = data.planner && data.planner.model ? `planner: ${data.planner.model}\n` : "";
  const reviewer = plannerReviews(data)
    ? "reviewer: planner (the chat)\n"
    : `reviewer: ${(data.review || {}).model || "?"}\n`;
  const tooltip = `${planner}${reviewer}aaagent: ${up.length ? `workers up: ${up.join(", ")}` : "workers stopped"}\nClick to open the aaagent view`;
  return { text, tooltip };
}

/** Notifications for changes between two status snapshots. The first snapshot is silent. */
function transitions(prev, next) {
  if (!prev || !next) return [];
  const before = new Map((prev.tasks || []).map((t) => [t.id, t]));
  const reviewer = next.reviewer || "orchestrator";
  const out = [];
  for (const t of next.tasks || []) {
    const old = before.get(t.id);
    if (!old) continue;
    const label = `${String(t.number).padStart(3, "0")} ${t.title}`;
    if (t.status === "committed" && old.status !== "committed") {
      out.push({ level: "info", task: t.id, message: `aaagent: ${label} committed${t.commit ? ` (${t.commit.slice(0, 7)})` : ""}.` });
    } else if (t.attention && t.attention !== old.attention) {
      const why = t.attention === "failed" ? "stopped after both workers failed" : "reached the review round limit";
      out.push({ level: "warning", task: t.id, message: `aaagent: ${label} ${why}. The planner is waiting for your decision in the chat.` });
    } else if (t.status === "approved" && old.status !== "approved") {
      out.push({ level: "status", task: t.id, message: `aaagent: ${label}: approved by the reviewer in round ${t.round}; the planner commits next.` });
    } else if (t.status === "awaiting_review" && old.status !== "awaiting_review" && reviewer === "orchestrator") {
      out.push({ level: "status", task: t.id, message: `aaagent: ${label}: worker finished round ${t.round}; the planner is reviewing.` });
    }
  }
  return out;
}

/** Whether to poll quickly: something is (or may soon be) moving. */
function isBusy(data) {
  if (!data) return false;
  return (data.tasks || []).some((t) => t.status === "running" || t.status === "retrying") ||
    (data.workers || []).some((w) => w.state === "running" || w.queued);
}

/** Wrap text so a terminal TUI receives it as one paste, not keystrokes. */
function bracketedPaste(text) {
  return `\x1b[200~${text}\x1b[201~`;
}

/** Claude Code @-mention for a file selection (lines are 1-based). */
function mention(relPath, startLine, endLine) {
  const p = relPath.includes(" ") ? `"${relPath}"` : relPath;
  if (!startLine) return `@${p} `;
  if (!endLine || endLine === startLine) return `@${p}#L${startLine} `;
  return `@${p}#L${startLine}-${endLine} `;
}

// -- images (must match lib/aaagent/attach.py) ---------------------------------

const IMAGE_EXTS = ["png", "jpg", "jpeg", "gif", "webp"];
const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
// Any file a prompt mentions (not only images) may come over the local-file bridge.
const MAX_FILE_BYTES = 5 * 1024 * 1024;

function startsWithBytes(buf, bytes, offset = 0) {
  if (!buf || buf.length < offset + bytes.length) return false;
  for (let i = 0; i < bytes.length; i++) if (buf[offset + i] !== bytes[i]) return false;
  return true;
}

const asciiBytes = (text) => Array.from(text, (c) => c.charCodeAt(0));
const PNG_SIG = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];

/** The image type of a Buffer/Uint8Array from its magic bytes, or null. `attach.py:sniff`. */
function sniffImage(buf) {
  if (!buf || !buf.length) return null;
  if (startsWithBytes(buf, PNG_SIG)) return "png";
  if (startsWithBytes(buf, [0xff, 0xd8, 0xff])) return "jpg";
  if (startsWithBytes(buf, asciiBytes("GIF87a")) || startsWithBytes(buf, asciiBytes("GIF89a"))) return "gif";
  if (startsWithBytes(buf, asciiBytes("RIFF")) && startsWithBytes(buf, asciiBytes("WEBP"), 8)) return "webp";
  return null;
}

const pad2 = (n) => String(n).padStart(2, "0");

/** The basename split the way Python's `Path` does: stem and the last suffix. */
function splitName(name) {
  const base = String(name || "").split(/[\\/]/).pop();
  const dot = base.lastIndexOf(".");
  if (dot <= 0 || base.endsWith(".")) return { stem: base, ext: "" };
  return { stem: base.slice(0, dot), ext: base.slice(dot) };
}

/** `<YYYYmmdd-HHMMSS>-<stem>.<ext>`, the same name `attach.py:safe_name` makes. */
function attachmentName(originalName, kind, date) {
  const d = date || new Date();
  const stamp = `${d.getFullYear()}${pad2(d.getMonth() + 1)}${pad2(d.getDate())}-` +
    `${pad2(d.getHours())}${pad2(d.getMinutes())}${pad2(d.getSeconds())}`;
  const parts = splitName(originalName);
  const stem = parts.stem.replace(/[^A-Za-z0-9._-]/g, "-").replace(/-+/g, "-").trim()
    .replace(/^-+|-+$/g, "").slice(0, 40).replace(/-+$/, "") || "image";
  const ext = parts.ext.replace(/^\./, "").toLowerCase();
  return `${stamp}-${stem}.${IMAGE_EXTS.includes(ext) ? ext : kind}`;
}

/** Whether the path has one of the image extensions we accept. */
function isImagePath(p) {
  const base = String(p || "").split(/[\\/]/).pop();
  const dot = base.lastIndexOf(".");
  if (dot <= 0) return false;
  return IMAGE_EXTS.includes(base.slice(dot + 1).toLowerCase());
}

/** `<YYYYmmdd-HHMMSS>-<stem>.<ext>` for any file: the original extension is kept. */
function fileAttachmentName(originalName, date) {
  const d = date || new Date();
  const stamp = `${d.getFullYear()}${pad2(d.getMonth() + 1)}${pad2(d.getDate())}-` +
    `${pad2(d.getHours())}${pad2(d.getMinutes())}${pad2(d.getSeconds())}`;
  const parts = splitName(originalName);
  const stem = parts.stem.replace(/[^A-Za-z0-9._-]/g, "-").replace(/-+/g, "-").trim()
    .replace(/^-+|-+$/g, "").slice(0, 40).replace(/-+$/, "") || "file";
  const ext = parts.ext.replace(/^\./, "").toLowerCase().replace(/[^a-z0-9]/g, "");
  return ext ? `${stamp}-${stem}.${ext}` : `${stamp}-${stem}`;
}

/** A URI path for `p`: `C:\a\b.js` and `c:/a/b.js` become `/c:/a/b.js`; POSIX paths stay. */
function localUriPath(p) {
  const text = String(p || "").replace(/\\/g, "/");
  if (/^[A-Za-z]:\//.test(text)) return `/${text}`;
  return text;
}

/** A key for comparing paths: Windows paths ignore case and `/` vs `\`. */
function pathKey(p, platform = process.platform) {
  const text = String(p || "");
  if (platform !== "win32") return text;
  const norm = text.replace(/\//g, "\\");
  return (norm.length > 3 ? norm.replace(/\\+$/, "") : norm).toLowerCase();
}

/** Whether `a` and `b` name the same path (case-insensitive on Windows). */
function samePath(a, b, platform = process.platform) {
  return pathKey(a, platform) === pathKey(b, platform);
}

/** Whether `child` is `parent` or inside it (case-insensitive on Windows). */
function pathWithin(child, parent, platform = process.platform) {
  const p = pathKey(parent, platform);
  const c = pathKey(child, platform);
  if (!p || !c) return false;
  if (c === p) return true;
  const sep = platform === "win32" ? "\\" : path.sep;
  return c.startsWith(p.endsWith(sep) ? p : p + sep);
}

/** Path of `file` relative to `project`, or null when outside (resolving symlinks as a fallback). */
function projectRelative(project, file, platform = process.platform) {
  const p = platform === "win32" ? path.win32 : path;
  const inside = (rel) => !!rel && !p.isAbsolute(rel) &&
    rel !== ".." && !rel.startsWith(".." + p.sep);
  const rel = p.relative(project, file);
  if (inside(rel) && (platform !== "win32" || pathWithin(file, project, platform))) return rel;
  try {
    // Resolve only the file's directory: an image symlinked into the project stays inside.
    const realProject = fs.realpathSync(project);
    const realFile = p.join(fs.realpathSync(p.dirname(file)), p.basename(file));
    const realRel = p.relative(realProject, realFile);
    return inside(realRel) ? realRel : null;
  } catch (err) {
    return null;
  }
}

module.exports = {
  visibleTasks, taskSummary, taskIcon, taskItem, fileItem, workerItem, statusBar, transitions,
  isBusy, bracketedPaste, mention, short, isFinal, modelTargets, modelChoices,
  thinkingTargets, thinkingChoices, reviewerChoices, workersDescription, ago, sessionItem,
  sessionChoices, plannerItem, reviewerItem, plannerReviews, addWorkerChoices,
  reviewRoundsItem, reviewRoundsChoices, parseReviewRounds,
  sandboxItem, sandboxChoices,
  BRANCH_MODES, gitItem, branchModeChoices,
  IMAGE_EXTS, MAX_IMAGE_BYTES, MAX_FILE_BYTES, sniffImage, attachmentName, fileAttachmentName,
  isImagePath, localUriPath, samePath, pathWithin, projectRelative, duration, QUIET_WARN_SECONDS,
};
