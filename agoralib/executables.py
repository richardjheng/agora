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


def _in_exact_dirs(directory: Path, lexical_dirs: Tuple[str, ...],
                   resolved_dirs: Tuple[str, ...]) -> bool:
    if not lexical_dirs and not resolved_dirs:
        return False
    if os.path.normcase(os.path.abspath(directory)) in lexical_dirs:
        return True
    try:
        resolved = os.path.normcase(os.path.realpath(directory))
    except OSError:
        return False
    return resolved in resolved_dirs or resolved in lexical_dirs


def _resolve_candidate(candidate: Path, lexical_roots: Tuple[str, ...],
                       resolved_roots: Tuple[str, ...],
                       exact_lexical: Tuple[str, ...] = (),
                       exact_resolved: Tuple[str, ...] = ()) -> Optional[Path]:
    if not candidate.is_absolute():
        return None
    try:
        # Check cheap lexical exclusions and file existence before calling realpath() syscalls.
        if (_under_any(os.path.abspath(candidate), lexical_roots)
                or os.path.normcase(os.path.abspath(candidate.parent)) in exact_lexical
                or not candidate.is_file()):
            return None
        if _in_exact_dirs(candidate.parent, exact_lexical, exact_resolved):
            return None
        resolved = candidate.resolve(strict=True)
        if (_under_any(os.fspath(resolved), resolved_roots + lexical_roots)
                or _in_exact_dirs(resolved.parent, exact_lexical, exact_resolved)):
            return None
        if resolved.is_file() and (sys.platform.startswith("win") or os.access(resolved, os.X_OK)):
            return resolved
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def exact_excluded_dirs() -> Tuple[Path, ...]:
    """Return directories excluded only at their own level (non-recursively), such as cwd."""
    return (Path.cwd(),)


def resolve_executable(candidate: Path, excluded_roots: Tuple[Path, ...],
                       *, exact_dirs: Optional[Tuple[Path, ...]] = None) -> Optional[Path]:
    if exact_dirs is None:
        exact_dirs = exact_excluded_dirs()
    return _resolve_candidate(candidate, *_excluded_paths(excluded_roots), *_excluded_paths(exact_dirs))


def resolve_trusted_executable(name: str, excluded_roots: Tuple[Path, ...],
                               *, exact_dirs: Optional[Tuple[Path, ...]] = None) -> Optional[Path]:
    """Search absolute host PATH entries in PATH and PATHEXT order."""
    extensions = [""]
    if sys.platform.startswith("win"):
        pathext = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.WS;.MSC"
        extensions = [ext for ext in pathext.split(";") if ext]
    if exact_dirs is None:
        exact_dirs = exact_excluded_dirs()
    lexical_roots, resolved_roots = _excluded_paths(excluded_roots)
    exact_lexical, exact_resolved = _excluded_paths(exact_dirs)
    seen_dirs = set()
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        lexical_dir = os.path.normcase(os.path.abspath(directory))
        if lexical_dir in seen_dirs:
            continue
        seen_dirs.add(lexical_dir)
        if _under_any(lexical_dir, lexical_roots) or lexical_dir in exact_lexical:
            continue
        for extension in extensions:
            resolved = _resolve_candidate(
                directory / (name + extension),
                lexical_roots,
                resolved_roots,
                exact_lexical,
                exact_resolved,
            )
            if resolved is not None:
                # A PATH directory may point into an excluded root even if its executable points back out.
                if _under_any(os.path.realpath(directory), resolved_roots):
                    break
                return resolved
    return None


def _import_config():
    if __package__:
        from agoralib import config
        return config
    import config
    return config


