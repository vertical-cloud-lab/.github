"""Redaction gate before an ORC dataset goes public (zenodo-dataset.yml, mode: publish).

Passes only if both hold; otherwise it exits 1, nothing is published, and the Zenodo draft stays a draft.

1. Pattern scan: every text file in DATA_DIR, and every text member of the .tar(.gz/.zst/.bz2/.xz), .zip,
   .gz and .zst bundles in it (one level of nesting too), is scanned with the transcript archive's patterns
   (byu-vcl transcripts-archive/transcripts.py: credentials, tokens, keys, e-mail and IP addresses,
   phone numbers, tailnet names, share links, high-entropy strings) and, if gitleaks is on PATH,
   gitleaks' service rules. Any hit fails. Binary files and members (checkpoints, arrays) are skipped.
   A format it can't open (7z, rar) or an archive nested deeper than that fails: its text can't be checked.
2. Review: DATA_DIR holds REVIEW.json written by the Claude session that reviewed this data against
   byu-vcl transcripts-archive/REVIEW.md (names of lab members and Sterling are fine):
       {"publish": true, "manifest_sha256": "<sha256 of MANIFEST.csv>", "summary": "..."}
   manifest_sha256 ties the verdict to exactly these files (MANIFEST.csv lists each file's sha256).

Environment: DATA_DIR, MANIFEST (default MANIFEST.csv), PATTERNS (path to transcripts.py),
GITLEAKS_MAX_BYTES (text copied out for gitleaks, default 4e9). Prints where and what kind of hit,
never the matched text.
"""
import csv
import gzip
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

import zstandard

DATA_DIR = pathlib.Path(os.environ.get("DATA_DIR", "vcl-data"))
MANIFEST = os.environ.get("MANIFEST", "").strip() or "MANIFEST.csv"
GITLEAKS_MAX = float(os.environ.get("GITLEAKS_MAX_BYTES") or 4e9)
SKIP = {".zenodo.json", "REVIEW.json"}
CHUNK = 1 << 20
UNOPENABLE = {b"7z\xbc\xaf": "7z", b"Rar!": "rar"}
ZSTD = b"\x28\xb5\x2f\xfd"
# Version numbers look like IP addresses to the transcript patterns (nvidia-cublas-cu12==12.9.3.13,
# lammps 2025.7.22.2.0). Blank those before scanning: a pinned version (after ==, >=, ~= ...) and any
# dotted run of 5 or more numbers. A bare 4-part address is still caught.
VERSIONS = re.compile(r"(?<=[=<>~!]=)v?\d+(?:\.\d+)+|(?<![\d.])\d+(?:\.\d+){4,}(?![\d.])")
ARCHIVE = (b"\x1f\x8b", ZSTD, b"BZh", b"\xfd7zXZ\x00", b"PK\x03\x04")

spec = importlib.util.spec_from_file_location("transcripts", os.environ["PATTERNS"])
tr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tr)

hits = {}       # "file!member" -> {kind: n}
problems = []   # gate failures other than hits
scan_root = pathlib.Path(tempfile.mkdtemp(prefix="gate-"))
copied = 0
nfiles = 0
gitleaks_partial = False


def is_text(sample: bytes) -> bool:
    if b"\0" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        return e.start >= len(sample) - 4  # a character cut at the sample's end


def scan_text(where: str, f) -> None:
    """Pattern-scan a binary file object as UTF-8 text, in line-aligned chunks; copy it out for gitleaks."""
    global copied, nfiles, gitleaks_partial
    counts, buf = {}, b""
    out = None
    if copied < GITLEAKS_MAX:
        nfiles += 1
        dst = scan_root / f"{nfiles}.txt"
        out = open(dst, "wb")
        (scan_root / (dst.name + ".where")).write_text(where, encoding="utf-8")
    else:
        gitleaks_partial = True
    while True:
        block = f.read(CHUNK)
        if out:
            out.write(block)
            copied += len(block)
        if not block:
            break
        buf += block
        cut = buf.rfind(b"\n")
        if cut < 0 and len(buf) < 8 * CHUNK:
            continue
        cut = len(buf) if cut < 0 else cut + 1
        tr.redact_text(VERSIONS.sub("0", buf[:cut].decode("utf-8", "replace")), counts)
        buf = buf[cut:]
    if buf:
        tr.redact_text(VERSIONS.sub("0", buf.decode("utf-8", "replace")), counts)
    if out:
        out.close()
    if counts:
        hits.setdefault(where, {}).update(counts)


