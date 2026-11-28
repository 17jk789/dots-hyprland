#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Sicherer Python-Launcher für das offizielle CachyOS-Repository-Setup.

Das offizielle CachyOS-Skript bleibt für CPU-Erkennung, Repository-Auswahl,
Pacman-Keyring, CachyOS-Pacman und das vollständige Systemupgrade zuständig.
Dieses Programm ersetzt das Upstream-Verfahren nicht, sondern lädt es kontrolliert,
prüft das Archiv und startet es erst nach einer ausdrücklichen Bestätigung.

Aufruf:
    python3 cachyos-official-setup.py --check
    python3 cachyos-official-setup.py --inspect-only
    python3 cachyos-official-setup.py

Optional kann ein außerhalb dieses Programms verifizierter SHA-256-Wert mit
--expected-sha256 angegeben werden. Das offizielle Archiv wird in der
CachyOS-Installationsanleitung nicht mit einer separaten Signatur ausgeliefert.
"""

from __future__ import annotations

import argparse
import hashlib
import lzma
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Sequence
from urllib.parse import urlparse


ARCHIVE_URL = "https://mirror.cachyos.org/cachyos-repo.tar.xz"
ALLOWED_DOWNLOAD_HOST = "mirror.cachyos.org"
PACMAN_CONF = Path("/etc/pacman.conf")
PACMAN_BACKUP_BY_UPSTREAM = Path("/etc/pacman.conf.bak")
PACMAN_LOCK = Path("/var/lib/pacman/db.lck")
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 256
MAX_EXTRACTED_BYTES = 32 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 45
USER_AGENT = "jk-gray-linux-cachyos-setup/2.0"
CACHYOS_KEY_ID = "F3B607488DB35A47"
CACHYOS_KEY_FINGERPRINT = "882DCFE48E2051D48E2562ABF3B607488DB35A47"
CACHYOS_KEYSERVER = "hkps://keyserver.ubuntu.com"
REQUIRED_FILES = {
    "cachyos-repo.sh",
    "install-repo.awk",
    "install-v4-repo.awk",
    "install-znver4-repo.awk",
    "remove-repo.awk",
}
REQUIRED_SCRIPT_MARKERS = (
    r"pacman-key\s+--recv-keys",
    r"pacman\s+-U",
    r"pacman\s+-Syu",
    r"pacman\.conf\.bak",
)
ARCH_REPOSITORIES = {"core", "extra", "multilib"}


class SetupError(RuntimeError):
    """Ein erwarteter, für Benutzer verständlicher Einrichtungsfehler."""


def status(level: str, message: str, *, error: bool = False) -> None:
    """Gibt Statusmeldungen im verbindlichen JK-Gray-Linux-Format aus."""
    labels = {"OK", "INFO", "WAIT", "WARN", "ERROR", "SKIP", "DEBUG"}
    if level not in labels:
        raise ValueError(f"Unsupported status level: {level}")
    stream = sys.stderr if error or level == "ERROR" else sys.stdout
    print(f"[ {level:<6}] {message}", file=stream)


def print_title() -> None:
    """Zeigt einen 60 Spalten breiten Haupttitel."""
    inner_width = 58
    title = "JK Gray Linux | Official CachyOS Setup"
    print()
    print(f"╔{'═' * inner_width}╗")
    print(f"║{title.center(inner_width)}║")
    print(f"╚{'═' * inner_width}╝")
    print()


def print_section(title: str) -> None:
    """Zeigt einen Abschnitt im JK-Gray-Linux-Rahmenformat."""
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
    cwd: Path | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Startet externe Prozesse ohne Shell-Auswertung und mit klarer Fehlerprüfung."""
    environment = os.environ.copy()
    environment.update({"LANG": "C", "LC_ALL": "C"})
    try:
        result = subprocess.run(
            list(command),
            cwd=str(cwd) if cwd else None,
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
            message += f"\n{detail[-3000:]}"
        raise SetupError(message)
    return result


def read_os_release() -> dict[str, str]:
    """Liest die Distributionskennung ohne Shell-Auswertung."""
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
    """Prüft, dass Pacman entfernte Bootstrap-Pakete nur signiert akzeptiert."""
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
            "SigLevel) before running the official installer."
        )
    status("OK", "Remote package signatures are required and trusted keys are enforced.")


