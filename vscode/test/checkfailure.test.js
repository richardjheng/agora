const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("path");
const {
  baselineSummary, checkFailureDetails, finishedActivities, finishedRelay, checkLogPath,
  consumeFinalizedCheck, interruptedCheck, isRunningActivity,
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

test("基準比對顯示不穩定、新失敗、待比對與舊欄位缺漏", () => {
  const flaky = { pending: false, new: [], preexisting: [], flaky: ["test.a", "test.b"], unparsed: [] };
  const flakyText = "唯一失敗為不穩定項目，可用 finalize 重跑完整驗證";
  assert.equal(baselineSummary(flaky), flakyText);
  assert.equal(baselineSummary({ ...flaky, new: ["test.c"], preexisting: ["test.d"], unparsed: ["test.e"] }),
    "新失敗 1 項、既有失敗 1 項、不穩定 2 項、無法比對 1 項");
  assert.equal(baselineSummary({ ...flaky, pending: true }), "基準比對進行中");
  assert.equal(baselineSummary(undefined), "");
  const details = checkFailureDetails({ ...failed, baseline_classification: flaky });
  assert.equal(details.summary, flakyText);
  assert.ok(details.notification.includes(flakyText));
});

test("同一分派的 manifest 補上舊 relay 缺少的基準比對和草稿", () => {
  const manifest = {
    dispatch_id: dispatchId,
    baseline_classification: { pending: true },
    report_draft: { id: "draft-a" },
  };
  const relay = finishedRelay(dispatchId, failed, undefined, manifest);
  assert.equal(checkFailureDetails(relay).summary, "基準比對進行中");
  assert.deepEqual(relay.report_draft, manifest.report_draft);
});

test("只補發曾提示驗證失敗的同一分派，成功後便消耗待通知項目", () => {
  const pending = new Map([["a", failed]]);
  const unrelated = { dispatch_id: "dispatch-b", commit_status: "committed" };
  const committed = { dispatch_id: dispatchId, commit_status: "committed" };
  assert.equal(consumeFinalizedCheck(new Map(), "a", committed), undefined);
  assert.equal(consumeFinalizedCheck(pending, "b", unrelated), undefined);
  assert.equal(consumeFinalizedCheck(pending, "a", unrelated, failed), undefined);
  const result = consumeFinalizedCheck(pending, "a", unrelated, failed, committed);
  assert.equal(result.relay, committed);
  assert.equal(result.remaining.size, 0);
  assert.equal(consumeFinalizedCheck(result.remaining, "a", committed), undefined);
});

test("整合驗證中斷顯示替代標籤和指定分派的重跑指令", () => {
  const item = { thread: "題目", dispatch_id: dispatchId };
  assert.equal(interruptedCheck(item), undefined);
  assert.equal(interruptedCheck({ ...item, check_interrupted: false }), undefined);
  assert.deepEqual(interruptedCheck({ ...item, check_interrupted: true }), {
    label: "整合驗證已中斷，請重跑",
    command: 'agora merge "題目" --dispatch-id "dispatch-a"',
  });
});

test("isRunningActivity 計入進行中的討論、分派與整合驗證，排除中斷項目", () => {
  const running = [
    { type: "discussion", thread: "t1" },
    { type: "relay", thread: "t2", dispatch_id: "d1", check_interrupted: false },
    { type: "merge_check", thread: "t3", status: "checking", check_interrupted: false },
  ];
  const notRunning = [
    { type: "merge_check", thread: "t3", status: "interrupted", check_interrupted: true },
    { type: "relay", thread: "t2", dispatch_id: "d1", check_interrupted: true },
    { type: "check_interrupted", thread: "t4", status: "check_timeout" },
    { type: "unknown", thread: "t5" },
    null,
    undefined,
  ];
  for (const item of running) assert.equal(isRunningActivity(item), true);
  for (const item of notRunning) assert.equal(isRunningActivity(item), false);

  const items = [...running, ...notRunning.filter(Boolean)];
  assert.equal(items.filter(isRunningActivity).length, 3);
  assert.equal(items.some(isRunningActivity), true);
  assert.equal(notRunning.filter(Boolean).some(isRunningActivity), false);
});

test("goneItems 過濾不因 merge_check 或中斷項目結束而發出通知", () => {
  const discussion = { type: "discussion", thread: "issue-22" };
  const relay = { type: "relay", thread: "issue-22", dispatch_id: dispatchId, check_interrupted: false };
  const mergeCheck = { type: "merge_check", thread: "issue-22", status: "checking", check_interrupted: false };
  const mergeInterrupted = { type: "merge_check", thread: "issue-22", status: "interrupted", check_interrupted: true };
  const checkInterrupted = { type: "check_interrupted", thread: "issue-22", status: "check_aborted" };
  const gone = finishedActivities([discussion, relay, mergeCheck, mergeInterrupted, checkInterrupted], [])
    .filter((item) => isRunningActivity(item) && ["discussion", "relay"].includes(item.type));
  assert.deepEqual(gone, [discussion, relay]);
});
