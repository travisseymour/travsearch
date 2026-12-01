# SPDX-FileCopyrightText: TravSearch | Copyright (c) 2026 Travis L. Seymour, PhD <nogard@ucsc.edu>
# SPDX-License-Identifier: GPL-3.0-or-later

"""Searching inside zip archives, including password-protected ones."""

from collections.abc import Callable, Iterator
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import threading
import zipfile
import zlib

from .extractors import (
    BINARY_SUFFIXES,
    OFFICE_SUFFIXES,
    PDF_SUFFIXES,
    extract_office_text,
    extract_pdf_text_from_bytes,
)
from .models import SearchArgs

try:  # pyzipper adds AES decryption (zips made by 7-Zip, WinZip, etc.); zipfile only handles ZipCrypto
    import pyzipper

    _ZipFile = pyzipper.AESZipFile
except ImportError:  # pragma: no cover - optional dependency
    pyzipper = None
    _ZipFile = zipfile.ZipFile

# Separator between the archive path and the member path in result labels: /path/a.zip::dir/file.txt
ZIP_MEMBER_SEP = "::"

# Members larger than this (uncompressed) are skipped to avoid exhausting memory
MAX_MEMBER_BYTES = 256 * 1024 * 1024

_RG_STDIN_LINE_RE = re.compile(r"^(\d+):(.*)$")
_READ_ERRORS = (RuntimeError, zipfile.BadZipFile, zlib.error, OSError, ValueError, EOFError)

# Returned by a password prompt to skip every remaining locked zip in this search
SKIP_ALL = object()

# ask(zip_label, previous_passwords_failed) -> password str | None (skip this zip) | SKIP_ALL
PasswordPrompt = Callable[[str, bool], "str | None | object"]


class ZipPasswordCache:
    """Thread-safe password resolution for encrypted zips.

    `passwords` is a list owned by the caller (most-recently-successful first) so it can persist
    across searches. For each locked zip, every cached password is tried before the user is asked.
    """

    def __init__(self, passwords: list[str], ask: PasswordPrompt | None):
        self._passwords = passwords
        self._ask = ask
        self._lock = threading.Lock()
        self._skip_all = False

    def resolve(self, zip_label: str, works: Callable[[bytes], bool]) -> bytes | None:
        with self._lock:
            for pw in list(self._passwords):
                if works(pw.encode()):
                    self._promote(pw)
                    return pw.encode()

            failed = bool(self._passwords)
            while not self._skip_all and self._ask is not None:
                reply = self._ask(zip_label, failed)
                if reply is SKIP_ALL:
                    self._skip_all = True
                    break
                if not reply:
                    break
                if works(reply.encode()):
                    self._promote(reply)
                    return reply.encode()
                failed = True
            return None

    def _promote(self, pw: str) -> None:
        if pw in self._passwords:
            self._passwords.remove(pw)
        self._passwords.insert(0, pw)


def _split_patterns(text: str) -> list[str]:
    return [p.strip() for p in text.split(",") if p.strip()]


def _glob_matches(member: str, pattern: str) -> bool:
    """Approximate rg/fd glob semantics for a path inside an archive."""
    pattern = pattern.strip("/")
    if "/" in pattern:
        return fnmatchcase(member, pattern) or fnmatchcase(member, f"*/{pattern}")
    # Bare patterns match the file name or any directory component (e.g. "node_modules")
    return any(fnmatchcase(part, pattern) for part in PurePosixPath(member).parts)


def member_selected(member: str, args: SearchArgs) -> bool:
    """Apply the UI's file-type, include and exclude options to an archive member."""
    suffix = PurePosixPath(member).suffix.lower()
    if suffix in BINARY_SUFFIXES:
        return False
    if suffix in OFFICE_SUFFIXES and not args.search_office:
        return False
    if suffix in PDF_SUFFIXES and not args.search_pdf:
        return False
    includes = _split_patterns(args.include)
    if includes and not any(_glob_matches(member, p) for p in includes):
        return False
    return not any(_glob_matches(member, p) for p in _split_patterns(args.exclude))


def _is_encrypted(info: zipfile.ZipInfo) -> bool:
    return bool(info.flag_bits & 0x1)


def _password_works(zf: zipfile.ZipFile, probe: zipfile.ZipInfo) -> Callable[[bytes], bool]:
    def works(pwd: bytes) -> bool:
        try:
            zf.read(probe, pwd=pwd)  # full read so the CRC check catches ZipCrypto false positives
            return True
        except NotImplementedError:
            raise
        except _READ_ERRORS:
            return False

    return works


