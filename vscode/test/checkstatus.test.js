const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");
const vm = require("node:vm");
const { reportDraftAction } = require("../reportconsent");

function setup(relay, manifest) {
  const entry = require.resolve("../extension");
  const requireExtension = createRequire(entry);
  const notifications = [];
  const clipboard = [];
  const vscode = {
    EventEmitter: class {},
    TreeItem: class {},
    TreeItemCollapsibleState: { None: 0 },
    ThemeIcon: class { constructor(id) { this.id = id; } },
    MarkdownString: class { appendMarkdown() {} appendText() {} },
    window: {
      async showInformationMessage(...args) { notifications.push(["info", ...args]); return "複製指令"; },
      async showWarningMessage(...args) { notifications.push(["warning", ...args]); return "複製指令"; },
    },
    env: { clipboard: { async writeText(value) { clipboard.push(value); } } },
  };
  const context = vm.createContext({
    require(id) {
      if (id === "vscode") return vscode;
      if (id === "fs") return { readFileSync: () => JSON.stringify(manifest) };
      return requireExtension(id);
    },
    module: { exports: {} },
  });
  const { ThreadsProvider, notifyFinished } = vm.runInContext(
    fs.readFileSync(entry, "utf8") + "\n({ ThreadsProvider, notifyFinished })", context, { filename: entry },
  );
  const thread = { id: "thread", dir: path.resolve("thread"), state: { topic: "項目", parties: {}, relay } };
  const provider = new ThreadsProvider({ discussion() {}, interruptedCheck() {} });
  return {
    tree: provider.getTreeItem(thread),
    notify: () => notifyFinished({ type: "relay", worker: "codex", dispatch_id: relay.dispatch_id }, thread, relay),
    notifications,
    clipboard,
  };
}

const reportDraft = { path: path.resolve("draft.md") };

for (const [status, label, icon, level] of [
  ["check_aborted", "驗證已由主持方中止（成果保留）", "debug-pause", "info"],
  ["check_timeout", "驗證逾時（成果保留）", "clock", "warning"],
]) {
  test(`${status} shows the retained result and copies the recovery command`, async () => {
    const command = 'agora finalize "thread" --dispatch-id dispatch';
    const relay = { status, worker: "codex", dispatch_id: "dispatch", recovery_command: command, report_draft: reportDraft };
    const { tree, notify, notifications, clipboard } = setup(relay);
    assert.ok(tree.description.includes(label));
    assert.equal(tree.iconPath.id, icon);
    await notify();
    const [[severity, message, ...buttons]] = notifications;
    assert.equal(severity, level);
    assert.ok(message.includes(label));
    assert.ok(message.includes(command));
    assert.deepEqual(buttons, ["開啟逐字稿", "檢視變更", "複製指令"]);
    assert.deepEqual(clipboard, [command]);
  });
}

test("checking stays active and urgent priority is read from the relay or matching manifest", () => {
  const relay = { status: "checking", worker: "codex", dispatch_id: "dispatch" };
  const urgent = { level: "urgent" };
  for (const { tree } of [
    setup({ ...relay, check_priority: urgent }),
    setup(relay, { dispatch_id: "dispatch", check_priority: urgent }),
  ]) {
    assert.equal(tree.iconPath.id, "sync~spin");
    assert.equal(tree.contextValue, "thread-relay-active");
    assert.ok(tree.description.includes("驗證中"));
    assert.ok(tree.description.includes("急件"));
  }
  assert.ok(!setup(relay, { dispatch_id: "other", check_priority: urgent }).tree.description.includes("急件"));
  assert.ok(!setup({ ...relay, check_priority: { level: "normal" } }).tree.description.includes("急件"));
});

test("a terminal check without a command has no copy action", async () => {
  const { notify, notifications, clipboard } = setup({ status: "check_timeout", worker: "codex" });
  await notify();
  assert.deepEqual(notifications[0].slice(2), ["開啟逐字稿", "檢視變更"]);
  assert.deepEqual(clipboard, []);
});

test("legacy relay states retain their icons and notification actions", async () => {
  const relay = { status: "failed", worker: "codex", report_draft: reportDraft };
  const { tree, notify, notifications } = setup(relay);
  assert.equal(tree.description, "0 則 · Codex 失敗");
  assert.equal(tree.iconPath.id, "tasklist");
  assert.equal(tree.contextValue, "thread-relay");
  await notify();
  assert.equal(notifications[0][0], "warning");
  assert.deepEqual(notifications[0].slice(2), ["開啟逐字稿", "檢視變更", reportDraftAction(relay).label]);
  const done = setup({ status: "done", worker: "codex" });
  await done.notify();
  assert.equal(done.notifications[0][0], "info");
});
