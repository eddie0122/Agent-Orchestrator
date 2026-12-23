"use strict";
// Runs activate() against a stub `vscode` module and a real temporary project, using the real
// aaagent CLI from this repo. No model is called: tasks are created and reviewed by hand.

const test = require("node:test");
const assert = require("node:assert");
const cp = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");
const Module = require("module");

const stub = require("./vscode-stub");
const origResolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  if (request === "vscode") return require.resolve("./vscode-stub");
  return origResolve.call(this, request, ...rest);
};

const REPO = path.resolve(__dirname, "..", "..");
const AAAGENT = path.join(REPO, "bin", "aaagent");
const pkg = require("../package.json");

function sh(cwd, cmd, args) {
  return cp.execFileSync(cmd, args, { cwd, encoding: "utf8",
    env: { ...process.env, GIT_AUTHOR_NAME: "t", GIT_AUTHOR_EMAIL: "t@example.invalid",
      GIT_COMMITTER_NAME: "t", GIT_COMMITTER_EMAIL: "t@example.invalid", AAAGENT_PROJECT: "" } });
}

/**
 * The CLI reads the developer's user config (~/.config/aaagent/config.toml) unless
 * AAAGENT_USER_CONFIG says otherwise. Point it at a file that does not exist so the
 * default workers apply, and restore the previous value when the test finishes.
 */
function isolateUserConfig(t, tmp) {
  const old = process.env.AAAGENT_USER_CONFIG;
  process.env.AAAGENT_USER_CONFIG = path.join(tmp, "none.toml");
  t.after(() => {
    if (old === undefined) delete process.env.AAAGENT_USER_CONFIG;
    else process.env.AAAGENT_USER_CONFIG = old;
  });
}

const tick = (ms = 50) => new Promise((r) => setTimeout(r, ms));

