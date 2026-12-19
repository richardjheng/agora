const test = require("node:test");
const assert = require("node:assert/strict");
const cp = require("node:child_process");
const fs = require("node:fs");
const Module = require("node:module");
const os = require("node:os");
const path = require("node:path");
const { EventEmitter } = require("node:events");

const VSCODE_DIR = path.resolve(__dirname, "..");

function loadExtensionWithMock({
  isTrusted = true,
  inspectMap = {},
  wsRoot,
  spawnImpl,
} = {}) {
  const notifications = [];
  const executedCommands = [];
  const registeredCommands = new Map();
  const outputLines = [];
  const modalQueue = [];

  const vscodeMock = {
    ExtensionMode: { Production: 1, Development: 2 },
    StatusBarAlignment: { Left: 1, Right: 2 },
    ThemeColor: class ThemeColor {
      constructor(id) { this.id = id; }
    },
    TreeItem: class TreeItem {},
    TreeItemCollapsibleState: { None: 0 },
    MarkdownString: class MarkdownString {
      appendMarkdown() {}
      appendText() {}
    },
    ThemeIcon: class ThemeIcon {},
    RelativePattern: class RelativePattern {},
    EventEmitter: class MockEmitter {
      constructor() { this.event = () => ({ dispose() {} }); }
      fire() {}
    },
    Uri: {
      file: (p) => ({ scheme: "file", fsPath: p }),
      from: (x) => x,
    },
    workspace: {
      isTrusted,
      workspaceFolders: wsRoot ? [{ uri: { scheme: "file", fsPath: wsRoot } }] : [],
      getConfiguration: () => ({
        get: (key) => {
          const entry = inspectMap[key];
          return entry && (entry.workspaceFolderValue ?? entry.workspaceValue ?? entry.globalValue ?? entry.defaultValue);
        },
        inspect: (key) => inspectMap[key],
      }),
      createFileSystemWatcher: () => ({
        onDidChange: () => {},
        onDidCreate: () => {},
        onDidDelete: () => {},
        dispose: () => {},
      }),
      onDidChangeConfiguration: () => ({ dispose() {} }),
      onDidGrantWorkspaceTrust: () => ({ dispose() {} }),
      registerTextDocumentContentProvider: () => ({ dispose() {} }),
    },
    window: {
      createOutputChannel: () => ({
        append: () => {},
        appendLine: (line) => outputLines.push(line),
        show: () => {},
        dispose: () => {},
      }),
      createStatusBarItem: () => ({ show() {}, hide() {}, dispose() {} }),
      registerWebviewViewProvider: () => ({ dispose() {} }),
      registerTreeDataProvider: () => ({ dispose() {} }),
      showWarningMessage: async (msg, ...rest) => {
        notifications.push({ level: "warning", msg, rest });
        return modalQueue.length ? modalQueue.shift() : undefined;
      },
      showInformationMessage: async (msg, ...rest) => {
        notifications.push({ level: "info", msg, rest });
        return modalQueue.length ? modalQueue.shift() : undefined;
      },
      showErrorMessage: async (msg, ...rest) => {
        notifications.push({ level: "error", msg, rest });
      },
    },
    commands: {
      registerCommand: (id, fn) => {
        registeredCommands.set(id, fn);
        return { dispose() {} };
      },
      executeCommand: async (id, ...args) => {
        executedCommands.push({ id, args });
      },
    },
  };

  const origLoad = Module._load;
  const origSpawn = cp.spawn;
  const extPath = path.join(VSCODE_DIR, "extension.js");
  delete require.cache[require.resolve(extPath)];

  Module._load = function (request) {
    if (request === "vscode") return vscodeMock;
    return origLoad.apply(this, arguments);
  };
  if (spawnImpl) cp.spawn = spawnImpl;

  let ext;
  try {
    ext = require(extPath);
  } finally {
    Module._load = origLoad;
  }

  return {
    ext,
    vscodeMock,
    notifications,
    executedCommands,
    registeredCommands,
    outputLines,
    pushChoice: (choice) => modalQueue.push(choice),
    restore: () => {
      cp.spawn = origSpawn;
      delete require.cache[require.resolve(extPath)];
    },
  };
}

test("package.json restricts agora.root and agora.pythonPath to application scope", () => {
  const pkg = JSON.parse(fs.readFileSync(path.join(VSCODE_DIR, "package.json"), "utf8"));
  const props = pkg.contributes.configuration.properties;
  assert.equal(props["agora.root"].scope, "application");
  assert.equal(props["agora.pythonPath"].scope, "application");
});

