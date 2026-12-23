"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const model = require("../src/model");

const task = (over) => ({
  id: "004-health", number: 4, title: "health", status: "planning", round: 0, worker: null,
  verdict: null, plan_written: true, job: null, next: null, blocked: null, attention: null,
  commit: null, files: [], ...over,
});

test("visibleTasks keeps unfinished tasks and the newest finished ones", () => {
  const tasks = [
    task({ id: "001-a", number: 1, status: "committed" }),
    task({ id: "002-b", number: 2, status: "committed" }),
    task({ id: "003-c", number: 3, status: "abandoned" }),
    task({ id: "004-d", number: 4, status: "awaiting_review" }),
  ];
  assert.deepStrictEqual(model.visibleTasks(tasks, 1).map((t) => t.number), [4, 3]);
  assert.deepStrictEqual(model.visibleTasks(tasks).map((t) => t.number), [4, 3, 2, 1]);
});

test("taskSummary describes each stage", () => {
  assert.strictEqual(model.taskSummary(task({ plan_written: false })), "planning");
  assert.strictEqual(model.taskSummary(task({ next: { phase: "implement" } })), "plan ready");
  assert.strictEqual(model.taskSummary(task({ status: "running", job: { phase: "implement", worker: "deepseek" } })),
    "implementing · deepseek");
  assert.strictEqual(model.taskSummary(task({ status: "running", job: { phase: "review", worker: "glm" } })),
    "reviewing · glm");
  assert.strictEqual(model.taskSummary(task({ status: "awaiting_review", round: 2 })), "in review (round 2)");
  assert.strictEqual(model.taskSummary(task({ status: "awaiting_review", round: 1, next: { phase: "commit" } })),
    "in review (round 1)");
  assert.strictEqual(model.taskSummary(task({ status: "committed", commit: "abcdef123456" })), "committed abcdef1");
  assert.strictEqual(model.taskSummary(task({ status: "failed", attention: "failed" })), "failed: needs you");
});

test("taskSummary shows a task whose dispatch runs in the background", () => {
  const bg = { pid: 42, started: "now" };
  assert.strictEqual(model.taskSummary(task({ status: "awaiting_review", round: 1, background: bg })),
    "in review (round 1) · in background");
  assert.strictEqual(model.taskSummary(task({ status: "running",
    job: { phase: "implement", worker: "worker1" }, background: bg })),
  "implementing · worker1 · bg");
  assert.strictEqual(model.taskSummary(task({ status: "awaiting_review", round: 1 })),
    "in review (round 1)");
});

test("taskItem marks final and active tasks for menus", () => {
  assert.strictEqual(model.taskItem(task({ status: "committed" })).contextValue, "task.final");
  const item = model.taskItem(task({ next: { phase: "fix", round: 2, worker: "glm" } }));
  assert.strictEqual(item.contextValue, "task.active");
  assert.strictEqual(item.label, "004 health");
  assert.match(item.tooltip, /next: fix round 2 → glm/);
});

test("taskItem shows the session that created the task", () => {
  const item = model.taskItem(task({ session: "8d1a2b3c-1111-2222-3333-444455556666" }));
  assert.match(item.tooltip, /^004-health\nstatus: planning\nsession: 8d1a2b3c($|\n)/);
  assert.ok(!/session:/.test(model.taskItem(task({ session: null })).tooltip));
});

test("taskItem shows a task whose dispatch runs in the background", () => {
  const item = model.taskItem(task({ worker: "worker1", background: { pid: 4242 } }));
  assert.match(item.tooltip, /worker: worker1\nrunning in the background \(pid 4242\)/);
  assert.doesNotMatch(model.taskItem(task({ background: null })).tooltip, /background/);
});

const session = (over) => ({
  id: "8d1a2b3c-1111-2222-3333-444455556666", short: "8d1a2b3c", title: "add a health endpoint",
  started: new Date(Date.now() - 3600 * 1000).toISOString(),
  last_active: new Date(Date.now() - 5 * 60 * 1000 - 500).toISOString(),
  available: true, current: false, tasks: [], ...over,
});

test("ago counts minutes, hours, days, then falls back to the date", () => {
  const now = new Date(2026, 10, 13, 12, 0, 0).getTime();
  const before = (ms) => new Date(now - ms).toISOString();
  assert.strictEqual(model.ago(before(30 * 1000), now), "just now");
  assert.strictEqual(model.ago(before(5 * 60 * 1000), now), "5 min ago");
  assert.strictEqual(model.ago(before(3 * 3600 * 1000), now), "3 h ago");
  assert.strictEqual(model.ago(before(24 * 3600 * 1000), now), "1 day ago");
  assert.strictEqual(model.ago(before(2 * 24 * 3600 * 1000), now), "2 days ago");
  assert.strictEqual(model.ago(before(30 * 24 * 3600 * 1000), now), "2026-10-14");
  assert.strictEqual(model.ago("not a date", now), "");
  assert.strictEqual(model.ago(null, now), "");
  // Python writes the UTC offset without the colon Date.parse insists on.
  assert.strictEqual(model.ago("2026-11-13T11:30:00+0000", Date.parse("2026-11-13T12:00:00Z")), "30 min ago");
});

test("sessionItem shows the title, its age and its tasks", () => {
  const s = session({ tasks: ["001-a"] });
  const item = model.sessionItem(s, { open: false });
  assert.strictEqual(item.id, `session:${s.id}`);
  assert.strictEqual(item.label, "add a health endpoint");
  assert.strictEqual(item.description, "5 min ago · 1 task");
  assert.strictEqual(item.contextValue, "session.available");
  assert.deepStrictEqual(item.icon, { id: "history" });
  assert.match(item.tooltip, /^add a health endpoint\nid: /);
  assert.match(item.tooltip, /tasks: 001-a/);
});

test("sessionItem marks the open session and the gone ones", () => {
  const open = model.sessionItem(session({ tasks: ["001-a", "002-b"] }), { open: true });
  assert.strictEqual(open.description, "open · 2 tasks");
  assert.strictEqual(open.contextValue, "session.open");
  assert.deepStrictEqual(open.icon, { id: "comment-discussion", color: "testing.iconPassed" });
  const gone = model.sessionItem(session({ available: false }), { open: false });
  assert.strictEqual(gone.description, "5 min ago · gone");
  assert.strictEqual(gone.contextValue, "session.gone");
  assert.deepStrictEqual(gone.icon, { id: "circle-slash" });
  const untitled = model.sessionItem(session({ title: "" }), { open: false });
  assert.strictEqual(untitled.label, "(no messages yet)");
  assert.strictEqual(untitled.description, "5 min ago");
});

