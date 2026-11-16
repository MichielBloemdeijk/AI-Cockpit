"""Where a worker's own file tools may not go (docs/jarvis-tasks/18-worker-access.md).

A worker reads every drive and writes anywhere except credential stores and,
for writes, the Windows system folders. Where the work belongs is a hint in the
brief, not a fence. In trusted mode a shell still reaches everything the
owner's Windows user can: these checks guide the file tools and the
instructions, they don't sandbox commands.
"""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path

from app.config import settings

# File names that hold keys or tokens wherever they are.
DENIED_NAMES = (".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*", "id_ed25519*", "id_ecdsa*",
                ".git-credentials", ".npmrc", ".pypirc", ".netrc", "_netrc")
ALLOWED_NAMES = (".env.example", ".env.sample", ".env.template")


def _home() -> Path:
    return Path.home()


def denied_folders() -> list[Path]:
    """Credential stores and Jarvis's own secrets: never read or written by a worker's file tools."""
    home, local, roaming = _home(), Path(os.environ.get("LOCALAPPDATA") or _home() / "AppData/Local"), \
        Path(os.environ.get("APPDATA") or _home() / "AppData/Roaming")
    folders = [
        home / ".ssh", home / ".aws", home / ".azure", home / ".config" / "gcloud", home / ".gnupg",
        home / ".docker", home / ".kube", home / ".claude", home / ".codex",
        local / "Google" / "Chrome" / "User Data", local / "Microsoft" / "Edge" / "User Data",
        local / "BraveSoftware", roaming / "Mozilla" / "Firefox" / "Profiles", roaming / "Opera Software",
        local / "1Password", roaming / "1Password", roaming / "Bitwarden", roaming / "KeePass",
        local / "Microsoft" / "Credentials", roaming / "Microsoft" / "Credentials",
        roaming / "Microsoft" / "Protect", local / "Packages" / "Microsoft.WindowsTerminal_8wekyb3d8bbwe" / "LocalState",
        # Jarvis's worker logins and its own browser's sign-ins.
        settings.codex_profiles_path, settings.codex_subscription_profile_path, settings.claude_profiles_path,
        settings.claude_subscription_profile_path, settings.claude_orchestration_profile_path,
        settings.task_orchestration_profile_path, settings.home_root / ".cockpit" / "jarvis" / "browser-profile",
    ]
    folders += [Path(value.strip()) for value in settings.task_deny_paths.split(",") if value.strip()]
    return folders


def denied_files() -> list[Path]:
    """Jarvis's databases hold app secrets and the Google sign-in; the debug tools read them safely."""
    data = settings.data_root / "data"
    return [path for path in data.glob("*.db*")] if data.is_dir() else []


def system_folders() -> list[Path]:
    """Written only by installers, never by a worker."""
    root = Path(os.environ.get("SystemRoot") or "C:/Windows")
    return [root, Path(os.environ.get("ProgramFiles") or "C:/Program Files"),
            Path(os.environ.get("ProgramFiles(x86)") or "C:/Program Files (x86)"),
            Path(os.environ.get("ProgramData") or "C:/ProgramData")]


def _key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _under(path: Path, folder: Path) -> bool:
    inner, outer = _key(path), _key(folder)
    return inner == outer or inner.startswith(outer.rstrip("\\/") + os.sep)


def denied(path: str | Path, *, write: bool = False) -> str | None:
    """Why a worker's file tools may not touch `path`, or None."""
    resolved = Path(path)
    name = resolved.name.casefold()
    if name not in ALLOWED_NAMES and any(fnmatch.fnmatch(name, pattern) for pattern in DENIED_NAMES):
        return f"{resolved.name} holds credentials; workers don't read or write it"
    if any(_key(resolved) == _key(file) for file in denied_files()):
        return "Jarvis's databases hold secrets; use the debug tools to read them"
    if folder := next((folder for folder in denied_folders() if _under(resolved, folder)), None):
        return f"{folder} holds credentials or sign-ins; workers don't read or write it"
    if write and (folder := next((folder for folder in system_folders() if _under(resolved, folder)), None)):
        return f"{folder} is a system folder; workers don't write there"
    return None


def instructions() -> str:
    """The same rules in words, for the worker's own shell, which no check reaches."""
    return ("Never read or change credential stores, even with a command: .env files (not .env.example), keys "
            "(.pem, .key, id_rsa), ~/.ssh, ~/.aws, ~/.config/gcloud, ~/.claude, ~/.codex, browser profiles, "
            "password managers, Jarvis's worker and browser profiles, and the databases in "
            f"{settings.data_root / 'data'} (use the debug tools for those). Never write in C:\\Windows, "
            "Program Files or ProgramData.")
