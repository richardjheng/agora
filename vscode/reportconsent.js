const path = require("path");

const REPORT_REPO = "richardjheng/agora";
const REVIEW_REPORT_DRAFT = "檢視回報草稿";
const CONSENT_NOTICE = "預設已排除 .env、金鑰、.git、.agora；平台審核仍可能拒絕";

function reportDraftAction(record) {
  const file = record?.report_draft?.path;
  return typeof file === "string" && path.isAbsolute(file) && path.basename(file) === "draft.md"
    ? { label: REVIEW_REPORT_DRAFT, path: file } : undefined;
}

function reportConfirmation(draft, markdown) {
  const firstLine = markdown.split(/\r\n|\n|\r/).find((line) => line.trim())?.trim();
  const title = (firstLine?.startsWith("# ") && firstLine.slice(2).trim())
    || `[${draft.code || "AGORA"}] ${draft.operation || "unknown"} 問題回報`;
  return `要將「${title}」送出到 ${REPORT_REPO}（公開 GitHub repo）嗎？`;
}

function reportPrefillUrl(summary) {
  // The CLI echoes the draft before its final result. Only trust the fallback line after its prompt.
  const lines = summary.trimEnd().split(/\r?\n/);
  const candidate = lines.pop()?.trim();
  if (!lines.pop()?.endsWith("請改用以下預填網址手動送出：") || !candidate?.startsWith("https://")) return undefined;
  try {
    const url = new URL(candidate);
    if (url.origin === "https://github.com" && !url.username && !url.password
      && url.pathname === `/${REPORT_REPO}/issues/new`) return url.href;
  } catch {
    return undefined;
  }
}

function consentSummary(record) {
  if (!record) return `此工作區目前沒有有效的外送同意紀錄。\n\n${CONSENT_NOTICE}`;
  const list = (values) => Array.isArray(values) && values.length ? values.join("、") : "無";
  const days = record.expires_days;
  return [
    `工作區：${record.workspace || "未提供"}`,
    `接收方：${list(record.recipients)}`,
    `用途：${record.purpose || "未提供"}`,
    `資料類別：${list(record.data_classes)}`,
    `允許的 glob：${list(record.allow_paths)}`,
    `${days ? "額外排除" : "排除"}的 glob：${list(record.deny_paths)}`,
    days ? `效期：${days} 天` : `到期時間：${record.expires_at || "未提供"}`,
    record.granted_by && `授權人：${record.granted_by}`,
    record.granted_at && `授權時間：${record.granted_at}`,
    "",
    CONSENT_NOTICE,
  ].filter((line) => line !== undefined && line !== null && line !== false).join("\n");
}

module.exports = { reportDraftAction, reportConfirmation, reportPrefillUrl, consentSummary };
