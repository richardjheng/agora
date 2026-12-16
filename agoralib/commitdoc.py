"""Structural checks for dispatch commit messages."""

import fnmatch
import re

from agoralib import checkqueue

DOCS_PATHS = ("*.md", "docs/**")
BEHAVIOR_PATHS = (
    "skills/**", "SKILL.md", "**/SKILL.md", "AGENTS.md", "CLAUDE.md", "GEMINI.md",
    "**/AGENTS.md", "**/CLAUDE.md", "**/GEMINI.md", ".claude/**", ".agents/**",
)
HEADINGS = {"為什麼": "why", "why": "why", "證據": "evidence", "evidence": "evidence",
            "邊界": "boundaries", "boundaries": "boundaries"}
PLACEHOLDER = re.compile(
    r"<!--|\{\{[^{}\n]+\}\}|[\[<][^\]>\n]*(?:請填|填寫|佔位|replace|insert|describe|TBD|TODO|placeholder)"
    r"[^\]>\n]*[\]>]", re.I
)
EMPTY = re.compile(r"(?:無|略|待補|待填|不適用|n/?a|none|tbd|todo|not applicable|[-–—]+)", re.I)
EVIDENCE = re.compile(
    r"https?://\S+|\b[0-9a-f]{7,64}\b|\btest_[\w.]+|\bTest\w+\.\w+\b|"
    r"\d+(?:\.\d+)?|\b(?:pytest|unittest)\s+\S+", re.I
)
PYTEST_SUMMARY = re.compile(
    r"\d+ (?:passed|failed|skipped|errors?|deselected|xfailed|xpassed|warnings?)"
    r"(?:, \d+ (?:passed|failed|skipped|errors?|deselected|xfailed|xpassed|warnings?))*"
    r"(?: in \d+(?:\.\d+)?s(?: \(\d+:\d+:\d+\))?)?"
)


def template(rules):
    if rules["lang"] == "en":
        summary = "[Replace with a one-line summary]"
        sections = (
            ("Why", "Describe the purpose and any alternative you considered"),
            ("Evidence", "For behavior changes, cite a test name, number, link or commit SHA"),
            ("Boundaries", "Describe the scope and when to revert"),
        )
        note = "For docs-only changes, one substantive sentence per section is enough. Explain any N/A."
    else:
        summary = "[請填寫一行摘要]"
        sections = (
            ("為什麼", "請填寫變更目的與考量過的替代方案"),
            ("證據", "行為變更請填寫測試名稱、數字、連結或 commit SHA"),
            ("邊界", "請填寫影響範圍與回滾條件"),
        )
        note = "純文件變更每段可簡寫一句。若不適用，請附理由。"
    labels = [f"## {name}\n[{hint}]" for name, hint in sections]
    for item in rules["extra_evidence"]:
        labels[1] += f"\n- {item}: [TODO]"
    return "\n\n".join([summary, *labels, f"<!-- {note} -->\n\nAgora-Doc: behavior|docs-only"]) + "\n"


def _substantive(value):
    lines = [line.strip(" \t-*`。.!！:：") for line in value.splitlines()]
    return any(line and not EMPTY.fullmatch(line) for line in lines)


def check(message, paths, rules):
    """Return structured defects. Content accuracy remains a review decision."""
    lines = message.strip().splitlines()
    summary = lines[0].strip() if lines else ""
    sections = {}
    current = None
    defects = []
    trailers = []
    body = lines[1:]
    trailer_start = len(body)
    while trailer_start and re.fullmatch(r"[\w-]+:\s*.*", body[trailer_start - 1]):
        trailer_start -= 1
    if trailer_start == 0 or not body[trailer_start - 1].strip():
        trailers = [line.split(":", 1)[1].strip() for line in body[trailer_start:]
                    if line.startswith("Agora-Doc:")]
        body = body[:trailer_start]
    kind = trailers[0] if len(trailers) == 1 else None
    if kind not in ("behavior", "docs-only"):
        defects.append({"field": "Agora-Doc", "reason": "需要唯一的 behavior 或 docs-only trailer"})
    if not _substantive(summary) or PLACEHOLDER.search(summary) or summary.startswith("#"):
        defects.append({"field": "summary", "reason": "缺少一行實質摘要"})
    for line in body:
        match = re.fullmatch(r"##\s+(.+?)\s*", line)
        if match:
            current = HEADINGS.get(match[1].casefold())
            if current in sections:
                defects.append({"field": current, "reason": "段落重複"})
            if current:
                sections.setdefault(current, [])
        elif current:
            sections[current].append(line)
    for field in ("why", "evidence", "boundaries"):
        paragraph = "\n".join(sections.get(field, ())).strip()
        if not _substantive(paragraph) or PLACEHOLDER.search(paragraph):
            defects.append({"field": field, "reason": "缺少段落、實質內容或仍有範本佔位符"})
    evidence = "\n".join(sections.get("evidence", ()))
    if kind == "behavior" and not EVIDENCE.search(evidence):
        defects.append({"field": "evidence", "reason": "需要測試名稱、數字、連結或 commit SHA"})
    for item in rules["extra_evidence"]:
        if item.casefold() not in evidence.casefold():
            defects.append({"field": "evidence", "reason": f"缺少 {item}"})
    if kind == "docs-only":
        for path in paths:
            if (any(fnmatch.fnmatchcase(path.casefold(), pat.casefold()) for pat in rules["behavior_doc_paths"])
                    or not any(fnmatch.fnmatchcase(path, pat) for pat in rules["docs_paths"])):
                defects.append({"field": "Agora-Doc", "reason": f"docs-only 不涵蓋 {path}", "path": path})
    return defects


def check_summary(meta, *, include_pytest=False):
    result = meta.get("check_result") or {}
    if not result:
        return "無紀錄"
    interruption = checkqueue.interruption_summary(result)
    if interruption:
        return interruption
    code = result.get("exit_code")
    status = f"exit={code}"
    if code != 0 and meta.get("preexisting_approval"):
        status += "（已核准既有失敗）"
    summary_lines = []
    for line in (result.get("output_tail") or "").splitlines():
        line = line.strip()
        if line.startswith(("Ran ", "OK", "FAILED", "語法檢查", "驗證結果")):
            summary_lines.append(line)
        elif include_pytest:
            candidate = line.strip("= ")
            if PYTEST_SUMMARY.fullmatch(candidate):
                summary_lines.append(candidate)
    if summary_lines:
        return f"{status}；{' / '.join(summary_lines[-3:])}"
    return status
