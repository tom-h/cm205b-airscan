#!/usr/bin/env python3
"""Audit the explicit public inventory without printing sensitive matching values.

This is a publication guard, not a guarantee of provenance or secret detection.
The export never reads Git history, local evidence, or unlisted files.
"""

import ast
import hashlib
import json
import re
from pathlib import Path

PATTERNS = {
    "private-path": rb"/(?:Users|home)/[^/\s]+/",
    "private-key": rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
    "private-address": rb"(?<![0-9.])(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![0-9.])",
    "credential-assignment": rb"(?i)(?:password|api_key|access_token)\s*[:=]\s*[\x22\x27][^\x22\x27]{8,}",
    "access-key": rb"\bAKIA[A-Z0-9]{16}\b",
    "github-token": rb"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b",
    "email-address": rb"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
}

# Exact, accepted outgoing settings contracts only; no incoming USB payloads.
OUTGOING_CONTRACTS = {
    "src/cm205b_airscan/contract.py": {
        "c83ce1eb27ea6c94a6a999369f7604e25f6a017846f37e60adf9738ba8ffdea0",
        "697eac327b0472aef47297e37fb925d6b1eadc95e8d3c0f9313bcb50bdff6900",
        "7a27c9e5c3545dfe7582b2fad88fa3c13bbc3ca705debdd72753df3ee16688a4",
        "fb340f2a769bd18b88d2385aaced2e199d7c2eff708cc0ee645163baf6266e8f",
    },
}
SYNTHETIC_FIXTURES = {
    "tests/fixtures/synthetic-a4-300.jpg": "accc502bebafaaf573dcd1eb88ef64728f8885a8367200a9c152f368f45a9305",
}
# A single invented negative-test marker. Never exempt an entire test file.
SYNTHETIC_MARKERS = {
    ("tests/test_release_review.py", "private-path"): {b"/" + b"home/example-private/"},
}
PRIVATE_PARTS = frozenset(
    {".git", ".local", ".scratch", ".agents", "archive", "output", "tmp", "__pycache__", ".venv"}
)


def public_inventory(root: Path) -> list[str]:
    """A reviewed list makes accidental new files opt-in, even with git add -A."""
    inventory = root / "PUBLIC_FILES.txt"
    if inventory.is_symlink():
        raise ValueError("inventory must be a regular file")
    return [
        line.strip()
        for line in inventory.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]


def review_files(root, files):
    root = Path(root).resolve()
    findings = []
    manifest = {}
    for name in sorted(files):
        relative = Path(name)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not relative.parts
            or relative.as_posix() != name
            or PRIVATE_PARTS.intersection(relative.parts)
        ):
            findings.append({"file": "<rejected>", "kind": "unsafe-path"})
            continue
        if name in manifest:
            findings.append({"file": name, "kind": "duplicate-entry"})
            continue
        path = root / relative
        if any(
            (root / Path(*relative.parts[:i])).is_symlink()
            for i in range(1, len(relative.parts) + 1)
        ):
            findings.append({"file": name, "kind": "symlink"})
            continue
        if not path.is_file():
            findings.append({"file": name, "kind": "missing-file"})
            continue
        data = path.read_bytes()
        manifest[name] = hashlib.sha256(data).hexdigest()
        if name in SYNTHETIC_FIXTURES:
            if manifest[name] != SYNTHETIC_FIXTURES[name]:
                findings.append({"file": name, "kind": "fixture-hash-mismatch"})
            continue
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            findings.append({"file": name, "kind": "binary-artifact"})
            continue
        if b"\0" in data:
            findings.append({"file": name, "kind": "binary-artifact"})
        for kind, pattern in PATTERNS.items():
            allowed = SYNTHETIC_MARKERS.get((name, kind), set())
            if any(match.group() not in allowed for match in re.finditer(pattern, data)):
                findings.append({"file": name, "kind": kind})
        if name.endswith(".py"):
            try:
                constants = [
                    n.value for n in ast.walk(ast.parse(data)) if isinstance(n, ast.Constant)
                ]
            except SyntaxError:
                findings.append({"file": name, "kind": "invalid-python"})
                continue
            for value in constants:
                payload = None
                # Long textual XML/HTTP fixtures and regexes are source, not binary captures.
                if isinstance(value, bytes) and len(value) > 64 and not value.isascii():
                    payload = value
                elif (
                    isinstance(value, str)
                    and len(value) >= 128
                    and re.fullmatch("[0-9a-fA-F]+", value)
                    and len(value) % 2 == 0
                ):
                    payload = bytes.fromhex(value)
                if payload is not None and hashlib.sha256(
                    payload
                ).hexdigest() not in OUTGOING_CONTRACTS.get(name, set()):
                    findings.append({"file": name, "kind": "unreviewed-embedded-payload"})
                    break
    return {
        "schema": 1,
        "status": "failed" if findings else "passed-automated-checks",
        "findings": findings,
        "manifest": manifest,
        "files": len(manifest),
    }


def main():
    root = Path(__file__).resolve().parents[1]
    report = review_files(root, public_inventory(root))
    print(json.dumps(report, sort_keys=True, indent=2))
    return bool(report["findings"])


if __name__ == "__main__":
    raise SystemExit(main())