test("sessionChoices leaves out the open session and the gone ones", () => {
  const a = session({ id: "aaaa1111-0000-0000-0000-000000000000", short: "aaaa1111", title: "",
    tasks: ["001-a", "002-b"] });
  const b = session({ id: "bbbb2222-0000-0000-0000-000000000000", short: "bbbb2222",
    title: "gone one", available: false });
  const c = session({ id: "cccc3333-0000-0000-0000-000000000000", short: "cccc3333", title: "open one" });
  const choices = model.sessionChoices([a, b, c], c.id);
  assert.deepStrictEqual(choices.map((x) => x.label), ["(no messages yet)"]);
  assert.strictEqual(choices[0].description, "5 min ago · 2 tasks");
  assert.strictEqual(choices[0].detail, "aaaa1111");
  assert.strictEqual(choices[0].session, a);
});

test("workerItem shows the job a worker is running and its model", () => {
  const w = model.workerItem({ name: "deepseek", model: "opencode-go/deepseek-v4.1-flash", pid: 9, state: "running",
    queued: 1, job: { task: "004-health", phase: "fix", round: 2 } });
  assert.strictEqual(w.description, "fixing 004 r2 · deepseek-v4.1-flash · 1 queued");
  assert.strictEqual(w.contextValue, "worker.running");
  assert.strictEqual(model.workerItem({ name: "glm", model: "opencode-go/glm-5.3-flash", state: "idle", queued: 0 }).description,
    "waiting for a plan · glm-5.3-flash");
  assert.strictEqual(model.workerItem({ name: "glm", model: "opencode-go/glm-5.3-flash", state: "stopped", queued: 0 }).description,
    "stopped");
});

test("workerItem marks the default and fallback workers", () => {
  const def = model.workerItem({ name: "worker1", model: "opencode-go/deepseek-v4.1-flash", state: "idle",
    queued: 0, default: true });
  assert.strictEqual(def.description, "waiting for a plan · deepseek-v4.1-flash · default");
  assert.strictEqual(def.contextValue, "worker.idle.default");
  const fallback = model.workerItem({ name: "worker2", model: "opencode-go/glm-5.3-flash", state: "stopped",
    queued: 0, fallback: true });
  assert.strictEqual(fallback.description, "stopped · fallback");
  assert.strictEqual(fallback.contextValue, "worker.stopped");
});

test("plannerItem shows the chat's model, backend and thinking level", () => {
  assert.deepStrictEqual(model.plannerItem({ model: "opus", thinking: "xhigh", backend: "claude" }), {
    id: "planner",
    label: "opus",
    description: "xhigh",
    tooltip: "Planner (the chat): opus\nruns on: Claude Code\nthinking: xhigh",
    icon: { id: "sparkle" },
    contextValue: "planner",
  });
  assert.deepStrictEqual(model.plannerItem({ model: "opencode-go/deepseek-v4.1-flash", thinking: "high",
    backend: "opencode" }), {
    id: "planner",
    label: "opencode-go/deepseek-v4.1-flash",
    description: "opencode",
    tooltip: "Planner (the chat): opencode-go/deepseek-v4.1-flash\nruns on: opencode\nthinking: not used on opencode",
    icon: { id: "sparkle" },
    contextValue: "planner",
  });
  // Old status data without a backend infers it from the model's slash.
  const old = model.plannerItem({ model: "opencode-go/kimi-k3", thinking: "high" });
  assert.strictEqual(old.description, "opencode");
  assert.strictEqual(old.tooltip,
    "Planner (the chat): opencode-go/kimi-k3\nruns on: opencode\nthinking: not used on opencode");
  assert.strictEqual(model.plannerItem({}).description, "default thinking");
  assert.strictEqual(model.plannerItem(undefined).label, "planner");
});

test("plannerItem shows Antigravity with and without a backend field", () => {
  assert.deepStrictEqual(model.plannerItem({ model: "antigravity/gemini-4-neon-high",
    thinking: "high", backend: "antigravity" }), {
    id: "planner",
    label: "antigravity/gemini-4-neon-high",
    description: "antigravity · high",
    tooltip: "Planner (the chat): antigravity/gemini-4-neon-high\nruns on: Antigravity\nthinking: high",
    icon: { id: "sparkle" },
    contextValue: "planner",
  });
  // Old status data without a backend infers it from the model id.
  for (const id of ["antigravity/gemini-4-neon-high", "gemini-4-neon-high"]) {
    const item = model.plannerItem({ model: id });
    assert.strictEqual(item.description, "antigravity");
    assert.strictEqual(item.tooltip,
      `Planner (the chat): ${id}\nruns on: Antigravity\nthinking: default`);
  }
  const bare = model.plannerItem({ model: "gemini-4-neon-high", thinking: "low" });
  assert.strictEqual(bare.description, "antigravity · low");
  assert.match(bare.tooltip, /thinking: low$/);
  assert.strictEqual(model.plannerItem({ model: "opus", backend: "antigravity" }).description,
    "antigravity");
});

test("gitItem shows the branch mode and the checked-out branch", () => {
  const current = model.gitItem({ mode: "current", branch: "main", batch: null, last_pr: null });
  assert.strictEqual(current.id, "git");
  assert.strictEqual(current.label, "Git: Current branch");
  assert.strictEqual(current.description, "on main");
  assert.strictEqual(current.contextValue, "git");
  assert.deepStrictEqual(current.icon, { id: "git-branch" });
  assert.match(current.tooltip, /Commit on the checked-out branch/);
  assert.match(current.tooltip, /Click to change$/);

  const branch = model.gitItem({ mode: "branch", branch: "feat/branch-mode", batch: null, last_pr: null });
  assert.strictEqual(branch.label, "Git: New branch");
  assert.match(branch.tooltip, /One branch per chat session; the planner asks before finishing it/);

  const pr = model.gitItem({ mode: "pr", branch: "fix/login-crash", batch: null, last_pr: null });
  assert.strictEqual(pr.label, "Git: New branch + pull request");
  assert.deepStrictEqual(pr.icon, { id: "git-pull-request" });
  assert.match(pr.tooltip, /One branch per chat session; the planner asks before opening the PR/);
});

test("gitItem shows No Git as its own mode", () => {
  const none = model.gitItem({ mode: "none", branch: null, batch: null, last_pr: null });
  assert.strictEqual(none.id, "git");
  assert.strictEqual(none.label, "Git: No Git");
  assert.strictEqual(none.description, "own history");
  assert.strictEqual(none.contextValue, "git");
  assert.deepStrictEqual(none.icon, { id: "circle-slash" });
  assert.match(none.tooltip, /^No repository needed; aaagent keeps its own history in \.aaagent\/shadow\.git/);
  assert.match(none.tooltip, /Click to change$/);
});