def scan_stream(where: str, f, depth=0) -> None:
    """Sniff a file object: recurse into archives, scan text, skip binary."""
    head = f.read(65536)
    rest = f
    f = io.BufferedReader(_Prefixed(head, rest), CHUNK)
    for magic, kind in UNOPENABLE.items():
        if head.startswith(magic):
            problems.append(f"{where}: a {kind} archive can't be opened to check its text; use .tar.zst, .tar.gz or .zip")
            return
    if depth >= 2 and (head.startswith(ARCHIVE) or (len(head) >= 262 and head[257:262] == b"ustar")):
        problems.append(f"{where}: an archive nested too deep to check; flatten the bundle")
        return
    if head.startswith(ZSTD):
        try:
            z = zstandard.ZstdDecompressor().stream_reader(f, read_across_frames=True)
            inner = b""
            while len(inner) < 65536:
                block = z.read(65536 - len(inner))
                if not block:
                    break
                inner += block
            if len(inner) >= 262 and inner[257:262] == b"ustar":
                f2 = io.BufferedReader(_Prefixed(inner, z), CHUNK)
                return scan_tar(where, tarfile.open(fileobj=f2, mode="r|"), depth)
            return scan_stream(where + "!unzstd", io.BufferedReader(_Prefixed(inner, z), CHUNK), depth + 1)
        except (zstandard.ZstdError, OSError, EOFError, tarfile.TarError) as e:
            problems.append(f"{where}: zstd data could not be read ({type(e).__name__})")
            return
    if depth < 2 and head[:2] == b"\x1f\x8b":
        try:
            g = gzip.GzipFile(fileobj=f)
            inner = g.read(65536)
            if len(inner) >= 262 and inner[257:262] == b"ustar":
                f2 = io.BufferedReader(_Prefixed(inner, g), CHUNK)
                return scan_tar(where, tarfile.open(fileobj=f2, mode="r|"), depth)
            return scan_stream(where + "!gunzip", io.BufferedReader(_Prefixed(inner, g), CHUNK), depth + 1)
        except (OSError, EOFError, tarfile.TarError) as e:
            problems.append(f"{where}: gzip data could not be read ({type(e).__name__})")
            return
    if depth < 2 and (head[:3] == b"BZh" or head[:6] == b"\xfd7zXZ\x00"):
        try:
            return scan_tar(where, tarfile.open(fileobj=f, mode="r|*"), depth)
        except tarfile.TarError:
            problems.append(f"{where}: bz2/xz data that isn't a tar archive; use .tar.gz or .zip")
            return
    if depth < 2 and len(head) >= 262 and head[257:262] == b"ustar":
        return scan_tar(where, tarfile.open(fileobj=f, mode="r|"), depth)
    if depth < 2 and head[:4] == b"PK\x03\x04":
        data = f.read(512 * 10**6 + 1)
        if len(data) > 512 * 10**6:
            problems.append(f"{where}: a zip inside a bundle over 512 MB; put it at the top level")
            return
        return scan_zip(where, zipfile.ZipFile(io.BytesIO(data)), depth)
    if is_text(head):
        scan_text(where, f)


def scan_tar(where, t, depth):
    for m in t:
        if m.isfile():
            scan_stream(f"{where}!{m.name}", t.extractfile(m), depth + 1)


def scan_zip(where, z, depth):
    for i in z.infolist():
        if not i.is_dir():
            with z.open(i) as fh:
                scan_stream(f"{where}!{i.filename}", fh, depth + 1)


class _Prefixed(io.RawIOBase):
    """Read `head` first, then the rest of an already-started stream."""

    def __init__(self, head, rest):
        self.head, self.rest = head, rest

    def readable(self):
        return True

    def readinto(self, b):
        if self.head:
            n = min(len(b), len(self.head))
            b[:n], self.head = self.head[:n], self.head[n:]
            return n
        data = self.rest.read(len(b))
        b[:len(data)] = data
        return len(data)


