const path = require("path");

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
  const summary = typeof text === "string" ? text.trim() : "";
  const notification = summary ? `${label}（${summary}），成果保留未提交` : `${label}，成果保留未提交`;
  return { label, summary, notification };
}

function finishedActivities(before, current) {
  const key = (item) => JSON.stringify([
    item.type, item.thread, item.type === "relay" ? item.dispatch_id || null : null,
  ]);
  const active = new Set(current.map(key));
  return before.filter((item) => !active.has(key(item)));
}

function dispatchDirectory(threadDir, dispatchId) {
  if (typeof dispatchId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(dispatchId)) return undefined;
  return path.join(threadDir, "dispatches", dispatchId);
}

function finishedRelay(dispatchId, latest, archived, manifest) {
  if (!dispatchId || latest?.dispatch_id === dispatchId) return latest;
  if (archived?.dispatch_id !== dispatchId) return undefined;
  // The archive retains the terminal status and model fields, which the manifest lacks.
  return manifest?.dispatch_id === dispatchId ? { ...manifest, ...archived } : archived;
}

function checkLogPath(threadDir, dispatchId, relay) {
  if (!dispatchId || relay?.dispatch_id !== dispatchId || !checkFailureDetails(relay)) return undefined;
  const directory = dispatchDirectory(threadDir, dispatchId);
  if (!directory) return undefined;
  const logs = [relay.check_failure_summary?.log, relay.check_result.log];
  return logs.find((log) => typeof log === "string" && path.isAbsolute(log)) || path.join(directory, "check.log");
}

module.exports = { checkFailureDetails, finishedActivities, dispatchDirectory, finishedRelay, checkLogPath };