test("gitItem describes the open batch, its base and its tasks", () => {
  const item = model.gitItem({
    mode: "branch", branch: "fix/login-crash",
    batch: { branch: "fix/login-crash", base: "main", tasks: ["022-branch-mode", "023-pr"], commits: 3 },
    last_pr: null,
  });
  assert.strictEqual(item.description, "on fix/login-crash (from main)");
  assert.match(item.tooltip, /batch: fix\/login-crash from main/);
  assert.match(item.tooltip, /commits: 3/);
  assert.match(item.tooltip, /tasks: 022-branch-mode, 023-pr/);
  assert.doesNotMatch(item.tooltip, /all tasks done/);
  assert.deepStrictEqual(item.icon, { id: "git-branch" });
});

test("gitItem says an idle branch with commits waits for the user", () => {
  const batch = { branch: "feat/x", base: "main", tasks: ["001-a"], commits: 2, idle: true };
  const pr = model.gitItem({ mode: "pr", branch: "feat/x", batch, last_pr: null });
  assert.strictEqual(pr.description, "on feat/x (from main) · waiting: PR?");
  assert.match(pr.tooltip, /commits: 2/);
  assert.match(pr.tooltip, /all tasks done \(2 commits\): the planner asks whether to open the pull request/);

  const branch = model.gitItem({ mode: "branch", branch: "feat/x", batch, last_pr: null });
  assert.strictEqual(branch.description, "on feat/x (from main) · waiting: finish?");
  assert.match(branch.tooltip, /all tasks done \(2 commits\): the planner asks whether to finish the branch/);

  const busy = model.gitItem({
    mode: "pr", branch: "feat/x",
    batch: { ...batch, idle: false }, last_pr: null,
  });
  assert.strictEqual(busy.description, "on feat/x (from main)");
  assert.doesNotMatch(busy.tooltip, /all tasks done/);

  const fresh = model.gitItem({
    mode: "pr", branch: "feat/x",
    batch: { ...batch, commits: 0 }, last_pr: null,
  });
  assert.strictEqual(fresh.description, "on feat/x (from main)");
});

test("gitItem shows pr-auto with the pull request icon and its own idle hint", () => {
  const auto = model.gitItem({ mode: "pr-auto", branch: "feat/x", batch: null, last_pr: null });
  assert.strictEqual(auto.label, "Git: New branch + pull request (auto)");
  assert.strictEqual(auto.description, "on feat/x");
  assert.deepStrictEqual(auto.icon, { id: "git-pull-request" });
  assert.match(auto.tooltip,
    /the planner opens the PR itself when your request is done, then the chat restarts/);

  const batch = { branch: "feat/x", base: "main", tasks: ["001-a"], commits: 2, idle: true };
  const idle = model.gitItem({ mode: "pr-auto", branch: "feat/x", batch, last_pr: null });
  assert.strictEqual(idle.description, "on feat/x (from main) · auto PR pending");
  assert.match(idle.tooltip,
    /all tasks done \(2 commits\): the planner opens the pull request when your request is done, then the chat restarts/);
  assert.deepStrictEqual(idle.icon, { id: "git-pull-request" });

  const busy = model.gitItem({
    mode: "pr-auto", branch: "feat/x",
    batch: { ...batch, idle: false }, last_pr: null,
  });
  assert.strictEqual(busy.description, "on feat/x (from main)");
  assert.doesNotMatch(busy.tooltip, /all tasks done/);
});

test("gitItem marks a failed PR unless a batch is open", () => {
  const failed = model.gitItem({
    mode: "pr", branch: "main", batch: null,
    last_pr: { branch: "fix/login-crash", url: null, error: "gh is not installed" },
  });
  assert.deepStrictEqual(failed.icon, { id: "warning", color: "problemsWarningIcon.foreground" });
  assert.match(failed.tooltip, /PR failed: gh is not installed — run aaagent pr/);
  const withBatch = model.gitItem({
    mode: "pr", branch: "feat/next", batch: { branch: "feat/next", base: "main", tasks: [] },
    last_pr: { branch: "feat/old", url: null, error: "gh is not installed" },
  });
  assert.deepStrictEqual(withBatch.icon, { id: "git-pull-request" });
  const opened = model.gitItem({
    mode: "pr", branch: "main", batch: null,
    last_pr: { branch: "feat/old", url: "https://example.invalid/pr/1", error: null },
  });
  assert.match(opened.tooltip, /pull request: https:\/\/example\.invalid\/pr\/1/);
});

test("gitItem handles a missing mode, a detached HEAD and no input", () => {
  const unknown = model.gitItem({ mode: "nonsense", branch: null });
  assert.strictEqual(unknown.label, "Git: Current branch");
  assert.strictEqual(unknown.description, "detached HEAD");
  assert.doesNotThrow(() => model.gitItem(undefined));
  assert.strictEqual(model.gitItem(undefined).label, "Git: Current branch");
  assert.strictEqual(model.gitItem(null).description, "detached HEAD");
});

test("branchModeChoices lists the five modes and marks the active one", () => {
  const choices = model.branchModeChoices("pr");
  assert.deepStrictEqual(choices.map((c) => c.mode), ["current", "branch", "pr", "pr-auto", "none"]);
  assert.deepStrictEqual(choices.map((c) => c.label),
    ["Current branch", "New branch", "New branch + pull request",
      "New branch + pull request (auto)", "No Git"]);
  assert.deepStrictEqual(choices.map((c) => c.description),
    [undefined, undefined, "current", undefined, undefined]);
  assert.match(choices[0].detail, /checked-out branch/);
  assert.match(choices[1].detail, /one branch per chat session/i);
  assert.match(choices[3].detail,
    /the planner opens the PR itself when your request is done, then the chat restarts/);
  assert.match(choices[4].detail, /\.aaagent\/shadow\.git/);
  assert.deepStrictEqual(model.branchModeChoices("current").map((c) => c.description),
    ["current", undefined, undefined, undefined, undefined]);
  assert.deepStrictEqual(model.branchModeChoices("pr-auto").map((c) => c.description),
    [undefined, undefined, undefined, "current", undefined]);
  assert.deepStrictEqual(model.branchModeChoices("none").map((c) => c.description),
    [undefined, undefined, undefined, undefined, "current"]);
  assert.deepStrictEqual(model.branchModeChoices(undefined).map((c) => c.mode),
    ["current", "branch", "pr", "pr-auto", "none"]);
});