def _rg_stdin_cmd(args: SearchArgs) -> list[str]:
    rg = shutil.which("rg")
    if rg is None:
        raise FileNotFoundError("'rg' not found — install ripgrep: sudo apt install ripgrep")
    cmd = [rg, "--no-heading", "--no-filename", "--line-number", "--color=never"]
    if args.plaintext:
        cmd.append("--fixed-strings")
    if not args.case_sensitive:
        cmd.append("--ignore-case")
    return cmd + ["-e", args.pattern, "-"]


def search_zip(
    zip_path: Path,
    args: SearchArgs,
    passwords: ZipPasswordCache,
    on_match: Callable[[str, str, str], None],
    on_error: Callable[[str], None],
    stop_event: threading.Event,
) -> tuple[int, int]:
    """Search the selected members of one zip. Returns (matched_members, searched_members); never raises."""
    try:
        rg_cmd = _rg_stdin_cmd(args)
    except FileNotFoundError as e:
        on_error(str(e))
        return 0, 0

    matched = searched = 0
    try:
        with _ZipFile(zip_path) as zf:
            members = [i for i in zf.infolist() if not i.is_dir() and member_selected(i.filename, args)]
            locked = [i for i in members if _is_encrypted(i)]
            pwd: bytes | None = None
            if locked:
                probe = min(locked, key=lambda i: i.file_size)
                try:
                    pwd = passwords.resolve(str(zip_path), _password_works(zf, probe))
                except NotImplementedError:
                    on_error(f"{zip_path}: encryption method not supported (install 'pyzipper' for AES zips)")
                    members = [i for i in members if not _is_encrypted(i)]
                else:
                    if pwd is None:
                        on_error(f"{zip_path}: skipped {len(locked)} encrypted file(s) — no valid password")
                        members = [i for i in members if not _is_encrypted(i)]

            for info in members:
                if stop_event.is_set():
                    break
                label = f"{zip_path}{ZIP_MEMBER_SEP}{info.filename}"
                if info.file_size > MAX_MEMBER_BYTES:
                    on_error(f"{label}: skipped (larger than {MAX_MEMBER_BYTES // (1024 * 1024)} MB)")
                    continue
                try:
                    data = zf.read(info, pwd=pwd if _is_encrypted(info) else None)
                except (NotImplementedError, *_READ_ERRORS) as e:
                    on_error(f"{label}: {e}")
                    continue
                searched += 1
                if _search_member_data(label, data, rg_cmd, on_match, on_error, stop_event):
                    matched += 1
    except (zipfile.BadZipFile, OSError, NotImplementedError, ValueError) as e:
        on_error(f"{zip_path}: {e}")
    return matched, searched


def _search_member_data(
    label: str,
    data: bytes,
    rg_cmd: list[str],
    on_match: Callable[[str, str, str], None],
    on_error: Callable[[str], None],
    stop_event: threading.Event,
) -> bool:
    suffix = PurePosixPath(label).suffix.lower()
    if suffix in OFFICE_SUFFIXES:
        text = extract_office_text(Path(label), data)
        if text is None:
            return False
        data = text.encode("utf-8")
    elif suffix in PDF_SUFFIXES:
        text = extract_pdf_text_from_bytes(data)
        if text is None:
            return False
        data = text.encode("utf-8")

    try:
        proc = subprocess.run(rg_cmd, input=data, capture_output=True, check=False)
    except OSError as e:
        on_error(f"{label}: {e}")
        return False
    if proc.returncode > 1:
        on_error(f"{label}: rg error: {proc.stderr.decode('utf-8', errors='replace').strip()}")

    found = False
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        if stop_event.is_set():
            break
        m = _RG_STDIN_LINE_RE.match(line)  # ignores rg's "binary file matches" notices
        if m:
            found = True
            display = f"{label}:{m.group(1)}:{m.group(2)}"
            on_match(label, display, display)
    return found


def iter_matching_member_names(
    zip_paths: list[Path],
    args: SearchArgs,
    on_error: Callable[[str], None],
    stop_event: threading.Event,
) -> Iterator[str]:
    """Filename mode: yield 'zip::member' labels whose file name matches the pattern (no password needed)."""
    flags = 0 if args.case_sensitive else re.IGNORECASE
    try:
        regex = re.compile(re.escape(args.pattern) if args.plaintext else args.pattern, flags)
    except re.error as e:
        on_error(f"invalid regex for zip member names: {e}")
        return
    excludes = _split_patterns(args.exclude)
    for zip_path in zip_paths:
        if stop_event.is_set():
            return
        try:
            with _ZipFile(zip_path) as zf:
                names = [i.filename for i in zf.infolist() if not i.is_dir()]
        except (zipfile.BadZipFile, OSError, NotImplementedError, ValueError) as e:
            on_error(f"{zip_path}: {e}")
            continue
        for name in names:
            if any(_glob_matches(name, p) for p in excludes):
                continue
            if regex.search(PurePosixPath(name).name):
                yield f"{zip_path}{ZIP_MEMBER_SEP}{name}"
