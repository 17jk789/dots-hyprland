#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CachyOS als nachrangige Paketquelle für Arch Linux einrichten.

Das Programm aktiviert ausschließlich das allgemeine [cachyos]-Repository.
Arch-Repositories bleiben davor und behalten damit bei Paketduplikaten Vorrang.
Es installiert weder CachyOS-Pacman noch CPU-optimierte CachyOS-Repositories.

Aufruf:
    python3 cachyos-backup-repo.py --check
    python3 cachyos-backup-repo.py

Die Installation erfordert eine interaktive Bestätigung und sudo-Rechte.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Sequence


PACMAN_CONF = Path("/etc/pacman.conf")
PACMAN_LOCK = Path("/var/lib/pacman/db.lck")
MIRRORLIST_PATH = Path("/etc/pacman.d/cachyos-mirrorlist")
KEY_ID = "F3B607488DB35A47"
EXPECTED_KEY_FINGERPRINT = "882DCFE48E2051D48E2562ABF3B607488DB35A47"
KEYSERVER = "hkps://keyserver.ubuntu.com"
PACKAGE_BASE_URL = "https://mirror.cachyos.org/repo/x86_64/cachyos"
KEYRING_URL = (
    f"{PACKAGE_BASE_URL}/cachyos-keyring-20240331-1-any.pkg.tar.zst"
)
MIRRORLIST_URL = (
    f"{PACKAGE_BASE_URL}/cachyos-mirrorlist-27-1-any.pkg.tar.zst"
)
REPOSITORY_NAME = "cachyos"
REPOSITORY_BLOCK = (
    "# CachyOS-Repository als nachrangige Quelle; Arch-Repositories bleiben zuerst\n"
    "[cachyos]\n"
    "Include = /etc/pacman.d/cachyos-mirrorlist\n"
)
OPTIMIZED_REPOSITORIES = {
    "cachyos-v3",
    "cachyos-core-v3",
    "cachyos-extra-v3",
    "cachyos-v4",
    "cachyos-core-v4",
    "cachyos-extra-v4",
    "cachyos-znver4",
    "cachyos-core-znver4",
    "cachyos-extra-znver4",
    "cachyos-znver5",
    "cachyos-core-znver5",
    "cachyos-extra-znver5",
}


class SetupError(RuntimeError):
    """Ein erwarteter, für Benutzer verständlicher Einrichtungsfehler."""


def status(level: str, message: str, *, error: bool = False) -> None:
    """Gibt eine Meldung im JK-Gray-Linux-Statusformat aus."""
    labels = {"OK", "INFO", "WAIT", "WARN", "ERROR", "SKIP", "DEBUG"}
    if level not in labels:
        raise ValueError(f"Unsupported status level: {level}")
    stream = sys.stderr if error or level == "ERROR" else sys.stdout
    print(f"[ {level:<6}] {message}", file=stream)


def print_title() -> None:
    """Zeigt den Haupttitel mit exakt 60 Spalten an."""
    inner_width = 58
    title = "JK Gray Linux | CachyOS Backup Repository"
    centered = title.center(inner_width)
    print()
    print(f"╔{'═' * inner_width}╗")
    print(f"║{centered}║")
    print(f"╚{'═' * inner_width}╝")
    print()


def print_section(title: str) -> None:
    """Zeigt einen Abschnitt im festgelegten Rahmenformat an."""
    inner_width = 58
    print()
    print(f"┌{'─' * inner_width}┐")
    print(f"│{title[:inner_width].ljust(inner_width)}│")
    print(f"└{'─' * inner_width}┘")