test("reviewerItem shows the planner when the chat reviews", () => {
  const planner = model.reviewerItem({ reviewer: "orchestrator", review: { planner_reviews: true } });
  assert.strictEqual(planner.label, "Planner (the chat)");
  assert.strictEqual(planner.description, "reviews each round in the chat");
  assert.strictEqual(planner.contextValue, "reviewer.planner");
  assert.deepStrictEqual(planner.icon, { id: "comment-discussion" });
  assert.match(planner.tooltip, /planner reviews each round itself/);
  // Older status data without a review entry, and no data at all, mean the same.
  assert.strictEqual(model.reviewerItem({ reviewer: "orchestrator" }).contextValue, "reviewer.planner");
  assert.strictEqual(model.reviewerItem({}).contextValue, "reviewer.planner");
  assert.strictEqual(model.reviewerItem(null).contextValue, "reviewer.planner");
});

test("reviewerItem shows the reviewer job like a worker", () => {
  const data = (review) => ({ reviewer: "reviewer", review: { planner_reviews: false, ...review } });
  const running = model.reviewerItem(data({
    model: "opencode-go/glm-5.3-flash", thinking: "high", backend: "opencode", pid: 12,
    state: "running", job: { task: "016-a-view", phase: "review", round: 2 }, queued: 1,
  }));
  assert.strictEqual(running.label, "glm-5.3-flash");
  assert.strictEqual(running.description, "reviewing 016 r2 · high · 1 queued");
  assert.strictEqual(running.contextValue, "reviewer.model.running");
  assert.deepStrictEqual(running.icon, { id: "sync~spin" });
  assert.strictEqual(running.tooltip,
    "reviewer: opencode-go/glm-5.3-flash\nbackend: opencode\nthinking: high\npid 12");
  const idle = model.reviewerItem(data({ model: "sonnet", state: "idle", pid: 3 }));
  assert.strictEqual(idle.description, "waiting for a round");
  assert.strictEqual(idle.contextValue, "reviewer.model.idle");
  assert.deepStrictEqual(idle.icon, { id: "circle-filled", color: "testing.iconPassed" });
  const stopped = model.reviewerItem(data({ model: "sonnet", state: "stopped", pid: null }));
  assert.strictEqual(stopped.description, "stopped");
  assert.strictEqual(stopped.contextValue, "reviewer.model.stopped");
  assert.deepStrictEqual(stopped.icon, { id: "circle-outline" });
  assert.match(stopped.tooltip, /\nnot running$/);
});

test("workerItem shows the thinking level when one is set", () => {
  const w = model.workerItem({ name: "deepseek", model: "opencode-go/deepseek-v4.1-flash", thinking: "high",
    pid: 9, state: "idle", queued: 0 });
  assert.strictEqual(w.description, "waiting for a plan · deepseek-v4.1-flash · high");
  assert.strictEqual(w.tooltip, "deepseek: opencode-go/deepseek-v4.1-flash\nthinking: high\npid 9");
  assert.strictEqual(model.workerItem({ name: "glm", model: "opencode-go/glm-5.3-flash", thinking: "",
    state: "stopped", queued: 0 }).tooltip, "glm: opencode-go/glm-5.3-flash\nnot running");
});

test("reviewerChoices lists the planner, typing, then the models with the current first", () => {
  const info = {
    reviewer: { model: "planner", choices: ["planner", "sonnet", "opencode-go/glm-5.3-flash"] },
  };
  assert.deepStrictEqual(model.reviewerChoices(info), [
    { label: "Planner (the chat)", description: "current", reviewer: "planner" },
    { label: "$(edit) Type a model name…", typed: true },
    { label: "sonnet", reviewer: "sonnet" },
    { label: "opencode-go/glm-5.3-flash", reviewer: "opencode-go/glm-5.3-flash" },
  ]);
  const modelReviewer = model.reviewerChoices({
    reviewer: { model: "opencode-go/glm-5.3-flash", choices: ["planner", "sonnet", "opencode-go/glm-5.3-flash"] },
  });
  assert.strictEqual(modelReviewer[0].description, "the chat reviews each round");
  assert.deepStrictEqual(modelReviewer[2],
    { label: "opencode-go/glm-5.3-flash", reviewer: "opencode-go/glm-5.3-flash", description: "current" });
  // No duplicate "planner" entry, whatever the choices say.
  assert.strictEqual(modelReviewer.filter((c) => c.reviewer === "planner").length, 1);
});

test("reviewRoundsItem shows the round limit, defaulting to 3", () => {
  const item = model.reviewRoundsItem({ flow: { max_review_rounds: 7 } });
  assert.deepStrictEqual(item, {
    id: "review-rounds",
    label: "Review rounds",
    description: "max 7 per task",
    tooltip: "How many implement/fix rounds a task gets without approval before aaagent stops and asks you.\nClick to change",
    icon: { id: "history" },
    contextValue: "reviewRounds",
  });
  assert.strictEqual(model.reviewRoundsItem({}).description, "max 3 per task");
  assert.strictEqual(model.reviewRoundsItem(null).description, "max 3 per task");
});

test("reviewRoundsChoices lists 1–10, marks the current one and offers typing", () => {
  const choices = model.reviewRoundsChoices(3);
  assert.strictEqual(choices.length, 11);
  assert.deepStrictEqual(choices.slice(0, 3), [
    { label: "1", description: "", value: 1 },
    { label: "2", description: "", value: 2 },
    { label: "3", description: "current", value: 3 },
  ]);
  assert.deepStrictEqual(choices[9], { label: "10", description: "", value: 10 });
  assert.deepStrictEqual(choices[10], { label: "Type a number…", value: null, custom: true });
  assert.strictEqual(model.reviewRoundsChoices(1)[0].description, "current");
  assert.ok(model.reviewRoundsChoices(undefined).every((c) => c.description !== "current"));
});

test("parseReviewRounds accepts whole numbers from 1 to 50", () => {
  assert.strictEqual(model.parseReviewRounds("1"), 1);
  assert.strictEqual(model.parseReviewRounds(" 50 "), 50);
  for (const bad of ["0", "51", "abc", "5.5", "-1", "", null]) {
    assert.strictEqual(model.parseReviewRounds(bad), null, `bad: ${bad}`);
  }
});

const sandboxTooltip = (extra = []) => [
  "OS sandbox for worker and reviewer jobs: writes only to the task's worktree; plan, reviews and config read-only; " +
    ".env hidden. Needs bubblewrap (and socat for Claude jobs).",
  ...extra,
  "Click to change",
].join("\n");