/** A timestamp the way `sessions.py` writes it: `%Y-%m-%dT%H:%M:%S%z`. */
function stamp(ms) {
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  const off = -d.getTimezoneOffset();
  const sign = off >= 0 ? "+" : "-";
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T` +
    `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}${sign}` +
    `${p(Math.floor(Math.abs(off) / 60))}${p(Math.abs(off) % 60)}`;
}

test("manifest: every command in a menu is declared, and every declared command is registered", async () => {
  const declared = new Set(pkg.contributes.commands.map((c) => c.command));
  for (const [where, items] of Object.entries(pkg.contributes.menus)) {
    for (const item of items) assert.ok(declared.has(item.command), `${where} uses undeclared ${item.command}`);
  }
  for (const w of pkg.contributes.viewsWelcome) {
    for (const m of w.contents.matchAll(/command:(aaagent\.[A-Za-z]+)/g)) assert.ok(declared.has(m[1]), m[1]);
  }
  const views = pkg.contributes.views.aaagent.map((v) => v.id);
  assert.deepStrictEqual(views,
    ["aaagent.planner", "aaagent.reviewer", "aaagent.workers", "aaagent.sessions", "aaagent.tasks"]);
  assert.ok(fs.existsSync(path.join(__dirname, "..", pkg.contributes.viewsContainers.activitybar[0].icon)));
  // registration is checked after activation below
  test.declared = declared;
});

test("activate() against a real project", async (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "aaagent-ext-"));
  isolateUserConfig(t, tmp);
  const project = path.join(tmp, "proj");
  fs.mkdirSync(project);
  sh(project, "git", ["init", "-q"]);
  fs.writeFileSync(path.join(project, "README.md"), "hi\n");
  sh(project, "git", ["add", "."]);
  sh(project, "git", ["commit", "-q", "-m", "init"]);

  const rec = stub._record;
  rec.config = { path: AAAGENT };
  stub.setFolder(project);

  const ext = require("../extension");
  const ctx = { subscriptions: [] };
  const api = ext.activate(ctx);
  // ensureWorkers starts real daemons. Kill them before removing the project directory:
  // killer locates daemons through .aaagent/workers/*.pid, which lives in that directory.
  t.after(() => {
    try {
      cp.execFileSync(AAAGENT, ["kill"], {
        cwd: project, timeout: 30000, stdio: "ignore",
        env: { ...process.env, AAAGENT_PROJECT: project },
      });
    } catch { /* nothing started */ }
    ctx.subscriptions.forEach((d) => d.dispose && d.dispose());
    fs.rmSync(tmp, { recursive: true, force: true });
  });
  await api.refresh();

  // every declared command is registered
  const declared = new Set(pkg.contributes.commands.map((c) => c.command));
  for (const id of declared) assert.ok(rec.commands.has(id), `not registered: ${id}`);

  assert.strictEqual(rec.context["aaagent.state"], "ready");
  assert.strictEqual(api.store.data.project, fs.realpathSync(project));
  const workersTree = rec.treeViews["aaagent.workers"].treeDataProvider;
  const tasksTree = rec.treeViews["aaagent.tasks"].treeDataProvider;
  const workerNodes = workersTree.getChildren().filter((n) => n.kind !== "sandbox");
  assert.deepStrictEqual(workerNodes.map((w) => w.name), ["worker1", "worker2"]);
  assert.strictEqual(workersTree.getTreeItem(workerNodes[0]).description, "stopped · default");
  // The Sandbox node comes last and is not a worker.
  const sandboxNode = workersTree.getChildren().at(-1);
  assert.strictEqual(sandboxNode.kind, "sandbox");
  const sandboxTreeItem = workersTree.getTreeItem(sandboxNode);
  assert.strictEqual(sandboxTreeItem.label, "Sandbox");
  assert.strictEqual(sandboxTreeItem.description, "off");
  assert.strictEqual(sandboxTreeItem.contextValue, "sandbox");
  assert.strictEqual(sandboxTreeItem.command.command, "aaagent.selectSandbox");
  assert.deepStrictEqual(tasksTree.getChildren(), []);
  // The `.aaagent/**` refresh watcher, the image-fetch watcher and the new-chat watcher.
  assert.strictEqual(rec.watchers.length, 3);
  assert.strictEqual(rec.treeViews["aaagent.workers"].description, "default: worker1 · fallback: worker2");

  // The Planner view shows the planner and where tasks commit; the Reviewer view shows one node.
  const plannerTree = rec.treeViews["aaagent.planner"].treeDataProvider;
  const reviewerTree = rec.treeViews["aaagent.reviewer"].treeDataProvider;
  assert.strictEqual(plannerTree.getChildren().length, 2);
  const plannerNode = plannerTree.getChildren()[0];
  const plannerItem = plannerTree.getTreeItem(plannerNode);
  assert.strictEqual(plannerItem.label, api.store.data.planner.model);
  assert.strictEqual(plannerItem.description, api.store.data.planner.thinking || "default thinking");
  assert.strictEqual(plannerItem.command.command, "aaagent.changePlannerModel");
  const checkout = sh(project, "git", ["rev-parse", "--abbrev-ref", "HEAD"]).trim();
  const gitNode = plannerTree.getChildren()[1];
  const gitTreeItem = plannerTree.getTreeItem(gitNode);
  assert.strictEqual(gitTreeItem.id, "git");
  assert.strictEqual(gitTreeItem.label, "Git: Current branch");
  assert.strictEqual(gitTreeItem.description, `on ${checkout}`);
  assert.strictEqual(gitTreeItem.contextValue, "git");
  assert.strictEqual(gitTreeItem.command.command, "aaagent.selectBranchMode");
  assert.strictEqual(reviewerTree.getChildren().length, 2);
  const reviewerItem = reviewerTree.getTreeItem(reviewerTree.getChildren()[0]);
  assert.strictEqual(reviewerItem.label, "Planner (the chat)");
  assert.strictEqual(reviewerItem.contextValue, "reviewer.planner");
  assert.strictEqual(reviewerItem.command.command, "aaagent.selectReviewer");
  const roundsNode = reviewerTree.getChildren()[1];
  assert.strictEqual(roundsNode.kind, "rounds");
  const roundsItem = reviewerTree.getTreeItem(roundsNode);
  assert.strictEqual(roundsItem.label, "Review rounds");
  assert.strictEqual(roundsItem.description,
    `max ${api.store.data.flow.max_review_rounds} per task`);
  assert.strictEqual(roundsItem.contextValue, "reviewRounds");
  assert.strictEqual(roundsItem.command.command, "aaagent.selectReviewRounds");
  assert.strictEqual(rec.context["aaagent.reviewerIsModel"], false);

  // a task with a plan, a (hand-written) report and a review
  sh(project, AAAGENT, ["new", "health endpoint"]);
  const taskDir = path.join(project, ".aaagent", "tasks", "001-health-endpoint");
  fs.writeFileSync(path.join(taskDir, "plan.md"), "---\ntask: 001\n---\n# Goal\nx\n");
  fs.writeFileSync(path.join(project, "app.py"), "print('ok')\n");
  fs.writeFileSync(path.join(taskDir, "report-1.md"), "---\nround: 1\nstatus: done\n---\n");
  fs.writeFileSync(path.join(taskDir, "review-1.md"), "---\nverdict: changes_requested\nround: 1\n---\n");
  await api.refresh();

  const nodes = tasksTree.getChildren();
  assert.strictEqual(nodes.length, 1);
  const item = tasksTree.getTreeItem(nodes[0]);
  assert.strictEqual(item.label, "001 health endpoint");
  assert.strictEqual(item.contextValue, "task.active");
  assert.strictEqual(item.collapsibleState, stub.TreeItemCollapsibleState.Collapsed);
  // every active task is expanded, not just active_task
  const savedData = api.store.data;
  api.store.data = { ...savedData, active_task: null, active_tasks: [nodes[0].task.id, "999-other"] };
  assert.strictEqual(tasksTree.getTreeItem(nodes[0]).collapsibleState,
    stub.TreeItemCollapsibleState.Expanded);
  api.store.data = savedData;
  const kids = tasksTree.getChildren(nodes[0]);
  assert.deepStrictEqual(kids.map((k) => (k.file ? k.file.name : k.type)), ["plan.md", "report-1.md", "review-1.md", "changes"]);
  const reviewItem = tasksTree.getTreeItem(kids[2]);
  assert.strictEqual(reviewItem.description, "changes requested");
  assert.strictEqual(reviewItem.command.command, "vscode.open");

  // diff document via the content provider
  await rec.commands.get("aaagent.showDiff")(nodes[0]);
  const doc = rec.opened.at(-1);
  assert.strictEqual(doc.languageId, "diff");
  assert.match(doc.text, /\+print\('ok'\)/);

  // status bar
  assert.match(rec.statusItems[0].text, /aaagent/);

  // Open Chat: one terminal per worker (split), then the chat as an editor tab
  await rec.commands.get("aaagent.openChat")();
  const names = rec.terminals.map((x) => x.name);
  assert.deepStrictEqual(names, ["aaagent: worker1", "aaagent: worker2", "aaagent: chat"]);
  const [ds, glm, chat] = rec.terminals;
  // Workers are daemons; their terminals only follow the log.
  assert.deepStrictEqual(ds.creationOptions.shellArgs, ["logs", "-f", "-n", "40", "worker1"]);
  assert.deepStrictEqual(glm.creationOptions.shellArgs, ["logs", "-f", "-n", "40", "worker2"]);
  assert.ok(fs.existsSync(path.join(project, ".aaagent", "workers", "worker1.pid")),
            "workers start ran before the terminals were created");
  assert.strictEqual(ds.creationOptions.shellPath, AAAGENT);
  assert.strictEqual(glm.creationOptions.location.parentTerminal, ds);
  assert.deepStrictEqual(chat.creationOptions.shellArgs, ["start", "--no-workers"]);
  assert.strictEqual(chat.creationOptions.location.viewColumn, stub.ViewColumn.Active);
  assert.strictEqual(chat.creationOptions.cwd, api.store.data.project);
  // Only the chat asks the hook to copy the user's images; worker terminals are plain.
  assert.strictEqual(chat.creationOptions.env.AAAGENT_VSCODE, "1");
  assert.strictEqual(ds.creationOptions.env.AAAGENT_VSCODE, undefined);
  // Both carry the extension host's PATH so `aaagent` runs with inheritEnv off on macOS.
  assert.strictEqual(chat.creationOptions.env.PATH, process.env.PATH);
  assert.strictEqual(ds.creationOptions.env.PATH, process.env.PATH);
  assert.strictEqual(glm.creationOptions.env.PATH, process.env.PATH);

  // Open Chat again reuses terminals
  await rec.commands.get("aaagent.openChat")();
  assert.strictEqual(rec.terminals.length, 3);

  // New Chat while busy asks first; Cancel keeps the current chat
  api.store.data.tasks.push({ id: "999-busy", status: "running" });
  rec.answer = undefined;
  await rec.commands.get("aaagent.newChat")();
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "warning" && /new chat/i.test(m)), JSON.stringify(rec.messages));
  assert.strictEqual(chat.exitStatus, undefined);
  api.store.data.tasks.pop();

  // New Chat: the open chat is closed and a fresh one takes its place
  await rec.commands.get("aaagent.newChat")();
  assert.ok(chat.exitStatus !== undefined, "the old chat is disposed");
  const liveChats = rec.terminals.filter((x) => x.name === "aaagent: chat" && x.exitStatus === undefined);
  assert.strictEqual(liveChats.length, 1);
  const newChat = liveChats[0];
  assert.notStrictEqual(newChat, chat);
  assert.deepStrictEqual(newChat.creationOptions.shellArgs, ["start", "--no-workers"]);
  assert.strictEqual(rec.terminals.length, 4);

  // Ask with a running chat: pasted, then Enter
  rec.inputBox = "add tests\nfor app.py";
  await rec.commands.get("aaagent.ask")();
  await tick(200);
  assert.deepStrictEqual(newChat.sent, [["\x1b[200~add tests\nfor app.py\x1b[201~", false], ["\r", false]]);

  // Ask with no chat: the request becomes the chat's first prompt
  newChat.dispose();
  rec.inputBox = "explain app.py";
  await rec.commands.get("aaagent.ask")();
  const chat2 = rec.terminals.at(-1);
  assert.deepStrictEqual(chat2.creationOptions.shellArgs, ["start", "--no-workers", "explain app.py"]);

  // Restore Previous Session…: picks a known session and reopens it with --session <id>.
  const sessionsFile = path.join(project, ".aaagent", "sessions.json");
  const writeSessions = (sessions, current) => fs.writeFileSync(sessionsFile,
    JSON.stringify({ current, sessions }, null, 2) + "\n");
  const resumeId = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
  const resumeTranscript = path.join(tmp, "resume-transcript.jsonl");
  fs.writeFileSync(resumeTranscript, "");
  const resumeSession = { id: resumeId, transcript_path: resumeTranscript,
    started: stamp(Date.now() - 3600 * 1000), last_active: stamp(Date.now() - 60 * 1000),
    title: "health endpoint" };
  writeSessions([resumeSession], null);
  await api.refresh();
  chat2.dispose();
  await rec.commands.get("aaagent.resumeChat")();
  const chat3 = rec.terminals.at(-1);
  assert.deepStrictEqual(chat3.creationOptions.shellArgs, ["start", "--no-workers", "--session", resumeId]);

  // Select Model: the planner from the list, saved to the user config, applied to the open chat.
  const userConfig = path.join(tmp, "user-config.toml");
  const oldOpencode = process.env.AAAGENT_OPENCODE_BIN;
  process.env.AAAGENT_USER_CONFIG = userConfig;
  process.env.AAAGENT_OPENCODE_BIN = path.join(REPO, "tests", "fake_opencode.py");
  t.after(() => {
    if (oldOpencode === undefined) delete process.env.AAAGENT_OPENCODE_BIN;
    else process.env.AAAGENT_OPENCODE_BIN = oldOpencode;
  });
  rec.answer = "Apply to Current Chat";
  rec.quickPicks = [
    (items) => items.find((i) => i.target === "planner"),
    (items) => items.find((i) => i.model === "sonnet"),
    (items) => items.find((i) => i.project === false),
  ];
  await rec.commands.get("aaagent.selectModel")();
  assert.match(fs.readFileSync(userConfig, "utf8"), /model = "sonnet"/);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /planner model: sonnet/.test(m)),
    JSON.stringify(rec.messages));
  assert.deepStrictEqual(chat3.sent.at(-2), ["\x1b[200~/model sonnet\x1b[201~", false]);

  // Select Model: a worker's model typed by hand, saved to this project only.
  rec.answer = undefined;
  rec.quickPicks = [
    (items) => items.find((i) => i.target === "worker1"),
    (items) => items.find((i) => i.typed),
    (items) => items.find((i) => i.project === true),
  ];
  rec.inputBoxes = ["opencode-go/kimi-k3"];
  await rec.commands.get("aaagent.selectModel")();
  assert.match(fs.readFileSync(path.join(project, ".aaagent", "config.toml"), "utf8"),
    /model = "opencode-go\/kimi-k3"/);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /worker1 model: opencode-go\/kimi-k3/.test(m)),
    JSON.stringify(rec.messages));

  // Select Thinking: the planner's level, saved to the user config.
  rec.quickPicks = [
    (items) => items.find((i) => i.target === "planner"),
    (items) => items.find((i) => i.level === "xhigh"),
    (items) => items.find((i) => i.project === false),
  ];
  await rec.commands.get("aaagent.selectThinking")();
  assert.match(fs.readFileSync(userConfig, "utf8"), /thinking = "xhigh"/);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /planner thinking: xhigh/.test(m)),
    JSON.stringify(rec.messages));

  // Select Model: an opencode planner cannot be applied to the running Claude chat, so no
  // "Apply to Current Chat" button appears and nothing is typed into the chat.
  const sentBefore = chat3.sent.length;
  const infoMessage = stub.window.showInformationMessage;
  let shown = null;
  stub.window.showInformationMessage = async (m, ...buttons) => {
    shown = { text: m, buttons };
    return undefined;
  };
  try {
    rec.quickPicks = [
      (items) => items.find((i) => i.target === "planner"),
      (items) => items.find((i) => i.typed),
      (items) => items.find((i) => i.project === false),
    ];
    rec.inputBoxes = ["opencode-go/kimi-k3"];
    await rec.commands.get("aaagent.selectModel")();
  } finally {
    stub.window.showInformationMessage = infoMessage;
  }
  assert.match(fs.readFileSync(userConfig, "utf8"), /model = "opencode-go\/kimi-k3"/);
  assert.deepStrictEqual(shown.buttons, []);
  assert.match(shown.text, /next chat/);
  assert.strictEqual(chat3.sent.length, sentBefore, "no /model is typed into the open chat");

  // Change Thinking: a worker from its context menu, saved to this project only.
  rec.quickPicks = [
    (items) => items.find((i) => i.level === "max"),
    (items) => items.find((i) => i.project === true),
  ];
  await rec.commands.get("aaagent.changeWorkerThinking")(workersTree.getChildren()[0]);
  assert.match(fs.readFileSync(path.join(project, ".aaagent", "config.toml"), "utf8"),
    /thinking = "max"/);
  await api.refresh();
  assert.strictEqual(api.store.data.workers.find((w) => w.name === "worker1").thinking, "max");
  assert.strictEqual(rec.treeViews["aaagent.workers"].description, "default: worker1 · fallback: worker2");

  // Change Reviewer…: one model reviews each round (its model goes into [reviewer]),
  // saved to this project only. A reviewer terminal appears.
  rec.answer = undefined;
  rec.quickPicks = [
    (items) => items.find((i) => i.reviewer === "opencode-go/glm-5.3-flash"),
    (items) => items.find((i) => i.project === true),
  ];
  await rec.commands.get("aaagent.selectReviewer")();
  assert.match(fs.readFileSync(path.join(project, ".aaagent", "config.toml"), "utf8"),
    /\[reviewer\]\nmodel = "opencode-go\/glm-5\.3-flash"/);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /reviewer: reviewer \(opencode-go\/glm-5\.3-flash\)/.test(m)),
    JSON.stringify(rec.messages));
  assert.ok(rec.terminals.some((term) => term.name === "aaagent: reviewer"
    && term.exitStatus === undefined), JSON.stringify(rec.terminals.map((term) => term.name)));
  await api.refresh();
  assert.strictEqual(api.store.data.reviewer, "reviewer");
  assert.strictEqual(rec.context["aaagent.reviewerIsModel"], true);
  const modelReviewerItem = reviewerTree.getTreeItem(reviewerTree.getChildren()[0]);
  assert.strictEqual(modelReviewerItem.label, "glm-5.3-flash");
  // ensureWorkers started the reviewer daemon, so it is idle rather than stopped.
  assert.strictEqual(modelReviewerItem.contextValue, "reviewer.model.idle");
  assert.strictEqual(modelReviewerItem.command.command, "aaagent.showReviewer");
  assert.strictEqual(rec.treeViews["aaagent.workers"].description, "default: worker1 · fallback: worker2");

  // Change Review Rounds…: pick 5 and save to this project only.
  rec.quickPicks = [
    (items) => items.find((i) => i.value === 5),
    (items) => items.find((i) => i.project === true),
  ];
  await rec.commands.get("aaagent.selectReviewRounds")();
  assert.match(fs.readFileSync(path.join(project, ".aaagent", "config.toml"), "utf8"),
    /max_review_rounds = 5/);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /max review rounds: 5/.test(m)),
    JSON.stringify(rec.messages));
  await api.refresh();
  assert.strictEqual(api.store.data.flow.max_review_rounds, 5);
  const changedRounds = reviewerTree.getChildren().find((n) => n.kind === "rounds");
  assert.strictEqual(reviewerTree.getTreeItem(changedRounds).description, "max 5 per task");

  // Change Sandbox…: pick On and save to this project only.
  const sandboxBefore = workersTree.getChildren().find((n) => n.kind === "sandbox");
  assert.strictEqual(workersTree.getTreeItem(sandboxBefore).description, "off");
  rec.quickPicks = [
    (items) => items.find((i) => i.value === "on"),
    (items) => items.find((i) => i.project === true),
  ];
  await rec.commands.get("aaagent.selectSandbox")();
  assert.match(fs.readFileSync(path.join(project, ".aaagent", "config.toml"), "utf8"),
    /sandbox = "on"/);
  // With bwrap missing the CLI prints a warning instead of the info message; accept either.
  assert.ok(rec.messages.some(([lvl, m]) => (lvl === "info" || lvl === "warning")
    && /sandbox \(workers and reviewer\): on/.test(m)), JSON.stringify(rec.messages.slice(-5)));
  await api.refresh();
  assert.strictEqual(api.store.data.sandbox.mode, "on");
  const sandboxAfter = workersTree.getChildren().find((n) => n.kind === "sandbox");
  assert.match(workersTree.getTreeItem(sandboxAfter).description, /^on/);

  // Change Reviewer Thinking… targets the reviewer, not the planner.
  rec.quickPicks = [
    (items) => items.find((i) => i.level === "high"),
    (items) => items.find((i) => i.project === true),
  ];
  await rec.commands.get("aaagent.changeReviewerThinking")();
  const reviewConf = fs.readFileSync(path.join(project, ".aaagent", "config.toml"), "utf8");
  assert.match(reviewConf, /\[reviewer\]\nmodel = "opencode-go\/glm-5\.3-flash"/);
  assert.match(reviewConf, /\[reviewer\][\s\S]*?thinking = "high"/);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /reviewer thinking: high/.test(m)),
    JSON.stringify(rec.messages));

  // Select Git Branch Mode…: the quick pick runs `aaagent branch-mode` and refreshes.
  rec.quickPicks = [(items) => items.find((i) => i.mode === "pr")];
  await rec.commands.get("aaagent.selectBranchMode")();
  assert.match(fs.readFileSync(path.join(project, ".aaagent", "config.toml"), "utf8"),
    /\[git\]\nbranch_mode = "pr"/);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /branch mode: pr/.test(m)),
    JSON.stringify(rec.messages.slice(-5)));
  assert.strictEqual(api.store.data.git.mode, "pr");
  const prTreeItem = plannerTree.getTreeItem(plannerTree.getChildren()[1]);
  assert.strictEqual(prTreeItem.label, "Git: New branch + pull request");
  // Picking the mode that is already set does nothing.
  rec.quickPicks = [(items) => items[2]];
  const beforeSamePick = rec.messages.length;
  await rec.commands.get("aaagent.selectBranchMode")();
  assert.strictEqual(rec.messages.length, beforeSamePick);

  // The reviewer's output opens its own terminal; Stop Reviewer asks only while it runs.
  const reviewerTerm = rec.terminals.find((term) => term.name === "aaagent: reviewer");
  assert.ok(reviewerTerm, JSON.stringify(rec.terminals.map((term) => term.name)));
  const reviewerShown = reviewerTerm.shown;
  await rec.commands.get("aaagent.showReviewer")();
  assert.strictEqual(reviewerTerm.shown, reviewerShown + 1);
  api.store.data.review.state = "running";
  const beforeStop = rec.messages.length;
  rec.answer = undefined;
  await rec.commands.get("aaagent.stopReviewer")();
  assert.ok(rec.messages.slice(beforeStop).some(([lvl, m]) => lvl === "warning" && /middle of a review/.test(m)),
    JSON.stringify(rec.messages.slice(beforeStop)));
  rec.answer = "Stop";
  await rec.commands.get("aaagent.stopReviewer")();
  api.store.data.review.state = "stopped";
  assert.ok(!rec.messages.some(([lvl]) => lvl === "error"), JSON.stringify(rec.messages));
  rec.answer = undefined;

  // Attach Image: one panel, reused on a second call, with a nonce CSP and the file button.
  const panelsBefore = rec.panels.length;
  await rec.commands.get("aaagent.attachImage")();
  assert.strictEqual(rec.panels.length, panelsBefore + 1);
  const panel = rec.panels.at(-1);
  assert.strictEqual(panel.viewType, "aaagent.attach");
  assert.strictEqual(panel.title, "aaagent: Attach Image");
  assert.match(panel.webview.html, /Content-Security-Policy" content="default-src 'none';/);
  assert.match(panel.webview.html, /script-src 'nonce-[^']+';/);
  assert.match(panel.webview.html, /Choose files…/);
  await rec.commands.get("aaagent.attachImage")();
  assert.strictEqual(rec.panels.length, panelsBefore + 1);
  assert.strictEqual(panel.revealed, 1);

  // Paste: the bytes land in .aaagent/attachments with a CLI-compatible name and are typed
  // into the chat input (no Enter).
  const png = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00, 0x00, 0x0d]);
  await panel.webview._handler({ type: "image", id: 1, name: "shot 1.png", data: png.toString("base64") });
  const attachDir = path.join(project, ".aaagent", "attachments");
  const saved = fs.readdirSync(attachDir);
  const shot = saved.find((f) => f.endsWith("-shot-1.png"));
  assert.ok(shot, JSON.stringify(saved));
  assert.match(shot, /^\d{8}-\d{6}-shot-1\.png$/);
  assert.deepStrictEqual(fs.readFileSync(path.join(attachDir, shot)), png);
  assert.deepStrictEqual(chat3.sent.at(-1),
    [`\x1b[200~@.aaagent/attachments/${shot} \x1b[201~`, false]);
  assert.ok(panel.webview.posted.some((m) => m.type === "saved" && m.id === 1 && m.name === `.aaagent/attachments/${shot}`),
    JSON.stringify(panel.webview.posted));

  // Not an image: an error goes back to the panel and nothing is written.
  const attachmentsCount = fs.readdirSync(attachDir).length;
  await panel.webview._handler({ type: "image", id: 2, name: "notes.txt", data: Buffer.from("hello").toString("base64") });
  assert.strictEqual(fs.readdirSync(attachDir).length, attachmentsCount);
  assert.ok(panel.webview.posted.some((m) => m.type === "error" && m.id === 2 && m.name === "notes.txt" && /not a PNG/.test(m.message)),
    JSON.stringify(panel.webview.posted));

  // Two images back to back without awaiting between them: messages are handled one at a
  // time, the pastes reach the chat in send order, both files are saved, and every reply
  // echoes the id the webview sent.
  const beforeBurst = chat3.sent.length;
  const firstMessage = panel.webview._handler({ type: "image", id: 21, name: "first.png", data: png.toString("base64") });
  const secondMessage = panel.webview._handler({ type: "image", id: 22, name: "second.png", data: png.toString("base64") });
  await Promise.all([firstMessage, secondMessage]);
  const burst = chat3.sent.slice(beforeBurst);
  assert.strictEqual(burst.length, 2, JSON.stringify(burst));
  assert.match(burst[0][0], /^\x1b\[200~@\.aaagent\/attachments\/\d{8}-\d{6}-first\.png \x1b\[201~$/);
  assert.match(burst[1][0], /^\x1b\[200~@\.aaagent\/attachments\/\d{8}-\d{6}-second\.png \x1b\[201~$/);
  const attachNames = fs.readdirSync(attachDir);
  assert.ok(attachNames.some((f) => f.endsWith("-first.png")), JSON.stringify(attachNames));
  assert.ok(attachNames.some((f) => f.endsWith("-second.png")), JSON.stringify(attachNames));
  const savedFor = (id) => panel.webview.posted.find((m) => m.type === "saved" && m.id === id);
  assert.match(savedFor(21).name, /-first\.png$/);
  assert.match(savedFor(22).name, /-second\.png$/);
  assert.deepStrictEqual(
    panel.webview.posted.filter((m) => m.type === "saved").map((m) => m.id).slice(-2), [21, 22],
    JSON.stringify(panel.webview.posted));

  // Attach to aaagent Chat: images in the workspace are mentioned in one paste; a non-image
  // and a file outside the project are skipped with a warning.
  const one = path.join(project, "one.png");
  const two = path.join(project, "two.jpg");
  const notes = path.join(project, "notes.txt");
  const outside = path.join(tmp, "outside.png");
  fs.writeFileSync(one, png);
  fs.writeFileSync(two, Buffer.from([0xff, 0xd8, 0xff, 0xe0]));
  fs.writeFileSync(notes, "hello\n");
  fs.writeFileSync(outside, png);
  const messagesBefore = rec.messages.length;
  await rec.commands.get("aaagent.attachFile")(stub.Uri.file(one),
    [stub.Uri.file(one), stub.Uri.file(two), stub.Uri.file(notes), stub.Uri.file(outside)]);
  assert.deepStrictEqual(chat3.sent.at(-1), ["\x1b[200~@one.png @two.jpg \x1b[201~", false]);
  const attachWarnings = rec.messages.slice(messagesBefore).filter(([lvl]) => lvl === "warning").map(([, m]) => m);
  assert.ok(attachWarnings.some((m) => /notes\.txt is not an image/.test(m)), JSON.stringify(attachWarnings));
  assert.ok(attachWarnings.some((m) => /outside the project/.test(m)), JSON.stringify(attachWarnings));

  // No uris array: the single uri is used.
  await rec.commands.get("aaagent.attachFile")(stub.Uri.file(two), []);
  assert.deepStrictEqual(chat3.sent.at(-1), ["\x1b[200~@two.jpg \x1b[201~", false]);

  // An image request the file watcher missed is picked up by the refresh's scan(): the image is
  // copied into .aaagent/attachments and the answer is written back for the chat hook.
  const fetchDir = path.join(project, ".aaagent", "fetch");
  fs.mkdirSync(fetchDir, { recursive: true });
  const localImage = path.join(tmp, "band.png");
  fs.writeFileSync(localImage, png);
  fs.writeFileSync(path.join(fetchDir, "beef.request.json"),
    JSON.stringify({ path: localImage, created: Date.now() / 1000 }));
  await api.refresh();
  // `scan()` runs alongside the refresh, not inside it.
  const resultFile = path.join(fetchDir, "beef.result.json");
  for (let i = 0; i < 100 && !fs.existsSync(resultFile); i++) await tick(20);
  const fetched = JSON.parse(fs.readFileSync(resultFile, "utf8"));
  assert.strictEqual(fetched.ok, true);
  assert.match(fetched.rel, /^\.aaagent\/attachments\/\d{8}-\d{6}-band\.png$/);
  assert.deepStrictEqual(fs.readFileSync(path.join(project, fetched.rel)), png);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "status" && /copied \d{8}-\d{6}-band\.png from your computer/.test(m)),
    JSON.stringify(rec.messages.slice(-5)));

  // A closed panel is forgotten: the next call opens a fresh one.
  panel.dispose();
  await rec.commands.get("aaagent.attachImage")();
  assert.strictEqual(rec.panels.length, panelsBefore + 2);
  rec.panels.at(-1).dispose();

  // abandon (confirmed)
  rec.answer = "Abandon";
  await rec.commands.get("aaagent.abandonTask")(nodes[0]);
  await api.refresh();
  assert.strictEqual(api.store.data.tasks[0].status, "abandoned");
  assert.strictEqual(tasksTree.getTreeItem(tasksTree.getChildren()[0]).contextValue, "task.final");
  assert.ok(!rec.messages.some(([lvl]) => lvl === "error"), JSON.stringify(rec.messages));

  // Sessions view: the session and the tasks it created, with their own plan/reports/Changes.
  const otherId = "bbbbbbbb-1111-2222-3333-444444444444";
  const otherTranscript = path.join(tmp, "other-transcript.jsonl");
  fs.writeFileSync(otherTranscript, "");
  const otherSession = { id: otherId, transcript_path: otherTranscript,
    started: stamp(Date.now() - 7200 * 1000), last_active: stamp(Date.now() - 30 * 1000),
    title: "" };
  writeSessions([resumeSession, otherSession], resumeId);
  sh(project, AAAGENT, ["new", "second thing"]);
  await api.refresh();
  assert.strictEqual(api.store.data.current_session, resumeId);

  const sessionsTree = rec.treeViews["aaagent.sessions"].treeDataProvider;
  const sessionNodes = sessionsTree.getChildren();
  assert.deepStrictEqual(sessionNodes.map((n) => n.session.id), [otherId, resumeId]);
  const resumeNode = sessionNodes.find((n) => n.session.id === resumeId);
  const resumeItem = sessionsTree.getTreeItem(resumeNode);
  assert.strictEqual(resumeItem.label, "health endpoint");
  // chat3 is still open, and sessions.json says this is the session it started.
  assert.strictEqual(resumeItem.contextValue, "session.open");
  assert.strictEqual(resumeItem.collapsibleState, stub.TreeItemCollapsibleState.Expanded);
  assert.strictEqual(resumeItem.description, "open · 1 task");
  assert.strictEqual(rec.treeViews["aaagent.sessions"].description, "open");

  const sessionTasks = sessionsTree.getChildren(resumeNode);
  assert.deepStrictEqual(sessionTasks.map((n) => n.task.id), ["002-second-thing"]);
  const sessionTaskItem = sessionsTree.getTreeItem(sessionTasks[0]);
  assert.strictEqual(sessionTaskItem.id, `s:${resumeId}:task:002-second-thing`);
  assert.match(sessionTaskItem.tooltip, /session: aaaaaaaa/);
  assert.deepStrictEqual(sessionsTree.getChildren(sessionTasks[0]).map((n) => (n.file ? n.file.name : n.type)),
    ["plan.md"]);
  const otherItem = sessionsTree.getTreeItem(sessionNodes.find((n) => n.session.id === otherId));
  assert.strictEqual(otherItem.label, "(no messages yet)");
  assert.strictEqual(otherItem.contextValue, "session.available");
  assert.strictEqual(otherItem.collapsibleState, stub.TreeItemCollapsibleState.None);

  // Open Session: the chat restarts with --session <id>.
  chat3.dispose();
  await api.refresh();
  assert.strictEqual(rec.treeViews["aaagent.sessions"].description, undefined);
  const terminalsBefore = rec.terminals.length;
  await rec.commands.get("aaagent.openSession")(resumeNode);
  assert.strictEqual(rec.terminals.length, terminalsBefore + 1);
  const chat4 = rec.terminals.at(-1);
  assert.deepStrictEqual(chat4.creationOptions.shellArgs, ["start", "--no-workers", "--session", resumeId]);
  await api.refresh();
  assert.strictEqual(rec.treeViews["aaagent.sessions"].description, "open");
  const openNode = sessionsTree.getChildren().find((n) => n.session.id === resumeId);
  assert.strictEqual(sessionsTree.getTreeItem(openNode).contextValue, "session.open");

  // Open Session on the open one just shows it; Restore Previous Session… picks another.
  await rec.commands.get("aaagent.openSession")(openNode);
  assert.strictEqual(rec.terminals.at(-1), chat4);
  assert.strictEqual(chat4.shown, 2);
  const beforeRestore = rec.terminals.length;
  await rec.commands.get("aaagent.resumeChat")();
  assert.strictEqual(rec.terminals.length, beforeRestore + 1);
  const chat5 = rec.terminals.at(-1);
  assert.deepStrictEqual(chat5.creationOptions.shellArgs, ["start", "--no-workers", "--session", otherId]);
  assert.ok(chat4.exitStatus !== undefined, "the old chat is closed");
  assert.ok(!rec.messages.some(([lvl]) => lvl === "error"), JSON.stringify(rec.messages));

  // Delete Session…: the open chat's session is refused; another one asks first, in a modal.
  await api.refresh();
  const readSessions = () => JSON.parse(fs.readFileSync(sessionsFile, "utf8")).sessions;
  const openSessionNode = sessionsTree.getChildren().find((n) => n.session.id === resumeId);
  assert.strictEqual(sessionsTree.getTreeItem(openSessionNode).contextValue, "session.open");
  const beforeRefusal = rec.messages.length;
  await rec.commands.get("aaagent.deleteSession")(openSessionNode);
  assert.ok(rec.messages.slice(beforeRefusal).some(([lvl, m]) => lvl === "info" && /open chat/.test(m)),
    JSON.stringify(rec.messages.slice(beforeRefusal)));
  assert.ok(readSessions().some((s) => s.id === resumeId), "the open session stays");

  // Dismissed: nothing is deleted.
  const otherNode = sessionsTree.getChildren().find((n) => n.session.id === otherId);
  rec.answer = undefined;
  await rec.commands.get("aaagent.deleteSession")(otherNode);
  await api.refresh();
  assert.ok(readSessions().some((s) => s.id === otherId), "a dismissed modal deletes nothing");

  // Confirmed: the session leaves the history.
  rec.answer = "Delete";
  await rec.commands.get("aaagent.deleteSession")(otherNode);
  await api.refresh();
  assert.deepStrictEqual(readSessions().map((s) => s.id), [resumeId]);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /deleted session bbbbbbbb/.test(m)),
    JSON.stringify(rec.messages.slice(-5)));
  // Add Worker…: picks a model and scope, then the new worker gets its own terminal.
  await api.refresh();
  rec.answer = undefined;
  rec.quickPicks = [
    (items) => items.find((i) => i.model === "opencode-go/kimi-k3"),
    (items) => items.find((i) => i.project === true),
  ];
  await rec.commands.get("aaagent.addWorker")();
  await api.refresh();
  assert.deepStrictEqual(api.store.data.workers.map((w) => w.name), ["worker1", "worker2", "worker3"]);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /^added worker3: opencode-go\/kimi-k3/.test(m)),
    JSON.stringify(rec.messages.slice(-5)));
  assert.ok(rec.terminals.some((term) => term.name === "aaagent: worker3" && term.exitStatus === undefined),
    JSON.stringify(rec.terminals.map((term) => term.name)));

  // Use as Default Worker: the Workers view description follows.
  const worker3 = workersTree.getChildren().find((w) => w.name === "worker3");
  await rec.commands.get("aaagent.setDefaultWorker")(worker3);
  await api.refresh();
  assert.strictEqual(rec.treeViews["aaagent.workers"].description, "default: worker3 · fallback: worker1");

  // Remove Worker…: asks first; a dismissed modal keeps the worker.
  rec.answer = undefined;
  await rec.commands.get("aaagent.removeWorker")(worker3);
  await api.refresh();
  assert.deepStrictEqual(api.store.data.workers.map((w) => w.name), ["worker1", "worker2", "worker3"]);

  // Confirmed: the worker leaves the config and its terminal closes.
  rec.answer = "Remove";
  await rec.commands.get("aaagent.removeWorker")(worker3);
  await api.refresh();
  assert.deepStrictEqual(api.store.data.workers.map((w) => w.name), ["worker1", "worker2"]);
  assert.ok(!rec.terminals.some((term) => term.name === "aaagent: worker3" && term.exitStatus === undefined));
  assert.strictEqual(rec.treeViews["aaagent.workers"].description, "default: worker1 · fallback: worker2");

  // The last worker cannot be removed.
  rec.answer = "Remove";
  await rec.commands.get("aaagent.removeWorker")(workersTree.getChildren().find((w) => w.name === "worker2"));
  await api.refresh();
  const beforeLast = rec.messages.length;
  await rec.commands.get("aaagent.removeWorker")(workersTree.getChildren()[0]);
  assert.ok(rec.messages.slice(beforeLast).some(([lvl, m]) => lvl === "info"
    && /needs at least one worker/.test(m)), JSON.stringify(rec.messages.slice(beforeLast)));
  await api.refresh();
  assert.deepStrictEqual(api.store.data.workers.map((w) => w.name), ["worker1"]);
  rec.answer = undefined;

  // Kill aaagent…: a dismissed modal does nothing; confirmed runs `aaagent kill` in this
  // project and closes the chat and every worker/reviewer terminal.
  const aliveBefore = rec.terminals.filter((term) => term.exitStatus === undefined).length;
  const messagesBeforeKill = rec.messages.length;
  await rec.commands.get("aaagent.killAll")();
  assert.ok(rec.messages.slice(messagesBeforeKill).some(([lvl, m]) => lvl === "warning"
    && /Kill every aaagent process/.test(m)), JSON.stringify(rec.messages.slice(messagesBeforeKill)));
  assert.strictEqual(rec.terminals.filter((term) => term.exitStatus === undefined).length, aliveBefore,
    "a dismissed modal closes nothing");

  rec.answer = "Kill";
  await rec.commands.get("aaagent.killAll")();
  assert.ok(!rec.messages.some(([lvl]) => lvl === "error"), JSON.stringify(rec.messages));
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info"
    && /^aaagent: (killed \d+ aaagent process\(es\)|no aaagent processes are running in this project)$/.test(m)),
    JSON.stringify(rec.messages.slice(-5)));
  assert.ok(!stub.window.terminals.some((term) => term.name === "aaagent: chat"
    || term.name.startsWith("aaagent: worker") || term.name === "aaagent: reviewer"),
    JSON.stringify(stub.window.terminals.map((term) => term.name)));
  assert.ok(!rec.terminals.some((term) => term.name.startsWith("aaagent: ") && term.exitStatus === undefined),
    JSON.stringify(rec.terminals.map((term) => term.name)));
  rec.answer = undefined;
});

test("not a git repository and missing CLI show the right welcome state", async (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "aaagent-ext-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  isolateUserConfig(t, tmp);
  const rec = stub._record;
  delete require.cache[require.resolve("../extension")];
  const ext = require("../extension");

  stub.setFolder(tmp);
  rec.config = { path: AAAGENT };
  const ctx = { subscriptions: [] };
  const api = ext.activate(ctx);
  t.after(() => ctx.subscriptions.forEach((d) => d.dispose && d.dispose()));
  await api.refresh();
  assert.strictEqual(rec.context["aaagent.state"], "noRepo");

  rec.config = { path: path.join(tmp, "missing-aaagent") };
  await api.refresh();
  assert.strictEqual(rec.context["aaagent.state"], "noCli");
});

test("the new-chat marker starts a fresh chat with its prompt", async (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "aaagent-ext-"));
  isolateUserConfig(t, tmp);
  const project = fs.realpathSync(fs.mkdtempSync(path.join(tmp, "proj-")));
  sh(project, "git", ["init", "-q"]);
  fs.writeFileSync(path.join(project, "README.md"), "hi\n");
  sh(project, "git", ["add", "."]);
  sh(project, "git", ["commit", "-q", "-m", "init"]);

  const rec = stub._record;
  rec.config = { path: AAAGENT };
  stub.setFolder(project);
  delete require.cache[require.resolve("../extension")];
  const ext = require("../extension");
  const ctx = { subscriptions: [] };
  const api = ext.activate(ctx);
  // Kill the daemons before removing the project directory that holds their pid files.
  t.after(() => {
    try {
      cp.execFileSync(AAAGENT, ["kill"], {
        cwd: project, timeout: 30000, stdio: "ignore",
        env: { ...process.env, AAAGENT_PROJECT: project },
      });
    } catch { /* nothing started */ }
    ctx.subscriptions.forEach((d) => d.dispose && d.dispose());
    fs.rmSync(tmp, { recursive: true, force: true });
  });
  await api.refresh();

  // The request has its own watcher, next to the refresh and image-fetch ones.
  const patterns = rec.watchers.map((w) => (w.pattern && w.pattern.pattern) || "");
  assert.ok(patterns.includes(".aaagent/new-chat.json"), JSON.stringify(patterns));

  // `aaagent pr` asked for a new chat: the chat closes and the fresh one starts with the prompt.
  const marker = path.join(project, ".aaagent", "new-chat.json");
  const before = rec.terminals.length;
  const messagesBefore = rec.messages.length;
  fs.writeFileSync(marker, JSON.stringify({
    reason: "pull-request", branch: "aaagent/001-health-endpoint", base: "main",
    pr_url: "https://example.invalid/pr/1", prompt: "the pull request is open; what next?", at: "now",
  }) + "\n");
  await api.handleNewChat(project);
  assert.ok(!fs.existsSync(marker), "the marker is consumed");
  const chat = rec.terminals.slice(before).find((x) => x.name === "aaagent: chat");
  assert.ok(chat, JSON.stringify(rec.terminals.slice(before).map((x) => x.name)));
  assert.deepStrictEqual(chat.creationOptions.shellArgs,
    ["start", "--no-workers", "the pull request is open; what next?"]);
  assert.ok(rec.messages.slice(messagesBefore).some(([lvl, m]) => lvl === "info"
    && /pull request is open; started a new chat/.test(m)), JSON.stringify(rec.messages.slice(messagesBefore)));

  // No pull request: the other wording and no first message.
  const beforeNoPr = rec.terminals.length;
  fs.writeFileSync(marker, JSON.stringify({ reason: "finished", pr_url: null, prompt: "" }) + "\n");
  await api.handleNewChat(project);
  assert.ok(!fs.existsSync(marker), "the marker is consumed");
  const plainChat = rec.terminals.slice(beforeNoPr).find((x) => x.name === "aaagent: chat");
  assert.ok(plainChat);
  assert.deepStrictEqual(plainChat.creationOptions.shellArgs, ["start", "--no-workers"]);
  assert.ok(rec.messages.some(([lvl, m]) => lvl === "info" && /branch is finished; started a new chat/.test(m)),
    JSON.stringify(rec.messages.slice(-5)));

  // A marker written while the chat is being replaced is not stranded: one more check runs
  // when the restart ends.
  const beforeAgain = rec.terminals.length;
  const realCreateTerminal = stub.window.createTerminal;
  let armed = true;
  stub.window.createTerminal = (options) => {
    if (armed && options.name === "aaagent: chat") {
      armed = false;
      // The second request arrives while the first restart is still running.
      fs.writeFileSync(marker, JSON.stringify({ pr_url: null, prompt: "the second request" }) + "\n");
      api.handleNewChat(project); // the watcher's call: busy, so it only marks the request
    }
    return realCreateTerminal(options);
  };
  try {
    fs.writeFileSync(marker, JSON.stringify({ pr_url: null, prompt: "the first request" }) + "\n");
    await api.handleNewChat(project);
  } finally {
    stub.window.createTerminal = realCreateTerminal;
  }
  const again = rec.terminals.slice(beforeAgain).filter((x) => x.name === "aaagent: chat");
  assert.deepStrictEqual(again.map((x) => x.creationOptions.shellArgs), [
    ["start", "--no-workers", "the first request"],
    ["start", "--no-workers", "the second request"],
  ]);
  assert.ok(!fs.existsSync(marker), "the second marker is consumed");

  // A broken marker is dropped and starts nothing.
  const beforeBroken = rec.terminals.length;
  fs.writeFileSync(marker, "{not json");
  await api.handleNewChat(project);
  assert.ok(!fs.existsSync(marker), "a broken marker is deleted");
  assert.strictEqual(rec.terminals.length, beforeBroken);
  // Without a marker there is nothing to restart.
  await api.handleNewChat(project);
  assert.strictEqual(rec.terminals.length, beforeBroken);
});

