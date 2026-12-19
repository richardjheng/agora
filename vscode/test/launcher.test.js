const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { EventEmitter } = require("node:events");
const { createRequire } = require("node:module");
const { PassThrough } = require("node:stream");

const entry = require.resolve("../extension");
const requireExtension = createRequire(entry);
const source = fs.readFileSync(entry, "utf8");
const workspace = path.resolve("workspace");
const bin = path.resolve("scripts");
const launcher = path.join(bin, "agora.EXE");
const core = path.resolve("bundled");
const staleTraceback = "Traceback (most recent call last):\r\n"
  + '    from agoralib.cli import main\r\n'
  + "ModuleNotFoundError: No module named 'agoralib'\r\n";

function setup({ root, bundled = core, stderr = staleTraceback, code = 1 } = {}) {
  const launches = [];
  const notifications = [];
  const vscode = {
    workspace: {
      getConfiguration: () => ({ inspect: (key) => ({ globalValue: key === "root" ? root : undefined }) }),
      workspaceFolders: [{ uri: { scheme: "file", fsPath: workspace } }],
    },
    window: { showErrorMessage: (message) => notifications.push(message) },
  };
  const stubs = {
    vscode,
    fs: { existsSync: (file) => file === launcher || !!root && file === path.join(root, "agora.py") },
    "./python": { findPython: () => ({ cmd: "python", args: [] }), missingPythonMessage: () => undefined },
    child_process: {
      spawn(cmd, args) {
        launches.push({ cmd, args: [...args] });
        const proc = new EventEmitter();
        proc.stdout = new PassThrough();
        proc.stderr = new PassThrough();
        proc.stdin = new PassThrough();
        queueMicrotask(() => {
          proc.stderr.write(stderr);
          proc.emit("close", code);
        });
        return proc;
      },
    },
  };
  const context = vm.createContext({
    require: (id) => stubs[id] || requireExtension(id),
    module: { exports: {} },
    process: { platform: "win32", env: { PATH: bin } },
    testBundledCore: bundled,
  });
  const { runAgora, showError } = vm.runInContext(
    source + "\nbundledCore = testBundledCore;\n({ runAgora, showError })", context, { filename: entry },
  );
  return { runAgora, showError, launches, notifications };
}

test("a stale PATH launcher shows manual reinstall and bundled-core guidance", async () => {
  const { runAgora, showError, launches, notifications } = setup();
  await assert.rejects(runAgora(["parties", "--json"], { log: false }), (error) => {
    showError(error);
    return true;
  });
  assert.deepEqual(launches, [{ cmd: launcher, args: ["--workspace", workspace, "parties", "--json"] }]);
  assert.equal(notifications.length, 1);
  assert.match(notifications[0], /PATH 上的 agora 指令安裝不完整或來源已搬移/);
  assert.ok(notifications[0].includes("python -m pip install -e ."));
  assert.ok(notifications[0].includes(`agora.root 指向內建核心 ${core}`));
});

test("missing agoralib.cli is caught even when the caller captures output and no core is bundled", async () => {
  const { runAgora } = setup({ bundled: null, stderr: 'ImportError: No module named "agoralib.cli"\n' });
  await assert.rejects(runAgora(["report"], { log: false, captureOutput: true }), (error) => {
    assert.ok(error.message.includes("python -m pip install -e ."));
    assert.ok(!error.message.includes("agora.root"));
    return true;
  });
});

test("an unrelated missing module retains the captured failure", async () => {
  const stderr = "ModuleNotFoundError: No module named 'agoralib.other'\n";
  const { runAgora } = setup({ stderr });
  const result = await runAgora(["report"], { log: false, captureOutput: true });
  assert.equal(result.stderr, stderr);
  assert.equal(result.code, 1);
});

test("a successful PATH command can write import-error text without a recovery warning", async () => {
  const { runAgora } = setup({ code: 0 });
  assert.equal(await runAgora(["parties"], { log: false }), "");
});

test("an explicit source root retains its original import error", async () => {
  const root = path.resolve("source");
  const { runAgora, launches } = setup({ root });
  await assert.rejects(runAgora(["parties"], { log: false }), /ModuleNotFoundError: No module named 'agoralib'/);
  assert.deepEqual(launches, [{ cmd: "python", args: [path.join(root, "agora.py"), "--workspace", workspace, "parties"] }]);
});