test("sandboxItem shows the worker OS sandbox and whether bwrap is there", () => {
  assert.deepStrictEqual(model.sandboxItem({ sandbox: { mode: "on", bwrap: true } }), {
    id: "sandbox",
    label: "Sandbox",
    description: "on",
    tooltip: sandboxTooltip(),
    icon: { id: "shield" },
    contextValue: "sandbox",
  });
  const off = model.sandboxItem({ sandbox: { mode: "off", bwrap: true } });
  assert.strictEqual(off.description, "off");
  assert.deepStrictEqual(off.icon, { id: "circle-slash" });
  assert.strictEqual(off.tooltip, sandboxTooltip());
  const missing = model.sandboxItem({ sandbox: { mode: "on", bwrap: false } });
  assert.strictEqual(missing.description, "on · bwrap missing");
  assert.deepStrictEqual(missing.icon, { id: "warning", color: "problemsWarningIcon.foreground" });
  assert.strictEqual(missing.tooltip,
    sandboxTooltip(["bwrap is not installed: sudo apt-get install bubblewrap socat"]));
  // Older status data has no sandbox key at all: show "off" and do not throw.
  assert.strictEqual(model.sandboxItem({}).description, "off");
  assert.strictEqual(model.sandboxItem(undefined).description, "off");
  assert.strictEqual(model.sandboxItem(null).description, "off");
});

test("sandboxChoices lists On and Off and marks the current one", () => {
  assert.deepStrictEqual(model.sandboxChoices("on"), [
    { label: "On", value: "on", description: "current" },
    { label: "Off", value: "off", description: "permission rules only" },
  ]);
  assert.deepStrictEqual(model.sandboxChoices("off"), [
    { label: "On", value: "on", description: "OS sandbox for worker and reviewer jobs (bubblewrap)" },
    { label: "Off", value: "off", description: "current" },
  ]);
  assert.strictEqual(model.sandboxChoices(undefined)[1].description, "current");
});

test("workersDescription names the default and fallback workers", () => {
  assert.strictEqual(model.workersDescription({
    workers: [{ name: "worker1", default: true }, { name: "worker2", fallback: true }],
  }), "default: worker1 · fallback: worker2");
  assert.strictEqual(model.workersDescription({
    workers: [{ name: "worker1", default: true }, { name: "worker2" }],
  }), "default: worker1");
  assert.strictEqual(model.workersDescription({ workers: [{ name: "only" }] }), "default: only");
  assert.strictEqual(model.workersDescription({ workers: [] }), undefined);
  assert.strictEqual(model.workersDescription(null), undefined);
});

test("statusBar names the reviewer in its tooltip", () => {
  const base = { workers: [], planner: { model: "opus" }, tasks: [] };
  assert.match(model.statusBar(base).tooltip, /^planner: opus\nreviewer: planner \(the chat\)\naaagent:/);
  assert.match(model.statusBar({ ...base, reviewer: "reviewer",
    review: { planner_reviews: false, model: "opencode-go/glm-5.3-flash" } }).tooltip,
  /^planner: opus\nreviewer: opencode-go\/glm-5\.3-flash\naaagent:/);
});

test("transitions say the planner and stay quiet while a worker reviews", () => {
  const before = { tasks: [task({ status: "running" })] };
  const after = { tasks: [task({ status: "awaiting_review", round: 2 })] };
  const ev = model.transitions(before, after);
  assert.strictEqual(ev[0].level, "status");
  assert.match(ev[0].message, /worker finished round 2; the planner is reviewing\.$/);
  assert.ok(!/Opus/.test(ev[0].message));
  assert.deepStrictEqual(
    model.transitions({ ...before, reviewer: "glm" }, { ...after, reviewer: "glm" }), []);
  const approved = model.transitions({ ...before, reviewer: "glm" },
    { reviewer: "glm", tasks: [task({ status: "approved", round: 2 })] });
  assert.strictEqual(approved[0].level, "status");
  assert.strictEqual(approved[0].message,
    "aaagent: 004 health: approved by the reviewer in round 2; the planner commits next.");
  const warning = model.transitions(before, { tasks: [task({ status: "failed", attention: "failed" })] });
  assert.match(warning[0].message, /The planner is waiting for your decision in the chat\.$/);
});

const modelInfo = () => ({
  planner: { model: "opus", choices: ["sonnet", "opus", "haiku"] },
  reviewer: { model: "planner", thinking: "", backend: null,
    choices: ["planner", "sonnet", "opencode-go/glm-5.3-flash"] },
  workers: {
    deepseek: { model: "opencode-go/deepseek-v4.1-flash" },
    glm: { model: "opencode-go/glm-5.3-flash" },
  },
  worker_choices: ["opencode-go/kimi-k3", "opencode-go/glm-5.3-flash"],
});

test("modelTargets lists the planner, the reviewer, then the workers", () => {
  assert.deepStrictEqual(model.modelTargets(modelInfo()), [
    { label: "Planner (Claude)", description: "opus", target: "planner" },
    { label: "Reviewer", description: "planner (the chat)", target: "reviewer" },
    { label: "Worker: deepseek", description: "opencode-go/deepseek-v4.1-flash", target: "deepseek" },
    { label: "Worker: glm", description: "opencode-go/glm-5.3-flash", target: "glm" },
  ]);
  const reviewer = model.modelTargets({ ...modelInfo(),
    reviewer: { model: "opencode-go/glm-5.3-flash", choices: [] } });
  assert.strictEqual(reviewer[1].description, "opencode-go/glm-5.3-flash");
});

test("modelChoices offers typing first, then the current model first and marked", () => {
  const info = modelInfo();
  const planner = model.modelChoices(info, "planner");
  assert.strictEqual(planner[0].typed, true);
  assert.deepStrictEqual(planner.slice(1), [
    { label: "opus", model: "opus", description: "current" },
    { label: "sonnet", model: "sonnet" },
    { label: "haiku", model: "haiku" },
  ]);
  // the worker's current model is not in `opencode models`: it is added first
  assert.deepStrictEqual(model.modelChoices(info, "deepseek"), [
    { label: "$(edit) Type a model name…", typed: true },
    { label: "opencode-go/deepseek-v4.1-flash", model: "opencode-go/deepseek-v4.1-flash", description: "current" },
    { label: "opencode-go/kimi-k3", model: "opencode-go/kimi-k3" },
    { label: "opencode-go/glm-5.3-flash", model: "opencode-go/glm-5.3-flash" },
  ]);
  assert.deepStrictEqual(model.modelChoices(info, "reviewer"), [
    { label: "$(edit) Type a model name…", typed: true },
    { label: "planner", model: "planner", description: "current" },
    { label: "sonnet", model: "sonnet" },
    { label: "opencode-go/glm-5.3-flash", model: "opencode-go/glm-5.3-flash" },
  ]);
});