def get_privilege_prefix() -> list[str]:
    """Prüft sudo vor jeder geplanten Systemänderung."""
    if os.geteuid() == 0:
        return []
    sudo_path = shutil.which("sudo")
    if not sudo_path:
        raise SetupError("Root privileges are required, but sudo was not found.")
    status("INFO", "Checking sudo permissions. Enter your password if requested.")
    run_command([sudo_path, "-v"])
    return [sudo_path]


def read_repository_list() -> list[str]:
    """Liest aktive Pacman-Repositories und prüft dabei die Konfigurationssyntax."""
    result = run_command(
        ["pacman-conf", "--config", str(PACMAN_CONF), "--repo-list"],
        capture_output=True,
    )
    return [item.strip() for item in result.stdout.splitlines() if item.strip()]


def preflight(
    *,
    check_only: bool,
    allow_existing_repositories: bool = False,
) -> list[str]:
    """Prüft Distribution, Werkzeuge, Konfiguration und Paketmanager-Sperre."""
    status("INFO", "Checking system requirements.")
    if platform.machine().lower() not in {"x86_64", "amd64"}:
        raise SetupError("The official CachyOS repository setup requires x86_64.")

    os_info = read_os_release()
    distro_id = os_info.get("ID", "").lower()
    id_like = os_info.get("ID_LIKE", "").lower().split()
    supported_ids = {"arch", "cachyos", "endeavouros", "garuda", "arcolinux"}
    if distro_id not in supported_ids and "arch" not in id_like:
        detected = os_info.get("PRETTY_NAME", distro_id or "unknown")
        raise SetupError(f"Unsupported distribution: {detected}.")

    required_programs = ("pacman", "pacman-conf", "pacman-key", "bash", "gawk", "gcc")
    for program in required_programs:
        if not shutil.which(program):
            raise SetupError(f"Required program not found: {program}")

    if not Path("/lib/ld-linux-x86-64.so.2").exists():
        raise SetupError(
            "The x86_64 dynamic loader was not found at /lib/ld-linux-x86-64.so.2."
        )
    if not PACMAN_CONF.is_file() or PACMAN_CONF.is_symlink():
        raise SetupError("/etc/pacman.conf is missing or is not a regular file.")
    if PACMAN_LOCK.exists():
        raise SetupError(
            "Pacman database lock detected. Close all package managers first. "
            "Do not delete the lock file manually."
        )
    if PACMAN_BACKUP_BY_UPSTREAM.exists() or PACMAN_BACKUP_BY_UPSTREAM.is_symlink():
        raise SetupError(
            "/etc/pacman.conf.bak already exists. The upstream installer uses this path; "
            "move or archive the existing backup manually before continuing."
        )

    ensure_remote_package_signatures_required()
    repositories = read_repository_list()
    existing_cachyos = [
        name
        for name in repositories
        if name == "cachyos" or name.startswith("cachyos-")
    ]
    if existing_cachyos:
        if allow_existing_repositories:
            status(
                "SKIP",
                "CachyOS repositories already exist; archive inspection will not change them.",
            )
        else:
            raise SetupError(
                "CachyOS repositories are already active: "
                + ", ".join(existing_cachyos)
                + ". The official installer will not be started over an existing setup."
            )

    status("OK", f"Distribution detected: {os_info.get('PRETTY_NAME', distro_id)}.")
    status("OK", "Architecture: x86_64.")
    status("OK", "Pacman configuration and database lock checked.")
    return [] if check_only else get_privilege_prefix()


