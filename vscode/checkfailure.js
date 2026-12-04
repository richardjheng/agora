const path = require("path");

function baselineSummary(classification) {
  if (!classification) return "";
  if (classification.pending === true) return "基準比對進行中";
  const counts = ["new", "preexisting", "flaky", "unparsed"]
    .map((field) => Array.isArray(classification[field]) ? classification[field].length : 0);
  const [newFailures, preexisting, flaky, unparsed] = counts;
  if (flaky && !(newFailures || preexisting || unparsed)) {
    return "唯一失敗為不穩定項目，可用 finalize 重跑完整驗證";
  }
  const labels = ["新失敗", "既有失敗", "不穩定", "無法比對"];
  return counts.map((count, i) => count ? `${labels[i]} ${count} 項` : "").filter(Boolean).join("、");
}

function checkFailureDetails(relay) {
  const result = relay?.check_result;
  if (relay?.status !== "failed"
    || !["check_failed", "check_failed_preexisting"].includes(relay.commit_status)
    || !result || typeof result !== "object" || Array.isArray(result)
    || !Number.isInteger(result.exit_code) || result.exit_code === 0) {
    return undefined;
  }
  const label = "收尾驗證失敗";
  const text = relay.check_failure_summary?.text;
  const summary = [typeof text === "string" ? text.trim() : "", baselineSummary(relay.baseline_classification)]
    .filter(Boolean).join("；");
  const notification = summary ? `${label}（${summary}），成果保留未提交` : `${label}，成果保留未提交`;
  return { label, summary, notification };
}

function isRunningActivity(item) {
  return !!item
    && ["discussion", "relay", "merge_check"].includes(item.type)
    && item.check_interrupted !== true;
}

function finishedActivities(before, current) {
  const key = (item) => JSON.stringify([
    item.type, item.thread, item.type === "relay" ? item.dispatch_id || null : null,
  ]);
  const active = new Set(current.map(key));
  return before.filter((item) => !active.has(key(item)));
}

function checkInterruptionDetails(relay) {
  const aborted = relay?.status === "check_aborted";
  if (!aborted && relay?.status !== "check_timeout") return undefined;
  const command = typeof relay.recovery_command === "string" && relay.recovery_command.trim()
    ? relay.recovery_command : undefined;
  return { warn: !aborted, icon: aborted ? "debug-pause" : "clock", command };
}

function dispatchDirectory(threadDir, dispatchId) {
  if (typeof dispatchId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(dispatchId)) return undefined;
  return path.join(threadDir, "dispatches", dispatchId);
}

function finishedRelay(dispatchId, latest, archived, manifest) {
  if (!dispatchId) return latest;
  const relay = latest?.dispatch_id === dispatchId ? latest : archived;
  if (relay?.dispatch_id !== dispatchId) return undefined;
  // The archive retains the terminal status and model fields, which the manifest lacks.
  if (manifest?.dispatch_id !== dispatchId) return relay;
  return {
    ...manifest, ...relay,
    report_draft: relay.report_draft ?? manifest.report_draft,
    baseline_classification: relay.baseline_classification ?? manifest.baseline_classification,
    recovery_command: relay.recovery_command ?? manifest.recovery_command,
  };
}

function consumeFinalizedCheck(pending, key, ...records) {
  const failure = pending.get(key);
  if (!failure?.dispatch_id) return undefined;
  const committed = records.find((record) =>
    record?.dispatch_id === failure.dispatch_id && record.commit_status === "committed");
  if (!committed) return undefined;
  const remaining = new Map(pending);
  remaining.delete(key);
  return { relay: committed, remaining };
}

function interruptedCheck(item) {
  if (item?.check_interrupted !== true) return undefined;
  const thread = JSON.stringify(item.thread);
  const dispatch = item.dispatch_id ? ` --dispatch-id ${JSON.stringify(item.dispatch_id)}` : "";
  return { label: "整合驗證已中斷，請重跑", command: `agora merge ${thread}${dispatch}` };
}

function checkLogPath(threadDir, dispatchId, relay) {
  if (!dispatchId || relay?.dispatch_id !== dispatchId || !checkFailureDetails(relay)) return undefined;
  const directory = dispatchDirectory(threadDir, dispatchId);
  if (!directory) return undefined;
  const logs = [relay.check_failure_summary?.log, relay.check_result.log];
  return logs.find((log) => typeof log === "string" && path.isAbsolute(log)) || path.join(directory, "check.log");
}

module.exports = {
  baselineSummary, checkFailureDetails, finishedActivities, dispatchDirectory, finishedRelay, checkLogPath,
  consumeFinalizedCheck, interruptedCheck, checkInterruptionDetails, isRunningActivity,
};
