#!/usr/bin/env python3
"""Check staged changes or every Git object about to leave the repository."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path


def _repo_root() -> Path:
    """The checkout the git commands should run in.

    Resolved from the *current* directory, not from ``__file__``. The pre-push hook
    executes a copy of this script out of a temp file (S-DEP-20 keeps the hook off
    workspace code), so ``__file__`` points at the temp directory and every git call
    would answer "not a git repository" — which, with ``check=True``, refuses pushes.
    That regression was measured: the first push after installing the temp-file hook
    failed closed. The ``__file__`` fallback keeps a direct invocation from another
    directory working when git is unavailable.
    """
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
        top = out.stdout.strip()
        if top:
            return Path(top)
    except (subprocess.CalledProcessError, OSError):
        pass
    return Path(__file__).resolve().parents[1]


ROOT = _repo_root()
PATTERNS = (
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(rb"(?i)\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b"),
    re.compile(rb"(?i)\bsk-proj-[A-Za-z0-9_-]{32,}\b"),
    re.compile(rb"(?i)\bAKIA[0-9A-Z]{16}\b"),
    # S-DOC-01: the shapes this repository actually uses were missing. The historical
    # leak (a bare Windows admin password pasted into a temp script) matched none of
    # the four rules above, so this gate would have stayed green through it. These
    # cover the provider keys soapbot ships with plus the generic assignment shape.
    re.compile(rb"(?i)\bsk-(?!proj-)[A-Za-z0-9_-]{20,}\b"),
    re.compile(rb"\bAIza[0-9A-Za-z_-]{30,}\b"),
    # Assignment shapes, deliberately narrow: `env:` references are configuration, and
    # short values like "test-key" are fixtures. A literal secret is long and opaque.
    re.compile(
        rb"(?i)\b(?:password|passwd|api_key|apikey|access_token|secret_key)"
        rb"\s*[:=]\s*['\"](?!env:)[^'\"\s]{16,}['\"]"
    ),
    re.compile(rb"gAAAAA[A-Za-z0-9_-]{40,}"),  # Fernet ciphertext
)
#: Matches containing one of these are documentation/fixtures, not credentials. The
#: marker must be inside the matched text — a real key never spells "example".
PLACEHOLDER_MARKERS = (
    b"example", b"secret", b"fake", b"dummy", b"placeholder", b"sample",
    b"xxxx", b"do-not-leak", b"should-not-leak", b"not-a-real", b"redacted",
    b"changeme", b"abcdefgh",
)

BLOCKED_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".sqlite", ".sqlite3", ".db", ".log"}
BLOCKED_BASENAMES = {"id_rsa", "id_ed25519"}
ENV_EXAMPLES = {".env.example", ".env.template", ".env.sample"}


def git(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=ROOT, input=data, capture_output=True, check=True,
    ).stdout


def check(name: str, content: bytes) -> str | None:
    path = Path(name.lower())
    if path.name in BLOCKED_BASENAMES or path.suffix in BLOCKED_SUFFIXES:
        return "sensitive filename"
    if (path.name.startswith(".env") and path.name not in ENV_EXAMPLES) or (
        "production" in path.name and path.suffix in {".yaml", ".yml", ".json", ".toml"}
    ):
        return "production configuration"
    if b"\0" in content[:8192]:
        return None
    for pattern in PATTERNS:
        for match in pattern.finditer(content):
            # Fixtures and docs mark their fake values ("sk-live-EXAMPLE-…"); a real
            # credential never spells one of those markers inside itself.
            if any(marker in match.group().lower() for marker in PLACEHOLDER_MARKERS):
                continue
            if pattern is PATTERNS[3] and match.group() == b"AKIA" + b"IOSFODNN7EXAMPLE":
                continue
            return "credential-like content"
    return None


def staged() -> list[tuple[str, bytes]]:
    entries = git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR").split(b"\0")
    result = []
    for raw in filter(None, entries):
        name = raw.decode("utf-8", errors="replace")
        result.append((name, git("show", f":{name}")))
    return result


def _cat_blobs(object_ids: list[str]) -> dict[str, bytes]:
    """Read many blobs in one ``git cat-file --batch`` instead of one process per blob.

    The output protocol is strictly parsed (header order, blob type, declared length,
    trailing data) so a truncated/garbled stream fails closed instead of silently
    certifying a shorter object or the wrong bytes.
    """
    unique = list(dict.fromkeys(object_ids))
    if not unique:
        return {}
    data = git(
        "cat-file",
        "--batch",
        data=("\n".join(unique) + "\n").encode("ascii"),
    )
    result: dict[str, bytes] = {}
    offset = 0
    for expected in unique:
        newline = data.find(b"\n", offset)
        if newline < 0:
            raise ValueError("git cat-file --batch: truncated object header")
        header = data[offset:newline].split()
        offset = newline + 1
        if len(header) < 2:
            raise ValueError("git cat-file --batch: malformed object header")
        oid_raw, kind_raw = header[0], header[1]
        if kind_raw == b"missing":
            raise ValueError(f"git cat-file --batch: missing object {expected}")
        if len(header) != 3 or kind_raw != b"blob":
            raise ValueError(f"git cat-file --batch: unexpected object header {header!r}")
        try:
            size = int(header[2])
        except ValueError as exc:
            raise ValueError("git cat-file --batch: invalid object length") from exc
        if size < 0:
            raise ValueError("git cat-file --batch: negative object length")
        start = offset
        end = start + size
        if end > len(data):
            raise ValueError(f"git cat-file --batch: truncated object {expected}")
        if data[end : end + 1] != b"\n":
            raise ValueError(f"git cat-file --batch: missing delimiter after {expected}")
        oid = oid_raw.decode("ascii", errors="replace")
        if oid != expected:
            raise ValueError(
                f"git cat-file --batch: order mismatch (expected {expected}, got {oid})"
            )
        result[expected] = data[start:end]
        offset = end + 1
    if offset != len(data):
        raise ValueError("git cat-file --batch: unexpected trailing data")
    return result


def _rev_list(local: str, remote: str) -> list[str]:
    """Commits reachable from ``local`` but not ``remote``, resilient to a rewritten remote.

    After a history rewrite the remote tip is an object that no longer exists locally, so
    ``rev-list local ^remote`` fails with "bad object". Failing closed there is right in
    principle (the gate must not guess) but wrong in effect: it blocks the *one* push that
    removes a leaked credential. The honest fallback is to stop pretending we know what is
    new and scan the entire local history instead — slower, and it cannot miss anything.

    This was lost once already: a later commit rebuilt the tree from branches created
    before it existed, silently reverting it. That is why the fallback lives next to the
    call site instead of a helper module — a revert has to delete the call too.
    """
    try:
        return git("rev-list", local, f"^{remote}").decode().splitlines()
    except subprocess.CalledProcessError:
        print(
            f"Secret scan: cannot compare {local[:12]} against remote {remote[:12]} "
            "(object missing locally — typical after a history rewrite); "
            "scanning the full local history instead.",
            file=sys.stderr,
        )
        return git("rev-list", local).decode().splitlines()


def outgoing(lines: list[str]) -> list[tuple[str, bytes]]:
    seen: set[tuple[str, str]] = set()
    pairs: list[tuple[str, str]] = []
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            continue
        _, local, _, remote = fields
        if local == "0" * 40 or not re.fullmatch(r"[0-9a-f]{40,64}", local):
            continue
        if re.fullmatch(r"[0-9a-f]{40,64}", remote) and int(remote, 16):
            commits = _rev_list(local, remote)
        else:
            commits = git("rev-list", local, "--not", "--remotes").decode().splitlines()
        for commit in commits:
            tree = git("ls-tree", "-r", "-z", commit)
            for item in filter(None, tree.split(b"\0")):
                meta, raw_name = item.split(b"\t", 1)
                mode, kind, object_id = meta.decode().split()
                if kind != "blob" or mode == "160000":
                    continue
                name = raw_name.decode("utf-8", errors="replace")
                key = (object_id, name)
                if key not in seen:
                    seen.add(key)
                    pairs.append((name, object_id))
    blobs = _cat_blobs([object_id for _, object_id in pairs])
    return [(name, blobs[object_id]) for name, object_id in pairs]


def committed() -> list[tuple[str, bytes]]:
    pairs: list[tuple[str, str]] = []
    for item in filter(None, git("ls-tree", "-r", "-z", "HEAD").split(b"\0")):
        meta, raw_name = item.split(b"\t", 1)
        _, kind, object_id = meta.decode().split()
        if kind == "blob":
            pairs.append((raw_name.decode("utf-8", errors="replace"), object_id))
    blobs = _cat_blobs([object_id for _, object_id in pairs])
    return [(name, blobs[object_id]) for name, object_id in pairs]


def main() -> int:
    try:
        lines = sys.stdin.read().splitlines() if "--pre-push" in sys.argv else []
        if "--pre-push" in sys.argv:
            if not lines:
                print("Push blocked: no pre-push ref data", file=sys.stderr)
                return 1
            items = outgoing(lines)
        elif "--committed" in sys.argv:
            items = committed()
        else:
            items = staged()
        findings = [(name, reason) for name, content in items if (reason := check(name, content))]
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        # "Failed closed" without saying *what* failed is what made a pre-push hook
        # block every push here with no way to diagnose it: the exception type alone
        # does not identify the command or its stderr. A scan that refuses to push must
        # be actionable, or the operator's only recourse is `--no-verify`.
        detail = ""
        if isinstance(exc, subprocess.CalledProcessError):
            cmd = exc.cmd
            rendered = " ".join(str(part) for part in cmd) if isinstance(cmd, list | tuple) else str(cmd)
            detail = f" running `{rendered}`"
            message = (exc.stderr or b"").decode("utf-8", "replace").strip()
            if message:
                detail += f": {message[:200]}"
        print(f"Secret scan failed closed: {type(exc).__name__}{detail}", file=sys.stderr)
        return 1
    for name, reason in findings:
        print(f"Push blocked: {name}: {reason}", file=sys.stderr)
    if findings:
        return 1
    print(f"Secret scan passed: {len(items)} Git objects checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