test("addWorkerChoices offers typing first, then the models for a new worker", () => {
  assert.deepStrictEqual(model.addWorkerChoices(modelInfo()), [
    { label: "$(edit) Type a model name…", typed: true },
    { label: "opencode-go/kimi-k3", model: "opencode-go/kimi-k3" },
    { label: "opencode-go/glm-5.3-flash", model: "opencode-go/glm-5.3-flash" },
  ]);
  assert.deepStrictEqual(model.addWorkerChoices({}), [{ label: "$(edit) Type a model name…", typed: true }]);
});

const thinkingInfo = () => ({
  planner: { model: "opus", thinking: "xhigh", choices: ["low", "medium", "high", "xhigh", "max"] },
  workers: {
    deepseek: { model: "opencode-go/deepseek-v4.1-flash", thinking: "high", choices: ["low", "high", "max"] },
    glm: { model: "opencode-go/glm-5.3-flash", thinking: "", choices: ["low", "high", "max"] },
  },
});

test("thinkingTargets lists the planner, then the reviewer only when a model reviews, then the workers", () => {
  assert.deepStrictEqual(model.thinkingTargets(thinkingInfo()), [
    { label: "Planner (Claude)", description: "xhigh · opus", target: "planner" },
    { label: "Worker: deepseek", description: "high · opencode-go/deepseek-v4.1-flash", target: "deepseek" },
    { label: "Worker: glm", description: "default · opencode-go/glm-5.3-flash", target: "glm" },
  ]);
  const withReviewer = model.thinkingTargets({ ...thinkingInfo(),
    reviewer: { model: "sonnet", thinking: "medium", choices: ["low", "medium", "high"] } });
  assert.deepStrictEqual(withReviewer.slice(0, 2), [
    { label: "Planner (Claude)", description: "xhigh · opus", target: "planner" },
    { label: "Reviewer", description: "medium · sonnet", target: "reviewer" },
  ]);
  assert.strictEqual(withReviewer.length, 4);
});

test("thinkingChoices offers Default and the levels, marking the current one", () => {
  const info = thinkingInfo();
  assert.deepStrictEqual(model.thinkingChoices(info, "planner"), [
    { label: "Default", description: "the model's own setting", level: "default" },
    { label: "low", level: "low" },
    { label: "medium", level: "medium" },
    { label: "high", level: "high" },
    { label: "xhigh", description: "current", level: "xhigh" },
    { label: "max", level: "max" },
  ]);
  assert.deepStrictEqual(model.thinkingChoices(info, "glm"), [
    { label: "Default", description: "the model's own setting", level: "default" },
    { label: "low", level: "low" },
    { label: "high", level: "high" },
    { label: "max", level: "max" },
  ]);
  assert.deepStrictEqual(model.thinkingChoices({
    ...info, reviewer: { model: "sonnet", thinking: "medium", choices: ["low", "medium", "high"] },
  }, "reviewer"), [
    { label: "Default", description: "the model's own setting", level: "default" },
    { label: "low", level: "low" },
    { label: "medium", description: "current", level: "medium" },
    { label: "high", level: "high" },
  ]);
});

test("statusBar prefers running work, then tasks needing the user", () => {
  const workers = [{ name: "deepseek", state: "idle" }, { name: "glm", state: "stopped" }];
  assert.match(model.statusBar(null).text, /aaagent$/);
  const running = { workers, active_task: "004-health",
    tasks: [task({ status: "running", job: { phase: "commit", worker: "glm" } })] };
  assert.strictEqual(model.statusBar(running).text, "$(sync~spin) aaagent: 004 committing · glm");
  const needs = { workers, planner: { model: "opus" }, active_task: null,
    tasks: [task({ status: "failed", attention: "failed" })] };
  assert.strictEqual(model.statusBar(needs).text, "$(warning) aaagent: 004 needs you");
  assert.match(model.statusBar(needs).tooltip, /^planner: opus\n/);
  assert.match(model.statusBar(needs).tooltip, /workers up: deepseek/);
  const single = { workers, active_task: "004-health",
    tasks: [task({ status: "awaiting_review", round: 2 })] };
  assert.strictEqual(model.statusBar(single).text, "$(hubot) aaagent: 004 in review (round 2)");
  const parallel = { workers, active_tasks: ["004-health", "005-x"], tasks: [
    task({ id: "005-x", number: 5, status: "awaiting_review", round: 1 }),
    task({ status: "awaiting_review", round: 2 }),
  ] };
  assert.strictEqual(model.statusBar(parallel).text, "$(hubot) aaagent: 005 in review (round 1)");
});

test("transitions notify on commit, attention, and finished rounds; first load is silent", () => {
  const before = { tasks: [task({ status: "running" }), task({ id: "005-x", number: 5, status: "running" })] };
  const after = { tasks: [
    task({ status: "committed", commit: "1234567890" }),
    task({ id: "005-x", number: 5, status: "awaiting_review", round: 1 }),
  ] };
  assert.deepStrictEqual(model.transitions(null, after), []);
  const ev = model.transitions(before, after);
  assert.deepStrictEqual(ev.map((e) => e.level), ["info", "status"]);
  assert.match(ev[0].message, /committed \(1234567\)/);
  const failed = { tasks: [task({ status: "failed", attention: "failed" }), after.tasks[1]] };
  assert.strictEqual(model.transitions(before, failed)[0].level, "warning");
  assert.deepStrictEqual(model.transitions(failed, failed), []);
});

test("isBusy follows running jobs and queues", () => {
  assert.strictEqual(model.isBusy({ tasks: [task({})], workers: [{ state: "idle", queued: 0 }] }), false);
  assert.strictEqual(model.isBusy({ tasks: [task({ status: "running" })], workers: [] }), true);
  assert.strictEqual(model.isBusy({ tasks: [], workers: [{ state: "idle", queued: 1 }] }), true);
});

test("mention and bracketed paste", () => {
  assert.strictEqual(model.mention("src/app.py", 10, 20), "@src/app.py#L10-20 ");
  assert.strictEqual(model.mention("src/app.py", 7, 7), "@src/app.py#L7 ");
  assert.strictEqual(model.mention("a b.py"), '@"a b.py" ');
  assert.strictEqual(model.bracketedPaste("x\ny"), "\x1b[200~x\ny\x1b[201~");
});

