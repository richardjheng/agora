"""Resolve host executables without searching workspace directories."""

import os
import sys
from pathlib import Path
from typing import Optional, Tuple


def _under_any(path: str, roots: Tuple[str, ...]) -> bool:
    path = os.path.normcase(path)
    for root in roots:
        try:
            if os.path.commonpath((path, root)) == root:
                return True
        except ValueError:
            continue
    return False


def is_within(child: Path, parent: Path) -> bool:
    """Check containment using both lexical and resolved paths."""
    return (
        _under_any(os.path.abspath(child), (os.path.normcase(os.path.abspath(parent)),))
        or _under_any(os.path.realpath(child), (os.path.normcase(os.path.realpath(parent)),))
    )


def _excluded_paths(roots: Tuple[Path, ...]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    return (
        tuple(os.path.normcase(os.path.abspath(root)) for root in roots),
        tuple(os.path.normcase(os.path.realpath(root)) for root in roots),
    )


def _resolve_candidate(candidate: Path, lexical_roots: Tuple[str, ...],
                       resolved_roots: Tuple[str, ...]) -> Optional[Path]:
    if not candidate.is_absolute():
        return None
    try:
        if _under_any(os.path.abspath(candidate), lexical_roots) or not candidate.is_file():
            return None
        resolved = candidate.resolve(strict=True)
        if _under_any(os.fspath(resolved), resolved_roots + lexical_roots):
            return None
        if resolved.is_file() and (sys.platform.startswith("win") or os.access(resolved, os.X_OK)):
            return resolved
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def resolve_executable(candidate: Path, excluded_roots: Tuple[Path, ...]) -> Optional[Path]:
    return _resolve_candidate(candidate, *_excluded_paths(excluded_roots))


def resolve_trusted_executable(name: str, excluded_roots: Tuple[Path, ...]) -> Optional[Path]:
    """Search absolute host PATH entries in PATH and PATHEXT order."""
    extensions = [""]
    if sys.platform.startswith("win"):
        pathext = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.WS;.MSC"
        extensions = [ext for ext in pathext.split(";") if ext]
    lexical_roots, resolved_roots = _excluded_paths(excluded_roots)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        directory = Path(entry)
        if not directory.is_absolute() or _under_any(os.path.abspath(directory), lexical_roots):
            continue
        for extension in extensions:
            resolved = _resolve_candidate(directory / (name + extension), lexical_roots, resolved_roots)
            if resolved is not None:
                # A PATH directory may point into an excluded root even if its executable points back out.
                if _under_any(os.path.realpath(directory), resolved_roots):
                    break
                return resolved
    return None


def git_excluded_roots(*directories: Path) -> Tuple[Path, ...]:
    from agoralib import config

    roots = dict.fromkeys((Path.cwd(), *map(Path, directories)))
    for directory in tuple(roots):
        control = config.resolve_control_root(directory)
        if control != directory:
            roots[control] = None
            roots[control / ".agora" / "worktrees"] = None
        project = config.find_root(directory)
        if project is not None:
            roots[project] = None
            roots[project / ".agora" / "worktrees"] = None
    return tuple(roots)


def git(cwd: Path) -> str:
    """Return an absolute Git path for a subprocess running in cwd."""
    found = resolve_trusted_executable("git", git_excluded_roots(cwd))
    if found is None:
        raise RuntimeError("找不到可信的 Git 執行檔。請檢查 Git 安裝與 PATH 是否包含工作區外的絕對安裝路徑。")
    return str(found)