def download_archive(destination: Path) -> str:
    """Lädt das offizielle Archiv ausschließlich über den CachyOS-HTTPS-Host."""
    status("WAIT", "Downloading the official CachyOS repository archive.")
    request = urllib.request.Request(
        ARCHIVE_URL,
        headers={"User-Agent": USER_AGENT, "Accept": "application/x-xz, application/octet-stream"},
    )
    digest = hashlib.sha256()
    total_bytes = 0

    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            final_url = response.geturl()
            parsed_url = urlparse(final_url)
            if (
                parsed_url.scheme != "https"
                or parsed_url.hostname != ALLOWED_DOWNLOAD_HOST
                or parsed_url.username is not None
                or parsed_url.password is not None
            ):
                raise SetupError("The archive download was redirected to an untrusted URL.")

            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    declared_size = int(content_length)
                except ValueError as exc:
                    raise SetupError(
                        "The archive returned an invalid Content-Length header."
                    ) from exc
                if declared_size <= 0 or declared_size > MAX_ARCHIVE_BYTES:
                    raise SetupError("The archive size is outside the permitted limit.")

            with destination.open("xb") as output:
                while True:
                    chunk = response.read(128 * 1024)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > MAX_ARCHIVE_BYTES:
                        raise SetupError("The downloaded archive exceeds the size limit.")
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
    except SetupError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SetupError(f"The official CachyOS archive download failed: {exc}") from exc

    if total_bytes == 0:
        raise SetupError("The downloaded CachyOS archive is empty.")
    status("OK", f"Archive downloaded ({total_bytes:,} bytes).")
    return digest.hexdigest()


def safe_extract_archive(archive_path: Path, destination: Path) -> Path:
    """Extrahiert nur geprüfte Dateien aus einem eng begrenzten Archivlayout."""
    try:
        destination.mkdir(mode=0o700, parents=True, exist_ok=False)
        extraction_root = destination.resolve(strict=True)
    except OSError as exc:
        raise SetupError(f"Could not create the archive extraction directory: {exc}") from exc

    try:
        with tarfile.open(archive_path, mode="r:xz") as archive:
            members = archive.getmembers()
            if not members or len(members) > MAX_ARCHIVE_MEMBERS:
                raise SetupError("The archive is empty or contains too many entries.")

            normalized_members: list[tuple[tarfile.TarInfo, PurePosixPath]] = []
            seen_paths: set[str] = set()
            top_level_names: set[str] = set()
            total_extracted_bytes = 0

            for member in members:
                relative_path = PurePosixPath(member.name)
                if (
                    relative_path.is_absolute()
                    or not relative_path.parts
                    or any(part in {"", ".", ".."} for part in relative_path.parts)
                    or "\\" in member.name
                ):
                    raise SetupError(f"Unsafe archive path detected: {member.name!r}")
                if len(relative_path.parts) > 2:
                    raise SetupError(f"Unexpected nested archive path: {member.name!r}")
                if not (member.isdir() or member.isfile()) or member.issparse():
                    raise SetupError(f"Disallowed archive file type: {member.name!r}")
                if member.mode & (stat.S_ISUID | stat.S_ISGID):
                    raise SetupError(f"Setuid/setgid archive entry rejected: {member.name!r}")
                if member.size < 0:
                    raise SetupError(f"Invalid archive entry size: {member.name!r}")
                if member.isfile():
                    total_extracted_bytes += member.size
                    if total_extracted_bytes > MAX_EXTRACTED_BYTES:
                        raise SetupError("The extracted archive exceeds the size limit.")
                normalized_name = relative_path.as_posix().rstrip("/")
                if normalized_name in seen_paths:
                    raise SetupError(f"Duplicate archive entry rejected: {member.name!r}")
                seen_paths.add(normalized_name)
                top_level_names.add(relative_path.parts[0])
                normalized_members.append((member, relative_path))

            if len(top_level_names) != 1:
                raise SetupError("The archive must contain exactly one top-level directory.")
            top_level_name = next(iter(top_level_names))
            if top_level_name in {".", ".."}:
                raise SetupError("The archive contains an invalid top-level directory.")

            for member, relative_path in normalized_members:
                target_path = destination.joinpath(*relative_path.parts)
                try:
                    target_path.resolve(strict=False).relative_to(extraction_root)
                except ValueError as exc:
                    raise SetupError(
                        f"Archive path escapes extraction directory: {member.name!r}"
                    ) from exc

                if member.isdir():
                    target_path.mkdir(mode=0o755, parents=True, exist_ok=True)
                    continue

                target_path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                flags |= getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(target_path, flags, 0o600)
                try:
                    source = archive.extractfile(member)
                    if source is None:
                        raise SetupError(f"Could not read archive member: {member.name}")
                    with source, os.fdopen(descriptor, "wb") as output:
                        shutil.copyfileobj(source, output, length=128 * 1024)
                    descriptor = -1
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)
                target_mode = 0o755 if member.mode & 0o111 else 0o644
                target_path.chmod(target_mode)
    except SetupError:
        raise
    except (tarfile.TarError, OSError, EOFError, UnicodeError, lzma.LZMAError, ValueError) as exc:
        raise SetupError(f"Archive validation or extraction failed: {exc}") from exc

    try:
        installer_candidates = list(destination.rglob("cachyos-repo.sh"))
    except OSError as exc:
        raise SetupError(f"Could not inspect extracted archive files: {exc}") from exc
    if len(installer_candidates) != 1:
        raise SetupError("The archive must contain exactly one cachyos-repo.sh file.")
    installer_path = installer_candidates[0]
    script_directory = installer_path.parent

    try:
        available_files = {
            path.name for path in script_directory.iterdir() if path.is_file()
        }
    except OSError as exc:
        raise SetupError(f"Could not inspect the upstream installer directory: {exc}") from exc
    missing_files = REQUIRED_FILES - available_files
    if missing_files:
        raise SetupError(
            "Official CachyOS setup files are missing: " + ", ".join(sorted(missing_files))
        )

    try:
        script_text = installer_path.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeError) as exc:
        raise SetupError(f"The upstream installer cannot be read safely: {exc}") from exc
    for marker in REQUIRED_SCRIPT_MARKERS:
        if re.search(marker, script_text, flags=re.IGNORECASE) is None:
            raise SetupError(
                "The downloaded installer does not match the expected CachyOS setup workflow."
            )

    syntax_result = run_command(
        ["bash", "-n", str(installer_path)],
        check=False,
        capture_output=True,
    )
    if syntax_result.returncode != 0:
        raise SetupError(
            "bash -n reported syntax errors in the upstream CachyOS installer. "
            + (syntax_result.stderr or "").strip()[-2000:]
        )

    for awk_file in sorted(REQUIRED_FILES - {"cachyos-repo.sh"}):
        awk_result = run_command(
            ["gawk", "--lint", "-f", str(script_directory / awk_file), "/dev/null"],
            check=False,
            capture_output=True,
        )
        if awk_result.returncode != 0:
            raise SetupError(f"GNU awk syntax check failed for {awk_file}.")

    try:
        installer_path.chmod(0o700)
    except OSError as exc:
        raise SetupError(f"Could not set safe permissions on the upstream installer: {exc}") from exc
    status("OK", "Archive paths, required files, Bash syntax, and AWK syntax checked.")
    return installer_path


