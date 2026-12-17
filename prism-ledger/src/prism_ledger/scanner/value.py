"""Project labels and discovery for scanned sessions.

Maps transcript locations to real directories and readable labels ("~/work/app"):
Claude Code names a project's transcript folder by replacing every
non-alphanumeric character of its path with "-", so the scanner walks $HOME once
(``scan_home``) to build the reverse index. ``load_store`` reads 100xprism's old
~/.100xprism/value.json once, as a hint only; it is never written.

Delivery value (git commits, PRs and releases per project) moves with the dashboard.
"""
import json
import os
import re

HOME = os.path.expanduser("~")
PROJECTS_DIR = os.path.join(HOME, ".claude", "projects")

STORE_DIR = os.path.join(HOME, ".100xprism")
STORE_PATH = os.path.join(STORE_DIR, "value.json")
STORE_VERSION = 4

def mangle_path(abs_path):
    """The ~/.claude/projects transcript-dir name for a path: every
    non-alphanumeric character becomes '-' (Claude Code's exact rule)."""
    return re.sub(r"[^a-zA-Z0-9]", "-", abs_path)


# The dashboard turns a transcript dir like "-Users-rajit-foo-bar" into a label.
#
# Important: this is a lossy fallback only. Claude Code mangles every
# non-alphanumeric character to "-", so "/" vs "." vs literal "-" cannot be
# reconstructed from the transcript directory name alone. Real paths should be
# recovered through the home scan index or resolve_real_dir(); this fallback must
# not pretend ambiguous "-" characters are path separators.
_HOME_MANGLED = mangle_path(HOME)  # e.g. "-Users-rajit-saha"


# ----------------------------------------------------------------- labels

def _label_from_dirname(dirname):
    if dirname == _HOME_MANGLED:
        return "~"
    prefix = _HOME_MANGLED + "-"
    if dirname.startswith(prefix):
        return "~/" + dirname[len(prefix):] + " (unresolved)"
    return "Unresolved · " + dirname.strip("-")


def project_label(transcript_path, dir_index=None):
    """Readable project name for a transcript path under ~/.claude/projects/."""
    if "/projects/" in transcript_path:
        dirname = transcript_path.split("/projects/")[1].split("/")[0]
    else:
        dirname = transcript_path
    real = (dir_index or {}).get(dirname) or resolve_real_dir(dirname)
    if real:
        return project_label_for_path(real)
    return _label_from_dirname(dirname)


def project_label_for_path(repo_abs_path):
    """The dashboard label a repo at this filesystem path would get."""
    abs_path = os.path.abspath(os.path.expanduser(repo_abs_path))
    try:
        if os.path.commonpath((HOME, abs_path)) == HOME:
            relative = os.path.relpath(abs_path, HOME)
            return "~" if relative == "." else "~/" + relative
    except ValueError:
        pass
    return abs_path


# ----------------------------------------------------------------- path resolution

def resolve_real_dir(mangled_dirname, root="/"):
    """Best-effort un-mangle of a ~/.claude/projects dir name to a real path.

    The mangling joins path parts with '-' and also turns every literal '-' in a
    segment into '-', so it is ambiguous. We walk the tokens left-to-right and at
    each step greedily extend the current segment with '-' as long as no child
    directory matches by '/'. Returns an absolute existing path, or None.
    """
    tokens = mangled_dirname.strip("-").split("-")
    if not tokens or tokens == [""]:
        return None
    cur = root.rstrip("/") or "/"
    i = 0
    while i < len(tokens):
        # Try the longest run of tokens (joined by '-') that names an existing child.
        matched = None
        seg = tokens[i]
        j = i
        # Prefer a single-token '/' child; if absent, glue tokens with '-'.
        while True:
            cand = os.path.join(cur, seg)
            if os.path.isdir(cand):
                matched = (cand, j)
            # look ahead: does gluing the next token (as a hyphen) reach a real dir?
            extend = (
                (j + 1 < len(tokens) and os.path.isdir(os.path.join(cur, seg + "-" + tokens[j + 1])))
                or (j + 1 < len(tokens) and not os.path.isdir(cand))
            )
            if extend:
                j += 1
                seg = seg + "-" + tokens[j]
                continue
            break
        if matched is None:
            # No existing child at this level → can't resolve further.
            return None
        cur, i = matched[0], matched[1] + 1
    return cur if os.path.isdir(cur) else None


# ----------------------------------------------------------------- git value

# ----------------------------------------------------------------- fs fallback + snapshot + cache

_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__",
              "dist", "build", ".next", ".cache"}


def load_store():
    try:
        with open(STORE_PATH, encoding="utf-8") as f:
            s = json.load(f)
        if s.get("version") == STORE_VERSION and isinstance(s.get("dirs"), dict):
            return s
    except (OSError, ValueError):
        pass
    return {"version": STORE_VERSION, "dirs": {}}


AGENT_MARKERS = ("CLAUDE.md", "AGENTS.md", "GEMINI.md", ".cursorrules",
                 ".windsurfrules", ".clinerules", ".github/copilot-instructions.md")
_DISCOVER_SKIP = _SKIP_DIRS | {
    "Library", "Movies", "Music", "Pictures", "Applications", "go",
    ".git", ".cache", ".npm", ".cargo", ".rustup", ".gradle", ".m2",
    ".nvm", ".pyenv", ".rbenv", ".vscode", ".vscode-server", ".Trash",
    ".cursor", ".docker", ".ollama", ".terraform.d",
}


def scan_home(root=None, max_depth=6):
    """One $HOME walk → (markers {real_dir: label}, index {mangled: real_dir}).

    Unlike discover_project_dirs, does NOT blanket-prune dotdirs — it uses the
    explicit _DISCOVER_SKIP denylist instead, so hidden project roots like
    .claude-mem are indexed and appear in the reverse-mangle index."""
    root = os.path.abspath(os.path.expanduser(root or HOME))
    base = root.rstrip("/").count("/")
    markers, index = {}, {}
    for dp, dirs, files in os.walk(root):
        if dp.rstrip("/").count("/") - base >= max_depth:
            dirs[:] = []
        dirs[:] = [d for d in dirs if d not in _DISCOVER_SKIP]
        # last-writer-wins for paths that mangle identically (e.g. .claude-mem/observer
        # vs .claude/mem/observer); the loser falls back to resolve_real_dir.
        index[mangle_path(dp)] = dp
        fs = set(files)
        if any((m in fs) or (os.sep in m and os.path.exists(os.path.join(dp, m)))
               for m in AGENT_MARKERS):
            markers[dp] = project_label_for_path(dp)
    return markers, index