def check_review() -> None:
    rv = DATA_DIR / "REVIEW.json"
    man = next((p for p in DATA_DIR.rglob(MANIFEST) if p.is_file()), None)
    if not rv.exists():
        problems.append("no REVIEW.json: the Claude review (byu-vcl transcripts-archive/REVIEW.md) didn't sign off")
        return
    try:
        v = json.loads(rv.read_text(encoding="utf-8"))
    except ValueError:
        problems.append("REVIEW.json is not valid JSON")
        return
    if v.get("publish") is not True:
        problems.append("REVIEW.json does not say \"publish\": true")
    if not man:
        problems.append(f"no {MANIFEST} to tie the review to")
    elif v.get("manifest_sha256", "").lower() != hashlib.sha256(man.read_bytes()).hexdigest():
        problems.append(f"REVIEW.json's manifest_sha256 is not this {MANIFEST}'s: the review was of other files")
    if v.get("summary"):
        print(f"Review: {str(v['summary'])[:600]}")
    if man:
        # The review covers what the manifest lists, so every file must be listed, with its sha256.
        rows = list(csv.DictReader(man.read_text(encoding="utf-8-sig").splitlines()))
        cols = {c.lower().strip(): c for c in (rows[0] if rows else {}) if c}
        fcol = next((cols[c] for c in ("path", "file", "filename", "name") if c in cols), None)
        scol = next((cols[c] for c in ("sha256", "sha-256", "sha256sum") if c in cols), None)
        listed = {}
        for r in rows if fcol and scol else []:
            listed.setdefault(pathlib.PurePosixPath((r[fcol] or "").replace("\\", "/")).name, set()).add(
                (r[scol] or "").strip().lower())
        for p in DATA_DIR.rglob("*"):
            if p.is_file() and p.name not in SKIP and p != man:
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    for block in iter(lambda: fh.read(1 << 22), b""):
                        h.update(block)
                if h.hexdigest() not in listed.get(p.name, ()):
                    problems.append(f"{p.name}: not in {MANIFEST}, or its sha256 differs")


def run_gitleaks() -> None:
    if not shutil.which("gitleaks"):
        print("::warning::gitleaks is not on PATH; pattern scan only")
        return
    report = pathlib.Path(tempfile.mkdtemp()) / "gl.json"   # holds any secret found; deleted below
    subprocess.run(["gitleaks", "dir", str(scan_root), "--report-format", "json", "--report-path", str(report),
                    "--exit-code", "0", "--no-banner", "--log-level", "warn"], check=True)
    try:
        for f in json.loads(report.read_text(encoding="utf-8")) or []:
            src = pathlib.Path(f.get("File", ""))
            w = scan_root / (src.name + ".where")
            where = w.read_text(encoding="utf-8") if w.exists() else src.name
            k = f"gitleaks:{f.get('RuleID', 'rule')}"
            hits.setdefault(where, {})[k] = hits.get(where, {}).get(k, 0) + 1
    finally:
        report.unlink(missing_ok=True)
    if gitleaks_partial:
        print(f"::warning::gitleaks checked the first {GITLEAKS_MAX / 1e9:.0f} GB of text; patterns checked all of it")


def main():
    if not DATA_DIR.is_dir():
        sys.exit(f"::error::{DATA_DIR} is missing")
    files = sorted(p for p in DATA_DIR.rglob("*") if p.is_file() and p.name not in SKIP)
    for p in files:
        rel = p.relative_to(DATA_DIR).as_posix()
        if p.suffix == ".zip":
            with zipfile.ZipFile(p) as z:
                scan_zip(rel, z, 0)
        else:
            with open(p, "rb") as fh:
                scan_stream(rel, fh)
    run_gitleaks()
    shutil.rmtree(scan_root, ignore_errors=True)
    check_review()
    lines = [f"- `{w}`: " + ", ".join(f"{k} x{n}" for k, n in sorted(c.items())) for w, c in sorted(hits.items())]
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if hits or problems:
        msg = ["Redaction gate FAILED; nothing was published (the Zenodo draft, if any, stays a draft).", *lines,
               *(f"- {p}" for p in problems)]
        print("\n".join(msg))
        if summary:
            pathlib.Path(summary).open("a", encoding="utf-8").write("\n".join(msg) + "\n")
        print(f"::error::redaction gate: {len(hits)} file(s) with pattern hits, {len(problems)} other problem(s)")
        sys.exit(1)
    msg = f"Redaction gate passed: {len(files)} files scanned, no pattern hits, review says publish."
    print(msg)
    if summary:
        pathlib.Path(summary).open("a", encoding="utf-8").write(msg + "\n")


if __name__ == "__main__":
    main()
