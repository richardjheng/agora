"""Run the VS Code extension's JavaScript tests during unittest discovery."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from time import monotonic

from agoralib.jobs import run_verification_command


VSCODE_DIR = Path(__file__).resolve().parents[1] / "vscode"
TIMEOUT_SECONDS = 300


class VSCodeJavaScriptTests(unittest.TestCase):
    def test_node_suite(self):
        # Agora's baseline comparison cannot approve a failed subtest.
        with self.subTest("VS Code JavaScript suite"):
            node = shutil.which("node")
            self.assertIsNotNone(node, "Node.js is required on PATH to run the VS Code tests.")
            files = sorted(path for path in VSCODE_DIR.glob("test/*.test.js") if path.is_file())
            self.assertTrue(files, f"No tests matched {VSCODE_DIR / 'test/*.test.js'}.")
            command = [
                node, "--test", "--test-reporter=tap",
                *(path.relative_to(VSCODE_DIR).as_posix() for path in files),
            ]

            deadline = monotonic() + TIMEOUT_SECONDS
            timed_out = False

            def interrupted():
                nonlocal timed_out
                timed_out = monotonic() >= deadline
                return timed_out

            # The runner terminates and waits for Node and its test workers.
            try:
                result = run_verification_command(
                    command, cwd=VSCODE_DIR, interrupted=interrupted, capture_output=True
                )
            except OSError as exc:
                self.fail(f"Could not run or clean up the VS Code JavaScript suite: {exc}")

            if timed_out or result.returncode != 0:
                reason = (
                    f"timed out after {TIMEOUT_SECONDS}s" if timed_out
                    else f"exited with code {result.returncode}"
                )
                # Keep TAP failure names even if later test output pushes them out of the tail.
                failures = "\n".join(
                    line for line in result.stdout.splitlines() if line.lstrip().startswith("not ok ")
                )
                self.fail(
                    f"Node.js {reason}.\n{failures}\n"
                    f"stdout tail:\n{result.stdout[-12000:]}\nstderr tail:\n{result.stderr[-4000:]}"
                )

            summary = "\n".join(result.stdout.strip().splitlines()[-8:])
            print(f"VS Code JavaScript suite passed ({len(files)} files).\n{summary}", flush=True)


class VSCodeExtensionTrustedExecutableTests(unittest.TestCase):
    def test_baseline_provider_and_agora_command_exclude_workspace_and_cwd(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required on PATH to test vscode/extension.js.")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            ws = base / "workspace"
            wt = ws / ".agora" / "worktrees" / "slot"
            cwd_dir = base / "host-cwd"
            cwd_tools = cwd_dir / "tools"
            host = base / "host-bin"
            for directory in (ws, wt, cwd_dir, cwd_tools, host):
                directory.mkdir(parents=True, exist_ok=True)
            (cwd_dir / ".agora").mkdir(exist_ok=True)

            def make_bin(directory, name):
                if os.name == "nt":
                    target = directory / f"{name}.cmd"
                    target.write_text("@echo off\r\n", encoding="ascii")
                else:
                    target = directory / name
                    target.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
                    target.chmod(0o755)
                return target

            for bad_dir in (cwd_dir, ws, wt):
                make_bin(bad_dir, "git")
                make_bin(bad_dir, "agora")
            cwd_tools_git = make_bin(cwd_tools, "git")
            cwd_tools_agora = make_bin(cwd_tools, "agora")
            trusted_git = make_bin(host, "git")
            trusted_agora = make_bin(host, "agora")

            script = r"""
const assert = require("assert");
const cp = require("child_process");
const fs = require("fs");
const Module = require("module");
const path = require("path");
const { EventEmitter } = require("events");

