"""Scan repository content, including untracked files. Diagnostics never print matched secrets."""
import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
RULES = {
    "personal home": re.compile(r"C:[/\\]+Users[/\\]+(?![\\/]|<[^>]+>|\$\{|\%[^%]+\%|\{\{)[^\\/\s'\x22]+", re.I),
    "provider credential": re.compile(r"(?<![\w-])(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|xox[baprs]-[\w-]{20,}|AKIA[A-Z0-9]{16}|AIza[\w-]{35}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{10,})"),
    "private key": re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----"),
    "embedded credential": re.compile(r"""(?i)(?:["']?(?:api[_-]?key|access[_-]?token|password|csrf[_-]?token|token|secret)["']?\s*[:=]\s*["']|Bearer\s+)[A-Za-z0-9_+/=-]{24,}"""),
}

SESSION_ID = re.compile(r"(?i)\b([0-9a-f]{8})-([0-9a-f]{4})-([0-9a-f]{4})-([0-9a-f]{4})-([0-9a-f]{12})\b")


def load_extra_rules(path: Path | None) -> dict[str, re.Pattern[str]]:
    """Load optional out-of-repo private regex rules (one pattern per line, '#' comments)."""
    if path is None:
        return {}
    extra: dict[str, re.Pattern[str]] = {}
    for idx, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            extra[f"extra rule #{idx}"] = re.compile(line, re.I)
        except re.error:
            raise ValueError(f"Invalid regular expression on extra rules line {idx}") from None
    return extra


def looks_like_real_id(hit):
    first, second, third, fourth, last = hit.groups()
    # The protocol documents patterned UUIDs. Tests also use a numbered nil-base fixture.
    numbered = first == "00000000" and second == "0000" and third[1:] == "000" and fourth == "8000" and last.startswith("00000000")
    patterned = all(len(set(part)) == 1 for part in (first, second, third[1:], fourth[1:], last))
    return not (numbered or patterned)


def texts(raw):
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return [raw.decode('utf-16', errors='replace')]
    return [raw.decode('utf-8-sig', errors='replace')]


def scan(root, *, extra_rules_file: Path | None = None):
    if not root.is_dir():
        return [(root, 0, "scan root is not a directory")]
    active_rules = {**RULES, **load_extra_rules(extra_rules_file)}
    issues = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if ".git" in rel.parts:
            continue
        if path.is_symlink():
            issues.append((rel, 0, "symlink requires review"))
            continue
        if not path.is_file():
            continue
        for name, rule in active_rules.items():
            if rule.search(rel.as_posix()):
                issues.append((rel, 0, "filename: " + name))
        try:
            buffers = texts(path.read_bytes())
        except OSError:
            issues.append((rel, 0, "unreadable file"))
            continue
        for buf in buffers:
            for line_no, line in enumerate(buf.splitlines(), 1):
                if any(looks_like_real_id(hit) for hit in SESSION_ID.finditer(line)):
                    issues.append((rel, line_no, "unredacted identifier"))
                issues.extend((rel, line_no, name) for name, rule in active_rules.items() if rule.search(line))
    return issues


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", nargs="?", type=Path, default=ROOT)
    parser.add_argument("--extra-rules-file", type=Path, default=None, help="Optional out-of-repo private regex file (one regex per line)")
    args = parser.parse_args()
    try:
        issues = scan(args.root.resolve(), extra_rules_file=args.extra_rules_file)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Cannot complete sanitization scan: {exc}\n")
    for path, line, reason in issues:
        print(f"{path}:{line}: {reason}")
    print(f"Sanitization findings: {len(issues)}")
    sys.exit(bool(issues))