test("a committed task's diff comes from aaagent diff, so it works in No Git", async () => {
  const { DiffProvider } = require("../src/diff");
  const calls = [];
  const provider = new DiffProvider({
    diff: async (project, task) => {
      calls.push([project, task]);
      return "commit abc123\n\n    the change\n\n+print('ok')";
    },
  });
  const uri = (commit) => stub.Uri.from({
    scheme: "aaagent-diff",
    path: "/001-health-endpoint.diff",
    query: new URLSearchParams({ project: "/p", commit }).toString(),
  });

  const committed = await provider.provideTextDocumentContent(uri("abc123"));
  assert.deepStrictEqual(calls, [["/p", "001-health-endpoint"]]);
  assert.match(committed, /^# aaagent: changes committed by 001-health-endpoint\n\n/);
  assert.match(committed, /\+print\('ok'\)/);

  const uncommitted = await provider.provideTextDocumentContent(uri(""));
  assert.match(uncommitted,
    /^# aaagent: uncommitted changes for 001-health-endpoint \(since the task started\)\n\n/);

  const failed = new DiffProvider({ diff: async () => { throw new Error("boom"); } });
  assert.match(await failed.provideTextDocumentContent(uri("abc123")),
    /^Could not load the changes for 001-health-endpoint:\nboom$/);
});

test("a quiet worker's warning icon reaches the Workers tree", () => {
  const { WorkersProvider } = require("../src/tree");
  const w = { name: "worker1", model: "opencode-go/deepseek-v4.1-flash", state: "running",
    job: { task: "052-live-activity", phase: "implement", round: 1 }, queued: 0,
    activity: { task_title: "live activity", phase: "implement", round: 1, started: 0,
      elapsed: 200, quiet: 200, steps: 3, tokens: { input: 100, output: 10 },
      last_action: "edit lib/foo.py", max_rounds: 3 } };
  const tree = new WorkersProvider({ data: { workers: [w] } });
  const children = tree.getChildren().filter((n) => n.kind !== "sandbox");
  assert.strictEqual(children.length, 1, "a running worker still has no children");
  const item = tree.getTreeItem(children[0]);
  assert.strictEqual(item.iconPath.id, "warning");
  assert.strictEqual(item.iconPath.color.id, "problemsWarningIcon.foreground");
  assert.match(item.description, /quiet 3m$/);
  assert.match(item.tooltip, /last: edit lib\/foo\.py \(3m20s ago\)/);
});
