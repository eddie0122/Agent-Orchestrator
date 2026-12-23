"use strict";
// Finds and runs the `aaagent` command.

const cp = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

class CliError extends Error {
  constructor(message, { code, stderr, kind } = {}) {
    super(message);
    this.code = code;
    this.stderr = stderr;
    this.kind = kind; // "notFound" | "noRepo" | "failed"
  }
}

function isExecutable(p, platform = process.platform) {
  try {
    if (platform === "win32") return fs.statSync(p).isFile();
    fs.accessSync(p, fs.constants.X_OK);
    return fs.statSync(p).isFile();
  } catch {
    return false;
  }
}

/** Resolve the aaagent binary: explicit setting, ~/.local/bin, then PATH. */
function findAaagent(configured, platform = process.platform) {
  const home = os.homedir();
  const name = platform === "win32" ? "aaagent.cmd" : "aaagent";
  if (configured) {
    const p = configured.startsWith("~") ? path.join(home, configured.slice(1)) : configured;
    if (isExecutable(p, platform)) return p;
    if (platform === "win32" && !/\.cmd$/i.test(p) && isExecutable(p + ".cmd", platform)) return p + ".cmd";
    return null;
  }
  const local = path.join(home, ".local", "bin", name);
  if (isExecutable(local, platform)) return local;
  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    if (dir && isExecutable(path.join(dir, name), platform)) return path.join(dir, name);
  }
  return null;
}

/**
 * How to start `bin` without a shell. On Windows a `.cmd` is a two-line launcher that
 * names python and the `bin/aaagent` script; Node cannot execFile a `.cmd` itself, and
 * cmd.exe would mangle prompts, so start Python directly.
 */
function launcher(bin, platform = process.platform) {
  if (platform !== "win32") return { file: bin, args: [] };
  if (/\.cmd$/i.test(bin)) {
    let text;
    try {
      text = fs.readFileSync(bin, "utf8");
    } catch (err) {
      throw new CliError(`could not read ${bin}; run install.ps1 again`, { kind: "notFound" });
    }
    const match = text.match(/^"([^"]+)"\s+-X\s+utf8\s+"([^"]+)"\s+%\*\s*$/m);
    if (!match) {
      throw new CliError(`${bin} is not an aaagent launcher; run install.ps1 again`, { kind: "notFound" });
    }
    return { file: match[1], args: ["-X", "utf8", match[2]] };
  }
  return { file: "python", args: ["-X", "utf8", bin] };
}

/** One command line for `cmd.exe /d /k`, keeping quotes around paths with spaces. */
function cmdCommandLine(file, args) {
  const quote = (s) => (/[\s"]/.test(String(s)) ? `"${String(s).replace(/"/g, '""')}"` : String(s));
  return `"${[file, ...args].map(quote).join(" ")}"`;
}

function cleanEnv() {
  const env = { ...process.env };
  delete env.AAAGENT_PROJECT; // let aaagent find the project from cwd
  return env;
}

function run(bin, args, cwd, { timeout = 20000 } = {}) {
  return new Promise((resolve, reject) => {
    let l;
    try {
      l = launcher(bin);
    } catch (err) {
      reject(err);
      return;
    }
    cp.execFile(l.file, [...l.args, ...args],
      { cwd, env: cleanEnv(), timeout, maxBuffer: 32 * 1024 * 1024, windowsHide: true },
      (err, stdout, stderr) => {
        if (err) {
          const msg = (stderr || err.message || "").trim();
          const kind = /not inside a git repository/.test(msg) ? "noRepo" : "failed";
          reject(new CliError(msg || `aaagent ${args.join(" ")} failed`, { code: err.code, stderr, kind }));
        } else {
          resolve(stdout);
        }
      });
  });
}

class Cli {
  constructor(getConfiguredPath) {
    this.getConfiguredPath = getConfiguredPath;
  }

  get bin() {
    return findAaagent(this.getConfiguredPath());
  }

  require() {
    const bin = this.bin;
    if (!bin) throw new CliError("aaagent command not found", { kind: "notFound" });
    return bin;
  }

  async status(cwd) {
    const out = await run(this.require(), ["status", "--json"], cwd);
    return JSON.parse(out);
  }

  diff(cwd, task) {
    return run(this.require(), ["diff", task], cwd, { timeout: 60000 });
  }

  exec(cwd, args, opts) {
    return run(this.require(), args, cwd, opts);
  }
}

module.exports = { Cli, CliError, findAaagent, launcher, cmdCommandLine };