const ws = process.env.TEST_WS;
const wt = process.env.TEST_WT;
const cwdDir = process.env.TEST_CWD;
const cwdTools = process.env.TEST_CWD_TOOLS;
const hostDir = process.env.TEST_HOST;
const cwdToolsGit = fs.realpathSync(process.env.TEST_CWD_TOOLS_GIT);
const cwdToolsAgora = fs.realpathSync(process.env.TEST_CWD_TOOLS_AGORA);
const trustedGit = fs.realpathSync(process.env.TEST_TRUSTED_GIT);
const trustedAgora = fs.realpathSync(process.env.TEST_TRUSTED_AGORA);
const fakeRepo = fs.realpathSync(process.env.TEST_FAKE_REPO);

let configValues = {};
const vscodeMock = {
  workspace: {
    workspaceFolders: [{ uri: { scheme: "file", fsPath: ws } }],
    getConfiguration: () => ({ inspect: (key) => ({ globalValue: configValues[key] }) }),
  },
  Uri: { from: (x) => x },
};

const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "vscode") return vscodeMock;
  return origLoad.apply(this, arguments);
};

const execFileCalls = [];
cp.execFile = function (file, args, opts, cb) {
  execFileCalls.push({ file, args, opts });
  cb(null, "baseline-ok", "");
};

const spawnCalls = [];
cp.spawn = function (cmd, args, opts) {
  spawnCalls.push({ cmd, args, opts });
  const proc = new EventEmitter();
  proc.stdout = new EventEmitter();
  proc.stdout.setEncoding = () => {};
  proc.stderr = new EventEmitter();
  proc.stderr.setEncoding = () => {};
  proc.stdin = { end: () => {} };
  process.nextTick(() => {
    proc.stdout.emit("data", "ok\n");
    proc.emit("close", 0);
  });
  return proc;
};

process.chdir(cwdDir);
const ext = require(path.join(process.env.TEST_VSCODE_DIR, "extension.js"));