def run_command(
    command: Sequence[str],
    *,
    check: bool = True,
    capture_output: bool = False,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Startet einen Prozess ohne Shell-Auswertung und prüft seinen Status."""
    environment = os.environ.copy()
    environment.update({"LANG": "C", "LC_ALL": "C"})
    try:
        result = subprocess.run(
            list(command),
            check=False,
            text=True,
            capture_output=capture_output,
            env=environment,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise SetupError(f"Required program not found: {command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SetupError(f"Command timed out: {command[0]}") from exc

    if check and result.returncode != 0:
        detail = ""
        if capture_output:
            detail = (result.stderr or result.stdout or "").strip()
        message = f"Command failed with exit code {result.returncode}: {command[0]}"
        if detail:
            message += f"\n{detail[-2000:]}"
        raise SetupError(message)
    return result


def read_os_release() -> dict[str, str]:
    """Liest die Distributionskennung ohne Shell-Ausführung aus."""
    path = Path("/etc/os-release")
    if not path.is_file():
        raise SetupError("/etc/os-release is missing; distribution check failed.")

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        if key not in {"ID", "ID_LIKE", "PRETTY_NAME"}:
            continue
        try:
            parsed = shlex.split(raw_value, posix=True)
        except ValueError as exc:
            raise SetupError(f"Invalid /etc/os-release value: {key}") from exc
        values[key] = parsed[0] if parsed else ""
    return values



def ensure_remote_package_signatures_required() -> None:
    """Verhindert Bootstrap-Installationen bei abgeschwächter Signaturprüfung."""
    global_result = run_command(
        ["pacman-conf", "--config", str(PACMAN_CONF), "SigLevel"],
        check=False,
        capture_output=True,
    )
    remote_result = run_command(
        ["pacman-conf", "--config", str(PACMAN_CONF), "RemoteFileSigLevel"],
        check=False,
        capture_output=True,
    )
    global_policy = global_result.stdout.split() if global_result.returncode == 0 else []
    remote_policy = remote_result.stdout.split() if remote_result.returncode == 0 else []
    effective_policy = remote_policy or global_policy or ["Required", "TrustedOnly"]
    policy = set(effective_policy)
    required_tokens = {"Required", "PackageRequired"}
    unsafe_tokens = {
        "Never",
        "Optional",
        "PackageOptional",
        "TrustAll",
        "PackageTrustAll",
    }
    if not policy.intersection(required_tokens) or policy.intersection(unsafe_tokens):
        raise SetupError(
            "Remote package signature verification is not strictly required. "
            "Set RemoteFileSigLevel = Required TrustedOnly (or use a secure inherited "
            "SigLevel) before installing CachyOS bootstrap packages."
        )
    status("OK", "Remote package signatures are required and trusted keys are enforced.")


def get_privilege_prefix() -> list[str]:
    """Prüft sudo und liefert das Präfix für privilegierte Befehle."""
    if os.geteuid() == 0:
        return []
    sudo_path = shutil.which("sudo")
    if not sudo_path:
        raise SetupError("Root privileges are required, but sudo was not found.")
    status("INFO", "Checking sudo permissions. Enter your password if requested.")
    run_command([sudo_path, "-v"])
    return [sudo_path]


def get_repository_list(config_path: Path) -> list[str]:
    """Liest aktive Repository-Namen über pacman-conf aus."""
    command = ["pacman-conf", "--config", str(config_path), "--repo-list"]
    result = run_command(command, capture_output=True)
    return [item.strip() for item in result.stdout.splitlines() if item.strip()]


def validate_system(*, check_only: bool) -> tuple[list[str], list[str]]:
    """Prüft Plattform, Pacman, Konfiguration und laufende Paketoperationen."""
    status("INFO", "Checking system requirements.")
    if platform.machine().lower() not in {"x86_64", "amd64"}:
        raise SetupError("This CachyOS repository setup requires x86_64.")

    os_info = read_os_release()
    distro_id = os_info.get("ID", "").lower()
    id_like = os_info.get("ID_LIKE", "").lower().split()
    supported_ids = {"arch", "cachyos", "endeavouros", "garuda", "arcolinux"}
    if distro_id not in supported_ids and "arch" not in id_like:
        detected = os_info.get("PRETTY_NAME", distro_id or "unknown")
        raise SetupError(f"Unsupported distribution: {detected}.")

    for program in ("pacman", "pacman-conf", "pacman-key"):
        if not shutil.which(program):
            raise SetupError(f"Required program not found: {program}")

    if not PACMAN_CONF.is_file() or PACMAN_CONF.is_symlink():
        raise SetupError("/etc/pacman.conf is missing or is not a regular file.")
    if PACMAN_LOCK.exists():
        raise SetupError(
            "Pacman database lock detected. Close all package managers first; "
            "never delete the lock file while a package operation may be running."
        )

    ensure_remote_package_signatures_required()
    current_repositories = get_repository_list(PACMAN_CONF)
    cachyos_repositories = [
        name for name in current_repositories if name == "cachyos" or name.startswith("cachyos-")
    ]
    if OPTIMIZED_REPOSITORIES.intersection(current_repositories):
        raise SetupError(
            "CPU-optimized CachyOS repositories are already active. "
            "This backup-only script will not modify an optimized setup."
        )
    if "cachyos" in current_repositories:
        if cachyos_repositories != ["cachyos"]:
            raise SetupError(
                "Additional CachyOS repositories are active. This backup-only script "
                "requires the general [cachyos] repository to be the only CachyOS repo."
            )
        arch_indexes = [
            current_repositories.index(name)
            for name in ("core", "extra", "multilib")
            if name in current_repositories
        ]
        cachyos_index = current_repositories.index("cachyos")
        if arch_indexes and cachyos_index < max(arch_indexes):
            raise SetupError(
                "The existing [cachyos] repository is ordered before an Arch repository. "
                "This script will not silently change an existing repository priority."
            )
        if not MIRRORLIST_PATH.is_file() or MIRRORLIST_PATH.stat().st_size == 0:
            raise SetupError(
                "The [cachyos] repository exists, but its mirrorlist is missing or empty. "
                "Repair the existing configuration before continuing."
            )
        status("SKIP", "The general [cachyos] repository is already configured after Arch.")
        return current_repositories, []
    if cachyos_repositories:
        raise SetupError(
            "Other CachyOS repositories are active. Inspect /etc/pacman.conf "
            "before using the backup-only setup."
        )

    # pacman-conf dient zugleich als Parserprüfung der bestehenden Konfiguration.
    status("OK", f"Distribution detected: {os_info.get('PRETTY_NAME', distro_id)}.")
    status("OK", "Pacman configuration and database lock checked.")
    return current_repositories, get_privilege_prefix() if not check_only else []


def confirm_installation() -> bool:
    """Verlangt eine explizite, interaktive Installationsbestätigung."""
    print_section("Planned changes")
    print("  • Import and locally sign the official CachyOS repository key.")
    print("  • Install cachyos-keyring and cachyos-mirrorlist.")
    print("  • Append only the general [cachyos] repository after existing repos.")
    print("  • Keep Arch repositories first; do not install CachyOS Pacman.")
    print("  • Do not enable V3, V4, or Zen-specific repositories.")
    print("  • Do not run a package database-only update or a system upgrade.")
    print()
    if not sys.stdin.isatty():
        raise SetupError("Interactive confirmation is required; no terminal is available.")

    while True:
        answer = input("? Continue installation? [y/N]: ").strip().lower()
        if answer in {"y", "yes"}:
            return True
        if answer in {"", "n", "no"}:
            return False
        status("ERROR", "Invalid answer. Enter y or n.", error=True)


def verify_remote_package_urls() -> None:
    """Prüft, ob die von CachyOS dokumentierten Paketdateien erreichbar sind."""
    status("INFO", "Checking official CachyOS package URLs.")
    for url in (KEYRING_URL, MIRRORLIST_URL):
        request = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                final_url = response.geturl()
                if (
                    response.status != 200
                    or not final_url.startswith("https://mirror.cachyos.org/")
                ):
                    raise SetupError("A CachyOS package URL returned an unexpected response.")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SetupError(
                "An official CachyOS bootstrap package is unavailable. "
                "No repository configuration was changed. Update the package URL "
                "only after checking the official CachyOS documentation."
            ) from exc
    status("OK", "Official CachyOS package URLs are reachable.")


def create_backup(privilege_prefix: list[str]) -> Path:
    """Erstellt eine nicht überschreibbare Sicherung der Pacman-Konfiguration."""
    timestamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    backup_path = Path(f"/etc/pacman.conf.jk-gray-cachyos.{timestamp}.bak")
    run_command(
        privilege_prefix + [
            "cp", "--archive", "--no-clobber", "--", str(PACMAN_CONF), str(backup_path)
        ]
    )
    if not backup_path.is_file() or backup_path.is_symlink():
        raise SetupError("The pacman.conf backup could not be verified.")
    original_hash = hashlib.sha256(PACMAN_CONF.read_bytes()).hexdigest()
    backup_hash_result = run_command(
        privilege_prefix + ["sha256sum", "--", str(backup_path)],
        capture_output=True,
    )
    backup_hash = backup_hash_result.stdout.split()[0]
    if original_hash != backup_hash:
        raise SetupError("The pacman.conf backup does not match the original file.")
    status("OK", f"Configuration backup created: {backup_path}")
    return backup_path


def install_bootstrap_packages(privilege_prefix: list[str]) -> None:
    """Richtet den offiziellen Schlüssel ein und installiert Keyring/Mirrorlist."""
    status("WAIT", "Importing the official CachyOS signing key.")
    run_command(
        privilege_prefix
        + ["pacman-key", "--recv-keys", KEY_ID, "--keyserver", KEYSERVER]
    )
    fingerprint_result = run_command(
        privilege_prefix + ["pacman-key", "--finger", KEY_ID],
        capture_output=True,
    )
    fingerprint_output = (
        (fingerprint_result.stdout or "") + (fingerprint_result.stderr or "")
    )
    fingerprint_text = re.sub(r"[^0-9A-Fa-f]", "", fingerprint_output).upper()
    if EXPECTED_KEY_FINGERPRINT not in fingerprint_text:
        raise SetupError(
            "The imported CachyOS key fingerprint does not match the official fingerprint. "
            "The key was not locally signed and no CachyOS package was installed."
        )
    status("OK", "CachyOS signing-key fingerprint verified.")
    run_command(privilege_prefix + ["pacman-key", "--lsign-key", KEY_ID])
    status("OK", "CachyOS signing key locally signed.")

    status("WAIT", "Installing CachyOS keyring and general mirrorlist packages.")
    run_command(
        privilege_prefix + ["pacman", "-U", "--", KEYRING_URL, MIRRORLIST_URL]
    )
    status("OK", "CachyOS keyring and general mirrorlist packages installed.")

    run_command(privilege_prefix + ["pacman", "-Q", "cachyos-keyring"])
    run_command(privilege_prefix + ["pacman", "-Q", "cachyos-mirrorlist"])
    if not MIRRORLIST_PATH.is_file() or MIRRORLIST_PATH.stat().st_size == 0:
        raise SetupError("The installed CachyOS mirrorlist is missing or empty.")


def build_staged_configuration() -> Path:
    """Erzeugt eine temporäre Konfiguration mit CachyOS als letztem Repository."""
    current_text = PACMAN_CONF.read_text(encoding="utf-8")
    if re.search(r"(?m)^\s*\[\s*cachyos\s*\]\s*(?:#.*)?$", current_text):
        raise SetupError("An active [cachyos] section appeared during setup; aborting.")

    suffix = "" if not current_text or current_text.endswith("\n") else "\n"
    updated_text = current_text + suffix + "\n" + REPOSITORY_BLOCK
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", prefix="pacman.conf.jk-gray-", delete=False
    ) as handle:
        handle.write(updated_text)
        staged_path = Path(handle.name)
    staged_path.chmod(0o600)

    try:
        repositories = get_repository_list(staged_path)
    except Exception:
        staged_path.unlink(missing_ok=True)
        raise

    if not repositories or repositories[-1] != REPOSITORY_NAME:
        staged_path.unlink(missing_ok=True)
        raise SetupError("The staged configuration does not place [cachyos] last.")
    return staged_path


def install_configuration_atomically(
    privilege_prefix: list[str], staged_path: Path
) -> None:
    """Installiert die geprüfte Konfiguration über eine atomare Umbenennung."""
    metadata = PACMAN_CONF.stat()
    temporary_target = Path(f"/etc/pacman.conf.jk-gray-new.{os.getpid()}")
    if temporary_target.exists() or temporary_target.is_symlink():
        raise SetupError(f"Temporary configuration target already exists: {temporary_target}")
    mode = f"{metadata.st_mode & 0o777:04o}"
    run_command(
        privilege_prefix
        + [
            "install",
            "--owner",
            str(metadata.st_uid),
            "--group",
            str(metadata.st_gid),
            "--mode",
            mode,
            "--",
            str(staged_path),
            str(temporary_target),
        ]
    )
    run_command(
        privilege_prefix
        + [
            "mv",
            "--no-target-directory",
            "--",
            str(temporary_target),
            str(PACMAN_CONF),
        ]
    )

    repositories = get_repository_list(PACMAN_CONF)
    if not repositories or repositories[-1] != REPOSITORY_NAME:
        raise SetupError(
            "The final pacman.conf repository order could not be verified. "
            "The backup remains available for manual recovery."
        )
    status("OK", "The [cachyos] repository is enabled after all existing repositories.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Add the general CachyOS repository as a secondary Arch package source."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check the system and existing Pacman configuration without changing anything.",
    )
    args = parser.parse_args()

    print_title()
    print_section("Preflight checks")
    repositories, privilege_prefix = validate_system(check_only=args.check)

    if args.check:
        status("OK", "All preliminary checks passed. No changes were made.")
        return 0

    if "cachyos" in repositories:
        status("OK", "The requested secondary repository is already configured.")
        return 0

    if not confirm_installation():
        status("SKIP", "Installation was cancelled. No changes were made.")
        return 0

    verify_remote_package_urls()
    backup_path = create_backup(privilege_prefix)
    staged_path: Path | None = None
    try:
        install_bootstrap_packages(privilege_prefix)
        staged_path = build_staged_configuration()
        install_configuration_atomically(privilege_prefix, staged_path)
    except Exception:
        status(
            "ERROR",
            f"Setup did not complete. The original configuration backup is: {backup_path}",
            error=True,
        )
        raise
    finally:
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)

    print_section("Installation summary")
    status("OK", "Arch repositories remain first and have package priority.")
    status("OK", "Only the general [cachyos] repository was enabled.")
    status("OK", "The CachyOS Pacman fork was not installed.")
    status("OK", f"Backup: {backup_path}")
    status("INFO", "No partial database-only update or system upgrade was started.")
    print()
    print("── Next steps ──")
    print("$ sudo pacman -Syu")
    print("$ sudo pacman -S mullvad-browser-bin")
    print("Use cachyos/PACKAGE to force a package from CachyOS when both repos provide it.")
    print("Pacman searches enabled repositories in order; Arch wins when names overlap.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SetupError as exc:
        status("ERROR", str(exc), error=True)
        raise SystemExit(1)
    except KeyboardInterrupt:
        status("ERROR", "Operation interrupted by the user.", error=True)
        raise SystemExit(130)
