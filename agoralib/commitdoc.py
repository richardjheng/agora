"""Structural checks for dispatch commit messages."""

import fnmatch
import re
import subprocess
from pathlib import Path

from agoralib import checkqueue, config, executables, quota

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
TRAILER_LINE = re.compile(r"[\w-]+:\s*.*")
ISSUE_REFERENCE = re.compile(
    r"(?:fix(?:es|ed)?|clos(?:e|es|ed)|resolv(?:e|es|ed)|refs?|see|part[ \t]+of)"
    r"[ \t]+(?:[a-z0-9-]+/[a-z0-9_.-]+)?#[0-9]+[ \t]*",
    re.IGNORECASE | re.ASCII,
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


def _issue_start(lines, end):
    while end > 1 and ISSUE_REFERENCE.fullmatch(lines[end - 1]):
        end -= 1
    return end


def _trailer_block(lines):
    """Return the starts of the issue references and trailers in the final block."""
    trailer_start = len(lines)
    while trailer_start > 1 and TRAILER_LINE.fullmatch(lines[trailer_start - 1]):
        trailer_start -= 1
    if trailer_start < len(lines):
        issue_start = _issue_start(lines, trailer_start)
        if issue_start == 1 or not lines[issue_start - 1].strip():
            return issue_start, trailer_start
    return len(lines), len(lines)


def append_trailers(message, trailers):
    """Append trailers, separating any preceding issue references for Git."""
    message = message.rstrip()
    lines = message.splitlines()
    issue_start, trailer_start = _trailer_block(lines)
    if issue_start < trailer_start:
        original_lines = message.splitlines(keepends=True)
        prefix = "".join(original_lines[:trailer_start])
        newline = "\r\n" if prefix.endswith("\r\n") else "\n"
        message = prefix + newline + "".join(original_lines[trailer_start:])
    separator = "\n" if trailer_start < len(lines) else "\n\n"
    return message + separator + "\n".join(trailers) + "\n"


def parse(message):
    """Parse summary, sections (why/evidence/boundaries), and Agora-Doc trailers."""
    lines = message.strip().splitlines()
    summary = lines[0].strip() if lines else ""
    issue_start, trailer_start = _trailer_block(lines)
    trailers = [line.split(":", 1)[1].strip() for line in lines[trailer_start:]
                if line.startswith("Agora-Doc:")]
    references = lines[issue_start:trailer_start]
    if issue_start == trailer_start < len(lines):
        # Finalize writes references as a separate paragraph. Recover them for merge.
        ref_end = trailer_start
        while ref_end > 1 and not lines[ref_end - 1].strip():
            ref_end -= 1
        ref_start = _issue_start(lines, ref_end)
        if ref_start < ref_end and (ref_start == 1 or not lines[ref_start - 1].strip()):
            issue_start = ref_start
            references = lines[ref_start:ref_end]
    sections = {}
    duplicates = []
    current = None
    for line in lines[1:issue_start]:
        match = re.fullmatch(r"##\s+(.+?)\s*", line)
        if match:
            current = HEADINGS.get(match[1].casefold())
            if current in sections:
                duplicates.append(current)
            if current:
                sections.setdefault(current, [])
        elif current:
            sections[current].append(line)
    parsed_sections = {
        field: "\n".join(sections[field]).strip()
        for field in ("why", "evidence", "boundaries")
        if field in sections
    }
    return {
        "summary": summary,
        "sections": parsed_sections,
        "duplicates": duplicates,
        "doc_trailers": trailers,
        "issue_references": references,
    }


def check(message, paths, rules):
    """Return structured defects. Content accuracy remains a review decision."""
    parsed = parse(message)
    summary = parsed["summary"]
    trailers = parsed["doc_trailers"]
    defects = []
    kind = trailers[0] if len(trailers) == 1 else None
    if kind not in ("behavior", "docs-only"):
        reason = "需要唯一的 behavior 或 docs-only trailer"
        if not trailers and any(line.lstrip().startswith("Agora-Doc:") for line in message.splitlines()):
            reason = "Agora-Doc 需位於訊息末尾的 trailer 區塊。請將它放在最後一段，並在 trailer 區塊上方空一行。"
        defects.append({"field": "Agora-Doc", "reason": reason})
    if not _substantive(summary) or PLACEHOLDER.search(summary) or summary.startswith("#"):
        defects.append({"field": "summary", "reason": "缺少一行實質摘要"})
    for field in parsed["duplicates"]:
        defects.append({"field": field, "reason": "段落重複"})
    for field in ("why", "evidence", "boundaries"):
        paragraph = parsed["sections"].get(field, "")
        if not _substantive(paragraph) or PLACEHOLDER.search(paragraph):
            defects.append({"field": field, "reason": "缺少段落、實質內容或仍有範本佔位符"})
    evidence = parsed["sections"].get("evidence", "")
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


def _git_output(root: Path, *args: str) -> str:
    proc = subprocess.run(
        [executables.git(root), *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        **quota.NO_WINDOW,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ValueError(f"git {' '.join(args)} 失敗：{detail or f'exit={proc.returncode}'}")
    return proc.stdout


def _strip_trailing_git_comments(message: str) -> str:
    lines = message.splitlines()
    while lines and (not lines[-1].strip() or lines[-1].lstrip().startswith("#")):
        lines.pop()
    return "\n".join(lines) + ("\n" if lines else "")


def run_commit_check(root: Path, control_root: Path, *, message_file=None, rev=None):
    """Run commit-doc check on a message file (staged changes) or an existing commit (--rev)."""
    if bool(message_file) == bool(rev):
        raise ValueError("請指定訊息檔路徑，或使用 --rev <commit>（兩者擇一）。")
    rules, output = config.effective_commit_doc_settings(
        control_root, config.load(control_root, strict=True).get("commit_doc")
    )
    if rules["mode"] == "off":
        return 0, ["commit_doc 模式為 off，略過檢查。"]

    if rev:
        message = _git_output(root, "log", "-1", "--format=%B", rev)
        raw_paths = _git_output(
            root, "diff-tree", "-m", "--first-parent", "--no-commit-id", "--name-only", "-r", "--root", "--no-renames", "-z", rev
        )
    else:
        path = Path(message_file)
        if not path.is_absolute():
            candidate = Path.cwd() / path
            path = candidate if candidate.exists() else root / path
        message = _strip_trailing_git_comments(path.read_text(encoding="utf-8"))
        raw_paths = _git_output(root, "diff", "--cached", "--name-only", "--no-renames", "-z")

    paths = [p for p in raw_paths.split("\0") if p]
    defects = check(message, paths, rules)
    if not defects:
        return 0, [*output, f"commit-check 通過（mode={rules['mode']}）。"]

    output.append(f"commit-check 發現 {len(defects)} 項缺項（mode={rules['mode']}）：")
    for item in defects:
        output.append(f"- {item['field']}: {item['reason']}")
    output.append("")
    output.append("參考範本：")
    output.append(template(rules).rstrip())
    if rules["mode"] == "warn":
        output.append("commit_doc 模式為 warn，僅提醒不阻擋。")
        return 0, output
    return 1, output