(async () => {
  process.env.PATHEXT = ".CMD;.EXE";
  process.env.PATH = [cwdDir, ws, wt, hostDir].join(path.delimiter);

  const provider = new ext.BaselineProvider();
  const text = await provider.provideTextDocumentContent({ query: "sha=abc123&path=a.txt" });
  assert.strictEqual(text, "baseline-ok");
  assert.strictEqual(execFileCalls.length, 1);
  assert.strictEqual(path.resolve(execFileCalls[0].file), path.resolve(trustedGit));

  assert.strictEqual(path.resolve(ext.findOnPath("agora")), path.resolve(trustedAgora));
  const agoraCmdTrusted = ext.agoraCommand();
  assert.strictEqual(path.resolve(agoraCmdTrusted.cmd), path.resolve(trustedAgora));

  configValues = { root: fakeRepo, pythonPath: process.execPath };
  const pyCmd = ext.agoraCommand();
  assert.strictEqual(pyCmd.cmd, process.execPath);
  const runOut = await ext.runAgora(["status"], { log: false });
  assert.strictEqual(runOut, "ok\n");
  assert.strictEqual(spawnCalls.length, 1);
  assert.strictEqual(spawnCalls[0].cmd, process.execPath);

  configValues = {};
  // process.cwd() 本身的同名檔應被排除，但 process.cwd() 子目錄中的可信執行檔應可被選中
  process.env.PATH = [cwdDir, cwdTools].join(path.delimiter);
  assert.strictEqual(path.resolve(ext.findOnPath("agora")), path.resolve(cwdToolsAgora));
  assert.strictEqual(path.resolve(ext.agoraCommand().cmd), path.resolve(cwdToolsAgora));
  const cwdToolsText = await provider.provideTextDocumentContent({ query: "sha=abc123&path=a.txt" });
  assert.strictEqual(cwdToolsText, "baseline-ok");
  assert.strictEqual(execFileCalls.length, 2);
  assert.strictEqual(path.resolve(execFileCalls[1].file), path.resolve(cwdToolsGit));

  process.env.PATH = [cwdDir, ws, wt].join(path.delimiter);
  assert.strictEqual(ext.findOnPath("agora"), undefined);
  assert.strictEqual(ext.agoraCommand(), undefined);
  await assert.rejects(() => ext.runAgora(["status"], { log: false }), /找不到 Agora/);
  assert.strictEqual(spawnCalls.length, 1);

  await assert.rejects(
    () => provider.provideTextDocumentContent({ query: "sha=abc123&path=a.txt" }),
    /找不到可用的 git 執行檔/
  );
  assert.strictEqual(execFileCalls.length, 2);

  if (process.platform === "win32") {
    const fakeTaskkillCwd = path.join(cwdDir, "taskkill.exe");
    fs.writeFileSync(fakeTaskkillCwd, "MZ");
    process.env.PATH = [cwdDir, hostDir].join(path.delimiter);
    const resolvedTaskkill = ext.resolveWindowsSystemExecutable("taskkill");
    assert.ok(resolvedTaskkill, "應解析到 System32\\taskkill.exe");
    assert.ok(path.isAbsolute(resolvedTaskkill));
    assert.notStrictEqual(path.resolve(resolvedTaskkill).toLowerCase(), path.resolve(fakeTaskkillCwd).toLowerCase());
    assert.strictEqual(path.basename(path.dirname(resolvedTaskkill)).toLowerCase(), "system32");

    const prevSysRoot = process.env.SystemRoot;
    delete process.env.SystemRoot;
    const fallbackTaskkill = ext.resolveWindowsSystemExecutable("taskkill");
    assert.ok(fallbackTaskkill, "SystemRoot 缺失時應退回 C:\\Windows\\System32\\taskkill.exe");
    assert.strictEqual(path.basename(path.dirname(fallbackTaskkill)).toLowerCase(), "system32");

    const spawnBefore = spawnCalls.length;
    ext.killTree({ pid: 4321, kill: () => {} });
    assert.strictEqual(spawnCalls.length, spawnBefore + 1);
    assert.strictEqual(path.resolve(spawnCalls[spawnBefore].cmd), path.resolve(fallbackTaskkill));
    assert.deepStrictEqual(spawnCalls[spawnBefore].args, ["/pid", "4321", "/T", "/F"]);

    process.env.SystemRoot = path.join(cwdDir, "missing-windows-root");
    assert.strictEqual(ext.resolveWindowsSystemExecutable("taskkill"), undefined);
    let killedByFallback = false;
    ext.killTree({ pid: 4321, kill: () => { killedByFallback = true; } });
    assert.strictEqual(killedByFallback, true, "找不到 taskkill.exe 時應退回 proc.kill()");
    assert.strictEqual(spawnCalls.length, spawnBefore + 1);
    if (prevSysRoot !== undefined) process.env.SystemRoot = prevSysRoot;
    else delete process.env.SystemRoot;
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
            fake_repo = base / "fake-agora-repo"
            fake_repo.mkdir()
            (fake_repo / "agora.py").write_text("# stub\n", encoding="ascii")

            harness = base / "run_ext_test.js"
            harness.write_text(script, encoding="utf-8")
            env = {
                **os.environ,
                "TEST_WS": str(ws),
                "TEST_WT": str(wt),
                "TEST_CWD": str(cwd_dir),
                "TEST_CWD_TOOLS": str(cwd_tools),
                "TEST_CWD_TOOLS_GIT": str(cwd_tools_git),
                "TEST_CWD_TOOLS_AGORA": str(cwd_tools_agora),
                "TEST_HOST": str(host),
                "TEST_TRUSTED_GIT": str(trusted_git),
                "TEST_TRUSTED_AGORA": str(trusted_agora),
                "TEST_FAKE_REPO": str(fake_repo),
                "TEST_VSCODE_DIR": str(VSCODE_DIR),
                "HOME": str(cwd_dir),
                "USERPROFILE": str(cwd_dir),
            }
            for var in ("AGORA_WORKSPACE", "AGORA_WORKTREE", "AGORA_CONTROL_ROOT"):
                env.pop(var, None)

            deadline = monotonic() + TIMEOUT_SECONDS
            proc = run_verification_command(
                [node, str(harness)],
                cwd=VSCODE_DIR,
                env=env,
                interrupted=lambda: monotonic() >= deadline,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
