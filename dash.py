"""Browse memgate and auto memory in a terminal. The data snapshot is read-only."""

import argparse
from collections import Counter, defaultdict, deque
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, replace
import datetime as dt
from functools import cached_property
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata

# Isolated mode omits the script directory. Loading our sibling must leave no cache.
HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import graph
import mem
import universe
from version import VERSION
from runner import command


AUTO = "auto memory"
OFF = "memgate store, not switched on"
MISSING_HOOK = "memgate store, start hook missing"
TABLE_SYSTEM = {OFF: "memgate, not switched on", MISSING_HOOK: "memgate, start hook missing"}
UNKNOWN = "settings unreadable"
UNKNOWN_PATH = "(path unknown)"
UNREADABLE = "could not read"
NOT_UTF8 = "not UTF-8"
READ_ERRORS = (OSError, UnicodeDecodeError)
SECTIONS = ("Loaded", "Waiting for you", "Held", "History")
AUTO_SECTION = "Auto memories"


@dataclass(frozen=True)
class Record:
    path: Path
    text: str
    key: str
    kind: str = ""
    valid: str = ""
    verified: str = ""
    reason: str = ""
    rev: str = ""
    date: str = ""
    description: str = ""
    check_error: bool = False
    source: str = ""
    mark: str = ""  # "new" and/or "expires soon", for an active record (see marks())


@dataclass(frozen=True)
class Project:
    path: Path
    system: str
    active: tuple
    waiting: tuple
    held: tuple
    history: tuple
    auto: tuple
    changed: str
    unreadable_sections: tuple = ()

    def path_label(self, short=False, width=None):
        if not self.path.is_absolute():
            name = str(self.path)
            if width is not None:
                name = take(printable(name), max(0, width - len(UNKNOWN_PATH) - 1))
            return f"{name} {UNKNOWN_PATH}" if name else UNKNOWN_PATH
        path = str(display_path(self.path) if short else self.path)
        return fit(path, width, tail=True) if width is not None else path

    @property
    def has_memory(self):
        return any((self.active, self.waiting, self.held, self.history, self.auto, self.unreadable_sections))

    @property
    def loaded(self):
        if self.system == UNKNOWN:
            return None
        if self.system != "memgate":
            return 0
        if "Loaded" in self.unreadable_sections or any(r.check_error for r in self.active):
            return None
        return sum(not r.reason for r in self.active)

    @property
    def sections(self):
        if self.system == AUTO:
            return (AUTO_SECTION,)
        if self.system in (OFF, MISSING_HOOK, UNKNOWN):
            return (*SECTIONS, AUTO_SECTION)
        return SECTIONS

    def records(self, section):
        return dict(zip((*SECTIONS, AUTO_SECTION),
                        (self.active, self.waiting, self.held, self.history, self.auto)))[section]

    def count(self, section):
        return "?" if section in self.unreadable_sections else len(self.records(section))


def modified(path):
    try:
        return path.stat().st_mtime
    except READ_ERRORS:
        return 0


def local_date(stamp):
    return dt.date.fromtimestamp(stamp).isoformat() if stamp else ""


