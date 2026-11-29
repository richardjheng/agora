const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("path");
const {
  checkFailureDetails, finishedActivities, finishedRelay, checkLogPath,
} = require("../checkfailure");

const threadDir = path.resolve("threads", "issue-22");
const dispatchId = "dispatch-a";
const summaryLog = path.join(threadDir, "dispatches", dispatchId, "check-record.log");
const resultLog = path.join(threadDir, "dispatches", dispatchId, "check-result.log");
const summary = "完整驗證失敗：3314 項中 1 個錯誤（mod.Class.test_x）";
const failed = {
  dispatch_id: dispatchId,
  status: "failed",
  commit_status: "check_failed",
  check_result: { exit_code: 1, log: resultLog },
};

test("收尾驗證失敗顯示摘要，舊分派缺少摘要時仍顯示成果保留", () => {
  assert.deepEqual(checkFailureDetails({ ...failed, check_failure_summary: { text: summary } }), {
    label: "收尾驗證失敗",
    summary,
    notification: `收尾驗證失敗（${summary}），成果保留未提交`,
  });
  assert.deepEqual(checkFailureDetails(failed), {
    label: "收尾驗證失敗",
    summary: "",
    notification: "收尾驗證失敗，成果保留未提交",
  });
  assert.equal(checkFailureDetails({ ...failed, commit_status: "check_failed_preexisting" }).label, "收尾驗證失敗");
});

test("一般失敗、零離開碼及不完整驗證結果沒有收尾驗證文案或紀錄", () => {
  const cases = [
    { status: "failed", check_failure_summary: { text: summary } },
    { ...failed, status: "done" },
    { ...failed, commit_status: "pending" },
    { ...failed, check_result: { exit_code: 0 } },
    { ...failed, check_result: {} },
    { ...failed, check_result: null },
    { ...failed, check_result: "失敗" },
    { ...failed, check_result: { exit_code: null } },
  ];
  for (const relay of cases) {
    assert.equal(checkFailureDetails(relay), undefined);
    assert.equal(checkLogPath(threadDir, dispatchId, relay), undefined);
  }
});

test("驗證紀錄優先使用摘要、驗證結果，再使用該分派的 check.log", () => {
  assert.equal(checkLogPath(threadDir, dispatchId, {
    ...failed, check_failure_summary: { log: summaryLog },
  }), summaryLog);
  assert.equal(checkLogPath(threadDir, dispatchId, failed), resultLog);
  assert.equal(checkLogPath(threadDir, dispatchId, {
    ...failed, check_result: { exit_code: 1 },
  }), path.join(threadDir, "dispatches", dispatchId, "check.log"));
});

test("同一討論串出現新分派時，舊分派仍會產生結束事件", () => {
  const discussion = { type: "discussion", thread: "issue-22" };
  const old = { type: "relay", thread: "issue-22", dispatch_id: dispatchId };
  const next = { ...old, dispatch_id: "dispatch-b" };
  assert.deepEqual(finishedActivities([old, discussion], [next, discussion]), [old]);
  assert.deepEqual(finishedActivities([old], [{ ...old, status: "checking" }]), []);
  assert.deepEqual(finishedActivities([discussion], []), [discussion]);
});

test("只從符合結束事件 ID 的分派解析驗證紀錄", () => {
  const next = { ...failed, dispatch_id: "dispatch-b" };
  const manifest = { dispatch_id: dispatchId, check_failure_summary: { log: summaryLog } };
  assert.equal(finishedRelay(dispatchId, failed, next), failed);
  assert.equal(checkLogPath(threadDir, dispatchId, next), undefined);
  assert.equal(checkLogPath(threadDir, undefined, failed), undefined);
  assert.equal(finishedRelay(dispatchId, next, undefined, manifest), undefined);
  assert.equal(finishedRelay(dispatchId, next, next, manifest), undefined);
  assert.equal(checkLogPath(threadDir, dispatchId, finishedRelay(dispatchId, next, failed, manifest)), summaryLog);
  assert.equal(checkLogPath(threadDir, dispatchId, finishedRelay(dispatchId, next, failed, {
    ...manifest, dispatch_id: "dispatch-b",
  })), resultLog);
});
