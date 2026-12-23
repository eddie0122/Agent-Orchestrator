"use strict";
// The chat and worker terminals. Each runs `aaagent` directly (no shell), so nothing needs quoting.

const vscode = require("vscode");
const { launcher } = require("./cli");
const model = require("./model");

const CHAT_NAME = "aaagent: chat";
const REVIEWER = "reviewer";
const workerName = (name) => `aaagent: ${name}`;

// Terminals we disposed ourselves. VSCode can keep a disposed terminal in `window.terminals`
// for a moment, so a "new chat" must not mistake it for the open one.
const closing = new WeakSet();

function findTerminal(name) {
  return vscode.window.terminals.find((t) => t.name === name && t.exitStatus === undefined && !closing.has(t));
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

class Terminals {
  constructor(cli, store) {
    this.cli = cli;
    this.store = store;
  }

  chat() {
    return findTerminal(CHAT_NAME);
  }

  workerTerminal(name) {
    return findTerminal(workerName(name));
  }

  env(project) {
    // With `terminal.integrated.inheritEnv` off, VSCode gives terminals a bare macOS GUI
    // PATH; passing the extension host's PATH keeps `aaagent` (and Python 3.11+) runnable.
    const env = { AAAGENT_PROJECT: project };
    if (process.env.PATH) env.PATH = process.env.PATH;
    return env;
  }

  /**
   * The chat's own env: `AAAGENT_VSCODE` tells the UserPromptSubmit hook
   * (`claude/hooks/local_images.py`) that the extension can copy the user's images here.
   * Workers do not get it; only the chat can ask for a file.
   */
  chatEnv(project) {
    return { ...this.env(project), AAAGENT_VSCODE: "1" };
  }

  /**
   * One terminal per worker, side by side in the panel. Workers are daemons started by
   * `aaagent workers start`, so closing a terminal or VSCode cannot kill them or their
   * jobs; each terminal only follows the daemon's log. The reviewer is a role of its own:
   * it gets the same terminal when a model reviews, and its terminal closes when the
   * planner reviews again.
   */
  async ensureWorkers(project, { reveal = false } = {}) {
    const bin = this.cli.require();
    const l = launcher(bin);
    const data = this.store.data || {};
    const workers = data.workers || [];
    const review = data.review;
    const reviewerRuns = !!review && !review.planner_reviews;
    if (!reviewerRuns) this.disposeWorkerTerminal(REVIEWER);
    const entries = reviewerRuns ? [...workers, { ...review, name: REVIEWER }] : workers;
    const names = entries.map((w) => w.name);
    if (names.length) {
      try {
        await this.cli.exec(project, ["workers", "start", ...names]);
      } catch (err) {
        // A stale store entry must not prevent the chat from opening: the log terminals
        // still work, and they show whatever the daemon reported.
        vscode.window.showWarningMessage(`aaagent: workers start failed: ${err.message}`);
      }
    }
    let parent = null;
    for (const w of entries) {
      const existing = this.workerTerminal(w.name);
      if (existing) {
        parent = parent || existing;
        continue;
      }
      const options = {
        name: workerName(w.name),
        shellPath: l.file,
        shellArgs: [...l.args, "logs", "-f", "-n", "40", w.name],
        cwd: project,
        env: this.env(project),
        iconPath: new vscode.ThemeIcon("server-process"),
        isTransient: false,
        location: parent ? { parentTerminal: parent } : vscode.TerminalLocation.Panel,
      };
      const term = vscode.window.createTerminal(options);
      parent = parent || term;
    }
    if (reveal && parent) parent.show(true);
    return parent;
  }

  /**
   * Open (or show) the chat. A first prompt is passed as an argument, which is reliable at startup.
   * resume: reopen this project's last aaagent chat (`aaagent start --continue`).
   * session: reopen one known session instead (`aaagent start --session <id>`).
   */
  async startChat(project, firstPrompt, { resume = false, session = null } = {}) {
    const existing = this.chat();
    if (existing) {
      existing.show(false);
      if (firstPrompt) await this.send(firstPrompt, { submit: true });
      return existing;
    }
    const bin = this.cli.require();
    const l = launcher(bin);
    await this.ensureWorkers(project);
    const where = vscode.workspace.getConfiguration("aaagent").get("chatLocation", "editor");
    const args = ["start", "--no-workers"];
    if (session) args.push("--session", session);
    else if (resume) args.push("--continue");
    if (firstPrompt) args.push(firstPrompt);
    const term = vscode.window.createTerminal({
      name: CHAT_NAME,
      shellPath: l.file,
      shellArgs: [...l.args, ...args],
      cwd: project,
      env: this.chatEnv(project),
      iconPath: new vscode.ThemeIcon("hubot"),
      location: where === "panel"
        ? vscode.TerminalLocation.Panel
        : { viewColumn: vscode.ViewColumn.Active, preserveFocus: false },
    });
    term.show(false);
    return term;
  }

  /** Close the chat, if one is open. True when a chat was closed. */
  async closeChat() {
    const existing = this.chat();
    if (!existing) return false;
    closing.add(existing);
    existing.dispose();
    const deadline = Date.now() + 3000;
    while (Date.now() < deadline) {
      if (existing.exitStatus !== undefined) break;
      if (!vscode.window.terminals.includes(existing)) break;
      await sleep(100);
    }
    return true;
  }

  /** Close the chat and every worker/reviewer terminal (after `aaagent kill`). Returns how many closed. */
  async closeAll() {
    let closed = 0;
    if (await this.closeChat()) closed += 1;
    for (const t of [...vscode.window.terminals]) {
      if (t.name === CHAT_NAME || !t.name.startsWith("aaagent: ")) continue;
      if (t.exitStatus !== undefined || closing.has(t)) continue;
      closing.add(t);
      t.dispose();
      closed += 1;
    }
    return closed;
  }

  /** Close the current chat and open a fresh one (a running worker job keeps going). */
  async newChat(project, firstPrompt) {
    await this.closeChat();
    return this.startChat(project, firstPrompt);
  }

  /** Close the current chat and reopen the session `sessionId` (a running job keeps going). */
  async openSession(project, sessionId) {
    await this.closeChat();
    return this.startChat(project, undefined, { session: sessionId });
  }

  /** Type text into the running chat. Multi-line text arrives as one paste. */
  async send(text, { submit }) {
    const term = this.chat();
    if (!term) return false;
    term.show(false);
    term.sendText(model.bracketedPaste(text), false);
    if (submit) {
      await sleep(150);
      term.sendText("\r", false);
    }
    return true;
  }

  async showWorker(project, name) {
    const existing = this.workerTerminal(name);
    if (existing) {
      existing.show(false);
      return existing;
    }
    const parent = await this.ensureWorkers(project);
    const term = this.workerTerminal(name) || parent;
    if (term) term.show(false);
    return term;
  }

  disposeWorkerTerminal(name) {
    const t = this.workerTerminal(name);
    if (t) t.dispose();
  }
}

module.exports = { Terminals, CHAT_NAME, workerName };