def check_expected_hash(actual_hash: str, expected_hash: str | None) -> None:
    """Vergleicht einen optional unabhängig beschafften SHA-256-Prüfwert."""
    if expected_hash is None:
        return
    normalized_hash = expected_hash.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", normalized_hash):
        raise SetupError("--expected-sha256 must contain exactly 64 hexadecimal characters.")
    if actual_hash.lower() != normalized_hash:
        raise SetupError("The archive SHA-256 does not match --expected-sha256.")
    status("OK", "The archive SHA-256 matches the supplied expected value.")



def verify_cachyos_signing_key(privilege_prefix: list[str]) -> None:
    """Importiert den Schlüssel vorab und prüft den vollständigen Fingerabdruck."""
    status("WAIT", "Retrieving the official CachyOS signing key for fingerprint verification.")
    run_command(
        privilege_prefix
        + ["pacman-key", "--recv-keys", CACHYOS_KEY_ID, "--keyserver", CACHYOS_KEYSERVER]
    )
    fingerprint_result = run_command(
        privilege_prefix + ["pacman-key", "--finger", CACHYOS_KEY_ID],
        capture_output=True,
    )
    fingerprint_output = (
        (fingerprint_result.stdout or "") + (fingerprint_result.stderr or "")
    )
    fingerprint_text = re.sub(r"[^0-9A-Fa-f]", "", fingerprint_output).upper()
    if CACHYOS_KEY_FINGERPRINT not in fingerprint_text:
        raise SetupError(
            "The imported CachyOS signing-key fingerprint does not match the official value. "
            "The official installer was not started."
        )
    status("OK", "CachyOS signing-key fingerprint verified.")