def resolve_configured_executable(raw_path: str, excluded_roots: Tuple[Path, ...],
                                  *, env_name: str = "") -> Path:
    """Validate an explicit user override path without accepting relative or workspace paths."""
    label = f"{env_name}={raw_path}" if env_name else raw_path
    if not raw_path or not raw_path.strip():
        raise FileNotFoundError(f"設定的執行檔路徑為空：{label}")
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        raise FileNotFoundError(f"拒絕相對路徑設定 {label}：請提供存在的絕對路徑")
    lexical_roots, resolved_roots = _excluded_paths(excluded_roots)
    if _under_any(os.path.abspath(candidate), lexical_roots):
        raise FileNotFoundError(f"拒絕指向工作區或受控目錄內的執行檔 {label}")
    if not candidate.is_file():
        raise FileNotFoundError(f"指定的執行檔不存在：{label}")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise FileNotFoundError(f"無法解析執行檔路徑 {label}：{exc}") from exc
    if _under_any(os.fspath(resolved), resolved_roots + lexical_roots):
        raise FileNotFoundError(f"拒絕解析後指向工作區或受控目錄內的執行檔 {label}")
    if not resolved.is_file() or (not sys.platform.startswith("win") and not os.access(resolved, os.X_OK)):
        raise FileNotFoundError(f"指定的路徑不可執行：{label}")
    return resolved


def excluded_roots(*directories: Path) -> Tuple[Path, ...]:
    """Return recursive exclusion roots: explicit targets, Agora env roots, and workspace/control/worktree roots.

    Process cwd itself is handled non-recursively via exact_excluded_dirs(), while any workspace
    or control root discovered from cwd is still excluded recursively.
    """
    config = _import_config()

    explicit = [*map(Path, directories)]
    env_dirs = [Path(value) for var in ("AGORA_WORKSPACE", "AGORA_WORKTREE", "AGORA_CONTROL_ROOT")
                if (value := os.environ.get(var))]
    roots = dict.fromkeys((*explicit, *env_dirs))
    for directory in (*roots, Path.cwd()):
        control = config.resolve_control_root(directory)
        if control != directory:
            roots[control] = None
            roots[control / ".agora" / "worktrees"] = None
        elif directory in roots and (directory / ".agora").is_dir() and not config.is_global_agora_dir(directory / ".agora"):
            roots[control / ".agora" / "worktrees"] = None
        project = config.find_root(directory)
        if project is not None:
            roots[project] = None
            roots[project / ".agora" / "worktrees"] = None
    return tuple(roots)


def git_excluded_roots(*directories: Path) -> Tuple[Path, ...]:
    return excluded_roots(*directories)


def git(cwd: Path) -> str:
    """Return an absolute Git path for a subprocess running in cwd."""
    found = resolve_trusted_executable("git", git_excluded_roots(cwd))
    if found is None:
        raise RuntimeError("找不到可信的 Git 執行檔。請檢查 Git 安裝與 PATH 是否包含工作區外的絕對安裝路徑。")
    return str(found)


def _windows_system32_dir() -> Path:
    """Return the Windows System32 directory from SystemRoot, GetSystemDirectoryW, or C:\\Windows."""
    system_root = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT")
    if system_root and system_root.strip():
        candidate = Path(system_root.strip())
        if candidate.is_absolute():
            return candidate / "System32"
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        length = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
        if 0 < length < len(buf):
            candidate = Path(buf.value)
            if candidate.is_absolute():
                return candidate
        elif length >= len(buf):
            buf = ctypes.create_unicode_buffer(length)
            if ctypes.windll.kernel32.GetSystemDirectoryW(buf, length) > 0:
                candidate = Path(buf.value)
                if candidate.is_absolute():
                    return candidate
    except (OSError, AttributeError):
        pass
    return Path("C:/Windows/System32")


def resolve_windows_system_executable(name: str) -> Optional[Path]:
    """Return the existing absolute path of a Windows System32 executable without searching PATH."""
    filename = name if name.lower().endswith(".exe") else f"{name}.exe"
    candidate = _windows_system32_dir() / filename
    if not candidate.is_absolute():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved.is_file():
        return resolved
    return None