test("sniffImage reads the magic bytes of the four accepted image types", () => {
  const png = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00]);
  assert.strictEqual(model.sniffImage(png), "png");
  assert.strictEqual(model.sniffImage(new Uint8Array(png)), "png");
  assert.strictEqual(model.sniffImage(Buffer.from([0xff, 0xd8, 0xff, 0xe0])), "jpg");
  assert.strictEqual(model.sniffImage(Buffer.from("GIF87a....")), "gif");
  assert.strictEqual(model.sniffImage(Buffer.from("GIF89a....")), "gif");
  const webp = Buffer.alloc(12);
  webp.write("RIFF", 0);
  webp.write("WEBP", 8);
  assert.strictEqual(model.sniffImage(webp), "webp");
  assert.strictEqual(model.sniffImage(Buffer.from("RIFFxxxxNOPE")), null);
  assert.strictEqual(model.sniffImage(Buffer.from("hello")), null);
  assert.strictEqual(model.sniffImage(Buffer.alloc(0)), null);
});

test("attachmentName mirrors the CLI names", () => {
  const date = new Date(2026, 2, 4, 5, 6, 7); // local time
  assert.strictEqual(model.attachmentName("shot 1.PNG", "png", date), "20260304-050607-shot-1.png");
  assert.strictEqual(model.attachmentName("스크린샷.png", "png", date), "20260304-050607-image.png");
  assert.strictEqual(model.attachmentName("", "png", date), "20260304-050607-image.png");
  assert.strictEqual(model.attachmentName("clip.bmp", "jpeg", date), "20260304-050607-clip.jpeg");
  assert.strictEqual(model.attachmentName("pasted", "webp", date), "20260304-050607-pasted.webp");
  assert.strictEqual(model.attachmentName("a--b.png", "png", date), "20260304-050607-a-b.png");
  assert.strictEqual(model.attachmentName(`${"x".repeat(60)}.png`, "png", date),
    `20260304-050607-${"x".repeat(40)}.png`);
});

test("isImagePath accepts the image extensions in any case", () => {
  assert.strictEqual(model.isImagePath("src/shot.PNG"), true);
  assert.strictEqual(model.isImagePath("a/b.jpg"), true);
  assert.strictEqual(model.isImagePath("a/b.jpeg"), true);
  assert.strictEqual(model.isImagePath("a/b.gif"), true);
  assert.strictEqual(model.isImagePath("a/b.webp"), true);
  assert.strictEqual(model.isImagePath("a/b.txt"), false);
  assert.strictEqual(model.isImagePath("a/b"), false);
  assert.strictEqual(model.isImagePath(".png"), false);
});

test("fileAttachmentName keeps the original extension, lowercased", () => {
  const date = new Date(2026, 2, 4, 5, 6, 7); // local time
  assert.strictEqual(model.fileAttachmentName("refresh-pages.js", date), "20260304-050607-refresh-pages.js");
  assert.strictEqual(model.fileAttachmentName("C:\\Users\\a\\Notes.TXT", date), "20260304-050607-Notes.txt");
  assert.strictEqual(model.fileAttachmentName("a b.cfg", date), "20260304-050607-a-b.cfg");
  assert.strictEqual(model.fileAttachmentName("a.tar.gz", date), "20260304-050607-a.tar.gz");
  assert.strictEqual(model.fileAttachmentName("스크린샷.js", date), "20260304-050607-file.js");
  assert.strictEqual(model.fileAttachmentName("", date), "20260304-050607-file");
  assert.strictEqual(model.fileAttachmentName("Makefile", date), "20260304-050607-Makefile");
  assert.strictEqual(model.fileAttachmentName("weird.$$$", date), "20260304-050607-weird");
  assert.strictEqual(model.fileAttachmentName(`${"x".repeat(60)}.py`, date),
    `20260304-050607-${"x".repeat(40)}.py`);
});

test("fileAttachmentName does not change attachmentName", () => {
  const date = new Date(2026, 2, 4, 5, 6, 7);
  assert.strictEqual(model.attachmentName("refresh-pages.js", "png", date), "20260304-050607-refresh-pages.png");
});

test("localUriPath makes a URI path out of a Windows path and leaves POSIX alone", () => {
  assert.strictEqual(model.localUriPath("C:\\Users\\a\\b.js"), "/C:/Users/a/b.js");
  assert.strictEqual(model.localUriPath("c:/Users/a/b.js"), "/c:/Users/a/b.js");
  assert.strictEqual(model.localUriPath("/c:/Users/a/b.js"), "/c:/Users/a/b.js");
  assert.strictEqual(model.localUriPath("/Users/a/b.js"), "/Users/a/b.js");
  assert.strictEqual(model.localUriPath("~/b.js"), "~/b.js");
  assert.strictEqual(model.localUriPath(""), "");
  assert.strictEqual(model.MAX_FILE_BYTES, model.MAX_IMAGE_BYTES);
});

// Live worker activity: the same example as tests/test_status.py, so both UIs agree.
const STARTED = Date.parse("2026-11-29T10:00:00Z") / 1000;
const activity = (over) => ({
  job: "job-1", worker: "worker1", task: "052-live-activity", phase: "implement", round: 1,
  started: STARTED, last_event: STARTED + 247, last_action: "edit lib/foo.py", steps: 23,
  tokens: { input: 12300, output: 4100 }, elapsed: 252, quiet: 5, max_rounds: 3,
  task_title: "live activity", ...over,
});

test("duration and QUIET_WARN_SECONDS mirror status.py", () => {
  assert.strictEqual(model.duration(45), "45s");
  assert.strictEqual(model.duration(252), "4m12s");
  assert.strictEqual(model.duration(3900), "1h05m");
  assert.strictEqual(model.duration(-5), "0s");
  assert.strictEqual(model.duration(null), "0s");
  assert.strictEqual(model.QUIET_WARN_SECONDS, 180);
});

test("workerItem shows the live activity in its description and tooltip", () => {
  const w = model.workerItem({
    name: "worker1", model: "opencode-go/deepseek-v4.1-flash", pid: 9, state: "running",
    job: { task: "052-live-activity", phase: "implement", round: 1 }, activity: activity(),
  });
  assert.strictEqual(w.description, "implementing 052 r1/3 · 4m12s · 23 steps · deepseek-v4.1-flash");
  assert.deepStrictEqual(w.icon, { id: "sync~spin" });
  const since = new Date(STARTED * 1000).toTimeString().slice(0, 8);
  assert.strictEqual(w.tooltip, [
    "worker1: opencode-go/deepseek-v4.1-flash",
    "task: 052 live activity",
    "phase: implement · round 1 of max 3",
    `running for 4m12s (since ${since})`,
    "steps: 23 · tokens: 12.3k in / 4.1k out",
    "last: edit lib/foo.py (5s ago)",
    "pid 9",
  ].join("\n"));
});

