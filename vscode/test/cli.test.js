"use strict";
// Finding and launching aaagent on POSIX and on Windows (paths with spaces, .cmd launchers).

const test = require("node:test");
const assert = require("node:assert");
const fs = require("fs");
const os = require("os");
const path = require("path");

const { CliError, cmdCommandLine, findAaagent, launcher } = require("../src/cli");

// Windows has no execute bit, so X_OK passes for every file there.
const HAS_EXEC_BIT = process.platform !== "win32";

function tempDir(t, prefix = "aaagent-cli-") {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function withPath(t, value) {
  const old = process.env.PATH;
  process.env.PATH = value;
  t.after(() => {
    if (old === undefined) delete process.env.PATH;
    else process.env.PATH = old;
  });
}

test("findAaagent on POSIX is unchanged", (t) => {
  const dir = tempDir(t);
  t.mock.method(os, "homedir", () => dir);
  withPath(t, "");
  const bin = path.join(dir, "aaagent");
  fs.writeFileSync(bin, "#!/bin/sh\n");
  fs.chmodSync(bin, 0o755);
  assert.strictEqual(findAaagent(bin, "linux"), bin);
  assert.strictEqual(findAaagent(bin, "darwin"), bin);

  const plain = path.join(dir, "plain");
  fs.writeFileSync(plain, "x");
  if (HAS_EXEC_BIT) {
    assert.strictEqual(findAaagent(plain, "linux"), null, "not executable on POSIX");
  }

  const missing = path.join(dir, "missing");
  assert.strictEqual(findAaagent(missing, "linux"), null);
  const local = path.join(dir, ".local", "bin", "aaagent");
  fs.mkdirSync(path.dirname(local), { recursive: true });
  fs.writeFileSync(local, "#!/bin/sh\n");
  fs.chmodSync(local, 0o755);
  assert.strictEqual(findAaagent("", "linux"), local);
  assert.strictEqual(findAaagent("", "win32"), null, "aaagent.cmd is what Windows looks for");
});

test("findAaagent on Windows accepts a file and a configured path with spaces", (t) => {
  const dir = tempDir(t, "aaagent cli ");
  const script = path.join(dir, "aaagent");
  fs.writeFileSync(script, "#!/usr/bin/env python3\n");
  assert.strictEqual(findAaagent(script, "win32"), script, "a script file is enough on Windows");

  const cmd = path.join(dir, "aaagent.cmd");
  fs.writeFileSync(cmd, "@echo off\r\n");
  assert.strictEqual(findAaagent(cmd, "win32"), cmd);
  if (HAS_EXEC_BIT) {
    assert.strictEqual(findAaagent(cmd, "linux"), null, "the .cmd is not executable on POSIX");
  }
});

test("findAaagent on Windows looks in ~/.local/bin and PATH for aaagent.cmd", (t) => {
  const home = tempDir(t);
  t.mock.method(os, "homedir", () => home);
  withPath(t, "");

  const local = path.join(home, ".local", "bin", "aaagent.cmd");
  fs.mkdirSync(path.dirname(local), { recursive: true });
  fs.writeFileSync(local, "@echo off\r\n");
  assert.strictEqual(findAaagent("", "win32"), local);
  assert.strictEqual(findAaagent("~", "win32"), null, "a directory is not a file");

  const onPath = tempDir(t, "aaagent path ");
  const cmd = path.join(onPath, "aaagent.cmd");
  fs.writeFileSync(cmd, "@echo off\r\n");
  fs.rmSync(local);
  process.env.PATH = [onPath].join(path.delimiter);
  assert.strictEqual(findAaagent("", "win32"), cmd);
});

test("findAaagent expands ~ for a configured path", (t) => {
  const home = tempDir(t);
  const local = path.join(home, ".local", "bin", "aaagent.cmd");
  fs.mkdirSync(path.dirname(local), { recursive: true });
  fs.writeFileSync(local, "@echo off\r\n");
  t.mock.method(os, "homedir", () => home);
  assert.strictEqual(findAaagent("~/.local/bin/aaagent.cmd", "win32"), local);
});

const LAUNCHER =
  '@echo off\r\n"C:\\Program Files\\Python\\python.exe" -X utf8 "C:\\My Repo\\bin\\aaagent" %*\r\n';

test("launcher is unchanged on POSIX", () => {
  assert.deepStrictEqual(launcher("/usr/local/bin/aaagent", "linux"), {
    file: "/usr/local/bin/aaagent", args: [],
  });
  assert.deepStrictEqual(launcher("/usr/local/bin/aaagent", "darwin"), {
    file: "/usr/local/bin/aaagent", args: [],
  });
});

test("launcher parses a Windows .cmd with paths that have spaces", (t) => {
  const dir = tempDir(t, "aaagent launcher ");
  const cmd = path.join(dir, "aaagent.cmd");
  fs.writeFileSync(cmd, LAUNCHER);
  assert.deepStrictEqual(launcher(cmd, "win32"), {
    file: "C:\\Program Files\\Python\\python.exe",
    args: ["-X", "utf8", "C:\\My Repo\\bin\\aaagent"],
  });
});

test("launcher accepts the chcp first line and non-ASCII paths", (t) => {
  const dir = tempDir(t, "aaagent launcher ");
  const cmd = path.join(dir, "aaagent.cmd");
  fs.writeFileSync(cmd,
    "@echo off & chcp 65001 >nul\r\n" +
    '"C:\\Users\\M\u00fcller\\AppData\\Local\\Programs\\Python\\python.exe" -X utf8 ' +
    '"C:\\Users\\\uc0ac\uc6a9\uc790\\Repo\\bin\\aaagent" %*\r\n');
  assert.deepStrictEqual(launcher(cmd, "win32"), {
    file: "C:\\Users\\M\u00fcller\\AppData\\Local\\Programs\\Python\\python.exe",
    args: ["-X", "utf8", "C:\\Users\\\uc0ac\uc6a9\uc790\\Repo\\bin\\aaagent"],
  });
});

test("launcher starts Python directly for a Windows script", () => {
  assert.deepStrictEqual(launcher("C:\\Repo\\bin\\aaagent", "win32"), {
    file: "python", args: ["-X", "utf8", "C:\\Repo\\bin\\aaagent"],
  });
});

test("launcher rejects a .cmd with the wrong content and tells the user to run install.ps1", (t) => {
  const dir = tempDir(t);
  const cmd = path.join(dir, "aaagent.cmd");
  fs.writeFileSync(cmd, "@echo off\r\necho hello\r\n");
  assert.throws(() => launcher(cmd, "win32"), (err) => {
    assert.ok(err instanceof CliError);
    assert.strictEqual(err.kind, "notFound");
    assert.match(err.message, /install\.ps1/);
    return true;
  });

  assert.throws(() => launcher(path.join(dir, "missing.cmd"), "win32"), (err) => {
    assert.ok(err instanceof CliError);
    assert.strictEqual(err.kind, "notFound");
    assert.match(err.message, /install\.ps1/);
    return true;
  });
});

test("cmdCommandLine keeps quotes around paths with spaces for cmd.exe", () => {
  assert.strictEqual(
    cmdCommandLine("C:\\Program Files\\Python\\python.exe",
      ["-X", "utf8", "C:\\My Repo\\bin\\aaagent", "doctor"]),
    '""C:\\Program Files\\Python\\python.exe" -X utf8 "C:\\My Repo\\bin\\aaagent" doctor"');
});
