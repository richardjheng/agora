const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { reportDraftAction, reportConfirmation, reportPrefillUrl, consentSummary } = require("../reportconsent");

test("完成通知只在有草稿檔案路徑時顯示檢視按鈕", () => {
  const draftPath = path.resolve(".agora", "reports", "draft-a", "draft.md");
  assert.deepEqual(reportDraftAction({ report_draft: { id: "draft-a", path: draftPath } }),
    { label: "檢視回報草稿", path: draftPath });
  for (const record of [undefined, {}, { report_draft: null }, { report_draft: { path: "draft.md" } }]) {
    assert.equal(reportDraftAction(record), undefined);
  }
});

test("送出確認顯示公開目標與使用者編輯後的標題", () => {
  const draft = { title: "舊標題", code: "AGORA-TEST", operation: "finalize" };
  const message = reportConfirmation(draft, "\r\n# 新標題\r\n本文");
  assert.match(message, /richardjheng\/agora（公開 GitHub repo）/);
  assert.match(message, /新標題/);
  assert.doesNotMatch(message, /舊標題/);
  assert.match(reportConfirmation(draft, "沒有 Markdown 標題"), /AGORA-TEST.*finalize/);
});

test("只允許固定公開 repo 的 HTTPS 預填網址", () => {
  const prefill = "https://github.com/richardjheng/agora/issues/new?title=Bug&body=Example";
  const result = (url) => `---\n⚠️ 未安裝 gh CLI，草稿已保留。請改用以下預填網址手動送出：\n${url}\n`;
  assert.equal(reportPrefillUrl(result(prefill)), prefill);
  assert.equal(reportPrefillUrl(`${result(prefill)}---\n已送出問題回報\n`), undefined);
  for (const invalid of [
    "https://github.com/another/agora/issues/new",
    "https://github.com/richardjheng/agora/issues/23",
    "https://github.com.example.com/richardjheng/agora/issues/new",
    "https://user@github.com/richardjheng/agora/issues/new",
  ]) assert.equal(reportPrefillUrl(result(invalid)), undefined);
});

test("外送同意摘要列出範圍、效期、預設排除與平台審核提示", () => {
  const grant = {
    workspace: path.resolve("project"), recipients: ["claude", "codex"], purpose: "檢查測試",
    data_classes: ["source", "context"], allow_paths: ["src/**"], deny_paths: ["src/internal/**"],
  };
  const summary = consentSummary({ ...grant, expires_days: "7" });
  for (const line of [
    grant.workspace, "接收方：claude、codex", "用途：檢查測試", "資料類別：source、context",
    "允許的 glob：src/**", "額外排除的 glob：src/internal/**", "效期：7 天",
    "預設已排除 .env、金鑰、.git、.agora；平台審核仍可能拒絕",
  ]) assert.ok(summary.includes(line), line);
  assert.match(consentSummary({ ...grant, expires_at: "2026-12-11T00:00:00Z", granted_by: "human" }),
    /到期時間：2026-12-11T00:00:00Z\n授權人：human/);
  assert.match(consentSummary(null), /沒有有效的外送同意紀錄/);
});