test("workerItem omits unknown steps from a fallback tooltip", () => {
  const w = model.workerItem({ name: "worker1", model: "opencode-go/test", state: "running",
    job: { task: "052-live-activity", phase: "implement", round: 1 },
    activity: { started: STARTED, elapsed: 30, quiet: null, steps: null, last_action: null } });
  assert.ok(!/steps:/.test(w.tooltip), w.tooltip);
  assert.ok(!/tokens:/.test(w.tooltip), w.tooltip);
  assert.match(w.description, /^implementing 052 r1 · 30s/);
});

test("workerItem warns when a running worker has gone quiet", () => {
  const w = model.workerItem({
    name: "worker1", model: "opencode-go/deepseek-v4.1-flash", state: "running",
    job: { task: "052-live-activity", phase: "implement", round: 1 },
    activity: activity({ quiet: 200 }), queued: 2,
  });
  assert.strictEqual(w.description,
    "implementing 052 r1/3 · 4m12s · 23 steps · deepseek-v4.1-flash · 2 queued · quiet 3m");
  assert.deepStrictEqual(w.icon, { id: "warning", color: "problemsWarningIcon.foreground" });
  assert.match(w.tooltip, /queued after this: 2/);
  assert.match(w.tooltip, /last: edit lib\/foo\.py \(3m20s ago\)/);
});

test("reviewerItem shows the reviewer job's live activity", () => {
  const item = model.reviewerItem({
    reviewer: "reviewer", flow: { max_review_rounds: 3 },
    review: { planner_reviews: false, model: "opencode-go/glm-5.3-flash", backend: "opencode",
      pid: 12, state: "running", thinking: "high", queued: 1,
      job: { task: "052-live-activity", phase: "review", round: 1 }, activity: activity() },
  });
  assert.strictEqual(item.description,
    "reviewing 052 r1/3 · 4m12s · 23 steps · glm-5.3-flash · high · 1 queued");
  assert.match(item.tooltip, /^reviewer: opencode-go\/glm-5\.3-flash\nbackend: opencode\nthinking: high\n/);
  assert.match(item.tooltip, /task: 052 live activity/);
  assert.match(item.tooltip, /steps: 23 · tokens: 12\.3k in \/ 4\.1k out/);
  assert.match(item.tooltip, /\npid 12$/);
});

test("taskSummary and statusBar describe running and queued tasks", () => {
  const running = task({ status: "running", number: 52,
    job: { phase: "implement", round: 1, worker: "worker1" }, max_rounds: 3,
    activity: activity() });
  assert.strictEqual(model.taskSummary(running), "implementing r1/3 · worker1 · 4m12s");
  const bar = model.statusBar({ tasks: [running], workers: [] });
  assert.strictEqual(bar.text, "$(sync~spin) aaagent: 052 implementing r1/3 · worker1 · 4m12s");
  const waiting = task({ status: "running",
    job: { phase: "implement", round: 1, worker: "worker1" },
    waiting: { worker: "worker1", behind: "051-busy" } });
  assert.strictEqual(model.taskSummary(waiting), "queued for worker1 (busy with 051)");
  assert.strictEqual(model.taskSummary({ ...waiting, waiting: { worker: "worker1", behind: null } }),
    "queued for worker1");
});

test("projectRelative handles ordinary paths, prefixes, and symlinked projects", () => {
  const project = path.join("/x", "proj");
  assert.strictEqual(model.projectRelative(project, path.join(project, "a", "b.py")),
    path.join("a", "b.py"));
  assert.strictEqual(model.projectRelative(project, path.join(project, "..foo")), "..foo");
  assert.strictEqual(model.projectRelative(project, path.join("/y", "a.py")), null);
  assert.strictEqual(model.projectRelative(project, path.join("/x", "proj-2", "a")), null);
  assert.strictEqual(model.projectRelative(project, path.join(project, "..", "proj-2", "a")), null);
  assert.strictEqual(model.projectRelative(project, path.join(project, "..")), null);

  // A project opened through a symlink (e.g. /var vs /private/var on macOS).
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "aaagent-model-"));
  try {
    const real = path.join(tmp, "real");
    fs.mkdirSync(path.join(real, "sub"), { recursive: true });
    const link = path.join(tmp, "link");
    fs.symlinkSync(real, link);
    const expected = path.join("sub", "file.png");
    assert.strictEqual(model.projectRelative(link, path.join(link, "sub", "file.png")), expected);
    assert.strictEqual(model.projectRelative(link, path.join(real, "sub", "file.png")), expected);
    // An image symlinked into the project itself stays inside.
    const outside = path.join(tmp, "outside.png");
    fs.writeFileSync(outside, "x");
    const insideLink = path.join(real, "linked.png");
    fs.symlinkSync(outside, insideLink);
    assert.strictEqual(model.projectRelative(link, insideLink), "linked.png");
    // A missing file outside the project gives null, not a relative path.
    assert.strictEqual(model.projectRelative(link, path.join(tmp, "missing.png")), null);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("path comparisons fold case and separators on Windows only", () => {
  assert.strictEqual(model.samePath("C:\\Repo\\Proj", "c:/repo/proj/", "win32"), true);
  assert.strictEqual(model.samePath("/a/b", "/a/B", "linux"), false);
  assert.strictEqual(model.samePath("/a/b", "/a/b", "darwin"), true);
  assert.strictEqual(model.pathWithin("c:\\repo\\proj\\sub", "C:\\Repo\\Proj", "win32"), true);
  assert.strictEqual(model.pathWithin("c:\\repo\\proj", "C:\\Repo\\Proj", "win32"), true);
  assert.strictEqual(model.pathWithin("C:\\Repo\\Proj-2", "C:\\Repo\\Proj", "win32"), false);
  assert.strictEqual(model.pathWithin("/a/b/c", "/a/b"), true);
  assert.strictEqual(model.pathWithin("/a/bc", "/a/b"), false);
  assert.strictEqual(model.pathWithin("/a/b", "/a/B"), false);
});

test("projectRelative compares Windows paths case-insensitively", () => {
  assert.strictEqual(model.projectRelative("C:\\proj", "c:\\proj\\a\\b.py", "win32"), "a\\b.py");
  assert.strictEqual(model.projectRelative("c:\\proj", "C:\\proj\\..foo", "win32"), "..foo");
  assert.strictEqual(model.projectRelative("C:\\proj", "C:\\proj-2\\a", "win32"), null);
  assert.strictEqual(model.projectRelative("C:\\proj", "c:\\other\\a", "win32"), null);
  assert.strictEqual(model.projectRelative("C:\\proj", "C:\\proj", "win32"), null);
});
