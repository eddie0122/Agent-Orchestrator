"use strict";
// aaagent for VSCode: sidebar with workers and tasks, chat and worker terminals, status bar.

const fs = require("fs");
const os = require("os");
const path = require("path");
const vscode = require("vscode");

const { AttachPanel } = require("./src/attach");
const { Cli, cmdCommandLine, launcher } = require("./src/cli");
const { DiffProvider, SCHEME } = require("./src/diff");
const { LocalFetcher } = require("./src/fetch");
const model = require("./src/model");
const { Terminals } = require("./src/terminals");
const { SessionsProvider, TasksProvider, WorkersProvider, PlannerProvider, ReviewerProvider } = require("./src/tree");

const STATE_MESSAGES = {
  noFolder: "Open a folder to use aaagent.",
  noCli: "The aaagent command was not found. Run install.sh (macOS/Linux) or install.ps1 (Windows) in the aaagent folder, or set aaagent.path.",
  noRepo: "This folder is not a git repository.",
  error: "aaagent status failed.",
};

function activate(context) {
  const config = () => vscode.workspace.getConfiguration("aaagent");
  const cli = new Cli(() => config().get("path", ""));
  const store = { data: null, error: null, state: "loading" };
  const planner = new PlannerProvider(store);
  const reviewer = new ReviewerProvider(store);
  const workers = new WorkersProvider(store);
  const tasks = new TasksProvider(store);
  const terminals = new Terminals(cli, store);
  const diffs = new DiffProvider(cli);
  const sub = (d) => context.subscriptions.push(d);

  // The chat terminal is open and this is the session it started.
  const isOpen = (session) => !!terminals.chat() && !!session.current;
  const sessions = new SessionsProvider(store, { isOpen, tasks });

  const plannerView = vscode.window.createTreeView("aaagent.planner", { treeDataProvider: planner });
  const reviewerView = vscode.window.createTreeView("aaagent.reviewer", { treeDataProvider: reviewer });
  const workersView = vscode.window.createTreeView("aaagent.workers", { treeDataProvider: workers });
  const sessionsView = vscode.window.createTreeView("aaagent.sessions", { treeDataProvider: sessions, showCollapseAll: true });
  const tasksView = vscode.window.createTreeView("aaagent.tasks", { treeDataProvider: tasks, showCollapseAll: true });
  sub(plannerView);
  sub(reviewerView);
  sub(workersView);
  sub(sessionsView);
  sub(tasksView);
  sub(vscode.workspace.registerTextDocumentContentProvider(SCHEME, diffs));

  const statusItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 50);
  statusItem.command = "workbench.view.extension.aaagent";
  sub(statusItem);

  // -- project + refresh ------------------------------------------------------

  function currentFolder() {
    const folders = vscode.workspace.workspaceFolders || [];
    if (!folders.length) return null;
    const editor = vscode.window.activeTextEditor;
    if (editor && editor.document.uri.scheme === "file") {
      const f = vscode.workspace.getWorkspaceFolder(editor.document.uri);
      if (f) return f.uri.fsPath;
    }
    return folders[0].uri.fsPath;
  }

  let watcher = null;
  let fetchWatcher = null;
  let newChatWatcher = null;
  let fetcher = null;
  let watchedProject = null;
  function watch(project) {
    if (model.samePath(project, watchedProject)) return;
    if (watcher) watcher.dispose();
    if (fetchWatcher) fetchWatcher.dispose();
    if (newChatWatcher) newChatWatcher.dispose();
    watchedProject = project;
    watcher = vscode.workspace.createFileSystemWatcher(new vscode.RelativePattern(vscode.Uri.file(project), ".aaagent/**"));
    watcher.onDidCreate(scheduleRefresh);
    watcher.onDidChange(scheduleRefresh);
    watcher.onDidDelete(scheduleRefresh);
    watchFetches(project);
    watchNewChat(project);
  }
  sub({
    dispose: () => {
      if (watcher) watcher.dispose();
      if (fetchWatcher) fetchWatcher.dispose();
      if (newChatWatcher) newChatWatcher.dispose();
    },
  });

  // The chat's Stop hook asks for a new chat after `aaagent pr` (git mode `pr-auto`).
  function watchNewChat(project) {
    newChatWatcher = vscode.workspace.createFileSystemWatcher(
      new vscode.RelativePattern(vscode.Uri.file(project), ".aaagent/new-chat.json"));
    newChatWatcher.onDidCreate(() => handleNewChat(project));
    newChatWatcher.onDidChange(() => handleNewChat(project));
    // A request written while the extension was not watching still gets its chat.
    handleNewChat(project);
  }

  let newChatBusy = false;
  let newChatAgain = false;
  async function handleNewChat(project) {
    if (newChatBusy) {
      newChatAgain = true; // an event that arrives during a restart must not be stranded
      return;
    }
    newChatBusy = true;
    try {
      const file = path.join(project, ".aaagent", "new-chat.json");
      let text;
      try {
        text = await fs.promises.readFile(file, "utf8");
      } catch (err) {
        return; // nothing to do, unless the file is there but cannot be read
      }
      // Delete before acting, so a failure can never restart the chat a second time.
      await fs.promises.unlink(file).catch(() => undefined);
      let data;
      try {
        data = JSON.parse(text);
      } catch (err) {
        return; // a broken marker is dropped and ignored
      }
      if (!data || typeof data !== "object") return;
      const prompt = typeof data.prompt === "string" && data.prompt.trim() ? data.prompt : undefined;
      try {
        await terminals.newChat(project, prompt);
      } catch (err) {
        vscode.window.showErrorMessage(`aaagent: ${err.message}`);
        return;
      }
      vscode.window.showInformationMessage(data.pr_url
        ? "aaagent: the request's pull request is open; started a new chat"
        : "aaagent: the branch is finished; started a new chat");
    } finally {
      newChatBusy = false;
      if (newChatAgain) {
        // A marker written while the chat was being replaced: look once more.
        newChatAgain = false;
        await handleNewChat(project);
      }
    }
  }

  // The chat hook asks us to copy a file that a prompt mentions from the user's computer.
  function watchFetches(project) {
    const local = new LocalFetcher({
      project,
      onSaved: (rel) => vscode.window.setStatusBarMessage(
        `aaagent: copied ${path.basename(rel)} from your computer`, 8000),
      onFailed: (from, message) => vscode.window.showWarningMessage(
        `aaagent could not copy ${path.basename(model.localUriPath(from))} from your computer: ${message}`,
        ...(model.isImagePath(from) ? ["Attach Image…"] : []))
        .then((pick) => { if (pick) vscode.commands.executeCommand("aaagent.attachImage"); }),
    });
    fetcher = local;
    fetchWatcher = vscode.workspace.createFileSystemWatcher(
      new vscode.RelativePattern(vscode.Uri.file(project), ".aaagent/fetch/*.request.json"));
    fetchWatcher.onDidCreate((uri) => local.handle(uri.fsPath));
    local.scan();
  }

  function notify(events) {
    const level = config().get("notifications", "all");
    if (level === "off") return;
    for (const ev of events) {
      if (ev.level === "status") {
        if (level === "all") vscode.window.setStatusBarMessage(ev.message, 8000);
      } else if (ev.level === "warning") {
        vscode.window.showWarningMessage(ev.message, "Open Chat").then((pick) => {
          if (pick) vscode.commands.executeCommand("aaagent.openChat");
        });
      } else {
        vscode.window.showInformationMessage(ev.message, "Show Changes").then((pick) => {
          const t = store.data && store.data.tasks.find((x) => x.id === ev.task);
          if (pick && t) vscode.commands.executeCommand("aaagent.showDiff", { type: "task", task: t });
        });
      }
    }
  }

  function render() {
    planner.refresh();
    reviewer.refresh();
    workers.refresh();
    sessions.refresh();
    tasks.refresh();
    workersView.description = model.workersDescription(store.data);
    sessionsView.description = terminals.chat() ? "open" : undefined;
    vscode.commands.executeCommand("setContext", "aaagent.reviewerIsModel", !model.plannerReviews(store.data));
    const sb = model.statusBar(store.data);
    statusItem.text = sb.text;
    statusItem.tooltip = store.data ? sb.tooltip : (STATE_MESSAGES[store.state] || sb.tooltip);
    statusItem.show();
    const needs = store.data ? store.data.tasks.filter((t) => t.attention && !model.isFinal(t)).length : 0;
    tasksView.badge = needs ? { value: needs, tooltip: `${needs} task(s) need you` } : undefined;
    tasksView.message = store.state === "error" && store.error
      ? `aaagent status failed: ${model.short(store.error.message, 200)}`
      : undefined;
  }

  // One refresh at a time; a request during a refresh queues exactly one more, and every
  // caller's promise settles after the data it asked for is loaded.
  let running = null;
  let queued = null;
  function refresh() {
    if (!running) {
      running = load().finally(() => { running = null; });
      return running;
    }
    if (!queued) queued = running.then(() => { queued = null; return refresh(); });
    return queued;
  }

  async function load() {
    {
      const folder = currentFolder();
      let state;
      if (!folder) {
        store.data = null;
        state = "noFolder";
      } else {
        try {
          const data = await cli.status(folder);
          const prev = store.data && model.samePath(store.data.project, data.project) ? store.data : null;
          store.data = data;
          store.error = null;
          state = "ready";
          watch(data.project);
          notify(model.transitions(prev, data));
        } catch (err) {
          store.data = null;
          store.error = err;
          state = err.kind === "notFound" ? "noCli" : err.kind === "noRepo" ? "noRepo" : "error";
        }
      }
      store.state = state;
      await vscode.commands.executeCommand("setContext", "aaagent.state", state);
      render();
      // File watchers drop events under load: the poll and the `.aaagent/**` refresh also look
      // for image requests still waiting for an answer. `LocalFetcher` skips handled ones.
      if (fetcher) fetcher.scan();
    }
  }

  let debounce = null;
  function scheduleRefresh() {
    if (disposed) return;
    clearTimeout(debounce);
    debounce = setTimeout(refresh, 300);
  }

  let pollTimer = null;
  let disposed = false;
  function poll() {
    if (disposed) return;
    const fast = model.isBusy(store.data);
    pollTimer = setTimeout(async () => {
      await refresh();
      poll();
    }, fast ? 3000 : 15000);
  }
  sub({ dispose: () => { disposed = true; clearTimeout(pollTimer); clearTimeout(debounce); } });

  sub(vscode.workspace.onDidChangeWorkspaceFolders(scheduleRefresh));
  sub(vscode.window.onDidChangeActiveTextEditor(() => {
    if (store.data && currentFolder() && !model.pathWithin(currentFolder(), store.data.project)) scheduleRefresh();
  }));
  sub(vscode.workspace.onDidChangeConfiguration((e) => {
    if (e.affectsConfiguration("aaagent")) scheduleRefresh();
  }));

  // -- helpers for commands ---------------------------------------------------

  function project() {
    if (store.data) return store.data.project;
    vscode.window.showErrorMessage(STATE_MESSAGES[store.state] || "aaagent is not ready yet.");
    return null;
  }

  async function pickTask(filter, placeHolder) {
    const list = ((store.data && store.data.tasks) || []).filter(filter).sort((a, b) => b.number - a.number);
    if (!list.length) {
      vscode.window.showInformationMessage("aaagent: no matching tasks.");
      return null;
    }
    const pick = await vscode.window.showQuickPick(
      list.map((t) => ({ label: model.taskItem(t).label, description: model.taskSummary(t), task: t })),
      { placeHolder });
    return pick ? pick.task : null;
  }

  async function pickWorker(placeHolder) {
    const list = (store.data && store.data.workers) || [];
    const pick = await vscode.window.showQuickPick(
      list.map((w) => ({ label: w.name, description: model.workerItem(w).description, worker: w })),
      { placeHolder });
    return pick ? pick.worker : null;
  }

  const taskOf = (node) => (node && node.task) || null;
  const workerOf = (node) => (node && node.name ? node : null);

  /** The session the open chat is running, if a chat is open. */
  function openSessionId() {
    return terminals.chat() && store.data ? store.data.current_session || null : null;
  }

  /** Quick-pick a session that can be reopened, leaving out the one the chat already runs. */
  async function pickSession(placeHolder) {
    const choices = model.sessionChoices((store.data && store.data.sessions) || [], openSessionId());
    if (!choices.length) {
      vscode.window.showInformationMessage("aaagent: no earlier session to restore.");
      return null;
    }
    const pick = await vscode.window.showQuickPick(choices, { placeHolder, matchOnDescription: true });
    return pick ? pick.session : null;
  }

  /** Close the chat and reopen `s`, after a warning when a worker is still busy. */
  async function restoreSession(p, s) {
    if (!s.available) {
      vscode.window.showWarningMessage("this session's conversation is gone and cannot be reopened");
      return;
    }
    if (terminals.chat() && model.isBusy(store.data)) {
      const ok = await vscode.window.showWarningMessage(
        "Switch to this session? The current chat closes.",
        {
          modal: true,
          detail: "Workers and running dispatches keep going in the background, and the new chat lists the unfinished task so Opus can pick it up.",
        },
        "Switch");
      if (ok !== "Switch") return;
    }
    await terminals.openSession(p, s.id);
  }

  /** Type `text` into the chat's input, starting a chat first if there is none. */
  async function sendToChat(p, text) {
    if (!terminals.chat()) {
      await terminals.startChat(p);
      await new Promise((r) => setTimeout(r, 5000));
    }
    await terminals.send(text, { submit: false });
  }

  /**
   * Pick a model for the planner or a worker (from a list or typed) and save it
   * user-wide or for this project. `node` is a worker tree item, which skips the
   * target step.
   */
  async function selectModel(node) {
    const p = project();
    if (!p) return;
    let info;
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Window, title: "aaagent: loading models…" },
      async () => { info = JSON.parse(await cli.exec(p, ["model", "--json"], { timeout: 70000 })); });
    let target = node && node.name;
    if (!target) {
      const pick = await vscode.window.showQuickPick(model.modelTargets(info), { placeHolder: "Change which model?" });
      if (!pick) return;
      target = pick.target;
    }
    const current = target === "planner"
      ? (info.planner || {}).model
      : target === "reviewer" ? (info.reviewer || {}).model
        : ((info.workers || {})[target] || {}).model;
    const choice = await vscode.window.showQuickPick(model.modelChoices(info, target), {
      placeHolder: `Model for ${target} (current: ${current})`,
      matchOnDescription: true,
    });
    if (!choice) return;
    let chosen;
    if (choice.typed) {
      const answer = await vscode.window.showInputBox({
        prompt: target === "planner" ? "Model name" : "Model name (opencode id like opencode-go/kimi-k3, Claude model like sonnet, or Antigravity id like antigravity/gemini-4-neon-high)",
        value: current,
        ignoreFocusOut: true,
      });
      chosen = (answer || "").trim();
      if (!chosen || chosen === current) return;
    } else {
      chosen = choice.model;
    }
    if (!chosen) return;
    const scope = await vscode.window.showQuickPick([
      { label: "All projects", description: "~/.config/aaagent/config.toml", project: false },
      { label: "This project only", description: ".aaagent/config.toml", project: true },
    ], { placeHolder: "Save where?" });
    if (!scope) return;
    const out = await cli.exec(p, ["model", target, chosen, ...(scope.project ? ["--project"] : [])]);
    let text = model.short(out, 300);
    // `/model` is a Claude Code chat command, and a running chat cannot switch backends:
    // only offer it when the old and new planner models both run on Claude Code.
    const claudeModel = (model) => !String(model || "").includes("/");
    const canApply = target === "planner" && terminals.chat()
      && claudeModel(current) && claudeModel(chosen);
    if (target === "planner" && !out.includes("next chat")) {
      text += " Applies when the next chat starts.";
    }
    const notable = out.split("\n").some((line) => /^(warning|note):/.test(line.trim()));
    const buttons = canApply ? ["Apply to Current Chat"] : [];
    const answer = notable
      ? await vscode.window.showWarningMessage(text, ...buttons)
      : await vscode.window.showInformationMessage(text, ...buttons);
    if (answer === "Apply to Current Chat") await terminals.send(`/model ${chosen}`, { submit: true });
  }

  /**
   * Pick a thinking level for the planner or a worker and save it user-wide or for this
   * project. `node` is a worker tree item, which skips the target step.
   */
  async function selectThinking(node) {
    const p = project();
    if (!p) return;
    let info;
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Window, title: "aaagent: loading thinking levels…" },
      async () => { info = JSON.parse(await cli.exec(p, ["thinking", "--json"], { timeout: 70000 })); });
    let target = node && node.name;
    if (!target) {
      const pick = await vscode.window.showQuickPick(model.thinkingTargets(info),
        { placeHolder: "Change the thinking level of what?" });
      if (!pick) return;
      target = pick.target;
    }
    const entry = target === "planner"
      ? (info.planner || {})
      : target === "reviewer" ? (info.reviewer || {}) : ((info.workers || {})[target] || {});
    const current = entry.thinking || "default";
    const choice = await vscode.window.showQuickPick(model.thinkingChoices(info, target), {
      placeHolder: `Thinking level for ${target} (current: ${current})`,
      matchOnDescription: true,
    });
    if (!choice) return;
    const scope = await vscode.window.showQuickPick([
      { label: "All projects", description: "~/.config/aaagent/config.toml", project: false },
      { label: "This project only", description: ".aaagent/config.toml", project: true },
    ], { placeHolder: "Save where?" });
    if (!scope) return;
    const out = await cli.exec(p, ["thinking", target, choice.level, ...(scope.project ? ["--project"] : [])]);
    const text = model.short(out, 300);
    const notable = out.split("\n").some((line) => /^(warning|note):/.test(line.trim()));
    if (notable) await vscode.window.showWarningMessage(text);
    else await vscode.window.showInformationMessage(text);
  }

  /**
   * Pick who reviews each round: the planner (the chat), or any Claude/opencode model,
   * saved user-wide or for this project.
   */
  async function selectReviewer() {
    const p = project();
    if (!p) return;
    let info;
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Window, title: "aaagent: loading models…" },
      async () => { info = JSON.parse(await cli.exec(p, ["model", "--json"], { timeout: 70000 })); });
    const current = (info.reviewer || {}).model || "planner";
    const choice = await vscode.window.showQuickPick(model.reviewerChoices(info), {
      placeHolder: "Who reviews each round?",
      matchOnDescription: true,
    });
    if (!choice) return;
    let chosen;
    if (choice.typed) {
      const answer = await vscode.window.showInputBox({
        prompt: "Reviewer model: a Claude model like sonnet, an opencode id like opencode-go/glm-5.3-flash, or an Antigravity id like antigravity/gemini-4-neon-high",
        value: current === "planner" ? "" : current,
        ignoreFocusOut: true,
      });
      chosen = (answer || "").trim();
      if (!chosen || chosen === current) return;
    } else {
      chosen = choice.reviewer;
    }
    if (!chosen || chosen === current) return;
    const scope = await vscode.window.showQuickPick([
      { label: "All projects", description: "~/.config/aaagent/config.toml", project: false },
      { label: "This project only", description: ".aaagent/config.toml", project: true },
    ], { placeHolder: "Save where?" });
    if (!scope) return;
    const out = await cli.exec(p, ["model", "reviewer", chosen, ...(scope.project ? ["--project"] : [])]);
    const text = model.short(out, 300);
    const notable = out.split("\n").some((line) => /^(warning|note):/.test(line.trim()));
    if (notable) await vscode.window.showWarningMessage(text);
    else await vscode.window.showInformationMessage(text);
    await refresh();
    await terminals.ensureWorkers(p);
  }

  /**
   * Where tasks commit: the checked-out branch, one branch per chat session (with or without
   * a pull request), or No Git (aaagent keeps its own history). Refusals, such as switching
   * to No Git while tasks are active, come back as `aaagent branch-mode`'s error.
   */
  async function selectBranchMode() {
    const p = project();
    if (!p) return;
    const current = (store.data && store.data.git && store.data.git.mode) || "current";
    const choice = await vscode.window.showQuickPick(model.branchModeChoices(current), {
      placeHolder: "Where do tasks commit? (or No Git)",
      matchOnDescription: true,
    });
    if (!choice || choice.mode === current) return;
    const out = await cli.exec(p, ["branch-mode", choice.mode]);
    const text = model.short(out, 300);
    const notable = out.split("\n").some((line) => /^(warning|note):/.test(line.trim()));
    if (notable) await vscode.window.showWarningMessage(text);
    else await vscode.window.showInformationMessage(text);
    await refresh();
  }

  /** How many implement/fix rounds a task gets before aaagent stops and asks the user. */
  async function selectReviewRounds() {
    const p = project();
    if (!p) return;
    const current = ((store.data && store.data.flow) || {}).max_review_rounds || 3;
    const choice = await vscode.window.showQuickPick(model.reviewRoundsChoices(current), {
      placeHolder: "Max review rounds per task (aaagent asks you after that many rounds without approval)",
      matchOnDescription: true,
    });
    if (!choice) return;
    let n;
    if (choice.custom) {
      const answer = await vscode.window.showInputBox({
        prompt: "Max review rounds (1–50)",
        value: String(current),
        validateInput: (t) => model.parseReviewRounds(t) ? null : "Enter a whole number from 1 to 50",
        ignoreFocusOut: true,
      });
      n = model.parseReviewRounds(answer);
      if (!n) return;
    } else {
      n = choice.value;
    }
    const scope = await vscode.window.showQuickPick([
      { label: "All projects", description: "~/.config/aaagent/config.toml", project: false },
      { label: "This project only", description: ".aaagent/config.toml", project: true },
    ], { placeHolder: "Save where?" });
    if (!scope) return;
    const out = await cli.exec(p, ["review-rounds", String(n), ...(scope.project ? ["--project"] : [])]);
    const text = model.short(out, 300);
    const notable = out.split("\n").some((line) => /^(warning|note):/.test(line.trim()));
    if (notable) await vscode.window.showWarningMessage(text);
    else await vscode.window.showInformationMessage(text);
    await refresh();
  }

  /** Whether worker and reviewer jobs run in an OS sandbox (bubblewrap, or Claude Code's own sandbox). */
  async function selectSandbox() {
    const p = project();
    if (!p) return;
    const current = ((store.data && store.data.sandbox) || {}).mode || "off";
    const choice = await vscode.window.showQuickPick(model.sandboxChoices(current), {
      placeHolder: "OS sandbox for worker and reviewer jobs (applies from each one's next job)",
      matchOnDescription: true,
    });
    if (!choice) return;
    const scope = await vscode.window.showQuickPick([
      { label: "All projects", description: "~/.config/aaagent/config.toml", project: false },
      { label: "This project only", description: ".aaagent/config.toml", project: true },
    ], { placeHolder: "Save where?" });
    if (!scope) return;
    const out = await cli.exec(p, ["sandbox", choice.value, ...(scope.project ? ["--project"] : [])]);
    const text = model.short(out, 300);
    const notable = out.split("\n").some((line) => /^(warning|note):/.test(line.trim()));
    if (notable) await vscode.window.showWarningMessage(text);
    else await vscode.window.showInformationMessage(text);
    await refresh();
  }

  function command(id, fn) {
    sub(vscode.commands.registerCommand(id, async (...args) => {
      try {
        await fn(...args);
      } catch (err) {
        vscode.window.showErrorMessage(`aaagent: ${err.message}`);
      } finally {
        scheduleRefresh();
      }
    }));
  }

  // -- commands -----------------------------------------------------------------

  command("aaagent.refresh", () => refresh());

  command("aaagent.newChat", async () => {
    const p = project();
    if (!p) return;
    if (terminals.chat() && model.isBusy(store.data)) {
      const ok = await vscode.window.showWarningMessage(
        "Start a new chat? The current chat closes.",
        {
          modal: true,
          detail: "Workers and running dispatches keep going in the background, and the new chat lists the unfinished task so Opus can pick it up.",
        },
        "New Chat");
      if (ok !== "New Chat") return;
    }
    await terminals.newChat(p);
  });

  command("aaagent.openChat", async () => {
    const p = project();
    if (p) await terminals.startChat(p);
  });

  command("aaagent.changePlannerModel", () => selectModel({ name: "planner" }));

  command("aaagent.changePlannerThinking", () => selectThinking({ name: "planner" }));

  command("aaagent.selectModel", (node) => selectModel(node));

  command("aaagent.changeWorkerModel", async (node) => {
    const w = workerOf(node) || await pickWorker("Change the model of which worker?");
    if (w) await selectModel(w);
  });

  command("aaagent.selectThinking", (node) => selectThinking(node));

  command("aaagent.selectReviewer", () => selectReviewer());

  command("aaagent.selectReviewRounds", () => selectReviewRounds());

  command("aaagent.selectSandbox", () => selectSandbox());

  command("aaagent.selectBranchMode", () => selectBranchMode());

  command("aaagent.changeReviewerThinking", async () => {
    if (model.plannerReviews(store.data)) {
      vscode.window.showInformationMessage(
        "The planner reviews in the chat; change the planner's thinking level instead.");
      return;
    }
    await selectThinking({ name: "reviewer" });
  });

  command("aaagent.showReviewer", async () => {
    const p = project();
    if (!p) return;
    if (model.plannerReviews(store.data)) {
      vscode.window.showInformationMessage("The planner reviews in the chat; there is no reviewer output.");
      return;
    }
    await terminals.showWorker(p, "reviewer");
  });

  command("aaagent.stopReviewer", async () => {
    const p = project();
    if (!p) return;
    const review = (store.data && store.data.review) || {};
    if (review.state === "running") {
      const ok = await vscode.window.showWarningMessage(
        "The reviewer is in the middle of a review. Stop it anyway?",
        { modal: true, detail: "The review job fails and the round goes back to the planner." }, "Stop");
      if (ok !== "Stop") return;
    }
    await cli.exec(p, ["stop", "reviewer"]);
  });

  command("aaagent.changeWorkerThinking", async (node) => {
    const w = workerOf(node) || await pickWorker("Change the thinking level of which worker?");
    if (w) await selectThinking(w);
  });

  command("aaagent.resumeChat", async () => {
    const p = project();
    if (!p) return;
    const s = await pickSession("Restore which session?");
    if (s) await restoreSession(p, s);
  });

  command("aaagent.openSession", async (node) => {
    const p = project();
    if (!p) return;
    const s = (node && node.session) || await pickSession("Open which session?");
    if (!s) return;
    if (isOpen(s)) {
      const chat = terminals.chat();
      if (chat) chat.show(false);
      return;
    }
    await restoreSession(p, s);
  });

  command("aaagent.deleteSession", async (node) => {
    const s = node && node.session;
    const p = project();
    if (!s || !p) return;
    if (openSessionId() === s.id) {
      vscode.window.showInformationMessage(
        "aaagent: this session is the open chat. Close the chat or start a new session first.");
      return;
    }
    const ok = await vscode.window.showWarningMessage(
      `Delete session "${model.short(s.title || "(no messages yet)", 60)}"?`,
      {
        modal: true,
        detail: "Its conversation is deleted and cannot be restored. The tasks it created stay.",
      },
      "Delete");
    if (ok !== "Delete") return;
    const out = await cli.exec(p, ["sessions", "delete", s.id, "--force"]);
    vscode.window.showInformationMessage(`aaagent: ${model.short(out, 200)}`);
  });

  command("aaagent.ask", async () => {
    const p = project();
    if (!p) return;
    const text = await vscode.window.showInputBox({
      title: "Ask Opus",
      prompt: "Opus plans the change, a worker implements it, Opus reviews, a worker commits.",
      placeHolder: "e.g. add a /health endpoint with a test",
      ignoreFocusOut: true,
    });
    if (!text || !text.trim()) return;
    if (terminals.chat()) await terminals.send(text.trim(), { submit: true });
    else await terminals.startChat(p, text.trim());
  });

  command("aaagent.sendSelection", async () => {
    const p = project();
    const editor = vscode.window.activeTextEditor;
    if (!p || !editor) return;
    const rel = model.projectRelative(p, editor.document.uri.fsPath);
    if (rel === null) {
      vscode.window.showWarningMessage("aaagent: this file is outside the project.");
      return;
    }
    const sel = editor.selection;
    const ref = sel.isEmpty
      ? model.mention(rel)
      : model.mention(rel, sel.start.line + 1, sel.end.character === 0 && sel.end.line > sel.start.line ? sel.end.line : sel.end.line + 1);
    await sendToChat(p, ref);
  });

  command("aaagent.attachImage", async () => {
    const p = project();
    if (!p) return;
    AttachPanel.show(context, {
      project: p,
      onAttached: (rel) => sendToChat(p, model.mention(rel)),
    });
  });

  command("aaagent.attachFile", async (uri, uris) => {
    const p = project();
    if (!p) return;
    const list = Array.isArray(uris) && uris.length ? uris : uri ? [uri]
      : vscode.window.activeTextEditor ? [vscode.window.activeTextEditor.document.uri] : [];
    const refs = [];
    for (const u of list) {
      if (!u || u.scheme !== "file") continue;
      const rel = model.projectRelative(p, u.fsPath);
      if (rel === null) {
        vscode.window.showWarningMessage("aaagent: this file is outside the project.");
        continue;
      }
      const name = path.basename(u.fsPath);
      if (!model.isImagePath(u.fsPath)) {
        vscode.window.showWarningMessage(`aaagent: ${name} is not an image.`);
        continue;
      }
      let size;
      try {
        size = fs.statSync(u.fsPath).size;
      } catch (err) {
        vscode.window.showWarningMessage(`aaagent: ${name}: ${err.message}`);
        continue;
      }
      if (size > model.MAX_IMAGE_BYTES) {
        vscode.window.showWarningMessage(
          `aaagent: ${name} is ${(size / (1024 * 1024)).toFixed(1)} MB; the limit is ${model.MAX_IMAGE_BYTES / (1024 * 1024)} MB`);
        continue;
      }
      refs.push(model.mention(rel.split(path.sep).join("/")));
    }
    if (refs.length) await sendToChat(p, refs.join(""));
  });

  command("aaagent.showDiff", async (node) => {
    const p = project();
    if (!p) return;
    const task = taskOf(node) || await pickTask((t) => t.round > 0 || t.commit, "Show changes for which task?");
    if (!task) return;
    const uri = DiffProvider.uri(p, task);
    diffs.refresh(uri);
    const doc = await vscode.workspace.openTextDocument(uri);
    await vscode.languages.setTextDocumentLanguage(doc, "diff");
    await vscode.window.showTextDocument(doc, { preview: true });
  });

  command("aaagent.openTaskFolder", async (node) => {
    const task = taskOf(node) || await pickTask(() => true, "Reveal which task folder?");
    if (task) await vscode.commands.executeCommand("revealInExplorer", vscode.Uri.file(task.path));
  });

  command("aaagent.abandonTask", async (node) => {
    const p = project();
    if (!p) return;
    const task = taskOf(node) || await pickTask((t) => !model.isFinal(t), "Abandon which task?");
    if (!task) return;
    const ok = await vscode.window.showWarningMessage(
      `Abandon ${model.taskItem(task).label}?`,
      { modal: true, detail: "The task stops here. Its uncommitted changes stay in the working tree for you to keep or discard." },
      "Abandon");
    if (ok !== "Abandon") return;
    const out = await cli.exec(p, ["abandon", task.id]);
    vscode.window.showInformationMessage(model.short(out, 300));
  });

  command("aaagent.startWorkers", async () => {
    const p = project();
    if (p) await terminals.ensureWorkers(p, { reveal: true });
  });

  command("aaagent.addWorker", async () => {
    const p = project();
    if (!p) return;
    let info;
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Window, title: "aaagent: loading models…" },
      async () => { info = JSON.parse(await cli.exec(p, ["model", "--json"], { timeout: 70000 })); });
    const choice = await vscode.window.showQuickPick(model.addWorkerChoices(info), {
      placeHolder: "Model for the new worker",
      matchOnDescription: true,
    });
    if (!choice) return;
    let chosen;
    if (choice.typed) {
      const answer = await vscode.window.showInputBox({
        prompt: "Model for the new worker",
        ignoreFocusOut: true,
      });
      chosen = (answer || "").trim();
      if (!chosen) return;
    } else {
      chosen = choice.model;
    }
    const scope = await vscode.window.showQuickPick([
      { label: "All projects", description: "~/.config/aaagent/config.toml", project: false },
      { label: "This project only", description: ".aaagent/config.toml", project: true },
    ], { placeHolder: "Save where?" });
    if (!scope) return;
    const out = await cli.exec(p, ["workers", "add", chosen, ...(scope.project ? ["--project"] : [])]);
    vscode.window.showInformationMessage(model.short(out.split("\n")[0], 300));
    await refresh();
    await terminals.ensureWorkers(p);
  });

  command("aaagent.removeWorker", async (node) => {
    const p = project();
    if (!p) return;
    const w = workerOf(node) || await pickWorker("Remove which worker?");
    if (!w) return;
    const list = (store.data && store.data.workers) || [];
    if (list.length <= 1) {
      vscode.window.showInformationMessage("aaagent needs at least one worker.");
      return;
    }
    const ok = await vscode.window.showWarningMessage(
      `Remove ${w.name} (${w.model})?`,
      {
        modal: true,
        detail: "Its configuration is deleted and its terminal closes. Tasks it worked on keep their history.",
      },
      "Remove");
    if (ok !== "Remove") return;
    const out = await cli.exec(p, ["workers", "remove", w.name]);
    terminals.disposeWorkerTerminal(w.name);
    vscode.window.showInformationMessage(model.short(out, 300));
  });

  command("aaagent.setDefaultWorker", async (node) => {
    const p = project();
    if (!p) return;
    const w = workerOf(node) || await pickWorker("Use which worker as the default?");
    if (!w) return;
    const out = await cli.exec(p, ["workers", "default", w.name]);
    vscode.window.showInformationMessage(model.short(out, 300));
  });

  command("aaagent.showWorker", async (node) => {
    const p = project();
    if (!p) return;
    const w = workerOf(node) || await pickWorker("Show which worker?");
    if (w) await terminals.showWorker(p, w.name);
  });

  command("aaagent.stopWorker", async (node) => {
    const p = project();
    if (!p) return;
    const w = workerOf(node) || await pickWorker("Stop which worker?");
    if (!w) return;
    if (w.state === "running") {
      const ok = await vscode.window.showWarningMessage(
        `${w.name} is in the middle of a job. Stop it anyway?`,
        { modal: true, detail: "The job fails and aaagent hands it to the other worker." }, "Stop");
      if (ok !== "Stop") return;
    }
    await cli.exec(p, ["stop", w.name]);
  });

  command("aaagent.stopWorkers", async () => {
    const p = project();
    if (p) await cli.exec(p, ["stop"]);
  });

  command("aaagent.killAll", async () => {
    const p = project();
    if (!p) return;
    const ok = await vscode.window.showWarningMessage(
      "Kill every aaagent process in this project?",
      { modal: true, detail: "Stops the chat (planner), the workers, the reviewer, and every running job or dispatch. Running jobs fail; their tasks stay and can be dispatched again." },
      "Kill");
    if (ok !== "Kill") return;
    let out;
    try {
      out = await cli.exec(p, ["kill"], { timeout: 60000 });
    } finally {
      await terminals.closeAll();
    }
    const lines = out.trim().split("\n");
    vscode.window.showInformationMessage(`aaagent: ${lines[lines.length - 1]}`);
  });

  command("aaagent.doctor", async () => {
    const bin = cli.require();
    let shellPath = "/bin/sh";
    let shellArgs = ["-c", `"$0" doctor; printf '\\nPress Enter to close.'; read _`, bin];
    if (process.platform === "win32") {
      const l = launcher(bin);
      shellPath = process.env.ComSpec || "cmd.exe";
      shellArgs = `/d /k ${cmdCommandLine(l.file, [...l.args, "doctor"])}`;
    }
    const term = vscode.window.createTerminal({
      name: "aaagent: doctor", shellPath,
      shellArgs,
      cwd: currentFolder() || os.homedir(),
    });
    term.show();
  });

  command("aaagent.openConfig", async () => {
    const file = path.join(os.homedir(), ".config", "aaagent", "config.toml");
    if (!fs.existsSync(file)) {
      fs.mkdirSync(path.dirname(file), { recursive: true });
      fs.writeFileSync(file, "# aaagent user config. Every option and its default is in config.default.toml\n# in the aaagent folder.\n");
    }
    await vscode.window.showTextDocument(vscode.Uri.file(file));
  });

  refresh().then(poll);
  return { store, refresh, handleNewChat }; // exposed for tests
}

function deactivate() {}

module.exports = { activate, deactivate };