def create_timestamped_backup(privilege_prefix: list[str]) -> Path:
    """Sichert pacman.conf zusätzlich zum vom Upstream-Skript erwarteten Backup."""
    timestamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    backup_path = Path(f"/etc/pacman.conf.jk-gray-cachyos-official.{timestamp}.bak")
    run_command(
        privilege_prefix
        + ["cp", "--archive", "--no-clobber", "--", str(PACMAN_CONF), str(backup_path)]
    )
    if not backup_path.is_file() or backup_path.is_symlink():
        raise SetupError("The independent pacman.conf backup could not be verified.")

    source_hash = hashlib.sha256(PACMAN_CONF.read_bytes()).hexdigest()
    backup_hash_result = run_command(
        privilege_prefix + ["sha256sum", "--", str(backup_path)],
        capture_output=True,
    )
    backup_hash = backup_hash_result.stdout.split()[0]
    if source_hash != backup_hash:
        raise SetupError("The independent pacman.conf backup does not match the original.")
    status("OK", f"Independent configuration backup created: {backup_path}")
    return backup_path


def confirm_upstream_installation(archive_hash: str, expected_hash: str | None) -> bool:
    """Zeigt Nebenwirkungen und verlangt eine eindeutige Bestätigung."""
    print_section("Official CachyOS changes")
    print("  • Import and locally sign the CachyOS repository key.")
    print("  • Install CachyOS keyring and CPU-specific mirrorlists.")
    print("  • Install the customized CachyOS Pacman package.")
    print("  • Detect CPU capabilities and select the matching CachyOS repository tier.")
    print("  • Back up /etc/pacman.conf to /etc/pacman.conf.bak.")
    print("  • Run a complete system upgrade with pacman -Syu.")
    print()
    print(f"Archive SHA-256: {archive_hash}")
    if expected_hash is None:
        status(
            "WARN",
            "The official installation instructions do not provide a detached archive signature. "
            "The download is protected by HTTPS, but the hash is not independently authenticated.",
        )
    else:
        status("OK", "An externally supplied archive SHA-256 was verified.")
    print()
    status(
        "WARN",
        "This changes Pacman and repository priority and can replace Arch packages. "
        "A complete system upgrade will start.",
    )

    if not sys.stdin.isatty():
        raise SetupError("Interactive confirmation is required; no terminal is available.")
    answer = input("? Enter CACHYOS exactly to continue [CACHYOS/abort]: ").strip()
    return answer == "CACHYOS"