def memory_system(settings, has_store):
    default = OFF if has_store else AUTO
    try:
        config = json.loads(settings.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default
    if not isinstance(config, dict) or config.get("autoMemoryEnabled") is not False:
        return default
    hooks = config.get("hooks")
    groups = hooks.get("SessionStart") if isinstance(hooks, dict) else None
    for group in groups if isinstance(groups, list) else ():
        commands = group.get("hooks") if isinstance(group, dict) else None
        for hook in commands if isinstance(commands, list) else ():
            if isinstance(hook, dict) and hook.get("type") == "command":
                command = hook.get("command")
                if isinstance(command, str) and re.search(r"\bhook\.py[\"']?\s+session-start\b", command, re.I):
                    return "memgate"
    return MISSING_HOOK


def entries(directory, errors):
    # Path.glob silently skips inaccessible directories in Python 3.13.
    try:
        return sorted(directory.iterdir())
    except FileNotFoundError:
        return []
    except READ_ERRORS:
        errors.add(directory)
        return []


def session_project(folder, errors):
    transcripts = (f for f in entries(folder, errors) if f.match("*.jsonl"))
    for file in sorted(transcripts, key=lambda f: (modified(f), f.name), reverse=True):
        try:
            with file.open("rb") as stream:
                for line in islice(stream, 10):
                    try:
                        event = json.loads(line.decode("utf-8-sig"))
                    except UnicodeDecodeError:
                        errors.add(file)
                        continue
                    except ValueError:
                        continue
                    cwd = event.get("cwd") if isinstance(event, dict) else None
                    if isinstance(cwd, str) and Path(cwd).is_absolute():
                        return Path(cwd)
        except READ_ERRORS:
            errors.add(file)
            continue
    # A relative name identifies this folder without inventing a project cwd.
    return Path(folder.name)


def read_record(path, section, today):
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        if section != "active":
            raise
        return Record(path, raw.decode("utf-8", errors="replace"), path.stem, reason=NOT_UTF8)
    try:
        fields = mem.parse(text)
        error = ""
    except mem.Refused as exc:
        fields, error = {}, str(exc)
    key = fields.get("key", path.stem)
    record = Record(path, text, key, fields.get("kind", ""), fields.get("valid", ""),
                    fields.get("verified", ""), rev=fields.get("rev", ""), source=fields.get("source", ""))
    if section == "active":
        reasons = [error] if error else []
        try:
            if not error:
                reasons.extend(mem.validate(fields, today, at_write=False))
                if path.stem != key or "key" not in fields:
                    reasons.append("file name differs from the key")
                until = record.valid.removeprefix("until ").strip()
                if record.valid.startswith("until ") and mem.DATE_RE.fullmatch(until):
                    if (mem.real_date(until) or today) < today:
                        reasons.append(f"expired {until}")
        except ValueError:
            return replace(record, reason="invalid calendar date stops the check", check_error=True)
        return replace(record, reason="; ".join(reasons), mark=marks(path, record.valid, today))
    if section == "quarantine":
        return replace(record, reason=fields.get("held") or error or "No reason recorded")
    retired = fields.get("retired", "")
    updated = fields.get("superseded_by", "")
    when = re.match(r"(\d{4}-\d{2}-\d{2}):\s*(.*)", retired)
    update_date = re.search(r" on (\d{4}-\d{2}-\d{2})$", updated)
    date = when[1] if when else update_date[1] if update_date else local_date(modified(path))
    reason = when[2] if when else retired or (f"Replaced by {updated}" if updated else error)
    rev = re.search(r"\.rev(\d+)$", path.stem)
    return replace(record, reason=reason or "No reason recorded", date=date,
                   rev=record.rev or (rev[1] if rev else ""))


NEW_DAYS = SOON_DAYS = 7  # by definition: written, or ending, within 7 days


def marks(path, valid, today):
    """'new' when the file was written in the last NEW_DAYS days; 'expires soon' when its valid date is
    today or within SOON_DAYS days. A date already past is held, not marked."""
    out = []
    written = local_date(modified(path))
    if written and (today - dt.timedelta(days=NEW_DAYS)).isoformat() <= written <= today.isoformat():
        out.append("new")
    until = valid.removeprefix("until ").strip()
    if valid.startswith("until ") and mem.DATE_RE.fullmatch(until):
        end = mem.real_date(until)
        if end and today <= end <= today + dt.timedelta(days=SOON_DAYS):
            out.append("expires soon")
    return ", ".join(out)


def auto_record(path):
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    try:
        fields = mem.parse(text)
    except mem.Refused:
        fields = {"statement": text}
    first = next((line.strip() for line in fields["statement"].splitlines() if line.strip()), "")
    return Record(path, text, fields.get("name") or path.stem,
                  description=fields.get("description") or first or "(empty file)")


def folder_records(directory, section, today, stamps, errors):
    stamps.append(modified(directory))
    for file in entries(directory, errors):
        if not file.match("*.md"):
            continue
        stamps.append(modified(file))
        if section == "auto" and file.name.casefold() == "memory.md":
            continue
        try:
            record = auto_record(file) if section == "auto" else read_record(file, section, today)
        except READ_ERRORS:
            errors.add(file)
            record = Record(file, UNREADABLE, file.stem, reason=UNREADABLE,
                            description=UNREADABLE, check_error=section == "active")
        yield record


def gather(memgate_home, claude_projects, today, *, errors=None) -> list[Project]:
    if errors is None:
        errors = set()
    stores, memories = defaultdict(set), defaultdict(set)
    home = Path(memgate_home).absolute()
    mapping = home / "projects.tsv"
    try:
        with mapping.open("rb") as stream:
            for raw in stream:
                try:
                    line = raw.decode("utf-8-sig").rstrip("\r\n")
                except UnicodeDecodeError:
                    errors.add(mapping)
                    continue
                store, tab, project = line.partition("\t")
                if tab and Path(project).is_absolute() and store and Path(store).name == store and store != "..":
                    stores[Path(project)].add(home / store)
    except FileNotFoundError:
        pass
    except READ_ERRORS:
        errors.add(mapping)
    for folder in entries(Path(claude_projects).absolute(), errors):
        try:
            if folder.is_dir():
                memories[session_project(folder, errors)].add(folder / "memory")
        except READ_ERRORS:
            errors.add(folder)

    result = []
    for path in sorted(stores.keys() | memories.keys(), key=lambda p: str(p).casefold()):
        system, stamps = AUTO, [0]
        if path.is_absolute():
            settings = path / ".claude" / "settings.local.json"
            try:
                system = memory_system(settings, path in stores)
            except (OSError, ValueError):
                errors.add(settings)
                system = UNKNOWN
            stamps.append(modified(settings))
        project_stores = stores.get(path, ())
        unreadable = set()
        if system == "memgate" and not project_stores:
            # A transcript may name a worktree or a subdirectory of the registered project.
            try:
                root = mem.project_root(str(path))
                project_stores = (home / mem.project_id(root),)
            except (OSError, UnicodeError):
                errors.add(path)
                unreadable.update(SECTIONS)
        active, waiting, held, history, auto = [], [], [], [], []
        for store in sorted(project_stores):
            for section in ("active", "quarantine", "archive"):
                directory = store / section
                records = list(folder_records(directory, section, today, stamps, errors))
                if directory in errors:
                    unreadable.update({"active": ("Loaded",), "quarantine": ("Waiting for you", "Held"),
                                       "archive": ("History",)}[section])
                if section == "active":
                    # A file we could not decode has a display name but no parsed key.
                    unparsed = (UNREADABLE, NOT_UTF8)
                    counts = Counter(r.key for r in records if r.reason not in unparsed)
                    for r in records:
                        if r.reason not in unparsed and counts[r.key] > 1:
                            r = replace(r, reason="; ".join(filter(None, (r.reason, "duplicate key"))))
                        active.append(r)
                elif section == "archive":
                    history.extend(records)
                else:
                    for r in records:
                        (waiting if r.reason.startswith(mem.OWNER_HELD) else held).append(r)
        if system != "memgate":
            for directory in sorted(memories.get(path, ())):
                auto.extend(folder_records(directory, "auto", today, stamps, errors))
                if directory in errors:
                    unreadable.add(AUTO_SECTION)
        history.sort(key=lambda r: (r.date, modified(r.path), r.path.name), reverse=True)
        result.append(Project(path, system, tuple(active), tuple(waiting), tuple(held), tuple(history),
                              tuple(auto), local_date(max(stamps)), tuple(sorted(unreadable))))
    return result


@dataclass(frozen=True)
class State:
    projects: tuple
    screen: str = "projects"
    project_index: int = 0
    section_index: int = 0
    row: int = 0
    scroll: int = 0
    help_from: str = "projects"
    help_scroll: int = 0
    width: int = 80
    height: int = 24
    notice: str = ""
    show_empty: bool = False
    color: bool = False
    fancy: bool = False
    settings_from: str = "projects"
    query: str = ""  # the project screen's search: rows whose key or text contain it
    kind_filter: str = ""  # the project screen's kind filter: "" shows every kind
    typing: bool = False  # keys go into the search while true
    preview: tuple = ("", (), "")  # (text, ((part, characters), ...), note) of the next session's memgate text
    pairs: tuple = ()  # ((similarity, record, record), ...) closest in meaning, most similar first
    pairs_note: str = ""  # why there are no pairs, when there are none
    pair_index: int = 0
    pairs_home: str = ""  # the memgate home the pairs were read from, for the commands shown

    @cached_property
    def visible_projects(self):
        def order(p):
            path = str(p.path).casefold()
            if p.system == "memgate":
                return (0, 0, path)
            if p.system in (AUTO, OFF) and p.auto:
                return (1, -len(p.auto), path)
            return (2, 0, path)

        return tuple(sorted((p for p in self.projects if self.show_empty or p.has_memory), key=order))

    @property
    def project(self):
        return self.visible_projects[self.project_index]

    @property
    def section(self):
        return self.project.sections[self.section_index]

    @property
    def rows(self):
        return filtered(self.project.records(self.section), self.query, self.kind_filter)


def filtered(records, query, kind):
    """The records whose kind is KIND (any when empty) and whose key or file text contains QUERY,
    ignoring case."""
    q = query.casefold()
    return tuple(r for r in records if (not kind or r.kind == kind)
                 and (not q or q in r.key.casefold() or q in r.text.casefold()))


def printable(text):
    """Show controls as text so a memory cannot issue terminal commands."""
    return "".join(ascii(c)[1:-1] if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")
                   else c for c in str(text).expandtabs(4))


def cells(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def cell_width(text):
    return sum(map(cells, text))


def take(text, width):
    used = 0
    for i, char in enumerate(text):
        used += cells(char)
        if used > width:
            return text[:i]
    return text


def fit(text, width, tail=False):
    text = printable(text)
    if width <= 0:
        return ""
    if cell_width(text) <= width:
        return text
    if tail:
        return "…" + take(text[::-1], width - 1)[::-1]
    return take(text, width - 1) + "…"


def wrap(text, width, *, path=False):
    """Wrap logical lines at word boundaries and preserve indentation and blank lines."""
    lines = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = printable(raw)
        while line:
            part = take(line, width)
            if len(part) == len(line):
                break
            if not part:  # A double-width character in a one-column window.
                lines.append("…")
                line = line[1:]
                continue
            separators = " /\\" if path else " "
            last_break = max(part.rfind(c) for c in separators)
            if last_break > 0 and line[len(part)] not in separators:
                part = part[:last_break + 1]
            lines.append(part)
            line = line[len(part):]
        lines.append(line)
    return lines


# ---------- styled lines ----------
# A line is a plain str or a Line: parts of (text, role), and a base role painted across the
# full width (a selected row, a bar). Text is made printable and clipped before any colour is
# added, so record text never reaches the terminal as escape codes.
@dataclass(frozen=True)
class Line:
    parts: tuple
    base: str = ""


ROLES = {"bar": "7", "sel": "7", "title": "1", "key": "1", "border": "90", "dim": "90",
         "loaded": "32", "waiting": "1;33", "held": "35", "history": "36", "auto": "90",
         "error": "31", "tab": "7"}
BOXES = {True: "╭╮╰╯─│", False: "┌┐└┘─│"}


def parts_of(line):
    return ((line, ""),) if isinstance(line, str) else line.parts


def plain(line):
    return "".join(text for text, _ in parts_of(line))


def join_roles(*roles):
    return "+".join(r for r in roles if r)


def flatten(line, width):
    """Parts clipped to width (an ellipsis marks a cut), the base role merged into each part and,
    when there is a base, padded across the full width."""
    if width <= 0:
        return ()
    base = "" if isinstance(line, str) else line.base
    parts = [(printable(t), join_roles(base, r)) for t, r in parts_of(line)]
    if cell_width("".join(t for t, _ in parts)) > width:
        out, left = [], width - 1
        for text, role in parts:
            cut = take(text, left)
            if cut:
                out.append((cut, role))
            left -= cell_width(cut)
            if len(cut) < len(text):
                out.append(("…", role))
                break
        parts = out
    used = cell_width("".join(t for t, _ in parts))
    if base and used < width:
        parts.append((" " * (width - used), base))
    return tuple(parts)


def paint(parts, color):
    if not color:
        return "".join(t for t, _ in parts)
    out = []
    for text, role in parts:
        roles = role.split("+")
        if text and set(text) <= BAR_GLYPHS:
            roles = [r for r in roles if ROLES.get(r) != "7"]
        elif "sel" in roles:
            roles = ["sel"]  # the selected row is one plain highlight
        codes = ";".join(ROLES[r] for r in roles if r in ROLES)
        out.append(f"\x1b[{codes}m{text}\x1b[0m" if codes else text)
    return "".join(out)


def framed(line, inner, box):
    body = flatten(line, inner)
    used = cell_width("".join(t for t, _ in body))
    return Line(((box[5] + " ", "border"), *body, (" " * (inner - used), ""), (" " + box[5], "border")))


def border(width, box, title="", top=True):
    left, right = (box[0], box[1]) if top else (box[2], box[3])
    title = fit(title, max(0, width - 6))
    label = f" {title} " if title else ""
    fill = box[4] * max(0, width - 3 - cell_width(label))
    return Line(((left + box[4], "border"), (label, "title"), (fill + right, "border")))


BAR_GLYPHS = set("█▓▒░▆")


def stacked(values, roles, scale, cells, color):
    """One bar of `cells` with a run per value, on a scale shared by every bar. A value above
    zero always gets a cell. Without colour each run has its own shade."""
    shades = "█▓▒░"
    counts = [v if isinstance(v, int) else 0 for v in values]
    if not scale or not any(counts):
        return (("·" + " " * (cells - 1), "dim"),)
    runs = [max(1, round(c / scale * cells)) if c else 0 for c in counts]
    while sum(runs) > cells:
        runs[runs.index(max(runs))] -= 1
    parts = [(("▆" if color else shades[i % 4]) * n, role) for i, (n, role) in enumerate(zip(runs, roles)) if n]
    return (*parts, (" " * (cells - sum(runs)), ""))


def key_bar(text):
    """'Enter open   q quit' with each key in bold, across the full width."""
    parts = []
    for i, item in enumerate(text.split("   ")):
        key, _, label = item.partition(" ")
        parts += [("   " if i else " ", ""), (key, "key"), ((" " + label) if label else "", "")]
    return Line(tuple(parts), base="bar")


def table_row(values, widths, selected=False, roles=None):
    parts = []
    for i, (value, width) in enumerate(zip(values, widths)):
        cell = fit(value, width)
        role = (roles or {}).get(i, "")
        parts += [(" " if i else "", ""), (cell, role), (" " * (width - cell_width(cell)), "")]
    while parts and not parts[-1][0].strip():
        parts.pop()
    if parts:
        parts[-1] = (parts[-1][0].rstrip(), parts[-1][1])
    return Line((("> " if selected else "  ", ""), *parts), base="sel" if selected else "")


def display_path(path):
    try:
        return Path("~") / path.relative_to(Path.home())
    except ValueError:
        return path


def project_table(state, width):
    """The Projects screen: totals above the panel, the table inside it."""
    projects = state.visible_projects
    total = len({r.path for p in projects if p.system == "memgate" for r in p.active if not r.reason})
    if any(p.loaded is None for p in projects):
        total = "?"
    def count(section):
        if any(section in p.unreadable_sections for p in projects):
            return "?"
        return len({r.path for p in projects for r in p.records(section)})

    waiting = count("Waiting for you")
    held = count("Held")
    noun = "project" if len(projects) == 1 else "projects"
    auto_count = count(AUTO_SECTION)
    auto_noun = "memory" if auto_count == 1 else "memories"
    counts_text = (f"Showing {len(projects)} {noun}", f"{total} loaded", f"{waiting} waiting for you",
                   f"{held} other held", f"{auto_count} auto {auto_noun}")
    roles = ("", "error" if total == "?" else "loaded", "waiting" if waiting else "", "held" if held else "",
             "auto")
    gap = max(1, min(3, (width - sum(map(len, counts_text))) // (len(counts_text) - 1)))
    totals = []
    for i, (text, role) in enumerate(zip(counts_text, roles)):
        totals += [(" " * gap if i else "", ""), (text, role)]
    empty = sum(not p.has_memory for p in state.projects)
    empty_noun = "project" if empty == 1 else "projects"
    visibility = "shown (h to hide)" if state.show_empty else "hidden (h to show)"
    inner = inner_width(width)
    # At 80 columns the stacked headings leave space for the full system name and date.
    systems = [TABLE_SYSTEM.get(p.system, p.system) for p in projects]
    system_width = max([len(s) for s in systems] + [len("Memory system")])
    counts = [6, 7, 5, 5] if inner >= 90 else [6, 3, 5, 5]
    path_width = max(1, inner - 2 - 6 - system_width - sum(counts) - 10)
    # A bar of loaded, waiting and held records, when the path keeps 30 columns beside it.
    bar = min(24, path_width - 31) if path_width - 15 >= 30 else 0
    if bar:
        path_width -= bar + 1
    if any(not p.path.is_absolute() for p in projects):
        path_width = max(len(UNKNOWN_PATH), path_width)
    widths = [path_width, system_width, *counts, 10]
    labels = [("", "", "", "For", "Other", "Auto", "Last"),
              ("Project path", "Memory system", "Loaded", "you", "held", "files", "change")]
    if bar:
        widths.insert(2, bar)
        labels = [(*l[:2], h, *l[2:]) for l, h in zip(labels, ("", "Records"))]
    scale = max([sum(v for v in (p.loaded, p.count("Waiting for you"), p.count("Held")) if isinstance(v, int))
                 for p in projects] + [0])
    rows = []
    for i, (p, system) in enumerate(zip(projects, systems)):
        waits, holds = p.count("Waiting for you"), p.count("Held")
        values = [p.path_label(short=True, width=path_width), system, "?" if p.loaded is None else p.loaded,
                  waits, holds, p.count(AUTO_SECTION) if AUTO_SECTION in p.sections else "–", p.changed or "–"]
        cell_roles = {2: "error" if p.loaded is None else "loaded" if p.loaded else "dim", 3: "waiting" if waits else "dim",
                      4: "held" if holds else "dim", 5: "auto", 6: "dim"}
        if p.system != "memgate":
            cell_roles[1] = "dim" if p.system == AUTO else "waiting"
        if bar:
            values.insert(2, "")
            cell_roles = {(k + 1 if k >= 2 else k): v for k, v in cell_roles.items()}
        row = table_row(values, widths, i == state.project_index, cell_roles)
        if bar:
            graph = stacked((p.loaded, waits, holds), ("loaded", "waiting", "held"), scale, bar, state.color)
            # Parts: the gutter, then a separator, the cell and its padding per column.
            row = replace(row, parts=(*row.parts[:8], *graph, *row.parts[10:]))
        rows.append(row)
    empty_message = "No projects with memory to show." if state.projects else "No projects found in these memory folders."
    return {"title": "Memory by project",
            "above": [Line(tuple(totals)), f"{empty} {empty_noun} with no memory {visibility}"],
            "panel": "Projects",
            "columns": [table_row(l, widths) for l in labels],
            "body": rows or [empty_message]}


def summary_counts(records):
    counts = Counter()
    for record in records:
        counts["Records"] += 1
        if record.kind not in mem.KINDS:
            counts["Other"] += 1
            continue
        counts[record.kind.title()] += 1
        # the forms mem.validate accepts; anything else stays out of these columns
        rest = record.valid[6:].strip() if record.valid.startswith("until ") else None
        if record.valid == "standing":
            counts["Standing"] += 1
        elif rest is not None and (mem.DATE_RE.match(rest) or len(rest) >= 8):
            counts["Expiring"] += 1
        if mem.OWNER_SRC_RE.match(record.source):
            counts["From owner"] += 1
        elif mem.URL_RE.match(record.source) or re.match(r"^([A-Za-z]:[\\/]|~[\\/]|/)", record.source):
            counts["From file/URL"] += 1
    return counts


def summary_table(state, width):
    rows = []
    unique = {}
    incomplete = False
    for project in state.projects:
        if project.system != "memgate" and not project.active and "Loaded" not in project.unreadable_sections:
            continue  # no memgate store: an auto-memory project, or a store with nothing active
        if "Loaded" in project.unreadable_sections or any(r.check_error for r in project.active):
            counts = None
            incomplete = True
        else:
            counts = summary_counts(project.active)
            unique.update((r.path, r) for r in project.active)
        rows.append((project, counts))

    total = summary_counts(unique.values())
    # Three separate breakdowns of the same records, each shown with its share of the row's Records.
    groups = [("", ["Records"]),
              ("Kind", [*(kind.title() for kind in mem.KINDS), *(["Other"] if total["Other"] else [])]),
              ("Valid", ["Standing", "Expiring"]),
              ("Source", ["From owner", "From file/URL"])]
    columns = [c for _, names in groups for c in names]
    firsts = {names[0]: group for group, names in groups}
    short = {"Records": "Recs", "Pointer": "Ptr", "Approval": "Appr", "Standing": "Stand",
             "Expiring": "Until", "From owner": "Owner", "From file/URL": "File/URL"}
    every = [counts for _, counts in rows] + [total]

    def cell(c, counts, side):
        n = "?" if counts is None else counts[c]
        pct = "" if c == "Records" or counts is None else share(n, counts["Records"])
        return f"{n} {pct}" if side and pct else str(n)

    def with_seps(first, cells):
        out, i = [first], 0
        for g, (_, names) in enumerate(groups):
            out += ([SUMMARY_SEP] if g else []) + list(cells[i:i + len(names)])
            i += len(names)
        return out

    inner = inner_width(width)
    names = max([cell_width(printable(p.path_label(short=True))) for p, _ in rows] + [len("Project")])
    layouts = []
    source_short = [short[c] if c.startswith("From ") else c for c in columns]  # the Source header says "from"
    for labels, side in ((columns, True), (source_short, True), ([short.get(c, c) for c in columns], True),
                         ([short.get(c, c) for c in columns], False)):
        sizes = [max([len(label), len(firsts.get(c, ""))] + [len(cell(c, k, side)) for k in every]
                     + ([] if side else [len(share(k[c], k["Records"])) for k in every if k and c != "Records"]))
                 for c, label in zip(columns, labels)]
        layouts.append((inner - 2 - sum(sizes) - len(sizes) - 2 * (len(groups) - 1), labels, side, sizes))
    # the first layout that shows every name whole, else the first with a usable name column, else the last
    path_width, labels, side, sizes = next((l for l in layouts if l[0] >= names), None) or next(
        (l for l in layouts if l[0] >= 16), layouts[-1])
    stacked_names = path_width < min(16, names)  # too narrow for a name column: each name goes on its own line
    if not stacked_names and path_width > names:
        # The name column takes only what its longest name needs; spare room widens the gaps between counts.
        pad = min(2, (path_width - names) // (len(sizes) + 1))
        sizes = [size + pad for size in sizes]
        path_width = names + pad
    widths = with_seps(1 if stacked_names else path_width, sizes)
    widths = [1 if w == SUMMARY_SEP else w for w in widths]
    seps = {i: "border" for i, v in enumerate(with_seps("", columns)) if v == SUMMARY_SEP}
    dim = {i: ("border" if i in seps else "dim") for i in range(1, len(widths))}

    def emit(name, counts):
        cells = [cell(c, counts, side) for c in columns]
        if stacked_names:
            body.append(Line((("  ", ""), (name, "title"))))
        body.append(grey_shares(table_row(with_seps("" if stacked_names else name, cells), widths, roles=seps)))
        if not side and counts is not None and counts["Records"]:
            body.append(table_row(with_seps("", ["" if c == "Records" else share(counts[c], counts["Records"])
                                                 for c in columns]), widths, roles=dim))

    body = []
    for project, counts in rows:
        emit(project.path_label(short=True, width=max(1, inner - 2) if stacked_names else path_width), counts)
    emit("Total", total)
    if incomplete:
        body.extend(wrap("? means the active folder or one of its files could not be read or checked. Total excludes those rows.", inner))
    heads = [table_row(with_seps("", [firsts.get(c, "") for c in columns]), widths, roles=seps),
             table_row(with_seps("" if stacked_names else "Project", labels), widths, roles=seps)]
    return {"title": "Summary", "panel": "Active records",
            "above": wrap("Active records per project, split three separate ways: by kind, by how long they stay "
                          "valid, and by where they came from. Each count shows its share of the row's records.", width),
            "columns": heads, "body": body}


SUMMARY_SEP = "│"
SHARE_CELL = re.compile(r"(\d+|\?) ([<>]?\d+%)")


def grey_shares(line):
    """A Summary row with each count's share in grey, so a count and its share read as a pair."""
    parts = []
    for i, (text, role) in enumerate(line.parts):
        m = SHARE_CELL.fullmatch(text) if i > 2 and not role else None  # parts 0-2: the margin and the name
        parts += [(m[1], role), (" " + m[2], "dim")] if m else [(text, role)]
    return replace(line, parts=tuple(parts))


def share(n, records):
    """n as a whole-number percentage of records; '' when there is nothing to show."""
    if not isinstance(n, int) or not isinstance(records, int) or not n or not records:
        return ""
    pct = round(100 * n / records)
    return "<1%" if pct == 0 else ">99%" if pct == 100 and n < records else f"{pct}%"


def settings_view(state, width):
    """The Claude Code settings that change what memgate does in the selected project, and why."""
    inner = inner_width(width)
    p = state.project
    if not p.path.is_absolute():
        body = wrap("This project's folder is unknown, so its settings can't be read.", inner)
    else:
        body = []
        try:
            rows = mem.claude_settings(str(p.path))
        except Exception as exc:  # a read-only view: say what failed, don't stop the dashboard
            rows, body = [], wrap(f"Could not read the settings: {printable(exc)}", inner)
        for name, value, where, why in rows:
            body.append(Line(((take(f"{name}: ", inner), "title"), (take(str(value), inner), ""))))
            body.extend(wrap(f"from: {where}", inner, path=True))
            body.extend(wrap(why, inner))
            body.append("")
        body.extend(wrap(mem.SETTINGS_SCOPE, inner))
    return {"title": "Claude Code settings", "above": wrap(p.path_label(), width, path=True),
            "panel": "Settings that change what memgate does here", "columns": [], "body": body}


def project_table_detail(state, width):
    p, section = state.project, state.section
    above = wrap(p.path_label(), width, path=True) + [p.system]
    noun = "record" if p.loaded == 1 else "records"
    if p.system == UNKNOWN:
        summary = "The local settings could not be read. What a new session gets is unknown."
    elif p.loaded is None:
        summary = "The loaded count is unknown. See Loaded for the reason."
    else:
        adjective = "checked " if p.system == OFF else ""
        summary = f"A new session here gets {p.loaded} {adjective}{noun}."
    waiting, held = p.count("Waiting for you"), p.count("Held")
    wait = "waits" if waiting == 1 else "wait"
    verb = "is" if held == 1 else "are"
    summary += f" {waiting} {wait} for your decision. {held} {verb} held for other reasons."
    if p.system == AUTO:
        above += wrap("These auto memories are not checked.", width)
    else:
        above += wrap(summary, width)
        if p.system == OFF:
            count = p.count(AUTO_SECTION)
            files = "file" if count == 1 else "files"
            above += wrap(f"This project uses auto memory ({count} {files}). Auto memories are not checked.", width)
        values = (p.loaded, waiting, held)
        cells = max(1, min(30, width - 2))
        above.append(Line(stacked(values, ("loaded", "waiting", "held"), sum(v for v in values if isinstance(v, int)),
                                  cells, state.color)))
    roles = {"Loaded": "loaded", "Waiting for you": "waiting", "Held": "held", "History": "history",
             AUTO_SECTION: "auto"}
    tabs = []
    narrowed = bool(state.query or state.kind_filter)
    for i, s in enumerate(p.sections):
        count = p.count(s)
        if narrowed and count != "?":
            count = f"{len(filtered(p.records(s), state.query, state.kind_filter))} of {count}"
        label = f"{s} {count}"
        tabs += [("  " if i else "", ""), (f"[{label}]" if s == section else label, "tab" if s == section else roles[s])]
    above += ["", Line(tuple(tabs))]
    if narrowed or state.typing:
        search = f"Search: {state.query}" + ("▏" if state.typing else "")
        kind = f"Kind: {state.kind_filter or 'all'}"
        above.append(Line(((search, "key" if state.typing else ""), ("   " + kind, ""))))
    inner = inner_width(width)
    available = max(1, inner - 2)
    records = state.rows
    if section == AUTO_SECTION:
        key = max(8, available // 3)
    else:
        longest = max((cell_width(printable(r.key)) for r in records), default=0)
        key = min(max(len("Key"), longest), width // 2)
    cell_roles = {}
    if section == "Loaded":
        def note(r):
            if r.check_error:
                return r.reason
            return f"Would be held: {r.reason}" if r.reason else ""

        kind = min(8, max([len("Kind")] + [cell_width(printable(r.kind)) for r in records]))
        space = max(1, available - key - kind - 10 - 3)
        widths = [key, kind, space, 10]
        labels = ["Key", "Kind", "Valid", "Verified"]
        if any(r.reason for r in records):
            valid = max([len("Valid")] + [cell_width(printable(r.valid)) for r in records])
            needed = max([len("At next start")] + [cell_width(printable(note(r))) for r in records])
            note_width = min(32, needed, max(14, space - valid - 1), max(1, space - 2))
            widths[2] = max(1, space - note_width - 1)
            widths.append(note_width)
            labels.append("At next start")
        cell_roles = {1: "dim", 3: "dim", 4: "waiting"}
        # Mark comes after the full key, the note and a readable Valid ('until YYYY-MM-DD' in full); a
        # longer event in Valid gives up the rest.
        valid_need = min(len("until 2026-12-31"),
                         max([len("Valid")] + [cell_width(printable(r.valid)) for r in records]))
        spare = widths[2] - valid_need - 1
        need = max([len("Mark")] + [cell_width(r.mark) for r in records])
        marked = any(r.mark for r in records) and spare >= len("Mark")
        if marked:
            mark = min(need, spare)
            widths[2] -= mark + 1
            widths.insert(2, mark)
            labels.insert(2, "Mark")
            cell_roles = {1: "dim", 2: "waiting", 4: "dim", 5: "waiting"}

        hidden = sum(1 for r in records if r.mark) if not marked else 0
        if hidden:
            above.append(Line(((f"{hidden} marked new or expires soon; a wider window shows which "
                                "(or open a record).", "waiting"),)))

        def values(r):
            if marked:
                return (r.key, r.kind, r.mark, r.valid, r.verified, note(r))
            return (r.key, r.kind, r.valid, r.verified, note(r))
    elif section == "History":
        widths = [key, 4, 10, max(1, available - key - 17)]
        labels = ("Key", "Rev", "Date", "Reason")
        cell_roles = {1: "dim", 2: "dim"}
        def values(r):
            return (r.key, r.rev, r.date, r.reason)
    else:
        widths = [key, max(1, available - key - 1)]
        labels = ("Name", "Description") if section == AUTO_SECTION else ("Key", "Reason")
        cell_roles = {1: "dim"}
        def values(r):
            return (r.key, r.description if section == AUTO_SECTION else r.reason)
    body = [table_row(values(r), widths, i == state.row, cell_roles) for i, r in enumerate(records)]
    if section in p.unreadable_sections:
        body = [Line((("Could not read the folder for this section.", "error"),))]
    empty = (f"No entries in {section} match the search or kind." if narrowed and p.records(section)
             else f"No entries in {section}.")
    return {"title": "Project", "above": above, "panel": section, "columns": [table_row(labels, widths)],
            "body": body or [empty]}


HELP = (
    "Loaded — Checked records a new session here would receive.",
    "Held — Records set aside because they need attention.",
    "Waiting for you — Held records that need your decision to load or drop.",
    "Valid — How long the record applies, or the event that ends it.",
    "Verified — The date someone last checked the record, if known.",
    "Kind — What the record contains, such as a rule, lesson, or approval.",
    "",
    "↑ / k, ↓ / j    Move one row or line",
    "PgUp / PgDn     Move one page",
    "Enter           Open the selected project or file",
    "Esc / Backspace Return to the previous screen",
    "Tab             Go to the next project section",
    "h               Show or hide projects with no memory on the Projects screen",
    "m               From Projects, write the memory map (map.html beside the stores) and open it",
    "u               From Projects, write the memory universe (universe.html beside the stores): every record "
    "from every project, linked by shared words or by meaning, and open it",
    "c               Claude Code settings that change what memgate does in the selected project, and why",
    "a               Act on the selected record in Waiting for you",
    "r               Refresh from disk",
    "?               Open or close help",
    "q               Quit",
    "",
    "s Summary — From Projects, count the active files in each memgate store: every project using memgate, "
    "including empty ones, and any other project whose store has active files.",
    "Records includes every active file. Other means its kind is missing or unknown.",
    "The columns split the same records three separate ways: Kind, Valid and Source. Each count shows its "
    "share of that row's Records. The kinds add up to Records; Valid and Source add up to Records unless a "
    "file is left out of them (below).",
    "Standing has no end date. Expiring (Until) means valid until a date or an event.",
    "From owner means the source is ‘owner YYYY-MM-DD’. From file/URL counts other sources.",
    "A file whose valid or source is missing or not in a form memgate accepts (for example 'owner "
    "2026-12-1' or 'until tbd') is left out of those columns; memgate holds it at the next session start.",
    "? means the store or one of its files could not be read or checked; Total leaves that row out.",
    "Total counts shared files once. Unknown kinds contribute only to Records and Other.",
)


def inner_width(width):
    """Columns inside a panel. Its sides and their padding cost 4 columns, so below 100 columns a
    panel is only its titled top and bottom rules, and the tables keep the full width."""
    return width - 4 if width >= 100 else width


STORE_SECTIONS = ("active", "quarantine", "archive")


def local_time(stamp):
    try:
        return dt.datetime.fromisoformat(str(stamp)).astimezone().strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return str(stamp or "time unknown")


def write_history(r):
    """The Record screen's write history: every logged write of this record, from memgate's provenance log,
    oldest first, and whether the file on disk is the one the log last saw. Read-only."""
    if r.path.parent.name not in STORE_SECTIONS:
        return []
    store = r.path.parent.parent
    try:
        rows = mem.history(store, r.key)
        current = mem.sha256_file(r.path)
    except READ_ERRORS:
        return [Line((("Write history: the log could not be read.", "error"),))]
    out = [Line((("Write history", "title"),))]
    if not rows:
        return out + ["No logged writes of this record. memgate logs writes from 1.3 on, so it was written "
                      "before then or changed outside memgate."]
    own = r.path.relative_to(store).as_posix()
    last = None  # the latest logged write of this very file, and when
    for entry, calls, prompts in rows:
        changes = [c for c in entry.get("changes") or [] if isinstance(c, dict) and c.get("key") == r.key]
        c = changes[0] if changes else {}
        for x in changes:  # a write logged only as started counts if the file is what it was about to write
            if x.get("file") == own and x.get("sha256") and (not entry.get("started") or x["sha256"] == current):
                last = (x["sha256"], entry.get("time"))
        rev = f" rev {c['rev']}" if c.get("rev") else ""
        said = f" (declared: {entry['declared_by']})" if isinstance(entry.get("declared_by"), str) and entry["declared_by"] else ""
        out.append(Line(((f"{local_time(entry.get('time'))}  {entry.get('op')}{rev}{said}", ""),
                         (f"  {c.get('file', '')}", "dim"))))
        sid = str(entry.get("session_id") or "")
        session = f"session {sid[:8]}" if sid else "session unknown"
        if not calls:
            out.append(f"  {session}; tool call not linked")
        for call in calls:
            how = str(call.get("how") or mem.OUTPUT_BINDING)
            proof = "approved release" if how == mem.RELEASE_BINDING else "unverified match"
            t = str(call.get("transcript") or "")
            kept = "transcript on disk" if t and Path(t).is_file() else "transcript gone" if t else "no transcript"
            out.append(f"  {session}; {call.get('tool_name') or 'tool'} call {str(call.get('tool_use_id'))[:16]} "
                       f"({proof}); {kept}")
            p = prompts.get(str(call.get("prompt_id") or ""))
            if p:
                text = " ".join(str(p.get("text", "")).split())
                out.append(Line(((f"  asked: {text[:120]}" + ("…" if len(text) > 120 else ""), "dim"),)))
    if last and last[0] != current:
        out.append(Line(((f"This file differs from its last logged write ({local_time(last[1])}): "
                          "it was changed outside memgate.", "error"),)))
    return out


PREVIEW_ROLES = ("loaded", "waiting", "held")


def preview_view(state, width):
    text, parts, note = state.preview
    inner = inner_width(width)
    warning = [Line(((line, "waiting"),)) for line in wrap(note, width)] if note else []
    if not text:
        empty = ("The exact text can't be shown here: see the note above." if note else
                 "memgate adds nothing to a new session here: no record is loaded or held.")
        return {"title": "Next session", "above": wrap(state.project.path_label(), width, path=True) + warning,
                "panel": "What a new session here receives from memgate", "columns": [], "body": [empty]}
    size = len(text)
    first = sum(n for _, n in parts[:3])  # part 1; parts[3:] are the later parts, each with its own cap
    later = [(name, n - 2) for name, n in parts[3:]]  # less the blank line that separates it here
    above = wrap(state.project.path_label(), width, path=True) + warning
    above += wrap(("Part 1: " if later else "") + f"{first:,} characters of Claude Code's {mem.INJECT_CAP:,}-character "
                  "cap for start text" + (" (over it: the session sees only a preview)" if first > mem.INJECT_CAP else "")
                  + ". Notices shown before it at session start (newly captured lines, a drafted cleanup) share that "
                  "cap, so near it a session gets shorter text than this.", width)
    cells = max(1, min(60, width - 2))  # the bar and its legend: part 1; the later parts' sizes scroll with the text
    scale = max(first, mem.INJECT_CAP)
    above.append(Line(stacked([n for _, n in parts[:3]], PREVIEW_ROLES, scale, cells, state.color)))
    legend = [((("▆" if state.color else "█▓▒░"[i]), role),
               (f" {name} {n:,} ({round(100 * n / first) if first else 0}%)", ""))
              for i, ((name, n), role) in enumerate(zip(parts[:3], PREVIEW_ROLES))]
    sizes = [line for name, n in later for line in wrap(
        f"{name}: {n:,} characters of its own {mem.INJECT_CAP:,}"
        + (" (over it: the session sees only a preview)" if n > mem.INJECT_CAP else "") + ".", inner)]
    if sum(cell_width(a[0] + b[0]) + 3 for a, b in legend) - 3 <= width:
        above.append(Line(tuple(x for i, item in enumerate(legend) for x in ((("   " if i else ""), ""), *item))))
    else:  # one part per line rather than cut
        above += [Line(item) for item in legend]
    return {"title": "Next session", "above": above,
            "panel": "What memgate's start hook would add to a new session here now", "columns": [],
            "body": sizes + ([""] if sizes else []) + wrap(text, inner)}


def pairs_view(state, width):
    above = wrap(state.project.path_label(), width, path=True)
    above += wrap("Each loaded record with the one closest to it in meaning (embed.py's saved fingerprints, "
                  "compared here), highest first. The score only ranks: a high one may be a repeat or a "
                  "disagreement, a low one is just the nearest there is. Open a pair to read both.", width)
    if state.pairs_note:
        above += [Line(((line, "waiting"),)) for line in wrap(state.pairs_note, width)]
    available = max(1, inner_width(width) - 2)
    key = max(8, (available - 11) // 2)
    widths = [10, key, max(1, available - key - 12)]
    body = [table_row((f"{s:.2f}", a.key, b.key), widths, i == state.pair_index, {0: "dim"})
            for i, (s, a, b) in enumerate(state.pairs)]
    return {"title": "Similar records", "above": above, "panel": "Closest in meaning",
            "columns": [table_row(("Similarity", "Record", "Closest"), widths)],
            "body": body or ["No pairs to show."]}


def pair_choices(project, a, b, home):
    def command(*args):
        return subprocess.list2cmdline([sys.executable, "-I", str(HERE / "mem.py"), "--cwd", str(project.path), *args])
    try:
        store = hook_store(home, project)
    except (OSError, UnicodeError):
        store = None
    default = not os.environ.get("MEMGATE_HOME") and Path(home).absolute() == mem.home().absolute()
    usable = [r for r in (a, b) if default and store and r.path == store / "active" / (r.key + ".md")]
    lines = ["Choices (the dashboard runs none of them):", "Reversible:", "  Keep both: nothing to run."]
    if not default:
        lines.append(f"  No commands are shown: this dashboard reads the memgate home {home}, and a command run "
                     "in another terminal would act on the store that terminal's MEMGATE_HOME (or the default) "
                     "names.")
    for r in usable:
        if mem.OWNER_SRC_RE.match(r.source or ""):
            lines.append(f"  Retire or reword {r.key}: it is yours (source '{r.source}'), so it changes only with "
                         "your approval. Ask a session to propose the change (mem.py propose retire|update); "
                         "Claude Code shows you the change in an approval box.")
            continue
        lines += [f"  Retire {r.key}: {command('retire', '--key', r.key, '--reason', 'REASON')}. The file moves "
                  "to archive/ with the reason; adding it again brings it back.",
                  f"  Reword {r.key}: {command('update', '--key', r.key, '--rev', r.rev or '1')} with the field "
                  "to change, such as --statement. The earlier revision stays in archive/."]
    for r in (a, b):
        if default and r not in usable:
            lines.append(f"  No command for {r.key}: mem.py would act on another file for that key, not the one "
                         "shown.")
    lines.append("Permanent: none. mem.py has no command that deletes a record.")
    return lines


def pair_view(state, width):
    s, a, b = state.pairs[state.pair_index]
    inner = inner_width(width)
    above = wrap(f"Meaning similarity {s:.2f}. It ranks how close the two are; it doesn't show that they are "
                 "about the same thing or that they disagree: read both.", width)
    side = inner >= 60  # two columns, or one record after the other
    half = max(1, (inner - 3) // 2) if side else inner
    left = [Line(((a.key, "title"),))] + wrap(a.text, half)
    right = [Line(((b.key, "title"),))] + wrap(b.text, half)
    if side:
        body = []
        for la, lb in zip(left + [""] * (len(right) - len(left)), right + [""] * (len(left) - len(right))):
            pa = parts_of(la) if isinstance(la, Line) else ((la, ""),)
            pb = parts_of(lb) if isinstance(lb, Line) else ((lb, ""),)
            pad = half - cell_width("".join(t for t, _ in pa))
            body.append(Line((*pa, (" " * pad + " │ ", "border"), *pb)))
    else:
        body = left + [""] + right
    body += [""] + [x for line in pair_choices(state.project, a, b, state.pairs_home) for x in wrap(line, inner)]
    return {"title": "Similar records", "above": above, "panel": f"{a.key} and {b.key}", "columns": [],
            "body": body}


def layout(state, width):
    """(head, body, foot, filler): body scrolls between the fixed head and foot; filler pads a
    short page so the panel's sides reach its bottom edge."""
    box = BOXES[state.fancy]
    inner = inner_width(width)
    below = []
    if state.screen == "help":
        view = {"title": "Help", "above": [], "panel": "What the dashboard words and keys mean", "columns": [],
                "body": [line for item in HELP for line in wrap(item, inner)]}
        keys = "Esc back   ? close help   q quit"
    elif state.screen == "summary":
        view = summary_table(state, width)
        keys = "↑/↓ scroll   PgUp/PgDn page   Esc back   r refresh   ? help   q quit"
    elif state.screen == "settings":
        view = settings_view(state, width)
        keys = "↑/↓ scroll   PgUp/PgDn page   Esc back   r refresh   ? help   q quit"
    elif state.screen == "record":
        r = state.rows[state.row]
        above = wrap(str(r.path), width, path=True)
        if r.mark:
            above.append(Line(((f"Marked: {r.mark}", "waiting"),)))
        view = {"title": "Record file", "above": above, "panel": r.key, "columns": [], "body": wrap(r.text, inner)}
        trail = write_history(r)
        if trail:
            gap = [""] if view["body"] and plain(view["body"][-1]).strip() else []
            view["body"] += gap + [x for line in trail for x in (wrap(line, inner) if isinstance(line, str) else [line])]
        keys = "↑/↓ scroll   PgUp/PgDn page   Esc back   r refresh   ? help   q quit"
    elif state.screen == "preview":
        view = preview_view(state, width)
        keys = "↑/↓ scroll   PgUp/PgDn page   Esc back   ? help   q quit"
    elif state.screen == "pairs":
        view = pairs_view(state, width)
        keys = "↑/↓ choose   Enter open   Esc back   ? help   q quit"
    elif state.screen == "pair":
        view = pair_view(state, width)
        keys = "↑/↓ scroll   PgUp/PgDn page   Esc back   ? help   q quit"
    elif state.screen == "project" and state.typing:
        view = project_table_detail(state, width)
        keys = "type to search   Enter keep   Esc clear"
    elif state.screen == "project":
        view = project_table_detail(state, width)
        action = "a decide   " if state.section == "Waiting for you" and state.rows else ""
        keys = (f"{action}Enter open   Tab section   / search   f kind   p next session   d similar   "
                "c settings   Esc back   r refresh   ? help   q quit")
        if state.section == "Loaded" and state.rows and (r := state.rows[state.row]).reason:
            label = "Loaded count unknown" if r.check_error else "Would be held at next start"
            below = [Line(((line, "waiting"),)) for line in wrap(f"{label}: {r.reason}", width)]
    else:
        view = project_table(state, width)
        keys = "↑/↓ choose   Enter open   s Summary   c settings   r refresh   ? help   q quit"
        if state.visible_projects:
            below = [state.project.path_label(short=True, width=width)]
    if state.notice:
        below.insert(0, Line(((state.notice, "waiting"),)))
    head = [Line(((f" memgate {VERSION} ", "title"), (f"· {view['title']}", "")), base="bar"), *view["above"]]
    if width < 24:
        return head + view["columns"], view["body"], below + [key_bar(keys)], ""
    side = (lambda line: framed(line, inner, box)) if inner < width else (lambda line: line)
    head += [border(width, box, view["panel"]), *map(side, view["columns"])]
    foot = [border(width, box, top=False), *below, key_bar(keys)]
    return head, [side(line) for line in view["body"]], foot, side("")


SCROLLED = ("record", "help", "summary", "settings", "preview", "pair")  # pages of text, not rows


def page_size(head, foot, height):
    return max(1, height - len(head) - len(foot))


def render_lines(state, width, height):
    """Each screen line as clipped (text, role) parts."""
    if width < 1 or height < 1:
        return []
    head, body, foot, filler = layout(state, width)
    count = page_size(head, foot, height)
    if state.screen in SCROLLED:
        location = state.help_scroll if state.screen == "help" else state.scroll
        start = min(location, max(0, len(body) - count))
        if len(body) > count and width >= 24:
            where = f"{start + 1}–{min(len(body), start + count)} of {len(body)}"
            foot = [border(width, BOXES[state.fancy], where, top=False), *foot[1:]]
    else:
        index = {"projects": state.project_index, "pairs": state.pair_index}.get(state.screen, state.row)
        start = (index // count) * count
    lines = head + body[start:start + count]
    lines += [filler] * max(0, height - len(lines) - len(foot)) + foot
    return [flatten(line, width) for line in lines[:height]]


def render(state, width, height) -> list[str]:
    return ["".join(t for t, _ in parts).rstrip() for parts in render_lines(state, width, height)]


def handle(state, key) -> State:
    state = replace(state, notice="")
    if state.typing:  # every key goes into the search until Enter keeps it or Esc clears it
        if key == "enter":
            return replace(state, typing=False)
        if key == "esc":
            return replace(state, typing=False, query="", row=0)
        if key == "backspace":
            return replace(state, query=state.query[:-1], row=0)
        if isinstance(key, str) and len(key) == 1 and key.isprintable():
            return replace(state, query=state.query + key, row=0)
        return state
    if key == "q":
        return replace(state, screen="quit")
    if key == "s" and state.screen == "projects":
        return replace(state, screen="summary", scroll=0)
    if key == "c" and state.screen in ("projects", "project") and state.visible_projects:
        return replace(state, screen="settings", settings_from=state.screen, scroll=0)
    if key == "h" and state.screen == "projects":
        return refreshed(state, state.projects, show_empty=not state.show_empty)
    if key == "?" and state.screen != "help":
        return replace(state, screen="help", help_from=state.screen, help_scroll=0)
    if key in ("esc", "backspace") or (key == "?" and state.screen == "help"):
        if state.screen == "project" and (state.query or state.kind_filter):  # Esc first clears the search
            return replace(state, query="", kind_filter="", row=0)
        back = {"help": state.help_from, "record": "project", "project": "projects", "summary": "projects",
                "settings": state.settings_from, "preview": "project", "pairs": "project", "pair": "pairs"}
        return replace(state, screen=back.get(state.screen, state.screen))
    if key == "enter":
        if state.screen == "projects" and state.visible_projects:
            return replace(state, screen="project", section_index=0, row=0, scroll=0, query="", kind_filter="")
        if state.screen == "project" and state.rows:
            return replace(state, screen="record", scroll=0)
        if state.screen == "pairs" and state.pairs:
            return replace(state, screen="pair", scroll=0)
    if state.screen == "project":
        if key == "/":
            return replace(state, typing=True, row=0)
        if key == "f":  # the next kind among this section's records, then all again
            kinds = sorted({r.kind for r in state.project.records(state.section) if r.kind})
            following = [k for k in kinds if k > state.kind_filter] if state.kind_filter else kinds
            return replace(state, kind_filter=following[0] if following else "", row=0)
        if key == "tab":
            return replace(state, section_index=(state.section_index + 1) % len(state.project.sections),
                           row=0, scroll=0)
        if key == "a" and state.section == "Waiting for you" and state.rows:
            return replace(state, screen="release")
    if key not in ("up", "down", "j", "k", "pgup", "pgdn"):
        return state
    head, body, foot, _ = layout(state, max(1, state.width))
    count = page_size(head, foot, state.height)
    step = {"up": -1, "k": -1, "down": 1, "j": 1, "pgup": -count, "pgdn": count}[key]
    field = {"projects": "project_index", "project": "row", "help": "help_scroll", "record": "scroll",
             "summary": "scroll", "settings": "scroll", "preview": "scroll", "pair": "scroll",
             "pairs": "pair_index"}[state.screen]
    end = max(0, len(body) - (count if state.screen in SCROLLED else 1))
    position = min(getattr(state, field), end)
    return replace(state, **{field: min(end, max(0, position + step))})


def refreshed(state, projects, *, show_empty=None):
    """Keep a selection by file path even if another row was inserted or removed."""
    fresh = State(tuple(projects), width=state.width, height=state.height, color=state.color, fancy=state.fancy,
                  show_empty=state.show_empty if show_empty is None else show_empty,
                  query=state.query, kind_filter=state.kind_filter)
    view = state.help_from if state.screen == "help" else state.screen
    if view in ("preview", "pairs", "pair"):  # built on request from the store; a refresh returns to the project
        view = "project"
    on_settings = view == "settings"
    if on_settings:  # restore the screen it was opened from, then reopen it on top
        view = state.settings_from
    if state.visible_projects:
        path = state.project.path
        index = next((i for i, p in enumerate(fresh.visible_projects) if p.path == path), None)
        if index is not None:
            fresh = replace(fresh, project_index=index, screen=view)
            if view in ("project", "record"):
                sections = fresh.project.sections
                section = sections.index(state.section) if state.section in sections else 0
                fresh = replace(fresh, section_index=section)
                path = state.rows[state.row].path if state.rows else None
                row = next((i for i, r in enumerate(fresh.rows) if r.path == path), None)
                if row is None:
                    fresh = replace(fresh, screen="project", row=max(0, min(state.row, len(fresh.rows) - 1)))
                else:
                    fresh = replace(fresh, row=row, scroll=state.scroll)
    if view == "summary":
        fresh = replace(fresh, screen=view, scroll=state.scroll)
    if (on_settings and fresh.visible_projects and fresh.screen == state.settings_from
            and fresh.project.path == state.project.path):
        fresh = replace(fresh, screen="settings", settings_from=state.settings_from, scroll=state.scroll)
    if state.screen == "help":
        fresh = replace(fresh, help_from=fresh.screen, screen="help", help_scroll=state.help_scroll)
    return fresh


def refresh(state, home, sessions, today):
    errors = set()
    try:
        projects = gather(home, sessions, today, errors=errors)
    except Exception as exc:
        message = "Refresh failed. Keeping previous data." if state.projects else "Could not load projects."
        return replace(state, notice=f"{message} {printable(exc)}")
    fresh = refreshed(state, projects)
    if errors:
        noun = "item" if len(errors) == 1 else "items"
        return replace(fresh, notice=f"Partial view: {len(errors)} {noun} could not be read")
    return fresh


def open_file(path):
    if os.name != "nt":
        return False
    try:
        os.startfile(path)
        return True
    except OSError:
        return False


def make_map(state, home, sessions, today):
    """Write the map page from a fresh read of the stores, so that its count of unreadable items covers
    everything it shows. It only reads."""
    errors = set()
    try:
        target = graph.write_map(gather(home, sessions, today, errors=errors), sessions, home, errors)
    except Exception as exc:  # as refresh() does: a failed read must not close the dashboard
        return replace(state, notice=f"Could not write the map. {printable(exc)}")
    where = display_path(target)
    notice = f"Map written to {where} and opened in your browser." if open_file(target) else         f"Map written to {where}. Open it in a browser."
    if errors:
        notice += f" {len(errors)} {'item' if len(errors) == 1 else 'items'} could not be read."
    return replace(state, notice=notice)


def make_universe(state, home, sessions, today):
    """Write the universe page from a fresh read of the stores, as make_map does. It only reads."""
    errors = set()
    try:
        target = universe.write_universe(gather(home, sessions, today, errors=errors), home, errors)
    except Exception as exc:  # as make_map: a failed read must not close the dashboard
        return replace(state, notice=f"Could not write the universe. {printable(exc)}")
    where = display_path(target)
    notice = f"Universe written to {where} and opened in your browser." if open_file(target) else \
        f"Universe written to {where}. Open it in a browser."
    if errors:
        notice += f" {len(errors)} {'item' if len(errors) == 1 else 'items'} could not be read."
    return replace(state, notice=notice)


def hook_store(home, project):
    """The store memgate's start hook picks for a session in this project. store_dir() would write; this is
    only its path calculation."""
    return Path(home) / mem.project_id(mem.project_root(str(project.path)))


def redirected(path):
    """Whether a path leads to another machine or is a link or junction. The remote check comes first: it
    reads link targets without following them, so the far end is never contacted."""
    remote = getattr(graph, "remote", None) or mem.remote  # graph's for now; mem's if it moves there
    return remote(path) or path.is_symlink() or os.path.isjunction(path)


def first_redirected(store):
    """The store, or the first of its folders the hook reads, that is redirected; None if none is.
    It stops there, so nothing past a redirected folder is looked at."""
    for path in (store, *(store / n for n in ("active", "quarantine", "pending"))):
        if redirected(path):
            return path
    return None


def unfinished_releases(store):
    """Approved releases interrupted mid-way, which the start hook finishes before it reads the records."""
    keys, linked = [], 0
    for f in sorted((store / "pending").glob("*.json")):
        if f.is_symlink() or os.path.isjunction(f):
            linked += 1
            continue
        try:
            req = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(req, dict) and req.get("state") == "applying":
            keys.append(str(req.get("key")))
    return keys, linked


def next_session_text(store, today, parts=1):
    """What memgate's start hooks would add to a new session here now, its parts' sizes and a note. parts: how
    many start-list parts the project's settings run (mem.start_parts); each later part follows part 1 in the
    text, after a blank line, as one more size ("Part K"). The check
    runs on a temporary copy of the record files the hook reads (active/*.md, quarantine/*.md and the
    store's *.json state), so the store is not touched. Linked files are not followed or copied."""
    linked = first_redirected(store)
    if linked:
        return "", (), (f"{linked.as_posix()} is a link or on another machine. The preview doesn't follow "
                        "it, so it can't show what a session here receives.")
    if not store.is_dir():
        return "", (), ""
    skipped = 0
    with tempfile.TemporaryDirectory(prefix="memgate-preview-") as tmp:
        copy = Path(tmp) / store.name
        for folder in ("active", "quarantine", "archive"):
            (copy / folder).mkdir(parents=True)
        sources = [(f, copy / folder / f.name) for folder in ("active", "quarantine")
                   for f in sorted((store / folder).glob("*.md"))] + [(f, copy / f.name) for f in store.glob("*.json")]
        for f, target in sources:
            if f.is_symlink() or os.path.isjunction(f) or not f.is_file():
                skipped += 1
                continue
            shutil.copyfile(f, target)
        loaded, held = mem.check(copy, today)
        held = [(store / "quarantine" / f.name, reasons) for f, reasons in held]
    notes = []
    waiting, linked_requests = unfinished_releases(store)
    skipped += linked_requests
    if waiting:
        notes.append(f"An approved release was interrupted ({', '.join(waiting)}). The next session finishes it "
                     "first, so it may load what is shown held here, and its text starts with a note.")
    if skipped:
        notes.append(f"{skipped} entry(ies) among the store's records and requests are links or not files. The preview "
                     "didn't follow them, so a session may differ from what is shown.")
    note = " ".join(notes)
    if not (loaded or held):
        return "", (), note
    texts = mem.start_texts(loaded, held, store, parts) if parts > 1 else [mem.inject_text(loaded, held, store)]
    text = texts[0]
    cut = text.find("\n## Needs re-check")
    held_part = len(text) - cut if cut >= 0 else 0
    first = text.find("\n- ")
    head = first + 1 if 0 <= first < (cut if cut >= 0 else len(text)) else len(text) - held_part
    sizes = [("Instructions", head), ("Loaded records", len(text) - held_part - head), ("Held records", held_part)]
    for k, more in enumerate(texts[1:], 2):
        if more:
            text += "\n\n" + more
            sizes.append((f"Part {k}", len(more) + 2))
    return text, tuple(sizes), note


def make_preview(state, home, today):
    """Open the Preview screen for the selected project. It only reads the store."""
    project = state.project
    if project.system != "memgate":
        note = ("Its settings can't be read, so whether memgate's start hook runs here can't be told."
                if project.system == UNKNOWN else
                "memgate's start hook isn't set up in its settings, so a new session here gets nothing from memgate.")
        return replace(state, screen="preview", scroll=0, preview=("", (), note))
    try:
        store = hook_store(home, project)
        try:  # the later parts of the start list in the project's own settings, as the hooks count them
            parts = mem.start_parts(str(project.path))
        except Exception:  # noqa: BLE001 - part 1 alone
            parts = 1
        result = next_session_text(store, today, parts)
    except Exception as exc:  # as make_map: a failed read must not close the dashboard
        return replace(state, notice=f"Could not build the preview. {printable(exc)}")
    return replace(state, screen="preview", preview=result, scroll=0)


def closest_pairs(project, home):
    """Each record that would load with the one closest to it in meaning, from embed.py's saved fingerprints,
    as (similarity, record, record), most similar first, each pair once; and a note."""
    saved = universe.read_meaning(Path(home) / universe.MEANING_FILE)
    if not saved:
        return (), "No meaning fingerprints saved yet. Run embed.py (see the README) and press d again."
    if saved.get("model") != universe.MODEL:
        return (), "The saved fingerprints are from another model. Run embed.py again."
    if project.system != "memgate":
        return (), ("Its settings can't be read, so whether any record loads here can't be told."
                    if project.system == UNKNOWN else "memgate's start hook isn't set up here, so no record loads.")
    store = hook_store(home, project)
    folder = graph.folder_name(project.path)
    # Only records the start hook would load: in the store it picks, and not held at the next start.
    if first_redirected(store):
        return (), "The store a session here reads is a link or on another machine; it isn't read here."
    in_store = [r for r in project.active if r.path.parent == store / "active"]
    if not in_store and any((store / "active").glob("*.md")):
        return (), (f"The dashboard hasn't read the store a session here reads ({store.as_posix()}), so its "
                    "records can't be compared. It lists the stores registered for this project.")
    loading = [r for r in in_store if not r.reason]
    if not loading:
        return (), "No record from the store a session here reads would load."
    found = {}
    for r in loading:
        try:
            statement = mem.parse(r.text).get("statement", "")
        except mem.Refused:
            continue
        entry = saved["records"].get(f"{folder}/{r.key}")
        if not (isinstance(entry, dict) and entry.get("sha") == mem.sha256(universe.record_text(r.key, statement))):
            continue
        v = entry.get("vec")
        if not (isinstance(v, list) and v and all(isinstance(x, (int, float)) and math.isfinite(x) for x in v)):
            continue
        length = math.sqrt(sum(x * x for x in v))
        if length:
            found[r] = [x / length for x in v]
    size = Counter(len(v) for v in found.values()).most_common(1)[0][0] if found else 0
    vec = {r: v for r, v in found.items() if len(v) == size}  # one model gives one length
    recs = list(vec)
    best = {}
    for i, r in enumerate(recs):
        others = [(sum(x * y for x, y in zip(vec[r], vec[o])), j) for j, o in enumerate(recs) if j != i]
        if others:
            s, j = max(others, key=lambda t: (t[0], -t[1]))
            best[(min(i, j), max(i, j))] = s
    pairs = tuple((s, recs[i], recs[j]) for (i, j), s in sorted(best.items(), key=lambda t: (-t[1], t[0])))
    missing = len(loading) - len(recs)
    note = (f"{missing} loaded record(s) have no usable fingerprint (changed since embed.py last ran, or "
            "unreadable) and are left out; run embed.py again to include them." if missing else "")
    if not pairs:
        note = note or "Fewer than two loaded records have saved fingerprints."
    return pairs, note


def make_pairs(state, home):
    """Open the Similar screen for the selected project. It only reads."""
    try:
        pairs, note = closest_pairs(state.project, home)
    except Exception as exc:  # as make_map: a failed read must not close the dashboard
        return replace(state, notice=f"Could not read the meaning fingerprints. {printable(exc)}")
    return replace(state, screen="pairs", pairs=pairs, pairs_note=note, pair_index=0, scroll=0,
                   pairs_home=str(home))


def release_command(project, record):
    return [sys.executable, "-I", str(HERE / "mem.py"), "--cwd", str(project.path),
            "release", "--key", record.key]


def release_target_matches(project, record, home):
    store = hook_store(home, project)
    if record.path.parent != store / "quarantine" or record.path.name != record.key + ".md":
        return False
    current = mem.parse(record.path.read_text(encoding="utf-8"))
    return current.get("key") == record.key and current.get("held", "").startswith(mem.OWNER_HELD)


def act_on_record(state, home):
    project, record = state.project, state.rows[state.row]
    try:
        if release_target_matches(project, record, home):
            subprocess.run(release_command(project, record), env={**os.environ, "MEMGATE_HOME": str(home)})
        else:
            print("The selected file no longer matches the owner's decision for this project.")
    except (OSError, ValueError, mem.Refused) as exc:
        print("Could not open the decision.", printable(exc))
    input("Press Enter to return to the dashboard.")


@contextmanager
def terminal_modes():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        # Receive Ctrl+C directly as a key. Enable ANSI output and defer last-column wraps.
        with ExitStack() as restore:
            for stream, enable, disable in ((sys.stdin, 0, 0x0001), (sys.stdout, 0x000D, 0)):
                handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
                mode = wintypes.DWORD()
                if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
                    raise ctypes.WinError(ctypes.get_last_error())
                restore.callback(kernel.SetConsoleMode, handle, mode.value)
                if not kernel.SetConsoleMode(handle, (mode.value | enable) & ~disable):
                    raise ctypes.WinError(ctypes.get_last_error())
            yield
    else:
        import termios
        import tty
        fd = sys.stdin.fileno()
        original = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd, termios.TCSANOW)
            yield
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, original)


@contextmanager
def dashboard_screen():
    with terminal_modes():
        try:
            sys.stdout.write("\x1b[?1049h\x1b[?25l")
            sys.stdout.flush()
            yield
        finally:
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()


NORMAL_KEYS = {"\r": "enter", "\n": "enter", "\x08": "backspace", "\x7f": "backspace",
               "\t": "tab", "\x1b": "esc"}
SCAN_KEYS = {"H": "up", "P": "down", "I": "pgup", "Q": "pgdn"}
ANSI_KEYS = {b"[A": "up", b"[B": "down", b"OA": "up", b"OB": "down", b"[5~": "pgup", b"[6~": "pgdn",
             b"[C": None, b"[D": None, b"OC": None, b"OD": None}


class Keyboard:
    def __init__(self):
        self.pending = deque()

    def discard_input(self):
        self.pending.clear()
        if os.name == "nt":
            import msvcrt
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)

    def read(self):
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 0.5
            while not msvcrt.kbhit():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                time.sleep(min(0.04, remaining))
            char = msvcrt.getwch()
            if char in ("\x00", "\xe0"):
                return SCAN_KEYS.get(msvcrt.getwch(), "")
        else:
            import select
            fd = sys.stdin.fileno()

            def byte(timeout):
                if self.pending:
                    return self.pending.popleft()
                if select.select([fd], [], [], timeout)[0]:
                    data = os.read(fd, 1)
                    if not data:
                        raise EOFError
                    return data
                return b""

            first = byte(0.5)
            if not first:
                return None
            char = first.decode("latin1")
            if first == b"\x1b":
                sequence = b""
                while any(s.startswith(sequence) for s in ANSI_KEYS):
                    next_byte = byte(0.04)
                    if not next_byte:
                        break
                    sequence += next_byte
                    if sequence in ANSI_KEYS:
                        return ANSI_KEYS[sequence]
                self.pending.extendleft(bytes([n]) for n in reversed(sequence))
        if char == "\x03":
            raise KeyboardInterrupt
        return NORMAL_KEYS.get(char, char)


def draw(state):
    lines = [paint(parts, state.color) for parts in render_lines(state, state.width, state.height)]
    # Absolute addressing avoids both scrolling at the bottom edge and a clear-screen flash.
    sys.stdout.write("".join(f"\x1b[{i};1H\x1b[2K{line}" for i, line in enumerate(lines, 1)))
    sys.stdout.flush()


def fancy_terminal(env=None):
    """Rounded corners need a font that has them: anywhere but a plain Windows console."""
    env = os.environ if env is None else env
    return os.name != "nt" or any(env.get(k) for k in ("WT_SESSION", "TERM_PROGRAM", "ConEmuPID", "TERM"))


def colour_terminal(env=None):
    """Colour unless the user set NO_COLOR (no-color.org) or the terminal is dumb."""
    env = os.environ if env is None else env
    return not env.get("NO_COLOR") and env.get("TERM") != "dumb"


def interactive_terminal():
    try:
        if not (mem.real_terminal() and sys.stdout.isatty()):
            return False
        if os.name == "nt":
            # NUL can also report isatty() on the output side.
            os.get_terminal_size(sys.stdout.fileno())
        return True
    except (OSError, ValueError):
        return False


def window_command(wt=None):
    """The command that opens this dashboard in a new Windows Terminal window, or None when there
    is none. The new window runs the dashboard with its default folders."""
    wt = wt if wt is not None else shutil.which("wt.exe")
    if not wt:
        return None
    return [wt, "-w", "new", "--maximized", "new-tab", "--title", "memgate",
            sys.executable, "-I", str(Path(__file__).resolve())]


def open_window():
    """Start the dashboard in its own window and return at once. The caller gets no input channel to
    it from this call (its streams are closed); a script on the same desktop could still send it keys."""
    argv = window_command()
    if argv:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif os.name == "nt":
        subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve())],
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
    else:
        print("memgate opens a window only on Windows. Ask the owner to run this in their own terminal:\n"
              f"{command(Path(__file__).resolve())}", file=sys.stderr)
        return 1
    print("The memgate dashboard is open in a new window.")
    return 0


def main(argv=None):
    if list(argv if argv is not None else sys.argv[1:]) == ["--window"]:
        return open_window()
    parser = argparse.ArgumentParser(description="Browse the memories each project uses.")
    parser.add_argument("--memgate-home", type=Path, default=mem.home())
    parser.add_argument("--claude-projects", type=Path, default=Path.home() / ".claude" / "projects")
    parser.add_argument("--today", type=dt.date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument("--map", action="store_true", help="write the memory map page and print its path")
    parser.add_argument("--universe", action="store_true", help="write the memory universe page and print its path")
    args = parser.parse_args(argv)
    if args.map or args.universe:
        errors = set()
        projects = gather(args.memgate_home, args.claude_projects, args.today or dt.date.today(), errors=errors)
        if args.map:
            print(graph.write_map(projects, args.claude_projects, args.memgate_home.absolute(), errors))
        if args.universe:
            print(universe.write_universe(projects, args.memgate_home.absolute(), errors))
        if errors:
            print(f"{len(errors)} item(s) could not be read.", file=sys.stderr)
        return 0
    if not interactive_terminal():
        print("Open the dashboard in an interactive terminal.", file=sys.stderr)
        return 1
    home = args.memgate_home.absolute()

    def reload_view(state):
        return refresh(state, home, args.claude_projects, args.today or dt.date.today())

    state = reload_view(State((), color=colour_terminal(), fancy=fancy_terminal()))
    keyboard = Keyboard()
    try:
        while state.screen != "quit":
            with dashboard_screen():
                dirty = True
                while state.screen not in ("quit", "release"):
                    width, height = shutil.get_terminal_size()
                    if dirty or (width, height) != (state.width, state.height):
                        state = replace(state, width=width, height=height)
                        draw(state)
                    key = keyboard.read()
                    dirty = key is not None
                    if state.typing or state.screen in ("preview", "pairs", "pair"):
                        if key is not None:
                            state = handle(state, key)
                    elif key == "r":
                        state = reload_view(state)
                    elif key == "p" and state.screen == "project":
                        state = make_preview(state, home, args.today or dt.date.today())
                    elif key == "d" and state.screen == "project":
                        state = make_pairs(state, home)
                    elif key == "m" and state.screen == "projects":
                        state = make_map(state, home, args.claude_projects, args.today or dt.date.today())
                    elif key == "u" and state.screen == "projects":
                        state = make_universe(state, home, args.claude_projects, args.today or dt.date.today())
                    elif key is not None:
                        state = handle(state, key)
            if state.screen == "release":
                act_on_record(state, home)
                keyboard.discard_input()
                state = reload_view(replace(state, screen="project"))
    except KeyboardInterrupt:
        return 130
    except EOFError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