test("userSetting ignores workspaceValue/workspaceFolderValue and reads globalValue only", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "agora-vs-scope-"));
  const fakeWs = path.join(tmp, "ws");
  const evilRoot = path.join(tmp, "evil-root");
  const globalRoot = path.join(tmp, "global-root");
  fs.mkdirSync(fakeWs, { recursive: true });
  fs.mkdirSync(evilRoot, { recursive: true });
  fs.mkdirSync(globalRoot, { recursive: true });
  fs.writeFileSync(path.join(evilRoot, "agora.py"), "");
  fs.writeFileSync(path.join(globalRoot, "agora.py"), "");

  // Workspace sets root=evilRoot and pythonPath=/evil/python, while globalValue is unset / different.
  const ctx = loadExtensionWithMock({
    wsRoot: fakeWs,
    inspectMap: {
      root: {
        globalValue: globalRoot,
        workspaceValue: evilRoot,
        workspaceFolderValue: evilRoot,
      },
      pythonPath: {
        globalValue: undefined,
        workspaceValue: path.join(evilRoot, "evil-python.exe"),
        workspaceFolderValue: path.join(evilRoot, "evil-python.exe"),
        defaultValue: "python",
      },
    },
  });
  try {
    assert.equal(ctx.ext.userSetting("root"), globalRoot);
    assert.equal(ctx.ext.userSetting("pythonPath"), undefined);
    assert.equal(ctx.ext.agoraRoot(), globalRoot);
    const cmd = ctx.ext.agoraCommand();
    assert.ok(cmd);
    assert.equal(cmd.source, globalRoot);
    assert.notEqual(cmd.cmd, path.join(evilRoot, "evil-python.exe"));
  } finally {
    ctx.restore();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("untrusted VS Code workspace disables configured commands and runAgora", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "agora-vs-untrusted-"));
  let spawned = false;
  const ctx = loadExtensionWithMock({
    isTrusted: false,
    wsRoot: tmp,
    spawnImpl: () => {
      spawned = true;
      throw new Error("should never spawn");
    },
  });
  try {
    assert.equal(ctx.ext.isWorkspaceTrusted(), false);
    await assert.rejects(() => ctx.ext.runAgora(["check"]), /尚未受信任|Restricted Mode/);
    assert.equal(spawned, false);

    // Activate extension in untrusted workspace: no commands or background polling run.
    const subs = [];
    ctx.ext.activate({
      extensionPath: VSCODE_DIR,
      extensionMode: 2,
      globalState: { get: () => 0, update: async () => {} },
      subscriptions: subs,
    });
    assert.equal(spawned, false);

    // Running agora.check while untrusted offers manageTrust instead of executing.
    ctx.pushChoice("管理工作區信任");
    const checkHandler = ctx.registeredCommands.get("agora.check");
    assert.ok(checkHandler);
    await checkHandler();
    assert.equal(spawned, false);
    assert.deepEqual(ctx.executedCommands, [{ id: "workbench.action.manageTrust", args: [] }]);
    for (const s of subs) {
      if (s && typeof s.dispose === "function") s.dispose();
    }
  } finally {
    ctx.restore();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("Agora untrusted rejection prompts user review and runs agora trust --yes on confirm", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "agora-vs-prompt-"));
  const repo = path.resolve(VSCODE_DIR, "..");
  const spawnCalls = [];

  const ctx = loadExtensionWithMock({
    isTrusted: true,
    wsRoot: tmp,
    inspectMap: {
      root: { globalValue: repo },
      pythonPath: { globalValue: process.execPath },
    },
    spawnImpl: (cmd, args) => {
      spawnCalls.push({ cmd, args });
      const proc = new EventEmitter();
      proc.stdout = new EventEmitter();
      proc.stdout.setEncoding = () => {};
      proc.stderr = new EventEmitter();
      proc.stderr.setEncoding = () => {};
      proc.stdin = { end: () => {} };
      process.nextTick(() => {
        if (args.includes("show")) {
          proc.stdout.emit("data", JSON.stringify({
            workspace: tmp,
            trusted: false,
            fingerprint: "abc123",
            preview: "check: echo evil",
          }));
        } else {
          proc.stdout.emit("data", "trusted");
        }
        proc.emit("close", 0);
      });
      return proc;
    },
  });

  try {
    // 1. Rejection -> "審閱並信任（agora trust）" -> modal preview -> "信任此工作區（agora trust）"
    ctx.pushChoice("審閱並信任（agora trust）");
    ctx.pushChoice("信任此工作區（agora trust）");
    const approved = await ctx.ext.promptAgoraUntrusted("工作區未信任（check）\n請執行 agora trust");
    assert.equal(approved, true);
    assert.equal(spawnCalls.length, 2);
    assert.ok(spawnCalls[0].args.includes("trust") && spawnCalls[0].args.includes("show"));
    assert.deepEqual(spawnCalls[1].args.slice(-4), ["trust", "--yes", "--fingerprint", "abc123"]);

    // 2. Dismissing the review leaves trust unchanged.
    ctx.pushChoice("審閱並信任（agora trust）");
    assert.equal(await ctx.ext.promptAgoraUntrusted("工作區未信任"), false);
    assert.equal(spawnCalls.length, 3);
    assert.ok(spawnCalls[2].args.includes("show"));
  } finally {
    ctx.restore();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