def verify_installed_setup() -> None:
    """Prüft nach dem Upstream-Lauf Pacman, Repositories und Mirrorlisten."""
    status("INFO", "Verifying the installed CachyOS setup.")
    repositories = read_repository_list()
    if "cachyos" not in repositories:
        raise SetupError(
            "The upstream installer returned success, but the general [cachyos] repository "
            "could not be confirmed. Keep the backup and inspect /etc/pacman.conf."
        )

    arch_indexes = [
        repositories.index(name) for name in ARCH_REPOSITORIES if name in repositories
    ]
    cachyos_indexes = [
        repositories.index(name)
        for name in repositories
        if name == "cachyos" or name.startswith("cachyos-")
    ]
    if arch_indexes and cachyos_indexes and max(cachyos_indexes) > min(arch_indexes):
        raise SetupError(
            "CachyOS repositories are not ordered before all Arch repositories as expected "
            "by the official setup."
        )

    if (
        not PACMAN_BACKUP_BY_UPSTREAM.is_file()
        or PACMAN_BACKUP_BY_UPSTREAM.is_symlink()
        or PACMAN_BACKUP_BY_UPSTREAM.stat().st_size == 0
    ):
        raise SetupError(
            "The upstream /etc/pacman.conf.bak backup is missing or invalid."
        )

    required_packages = ("pacman", "cachyos-keyring", "cachyos-mirrorlist")
    for package_name in required_packages:
        run_command(["pacman", "-Q", package_name], capture_output=True)

    if not Path("/etc/pacman.d/cachyos-mirrorlist").is_file():
        raise SetupError("The general CachyOS mirrorlist is missing after installation.")
    if any("v3" in name for name in repositories if name.startswith("cachyos-")):
        if not Path("/etc/pacman.d/cachyos-v3-mirrorlist").is_file():
            raise SetupError("The CachyOS V3 mirrorlist is missing after installation.")
    if any(
        "v4" in name or "znver4" in name or "znver5" in name
        for name in repositories
        if name.startswith("cachyos-")
    ):
        if not Path("/etc/pacman.d/cachyos-v4-mirrorlist").is_file():
            raise SetupError("The CachyOS V4 mirrorlist is missing after installation.")

    status("OK", "CachyOS repositories, package manager, and mirrorlists are present.")
    status("OK", "CachyOS repositories appear before Arch repositories.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Safely validate and launch the official CachyOS repository setup."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check local requirements without downloading or changing the system.",
    )
    parser.add_argument(
        "--inspect-only",
        action="store_true",
        help="Download and validate the official archive without executing it.",
    )
    parser.add_argument(
        "--expected-sha256",
        metavar="HASH",
        help="Require this independently obtained SHA-256 value for the archive.",
    )
    args = parser.parse_args()

    if args.check and args.inspect_only:
        parser.error("--check and --inspect-only cannot be used together.")

    print_title()
    print_section("Preflight checks")
    privilege_prefix = preflight(
        check_only=args.check or args.inspect_only,
        allow_existing_repositories=args.inspect_only,
    )

    if args.check:
        status("OK", "All preliminary checks passed. No changes were made.")
        return 0

    with tempfile.TemporaryDirectory(prefix="jk-gray-cachyos-official-") as temporary_name:
        temporary_directory = Path(temporary_name)
        archive_path = temporary_directory / "cachyos-repo.tar.xz"
        extraction_path = temporary_directory / "extracted"

        archive_hash = download_archive(archive_path)
        check_expected_hash(archive_hash, args.expected_sha256)
        installer_path = safe_extract_archive(archive_path, extraction_path)
        installer_directory = installer_path.parent
        installer_hash = hashlib.sha256(installer_path.read_bytes()).hexdigest()
        status("INFO", f"Upstream installer SHA-256: {installer_hash}")

        if args.inspect_only:
            status("OK", "Inspection completed. No system files or packages were changed.")
            status("INFO", f"Archive SHA-256: {archive_hash}")
            status(
                "INFO",
                "Use --expected-sha256 with a separately verified hash before execution.",
            )
            return 0

        if not confirm_upstream_installation(archive_hash, args.expected_sha256):
            status("SKIP", "Installation was cancelled. No system changes were started.")
            return 0

        backup_path = create_timestamped_backup(privilege_prefix)
        verify_cachyos_signing_key(privilege_prefix)
        status("WAIT", "Starting the official CachyOS installer.")
        command = privilege_prefix + ["bash", str(installer_path), "--install"]
        result = run_command(command, check=False, cwd=installer_directory)
        if result.returncode != 0:
            raise SetupError(
                f"The official CachyOS installer failed with exit code {result.returncode}. "
                f"The independent configuration backup is {backup_path}. "
                "Do not restore the configuration blindly: the package transaction may "
                "already have changed installed packages. Inspect Pacman output first."
            )

        try:
            verify_installed_setup()
        except SetupError as exc:
            raise SetupError(
                f"Post-installation verification failed: {exc} "
                f"The independent configuration backup is {backup_path}."
            ) from exc

    print_section("Installation summary")
    status("OK", "The official CachyOS setup completed and passed verification.")
    status("OK", f"Independent backup: {backup_path}")
    status("INFO", "No automatic reboot was performed.")
    status(
        "WARN",
        "The system now uses CachyOS Pacman and optimized repositories. "
        "Review package-manager output before your next upgrade.",
    )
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
