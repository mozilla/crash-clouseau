# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Patch-extraction foundation (#14).

Fetch a changeset's raw unified diff once and derive, per file/hunk, the
added/deleted text, the ``@@`` enclosing-function context (a per-hunk function
name for free — verified present in mozilla hg ``raw-rev`` git-format diffs), a
touched-identifier set, a cosmetic/whitespace-only flag, cheap regex change-tags,
churn counts, and file metadata (rename/copy/new/deleted/binary/mode-only).

Shared by Patch Scout (#07) and Data-flow Tracer (#08) so neither re-fetches or
re-splits diffs, and usable by the current line-proximity scorer. Pure + cacheable;
no LLM, no searchfox, no new deps. ``fetch_raw_diff`` takes an **hg** node (the DB
stores hg revs); callers holding a git hash convert via ``inspector.git2hg`` first.

NOTE: the small derived-index persistence (``patch_file``/``patch_func`` tables)
that the plan marks optional ("cheap to recompute") is intentionally deferred —
this module recomputes per run.
"""
from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from libmozdata.hgmozilla import RawRevision

from crashclouseau import config, utils
from crashclouseau.logger import logger

_DEFAULTS = {"diff_byte_cap": 1_000_000, "min_identifier_len": 3, "timeout_secs": 30}


def _cfg(key):
    return config.get_patch_extraction_cfg().get(key, _DEFAULTS[key])


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Hunk:
    old_start: int
    new_start: int
    enclosing_function: str = ""  # raw ``@@ ... @@ <ctx>`` suffix (may be empty)
    added_lines: list = field(default_factory=list)    # [(new_lineno, text)]
    deleted_lines: list = field(default_factory=list)  # [(old_lineno, text)]
    # Each contiguous run of -/+ lines: ({old_lineno deleted}, {new_lineno added}).
    blocks: list = field(default_factory=list)


@dataclass
class FileDiff:
    filename: str
    old_path: str = ""
    status: str = "modified"  # modified|added|deleted|renamed|copied
    is_binary: bool = False
    mode_only: bool = False
    hunks: list = field(default_factory=list)


@dataclass
class PatchExtraction:
    node: str
    channel: str
    raw_diff: str | None
    files: list

    def is_empty(self):
        return not self.files

    def enclosing_functions(self):
        return enclosing_functions(self.files)

    def touched_identifiers(self, lang=None):
        return touched_identifiers(self.files, lang)

    def change_tags(self):
        return change_tags(self.files)

    def churn(self):
        return churn(self.files)

    def is_cosmetic(self):
        """True when EVERY changed file is a pure reflow/reindent/mode/rename (no
        semantic change). A non-empty inert patch is a strong down-rank signal."""
        return bool(self.files) and all(file_is_cosmetic(f) for f in self.files)

    def is_inert(self):
        """True when the whole patch is noise for crash-triage purposes: every file is
        cosmetic, comment-only, a doc file, or a generated lockfile. 'Down-rank, never drop'
        (a real fix CAN be comment-adjacent) — this is only a ranking/confidence hint,
        surfaced to the agent, not a hard filter."""
        return bool(self.files) and all(
            file_is_cosmetic(f) or file_is_comment_only(f) or file_is_doc(f) or file_is_generated(f)
            for f in self.files
        )

    def is_refactor(self):
        """True when the patch is (almost) pure code MOTION — extract-method, inline, or a
        relocated block — rather than a behavior change: the normalized added and deleted
        lines are largely the SAME content moved around (high multiset overlap across the
        whole patch), so it is very unlikely to be the regressor (the canary's known FPs:
        extract-method 4cb85f483290/bug 2023670, file-move 1986107). A DOWN-RANK hint only
        (an extract CAN still shift a lifetime/ordering) — never a hard drop. Distinct from
        is_cosmetic, which is per-hunk whitespace reflow; motion is measured across files."""
        return files_are_code_motion(self.files)


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #
_RAW_CACHE: dict = {}


def fetch_raw_diff(node, channel):
    """Fetch the raw unified diff for an hg *node* via libmozdata's maintained raw-rev
    client, which sets our User-Agent and adds 429 retry/backoff. Returns None (logged)
    on failure so callers degrade rather than raise; truncated to the byte cap; cached.
    ``RawRevision.get_revision`` returns the body only on HTTP 200 (a diff isn't JSON, so
    its callback hands back ``res.text``); a 404/error yields no body, so we never
    mistake an error page for a diff."""
    key = (channel, node)
    if key in _RAW_CACHE:
        return _RAW_CACHE[key]
    text = None
    try:
        diff = RawRevision.get_revision(channel=channel, node=node)
        if diff:
            cap = _cfg("diff_byte_cap")
            text = diff[:cap] if (cap and len(diff) > cap) else diff
    except Exception as exc:
        logger.warning("patch_extract: raw-rev fetch failed for %s %s: %s", channel, node, exc)
    _RAW_CACHE[key] = text
    return text


# --------------------------------------------------------------------------- #
# Parse
# --------------------------------------------------------------------------- #
_FILE_RE = re.compile(r"^diff --git a/(.*?) b/(.*)$")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(?: (.*))?$")


def parse_hunks(raw_diff_text):
    """Parse a git-format unified diff into per-file/per-hunk structures."""
    files = []
    if not raw_diff_text:
        return files
    lines = raw_diff_text.splitlines()
    i, n = 0, len(lines)
    cur = None
    hunk = None
    old_ln = new_ln = 0

    while i < n:
        line = lines[i]
        m = _FILE_RE.match(line)
        if m:
            cur = FileDiff(filename=m.group(2), old_path=m.group(1), hunks=[])
            files.append(cur)
            hunk = None
            i += 1
            # file header block until first hunk or next file
            while i < n:
                header = lines[i]
                if header.startswith("diff --git ") or header.startswith("@@ "):
                    break
                if header.startswith("new file mode"):
                    cur.status = "added"
                elif header.startswith("deleted file mode"):
                    cur.status = "deleted"
                elif header.startswith("rename from"):
                    cur.status = "renamed"
                elif header.startswith("rename to "):
                    cur.filename = header[len("rename to "):].strip()
                elif header.startswith("copy from"):
                    cur.status = "copied"
                elif header.startswith("copy to "):
                    cur.filename = header[len("copy to "):].strip()
                elif header.startswith("Binary files") or header.startswith("GIT binary patch"):
                    cur.is_binary = True
                elif header.startswith("+++ "):
                    path = header[4:].strip()
                    if path != "/dev/null":
                        cur.filename = path[2:] if path.startswith("b/") else path
                i += 1
            continue

        hm = _HUNK_RE.match(line)
        if hm and cur is not None:
            old_ln = int(hm.group(1))
            new_ln = int(hm.group(2))
            hunk = Hunk(
                old_start=old_ln,
                new_start=new_ln,
                enclosing_function=(hm.group(3) or "").strip(),
            )
            block = None
            cur.hunks.append(hunk)
            i += 1
            continue

        if hunk is not None:
            if line.startswith(("+", "-")):
                if block is None:
                    block = (set(), set())
                    hunk.blocks.append(block)
                if line.startswith("+"):
                    hunk.added_lines.append((new_ln, line[1:]))
                    block[1].add(new_ln)
                    new_ln += 1
                else:
                    hunk.deleted_lines.append((old_ln, line[1:]))
                    block[0].add(old_ln)
                    old_ln += 1
            elif line.startswith(" "):
                block = None
                old_ln += 1
                new_ln += 1
            # The no-newline marker consumes no source line.
        i += 1

    for fd in files:
        if not fd.hunks and not fd.is_binary and fd.status == "modified":
            fd.mode_only = True
    return files


# --------------------------------------------------------------------------- #
# Cheap derived signals (no LLM / searchfox)
# --------------------------------------------------------------------------- #
_FUNC_NAME_RE = re.compile(r"([A-Za-z_][\w:~]*)\s*\(")
# Kotlin: `fun name(`, `fun <T> name(`, `fun Receiver.name(` -- the generic `ident(` rule below
# would return `fun` (or the receiver) for these.
_KT_FUN_RE = re.compile(r"\bfun\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?(\w+)\s*\(")


def _func_name(ctx):
    """Function name out of a ``@@`` context suffix, e.g.
    'NS_IMETHODIMP HTMLEditor::NotifySelectionChanged(...)' -> 'HTMLEditor::NotifySelectionChanged'.
    hg truncates the context to ~40 chars, so the paren is often cut off; fall back to
    the last qualified/long identifier (the truncated name). Empty for non-code
    contexts (e.g. a TOML 'skip-if = [' table header). A Kotlin ``fun`` in the context is
    the one case where a member function is recoverable at all: hg's funcname heuristic
    emits the last column-0 line, which in a .kt file is usually ``class Foo(`` -- the
    generic rule below then names the class, not the method."""
    if not ctx:
        return ""
    kt = _KT_FUN_RE.search(ctx)
    if kt:
        return kt.group(1)
    paren = _FUNC_NAME_RE.findall(ctx)
    if paren:
        return paren[0]
    idents = re.findall(r"[A-Za-z_][\w:~]*", ctx)
    if not idents:
        return ""
    cand = idents[-1]
    return cand if ("::" in cand or len(cand) >= 4) else ""


def enclosing_functions(files):
    """Per file, the de-duplicated enclosing-function names touched. The primary,
    symbol-index-free join key to the call-graph neighborhood (#07)."""
    out = {}
    for fd in files:
        names, seen = [], set()
        for h in fd.hunks:
            name = _func_name(h.enclosing_function)
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        out[fd.filename] = names
    return out


_LANG_BY_EXT = {
    "cpp": "cpp", "cc": "cpp", "cxx": "cpp", "h": "cpp", "hpp": "cpp", "c": "cpp",
    "mm": "cpp", "m": "cpp", "rs": "rust", "js": "js", "jsm": "js", "mjs": "js",
    "jsx": "js", "ts": "js", "tsx": "js", "kt": "kotlin", "kts": "kotlin",
}
_KEYWORDS = {
    "cpp": {"if", "else", "for", "while", "do", "switch", "case", "break", "continue",
            "return", "const", "static", "void", "int", "bool", "char", "class",
            "struct", "enum", "namespace", "template", "typename", "public", "private",
            "protected", "virtual", "override", "new", "delete", "nullptr", "true",
            "false", "auto", "using", "typedef", "sizeof", "this", "operator", "inline",
            "explicit", "friend", "mutable", "volatile", "unsigned", "signed", "long",
            "short", "float", "double", "goto", "default", "try", "catch", "throw"},
    "rust": {"fn", "let", "mut", "if", "else", "match", "for", "while", "loop", "return",
             "struct", "enum", "impl", "trait", "pub", "use", "mod", "self", "super",
             "crate", "where", "move", "ref", "as", "dyn", "async", "await", "unsafe",
             "const", "static", "true", "false", "break", "continue", "type", "in"},
    "js": {"function", "var", "let", "const", "if", "else", "for", "while", "do",
           "switch", "case", "break", "continue", "return", "class", "extends", "new",
           "this", "super", "import", "export", "default", "try", "catch", "finally",
           "throw", "typeof", "instanceof", "true", "false", "null", "undefined",
           "void", "async", "await", "yield", "of", "in"},
    # Fenix / android-components (`.kt` is an interesting extension since plan 16). Without
    # this a Kotlin hunk fell through to the cpp set and `fun`, `val`, `when`, `override`,
    # `suspend` came out as "identifiers" the call-graph pre-filter then looked for.
    "kotlin": {"fun", "val", "var", "when", "object", "data", "sealed", "override",
               "suspend", "companion", "init", "lateinit", "by", "is", "in", "as",
               "typealias", "reified", "crossinline", "noinline", "vararg", "operator",
               "infix", "tailrec", "inline", "internal", "open", "abstract", "enum",
               "annotation", "const", "expect", "actual", "external", "value", "if",
               "else", "for", "while", "do", "return", "class", "interface", "import",
               "package", "this", "super", "null", "true", "false", "try", "catch",
               "finally", "throw", "break", "continue", "private", "public", "protected",
               "final", "where", "out", "get", "set", "constructor", "field", "it"},
}
_IDENT_RE = re.compile(r"[A-Za-z_]\w*")


def lang_for(filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return _LANG_BY_EXT.get(ext, "cpp")


def touched_identifiers(files, lang=None):
    """Identifiers in added+deleted text, minus keywords and sub-``min_identifier_len``
    tokens. A cheap candidate pre-filter (#07), not a gate. When *lang* is None it is
    inferred per file from the extension."""
    min_len = _cfg("min_identifier_len")
    out = set()
    for fd in files:
        kw = _KEYWORDS.get(lang or lang_for(fd.filename), set())
        for h in fd.hunks:
            for _, text in h.added_lines + h.deleted_lines:
                for tok in _IDENT_RE.findall(text):
                    if len(tok) >= min_len and tok not in kw:
                        out.add(tok)
    return out


_BRACES = {"{", "}", "};", "});", "),", "{}", "()", ")", "("}


def _norm(text):
    return re.sub(r"\s+", "", text)


def is_cosmetic(hunk):
    """True when the changed lines are a pure reflow/reindent/brace move: the
    whitespace-normalized added and deleted content (minus brace-only tokens) match."""
    add = [x for x in (_norm(t) for _, t in hunk.added_lines) if x and x not in _BRACES]
    dele = [x for x in (_norm(t) for _, t in hunk.deleted_lines) if x and x not in _BRACES]
    return sorted(add) == sorted(dele)


# Fraction of ALL changed lines that must be shared (relocated) content for the whole patch
# to read as code MOTION rather than a behavior change, plus a per-side floor so a tiny diff
# can't trip it. We use a symmetric Dice-style ratio 2*shared/(added+deleted): high only when
# BOTH sides are mostly the same lines moved around (extract-method's wrapper signature/call
# lines are the small non-shared remainder), and it correctly rejects "delete 2, add 20 new".
_MOTION_OVERLAP = 0.8
_MOTION_MIN_LINES = 4


def files_are_code_motion(files):
    """True when the added and deleted lines across the WHOLE patch are largely the same
    normalized content relocated: extract-method, inline, or a moved block. Measured as a
    symmetric multiset overlap ``2*shared/(added+deleted) >= _MOTION_OVERLAP``; each side must
    clear ``_MOTION_MIN_LINES`` so a tiny diff (or a small deletion whose lines happen to
    reappear among many genuinely-new added lines) is never flagged. Down-rank hint, not a gate."""
    added, deleted = [], []
    for fd in files:
        for h in fd.hunks:
            added += [x for x in (_norm(t) for _, t in h.added_lines) if x and x not in _BRACES]
            deleted += [x for x in (_norm(t) for _, t in h.deleted_lines) if x and x not in _BRACES]
    if len(added) < _MOTION_MIN_LINES or len(deleted) < _MOTION_MIN_LINES:
        return False
    common = sum((Counter(added) & Counter(deleted)).values())
    return (2 * common) >= _MOTION_OVERLAP * (len(added) + len(deleted))


def file_is_cosmetic(file_diff):
    if file_diff.mode_only:
        return True
    if not file_diff.hunks:
        return file_diff.status in ("renamed", "copied")
    return all(is_cosmetic(h) for h in file_diff.hunks)


_DOC_SUFFIXES = (".md", ".rst", ".txt", ".mdn")


def _is_comment_line(x):
    """Conservatively true for C/C++/Rust/JS comment lines: ``//``, ``/*``/``*/``, and
    block-comment bodies (bare ``*`` or ``* text``). Deliberately NOT ``#`` — in C/C++
    that is a preprocessor directive, a *semantic* change — and NOT ``*ident`` / ``*(``
    which are pointer-deref writes, not comments (the false-positive that would down-rank
    a real regressor). Missing a comment (false negative) is harmless; matching real code
    (false positive) is not."""
    return x.startswith("//") or x.startswith("/*") or x.startswith("*/") or x == "*" or x.startswith("* ")


def is_comment_only(hunk):
    """True when every non-blank changed line is a comment line. Down-rank hint only,
    never a hard filter."""
    lines = [t.strip() for _, t in (hunk.added_lines + hunk.deleted_lines)]
    lines = [x for x in lines if x]
    return bool(lines) and all(_is_comment_line(x) for x in lines)


def file_is_comment_only(file_diff):
    return bool(file_diff.hunks) and all(is_comment_only(h) for h in file_diff.hunks)


def file_is_doc(file_diff):
    name = (file_diff.filename or "").lower()
    return name.endswith(_DOC_SUFFIXES) or "/docs/" in name or name.startswith("docs/")


# Machine-written dependency manifests: a package-manager lockfile is regenerated wholesale
# by a version bump and never contains behaviour a crash can be traced to. It was still the
# first thing the agent saw of 36b14b9bf5f9 (the wgpu bump behind bug 2066780): the patch
# tool renders files in diff order, which is alphabetical, and ``Cargo.lock`` sorts before
# every source directory -- so it consumed part of the line budget AND was the only diff
# content left for the model to cite once the cap hit, and the panel for 87581617-d25a
# showed a ``Cargo.lock`` line as the "changed code" of a wgpu-core race. Matched on the
# basename so vendored crates' own lockfiles are caught too.
_LOCKFILES = frozenset((
    "cargo.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock",
    "poetry.lock", "pipfile.lock", "gemfile.lock", ".cargo-checksum.json",
))


def file_is_generated(file_diff):
    """True for a package-manager lockfile / vendoring checksum: generated, never the cause."""
    name = (file_diff.filename or "").lower()
    return name.rsplit("/", 1)[-1] in _LOCKFILES


_TAG_PATTERNS = {
    "free": re.compile(r"\b(free|delete|Release|RefPtr|UniquePtr|Drop|dealloc|reset)\b"),
    "alloc": re.compile(r"\b(malloc|calloc|realloc|MakeUnique|MakeRefPtr|new)\b"),
    "null_check": re.compile(r"if\s*\(\s*!|==\s*nullptr|!=\s*nullptr|\bNS_ENSURE|\bnullptr\b"),
    "deref": re.compile(r"->|\.get\(|operator\*"),
    "bounds": re.compile(r"\[|\blength\b|\bsize\b|\bcount\b|\bindex\b|\bcapacity\b"),
    "lock": re.compile(r"\b(Lock|Mutex|Monitor|AutoLock)\b"),
    "assert": re.compile(
        r"\bMOZ_ASSERT|\bMOZ_DIAGNOSTIC|\bMOZ_CRASH|\bMOZ_RELEASE_ASSERT"
        r"|\bNS_ASSERTION|\bassert\s*\("
    ),
}


def change_tags(files):
    """Cheap regex pre-tags from a closed set. A pre-filter/feature, never a verdict."""
    tags = set()
    for fd in files:
        for h in fd.hunks:
            for _, text in h.added_lines + h.deleted_lines:
                for tag, pat in _TAG_PATTERNS.items():
                    if pat.search(text):
                        tags.add(tag)
    return tags or {"other"}


def churn(files):
    per_file = {}
    total_added = total_deleted = total_hunks = 0
    for fd in files:
        added = sum(len(h.added_lines) for h in fd.hunks)
        deleted = sum(len(h.deleted_lines) for h in fd.hunks)
        per_file[fd.filename] = {
            "added": added, "deleted": deleted, "hunks": len(fd.hunks)
        }
        total_added += added
        total_deleted += deleted
        total_hunks += len(fd.hunks)
    return {
        "files": len(files),
        "added": total_added,
        "deleted": total_deleted,
        "hunks": total_hunks,
        "per_file": per_file,
    }


def extract(node, channel):
    """Top-level: fetch -> parse -> derive. Pure/cacheable; never raises (a failed
    fetch yields a populated-but-text-empty result)."""
    raw = fetch_raw_diff(node, channel)
    return PatchExtraction(
        node=node, channel=channel, raw_diff=raw, files=parse_hunks(raw)
    )


# --------------------------------------------------------------------------- #
# Did this patch add the check that fails?
# --------------------------------------------------------------------------- #
# `MOZ_RELEASE_ASSERT(cond) (message)`, `MOZ_DIAGNOSTIC_ASSERT(cond)`, `MOZ_CRASH(message)`.
_REASON_RE = re.compile(r"^(MOZ_[A-Z_]+)\((.*?)\)(?: \((.*)\))?$", re.S)
_LITERALS_RE = re.compile(r'^(?:\s*"((?:[^"\\]|\\.)*)")+\s*$', re.S)
_LITERAL_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_MIN_CHECK_LEN = 8


def _crash_check(reason):
    """``(macro, args)`` a source invocation must match, or ``None``. *args* holds the
    whitespace-free condition and/or the message; vague checks give ``None``."""
    m = _REASON_RE.match(str(reason or "").strip())
    if not m:
        return None
    macro, inner, message = m.group(1), m.group(2).strip(), (m.group(3) or "").strip()
    if macro == "MOZ_CRASH":
        message = message or inner
        return (macro, (("literal", message),)) if len(message) >= _MIN_CHECK_LEN else None
    cond = _norm(inner)
    if message:
        return ((macro, (("expr", cond), ("literal", message)))
                if len(message) >= _MIN_CHECK_LEN else None)
    return (macro, (("expr", cond),)) if len(cond) >= _MIN_CHECK_LEN else None


# Match complete non-code regions so their punctuation cannot affect the argument parser.
_NON_CODE_RE = re.compile(
    r'(?P<comment>//[^\n]*|/\*.*?(?:\*/|\Z))'
    r'|(?<!\w)(?:u8|[uUL])?R"(?P<delimiter>[^()\\\s]{0,16})\(.*?(?:\)(?P=delimiter)"|\Z)'
    r"""|"(?:\\.|[^"\\\n])*(?:"|$)|'(?:\\.|[^'\\\n])*(?:'|$)""",
    re.S | re.M,
)


def _masks(text):
    """Blank comments in the source and literals in the code mask, preserving offsets."""
    source = list(text)
    code = source.copy()
    for match in _NON_CODE_RE.finditer(text):
        start, end = match.span()
        blank = re.sub(r"[^\n]", " ", match[0])
        code[start:end] = blank
        if match["comment"]:
            source[start:end] = blank
    return "".join(source), "".join(code)


def _invocation_args(text, code, opening):
    """Return the call's arguments and closing offset, or None for an incomplete call."""
    args, depth = [], 0
    start = opening + 1
    for i in range(start, len(code)):
        ch = code[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return (args + [text[start:i]], i) if ch == ")" else None
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(text[start:i])
            start = i + 1
    return None


def _arg_matches(arg, want):
    kind, value = want
    if kind == "expr":
        return _norm(arg) == value
    return bool(_LITERALS_RE.match(arg)) and "".join(_LITERAL_RE.findall(arg)) == value


def _matching_checks(check, text, code):
    """Return one-based line spans for matching macro invocations."""
    macro, wanted = check
    newlines = [m.start() for m in re.finditer("\n", code)]
    spans = []
    for match in re.finditer(r"\b{}\s*\(".format(macro), code):
        call = _invocation_args(text, code, match.end() - 1)
        if call is None:
            continue
        args, end = call
        if len(args) == len(wanted) and all(map(_arg_matches, args, wanted)):
            spans.append((bisect_right(newlines, match.start()) + 1,
                          bisect_right(newlines, end) + 1))
    return spans


def _blamed_checks(check, path, sites, node, channel):
    """Yield the candidate's source lines for each matching invocation hit by a frame."""
    from crashclouseau import hgedge, inspector

    by_revision = defaultdict(set)
    for line, uri in sites:
        if isinstance(line, int) and line > 0:
            _, rev = inspector.get_path_node(uri)
            if rev:
                by_revision[rev].add(line)

    short = utils.short_rev(node.lower())
    for rev, lines in by_revision.items():
        rows = hgedge.annotate(path, rev, channel, ignore_whitespace=True) or []
        text, code = _masks("\n".join((row.get("line") or "").rstrip("\n") for row in rows))
        source_lines = text.split("\n")
        for first, last in _matching_checks(check, text, code):
            if lines.isdisjoint(range(first, last + 1)):
                continue
            targets = set()
            for row, source in zip(rows[first - 1:last], source_lines[first - 1:last]):
                if not source.strip():
                    continue
                owner = utils.short_rev((row.get("node") or "").lower())
                target = row.get("targetline")
                if owner != short or not isinstance(target, int) or target < 1:
                    break
                targets.add(target)
            else:
                if targets:
                    yield targets


def _check_changes(files, check, stack_paths, node, parent, channel):
    """Read before/after checks in changed stack files and other possible sources of a move."""
    from crashclouseau import hgedge

    needles = [check[0]] + [_norm(value) for _, value in check[1]]
    changes = {}
    for fd in files:
        if fd.filename not in stack_paths:
            removed = _norm("".join(t for h in fd.hunks for _, t in h.deleted_lines)).replace('""', '')
            if not any(n in removed for n in needles):
                continue
        old = ("" if fd.status == "added"
               else hgedge.raw_file(fd.old_path or fd.filename, parent, channel))
        new = "" if fd.status == "deleted" else hgedge.raw_file(fd.filename, node, channel)
        if old is None or new is None:
            return None
        changes[fd.filename] = (_matching_checks(check, *_masks(old)),
                                _matching_checks(check, *_masks(new)))
    return changes


def crash_check_origin(node, channel, reason, sites):
    """Return the path and line where *node* introduced the check hit by a crash frame.

    Use the crash build's blame to locate the invocation in the candidate. Verify that
    its changed lines add the invocation without replacing an old copy, and that the
    patch increases the number of copies across the files it might have moved one from.
    *sites* maps source paths to (line, source URI) pairs in stack order.
    """
    from crashclouseau import sigage

    check = _crash_check(reason)
    if not check or not sites or not node:
        return None

    files = extract(node, channel).files
    by_path = {fd.filename: fd for fd in files}
    changes = None
    macro = re.compile(r"\b{}\b".format(check[0]))
    for path, frames in sites.items():
        fd = by_path.get(path)
        # A newly written invocation has its macro on an added line.
        if fd is None or not any(macro.search(t) for h in fd.hunks for _, t in h.added_lines):
            continue
        for targets in _blamed_checks(check, path, frames, node, channel):
            if changes is None:
                parents = (sigage.json_rev(node, channel) or {}).get("parents") or []
                if len(parents) != 1:
                    return None
                changes = _check_changes(files, check, sites, node, parents[0], channel)
                if changes is None or sum(len(new) - len(old) for old, new in changes.values()) <= 0:
                    return None

            old, new = changes[path]
            old_lines = {line for first, last in old for line in range(first, last + 1)}
            for first, last in new:
                span = range(first, last + 1)
                if not targets.issubset(span):
                    continue
                removed = [deleted for h in fd.hunks for deleted, added in h.blocks
                           if not added.isdisjoint(span)]
                if removed and all(old_lines.isdisjoint(lines) for lines in removed):
                    return {"file": path, "line": first}
    return None
