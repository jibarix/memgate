"""memgate hooks. Usage (from settings.json):  <RUN> hook.py session-start | pre-tool-use | post-tool-use
| upkeep (SessionStart after a compaction: see upkeep.py) | pre-compact | post-compact | stop (follow-ups:
see followup.py) | user-prompt-submit (the per-message memory pick: see pick.py)
Reads the hook JSON on stdin. Any crash exits 1 (non-blocking: the action goes ahead, the error is shown).
A call that loads a mem.py or runner.py naming another version than this file (an update switched the folder
as it ran) does nothing and says so: see Switched. It compares version numbers: two builds with the same number
look alike, and a hook.py from before 1.4.2 has no check.
"""
import json, os, re, shlex, sys

CODE_VERSION = "1.16.1"  # equal to version.py, mem.py and runner.py

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    import runner  # noqa: E402
    if getattr(runner, "CODE_VERSION", None) != CODE_VERSION:  # checked before its functions are used
        raise ImportError
except ImportError:  # gone between an update's two renames, or another version: nothing below can run safely
    _mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if _mode == "post-tool-use":  # the call already ran: say what it may have left undone, don't block
        _said = ("memgate was updated while this call ran. If it wrote a memgate record, the write stands but its "
                 "history doesn't link it to this call; if it was an approved release, it was not applied: ask for "
                 "the release again.")
        sys.stdout.write(json.dumps({"systemMessage": _said, "hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": _said}}) + "\n")
        sys.exit(0)
    if _mode == "session-start":
        if len(sys.argv) <= 2:  # a later part leaves this to part 1
            sys.stdout.write("memgate was updated while this call ran; no records were loaded. They load at the "
                             "next session start.\n")
        sys.exit(0)
    if _mode in ("upkeep", "pre-compact", "post-compact", "stop", "user-prompt-submit"):  # fail open: exit 2
        sys.exit(0)  # would block the compaction, the end of the turn or the owner's message
    # before a call: refuse it, as a missing hook.py does
    sys.stderr.write("memgate was updated while this call ran, so it checked nothing. Run it again.\n")
    sys.exit(2)
from runner import command  # noqa: E402


class Switched(BaseException):  # not an Exception, so the broad handlers below let it through to main()
    """This call loaded a mem.py of another version than this hook.py, or none: an update switched the
    folder while it ran."""


def load_mem():
    sys.path.insert(0, HERE)
    try:
        import mem
    except ImportError:  # the folder is gone for a moment, between an update's two renames
        raise Switched
    if getattr(mem, "CODE_VERSION", None) != CODE_VERSION:
        raise Switched
    if mem.ASKED is None:
        mem.ASKED = {}
    return mem


def home_dir() -> str:  # same rule as mem.home(), without importing mem (startup cost on every tool call)
    return os.environ.get("MEMGATE_HOME") or os.path.join(os.path.expanduser("~"), ".claude", "memgate")

MUTATING = re.compile(
    r"(>>?|(?<!\.)\b(set-content|add-content|out-file|new-item|remove-item|rm|del|erase|rmdir|mv|move-item|"
    r"rename-item|ren|copy-item|cp|copy|tee|tee-object|truncate|touch|clear-content|python|py|node)\b|\bsed\s+(-\w+\s+)*-i|\bperl\s+-\w*i)",
    re.I)


def norm(s: str) -> str:
    return s.replace("\\", "/").lower()


def store_markers() -> list:
    h = norm(home_dir())
    return [h, "~/.claude/memgate", "$home/.claude/memgate", "$env:userprofile/.claude/memgate", ".claude/memgate"]


def names_store(text: str) -> bool:
    t = norm(text)
    return any(m in t for m in store_markers())


# Redirections that write nowhere: to the null device, or one output stream into another. $null is the
# null device only in PowerShell; in Bash it is an ordinary variable.
SAFE_REDIRECT = {
    "Bash": re.compile(r"(?<![\w>])[\d&]?>>?[ \t]*/dev/null(?=[\s;&|)]|$)|(?<![\w>])\d?>&\d(?=[\s;&|)]|$)"),
    "PowerShell": re.compile(r"(?<![\w>])[\d*]?>>?[ \t]*\$null(?=[\s;&|)]|$)|(?<![\w>])\d?>&\d(?=[\s;&|)]|$)", re.I)}
# A heredoc with a quoted word (<<'EOF'): its body is not expanded, so it is text given to the command.
HEREDOC = re.compile(r"(?<!<)<<(-?)[ \t]*(['\"])([A-Za-z_]\w*)\2(?=[ \t;&|>)]|$)")
# Before a heredoc's <<, text that could put the << in a quote, comment, arithmetic or test, or continue a line.
NOT_PLAIN = re.compile(r"['\"`\\#]|\$\(|\(\(|\$\[|\[\[|<<")
# After the quoted word, on the same line: nothing that could carry the command onto the next line or
# pass cat's output on to another command.
REST_PLAIN = re.compile(r"[^'\"`\\#(<{|]*")
# Commands that only read, whatever their arguments (find and rg without the options that write or run).
READERS = {"cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "ls", "wc", "echo", "cd", "pwd", "find",
           "get-content", "gc", "select-string", "sls", "get-childitem", "gci", "dir", "get-item", "test-path",
           "type", "set-location", "write-output"}
READER_UNSAFE = re.compile(r"[`<>(){}]|\$\(|\$\{")
# Words that run code given to them: with the store named anywhere in the command, it could be written.
INTERPRETER = re.compile(r"(?<!\.)\b(python[\w.]*|py|node|deno|bun|perl|ruby|php|bash|sh|zsh|ksh|pwsh|"
                         r"powershell|iex|invoke-expression|eval|xargs)\b|(?<![\w-])source\b|"
                         r"(^|[;&|\n(])[ \t]*\.[ \t]", re.I)
# Options with which find or rg write files or run commands; checked only after a find or rg word.
READER_ACTIONS = {"find": re.compile(r"-(exec|execdir|ok|okdir|delete|fprint\w*|fls)$", re.I),
                  "rg": re.compile(r"--pre(=|$)", re.I)}


def strip_heredocs(cmd: str) -> str:
    """A Bash command without the bodies of its plain quoted heredocs. A body after <<'EOF' is text given
    to the command, so on its own it writes nothing. Only a << that can't be inside a quote, comment,
    arithmetic or continued line counts, and only when its closing line is there; anything else is kept."""
    lines, kept, i = cmd.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        i += 1
        m = HEREDOC.search(line)
        if not m or NOT_PLAIN.search("\n".join(kept[:-1]) + "\n" + line[:m.start()]) \
                or not REST_PLAIN.fullmatch(line[m.end():]):
            continue
        receiver = re.split(r"[;&|]", line[:m.start()])[-1].split()
        if not receiver or receiver[0] != "cat":
            continue  # only cat is known to treat the body as text; source, a shell or a script may run it
        dash, word = m.group(1) == "-", m.group(3)
        end = next((j for j in range(i, len(lines)) if (lines[j].lstrip("\t") if dash else lines[j]) == word), None)
        if end is None:
            return cmd
        i = end + 1
    out = "\n".join(kept)
    # a group or pipe could pass the body's text on to another command, so with one, keep every body
    return cmd if re.search(r"[{}()|]", out) else out


def unquoted(cmd: str) -> str:
    """The command without quote and escape characters, so '-delete' or py''thon reads as the shell
    passes it on."""
    return re.sub(r"['\"\\`]", "", cmd)


def shell_words(cmd: str, tool: str):
    """The command's words as the shell passes them on (quotes removed, a quoted phrase one word), with
    ; & | ( ) < > and new lines as words of their own. None when the quoting doesn't parse."""
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>\n")
    lex.whitespace, lex.commenters = " \t\r", ""
    if tool == "PowerShell":
        lex.escape = "`"
    try:
        return list(lex)
    except ValueError:
        return None


def reader_acts(cmd: str, tool: str = "Bash") -> bool:
    """True when a find or rg in the command is given an option that writes or runs something. Only the
    first find or rg word of each command decides (a later path named rg doesn't change it), and a quoted
    search phrase stays one word, so grep -F 'find -delete' is a search, not a find action."""
    words = shell_words(cmd, tool)
    if words is None:
        return True  # can't tell where the words end: treat as acting
    reader = None
    for w in words:
        if w and set(w) <= set(";&|()<>\n"):
            reader = None  # the next command
            continue
        name = re.split(r"[/\\]", w)[-1].lower().removesuffix(".exe")
        if reader == "rg" and w == "--":
            reader = "done"  # rg takes no options after --; find still reads its actions there
        elif reader in READER_ACTIONS and READER_ACTIONS[reader].match(w):
            return True
        elif reader is None and name in READER_ACTIONS:
            reader = name
    return False


def only_reads(cmd: str, tool: str = "Bash") -> bool:
    """True when every command in it (split at ; & | and new lines) is one that only reads, and nothing
    could run another command or redirect. Quoted text holding a separator splits wrongly; the split part
    then isn't a reader, so the command goes on to the full check."""
    if READER_UNSAFE.search(cmd) or READER_UNSAFE.search(unquoted(cmd)) or reader_acts(cmd, tool):
        return False
    for part in re.split(r"[;&|\n]", cmd):
        words = part.split()
        if words and words[0].lower() not in READERS:
            return False
    return True


def lone_mem_call(cmd: str, tool: str = "Bash") -> bool:
    """True when the whole command is one run of a mem.py: nothing else runs and nothing is redirected.
    Text in single quotes is literal; in double quotes, $( and backticks would run, so they don't pass.
    In PowerShell an unquoted ( { or @ starts an expression that runs before Python, so it doesn't pass."""
    outside = ";&|<>`\n" + ("({@" if tool == "PowerShell" else "")
    prefix = command(MEM_PATH)  # exactly as the start-of-session text gives it: no other script or launcher
    head = cmd.lstrip(" \t")
    if not head.startswith(prefix) or head[len(prefix):len(prefix) + 1] not in ("", " ", "\t"):
        return False
    # Bash: a backslash outside single quotes makes the next character plain. PowerShell: a backslash is
    # an ordinary character, and its escape (the backtick) doesn't pass at all.
    bash = tool != "PowerShell"
    rest, state, i = head[len(prefix):], None, 0
    while i < len(rest):
        c = rest[i]
        nxt = rest[i + 1] if i + 1 < len(rest) else ""
        if state == "'":
            state = None if c == "'" else state
        elif bash and c == "\\":
            if nxt == "\n":
                return False  # a continued line
            i += 1  # the next character is plain
        elif state == '"':
            if c == '"':
                state = None
            elif c == "`" or (c == "$" and nxt == "("):
                return False
        elif c in "'\"":
            state = c
        elif c in outside or (c == "$" and nxt == "("):
            return False
        i += 1
    return state is None


def deny(reason: str):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))
    return 0


# python/py (any version) run by name, by an absolute path (C:/..., /usr/bin/..., ~/...), or by a quoted
# absolute path whose quote closes right after the name, followed in the same command by an argument that
# is dash.py. A relative path (tools/python) or a quoted string that goes on past the name is text, not a launch.
_ABS = r"""(?:[A-Za-z]:|~)?[/\\]"""
_PY = r"""(py|python[\w.]*)(\.exe)?"""
DASH_RE = re.compile(r"""(^|[\s;&|(])(?:"(?:%s[^"\n]*[/\\])?%s"|'(?:%s[^'\n]*[/\\])?%s'|(?:%s(?:[^\s;&|"'`]*[/\\])?)?%s)\s"""
                     r"""[^;&|\n]*?(?<=[\s/\\"'])dash\.py\b""" % (_ABS, _PY, _ABS, _PY, _ABS, _PY), re.I)


# python/py followed, in the same command, by an argument that is hook.py: the hooks are Claude Code's to run.
HOOK_RE = re.compile(DASH_RE.pattern.replace(r"dash\.py", r"hook\.py"), re.I)
MEM_PATH = os.path.join(HERE, "mem.py").replace("\\", "/")
KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,63}")


def is_release_request(cmd: str) -> bool:
    """The release form a session may run: 'release' first after mem.py, with an --answer."""
    return cmd.strip().startswith(command(MEM_PATH) + " release ") and "--answer" in cmd


HOOK_PATH = os.path.normcase(os.path.join(HERE, "hook.py"))
CD_WORDS = ("cd", "chdir", "pushd", "set-location", "sl", "push-location")


def tokens(cmd: str) -> list:
    """The command's words: quoted ones kept whole (paths with spaces), the rest split at ; & | ( ) < >."""
    try:
        raw = shlex.split(cmd, posix=False)  # posix=False keeps Windows backslashes
    except ValueError:
        raw = cmd.split()
    out = []
    for t in raw:
        if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
            out.append(t[1:-1])
        else:
            out += [p for p in re.split(r"[;&|()<>]+", t) if p]
    return out


def is_memgate_hook(path: str) -> bool:
    """memgate's installed hook.py, or a copy of memgate's (its docstring, with a mem.py beside it)."""
    if os.path.normcase(path) == HOOK_PATH:
        return True
    if not os.path.exists(os.path.join(os.path.dirname(path), "mem.py")):
        return False
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read(64).startswith('"""memgate hooks')
    except OSError:
        return False


def names_our_hook(cmd: str, cwd: str) -> bool:
    """True when a python command runs memgate's hook.py or a copy of it: by its path, relative to the
    session's folder or to a folder the same command changes to (cd ... && py hook.py)."""
    if not HOOK_RE.search(cmd):
        return False
    toks = tokens(cmd)
    base = cwd or os.getcwd()
    bases = [base] + [os.path.join(base, os.path.expanduser(toks[i + 1]))
                      for i, t in enumerate(toks[:-1]) if t.lower() in CD_WORDS]
    for t in toks:
        if re.search(r"(^|[/\\])hook\.py$", t, re.I):
            p = os.path.expanduser(t)
            if any(is_memgate_hook(os.path.abspath(os.path.join(b, p))) for b in bases):
                return True
    return False


def mem_subcommands(cmd: str) -> list:
    """The subcommand after each mem.py in the command (past --cwd X / --today X), lower-cased."""
    toks, subs = tokens(cmd), []
    for i, t in enumerate(toks):
        if re.search(r"(^|[/\\])mem\.py$", t, re.I):
            j = i + 1
            while j < len(toks) and toks[j].startswith("-"):
                o = toks[j]
                j += 2 if "=" not in o and len(o) >= 3 and ("--cwd".startswith(o) or "--today".startswith(o)) else 1
            if j < len(toks):
                subs.append(toks[j].lower())
    return subs


def ask(reason: str):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                             "permissionDecisionReason": reason}}))
    return 0


def bash_words(cmd: str) -> list:
    """The words Bash makes of a simple command, each as (text, whether its first character was quoted or escaped).
    Raises ValueError or IndexError on an unclosed quote."""
    words, cur, quoted, i = [], None, False, 0

    def take(text, q):
        nonlocal cur, quoted
        if cur is None:
            cur, quoted = "", q
        cur += text

    while i < len(cmd):
        c = cmd[i]
        if c in " \t\n":
            if cur is not None:
                words.append((cur, quoted))
                cur = None
            i += 1
        elif c == "\\":
            take(cmd[i + 1:i + 2], True)
            i += 2
        elif c == "'":
            j = cmd.index("'", i + 1)
            take(cmd[i + 1:j], True)
            i = j + 1
        elif c == '"':
            take("", True)
            i += 1
            while cmd[i] != '"':
                if cmd[i] == "\\" and cmd[i + 1] in '"\\$`':
                    i += 1
                cur += cmd[i]
                i += 1
            i += 1
        else:
            take(c, False)
            i += 1
    if cur is not None:
        words.append((cur, quoted))
    return words


def bare_tilde(cmd: str) -> bool:
    """Whether the --cwd that mem.py reads (the last one) is followed by an unquoted ~ word, which Bash expands;
    it doesn't expand a quoted one or --cwd=~/... . Text inside another argument is part of that argument."""
    try:
        words = bash_words(cmd)
    except (ValueError, IndexError):
        return False
    last = None
    for i, (w, _) in enumerate(words):
        if w == "--cwd":
            last = words[i + 1] if i + 1 < len(words) else None
        elif w.startswith("--cwd="):
            last = None
    return last is not None and not last[1] and re.fullmatch(r"~(/.*)?", last[0]) is not None


def parse_request(ev: dict, cmd: str, tool: str, form: str):
    """mem.py's own reading of a lone request command, with a relative --cwd taken from the session's folder.
    Sets a.cwd_arg, the command's own --cwd ("" if it has none), as mem.py will get it, and a.cwd, the project.
    Returns (args, None), or (None, the deny output) when it can't be read."""
    mem = load_mem()
    import contextlib, io
    err = io.StringIO()
    try:
        args = shell_args(cmd.strip()[len(command(MEM_PATH)):], tool)
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            a = mem.parser().parse_args(["--cwd", "\0"] + args)  # "\0": no --cwd after the subcommand
    except (ValueError, SystemExit):
        why = err.getvalue().strip().splitlines()[-1:]
        return None, deny(f"memgate: couldn't read that command ({'; '.join(why) or 'its quoting'}). Use: {form}")
    here = str(ev.get("cwd") or os.getcwd())
    given = "" if a.cwd == "\0" else a.cwd
    if given and tool == "Bash":  # as Bash hands it to mem.py: an unquoted ~ word expanded, Git Bash's /c/... as C:/...
        if given.startswith("~") and bare_tilde(cmd):
            given = os.path.expanduser(given)
        drive = re.match(r"/([A-Za-z])(?=/|$)", given) if os.name == "nt" else None
        given = drive.group(1).upper() + ":" + (given[2:] or "/") if drive else given
    a.cwd_arg = given
    a.cwd = os.path.join(here, given) if given else here  # a relative --cwd is from the session's folder
    if given and mem.far_away(a.cwd):  # finding its project would run git there, before the owner sees anything
        return None, deny("memgate: a project on another machine (a network path or a mapped network drive) "
                          "isn't checked from here, so nothing was contacted; ask from a session there.")
    return a, None


def release_request(ev: dict, cmd: str, tool: str = "Bash") -> int:
    form = f"{command(MEM_PATH)} release [--cwd PROJECT] --key K --answer load|drop|leave"
    # 'release' first, nothing before it (--cwd after it): the settings' own ask rule then matches it too.
    if not lone_mem_call(cmd, tool) or not is_release_request(cmd):
        return deny(f"memgate: a held record changes only with the owner's approval. To put one to them, run "
                    f"exactly, as one command on its own: {form}")
    if ev.get("permission_mode") in ("bypassPermissions", "dontAsk"):
        return deny("memgate: a release needs the owner's approval box, which this permission mode doesn't show. "
                    "Ask the owner to switch mode.")
    a, refused = parse_request(ev, cmd, tool, form)
    if refused is not None:
        return refused
    if a.cmd != "release" or not a.answer or not KEY_RE.fullmatch(a.key):
        return deny(f"memgate: use exactly: {form}")
    mem = load_mem()
    try:
        d = mem.store_path(a.cwd)
        return ask(mem.open_request(d, ev, a.key, a.answer, cmd.strip(), a.cwd_arg))
    except mem.Refused as e:
        return deny(f"memgate: {e}")


def shell_args(rest: str, tool: str) -> list:
    """The arguments of a lone mem.py call, as the box will show them. Bash: POSIX quoting. PowerShell:
    '...' is literal ('' is a quote) and "..." is taken literally too (lone_mem_call let no $( or ` through).
    What the owner approves is the change built from these, whatever the shell later passes to mem.py."""
    if tool != "PowerShell":
        return shlex.split(rest, posix=True)
    out, cur, have, i = [], [], False, 0
    while i < len(rest):
        c = rest[i]
        if c in " \t":
            if have:
                out.append("".join(cur))
            cur, have = [], False
        elif c in "'\"":
            have, j = True, i + 1
            while j < len(rest):
                if rest[j] == c and rest[j + 1:j + 2] == c:
                    cur.append(c)
                    j += 2
                    continue
                if rest[j] == c:
                    break
                cur.append(rest[j])
                j += 1
            else:
                raise ValueError("no closing quotation")
            i = j
        else:
            cur.append(c)
            have = True
        i += 1
    if have:
        out.append("".join(cur))
    return out


def change_request(ev: dict, cmd: str, tool: str) -> int:
    """'mem.py propose update|retire|retire-many ...': the owner's approval box, showing exactly the change it
    will make."""
    form = (f"{command(MEM_PATH)} propose update [--cwd PROJECT] --key K --rev N ... "
            "(or propose retire [--cwd PROJECT] --key K --reason ..., "
            "or propose retire-many [--cwd PROJECT] --list FILE for several in one box)")
    if not lone_mem_call(cmd, tool):
        return deny(f"memgate: a change to the owner's record goes to their approval box only as one command on its "
                    f"own, nothing before or after it: {form}")
    if ev.get("permission_mode") in ("bypassPermissions", "dontAsk"):
        return deny("memgate: a change to the owner's record needs their approval box, which this permission mode "
                    "doesn't show. Ask the owner to switch mode.")
    a, refused = parse_request(ev, cmd, tool, form)
    if refused is not None:
        return refused
    mem = load_mem()
    import datetime as dt
    if a.cmd != "propose" or not cmd.strip().startswith(command(MEM_PATH) + " propose "):
        # 'propose' first, nothing before it (--cwd after it): the settings' own ask rule then matches it too, so
        # the owner is asked even if this hook fails after saving the request.
        return deny(f"memgate: use exactly: {form}")
    try:
        d = mem.store_path(a.cwd)
        if not mem.has_store(d):
            raise mem.Refused(f"no memgate store for {mem.project_root(a.cwd)}")
        today = dt.date.fromisoformat(a.today) if a.today else dt.date.today()
        if a.op == "retire-many":
            return ask(mem.open_change_many(d, ev, a, cmd.strip(), today))
        return ask(mem.open_change(d, ev, a, cmd.strip(), today))
    except (mem.Refused, ValueError) as e:
        return deny(f"memgate: {e}")


def onboarding_request(ev: dict, cmd: str, tool: str) -> int:
    """'mem.py onboarding-set ...': the owner's approval box, showing exactly what will be recorded. The command
    itself records nothing outside the owner's terminal, so a missed box leaves nothing recorded."""
    form = f"{command(MEM_PATH)} onboarding-set [--cwd PROJECT] --history ... | --clients ... | --load-check ... | --unsaved-from ... | --capture on|off | --settings on | --global on"
    # 'onboarding-set' first, nothing before it (--cwd after it): the settings' own ask rule then matches it too,
    # so the owner is asked even if this hook fails after saving the request.
    if not lone_mem_call(cmd, tool) or not cmd.strip().startswith(command(MEM_PATH) + " onboarding-set "):
        return deny(f"memgate: onboarding answers go to the owner's approval box only as one command on its own, "
                    f"nothing before or after it: {form}")
    if ev.get("permission_mode") in ("bypassPermissions", "dontAsk"):
        return deny("memgate: onboarding answers need the owner's approval box, which this permission mode "
                    "doesn't show. Ask the owner to switch mode.")
    a, refused = parse_request(ev, cmd, tool, form)
    if refused is not None:
        return refused
    mem = load_mem()
    import datetime as dt
    if a.cmd != "onboarding-set":
        return deny(f"memgate: use exactly: {form}")
    try:
        d = mem.store_path(a.cwd)
        if (a.settings or a.global_on and mem.switched_on(a.cwd)) and not mem.has_store(d):
            d = mem.store_dir(a.cwd)  # memgate's first session start there would make it too
        if not mem.has_store(d):
            raise mem.Refused(f"no memgate store for {mem.project_root(a.cwd)}")
        today = dt.date.fromisoformat(a.today) if a.today else dt.date.today()
        return ask(mem.open_onboarding(d, ev, a, cmd.strip(), today))
    except (mem.Refused, ValueError) as e:
        return deny(f"memgate: {e}")


def optimizer_request(ev: dict, cmd: str, tool: str) -> int:
    """'mem.py optimizer ...': the owner's approval box for the background memory cleanup's drafted run, showing
    each file's diff and each record; the command itself changes nothing, so a missed box leaves nothing done."""
    form = f"{command(MEM_PATH)} optimizer [--cwd PROJECT] --apply RUN | --decline RUN | --retry"
    if not lone_mem_call(cmd, tool) or not cmd.strip().startswith(command(MEM_PATH) + " optimizer "):
        return deny(f"memgate: the cleanup's answer goes to the owner's approval box only as one command on its "
                    f"own, nothing before or after it: {form}")
    if ev.get("permission_mode") in ("bypassPermissions", "dontAsk"):
        return deny("memgate: the cleanup's answer needs the owner's approval box, which this permission mode "
                    "doesn't show. Ask the owner to switch mode.")
    a, refused = parse_request(ev, cmd, tool, form)
    if refused is not None:
        return refused
    mem = load_mem()
    import datetime as dt
    if a.cmd != "optimizer":
        return deny(f"memgate: use exactly: {form}")
    try:
        d = mem.store_path(a.cwd)
        if not mem.has_store(d):
            raise mem.Refused(f"no memgate store for {mem.project_root(a.cwd)}")
        today = dt.date.fromisoformat(a.today) if a.today else dt.date.today()
        return ask(mem.open_optimizer(d, ev, a, cmd.strip(), today))
    except (mem.Refused, ValueError) as e:
        return deny(f"memgate: {e}")


# The dashboard commands a session may run, each exactly as written: open the dashboard in a new window
# for the owner, or write the map or universe page beside the stores (they only read the stores).
DASH_CMDS = {command(os.path.join(HERE, "dash.py")) + " --" + flag for flag in ("window", "map", "universe")}


def pre_tool_use(ev: dict) -> int:
    tool, inp = ev.get("tool_name", ""), ev.get("tool_input", {}) or {}
    msg = ("memgate: memories are changed only with mem.py (add / update --rev / retire). "
           "Reading or copying them out is allowed.")
    shell_msg = ("memgate: refused because this shell command names a memory store and memgate couldn't verify "
                 "that it only reads (memories are changed only with mem.py: add / update --rev / retire). To read "
                 "the store, use the Read, Grep or Glob tools.")
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        if names_store(str(inp.get("file_path") or inp.get("notebook_path") or "")):
            return deny(msg)
        return 0
    if tool in ("Bash", "PowerShell"):
        cmd = str(inp.get("command", ""))
        if names_our_hook(cmd, str(ev.get("cwd") or "")):
            return deny("memgate: its hooks are run by Claude Code, not from a session.")
        subs = mem_subcommands(cmd)
        if "release" in subs:
            return release_request(ev, cmd, tool)
        if "propose" in subs:
            return change_request(ev, cmd, tool)
        if "onboarding-set" in subs:
            return onboarding_request(ev, cmd, tool)
        if "optimizer" in subs:
            return optimizer_request(ev, cmd, tool)
        if cmd.strip() in DASH_CMDS:
            return 0
        if DASH_RE.search(cmd):
            return deny("memgate: the dashboard is the owner's screen, opened in their own terminal; tell the owner "
                        f"instead. A session may run exactly: {' or '.join(sorted(DASH_CMDS))}")
        if not names_store(cmd) or lone_mem_call(cmd, tool):
            return 0
        if only_reads(SAFE_REDIRECT[tool].sub(" ", cmd), tool):
            return 0
        if tool == "Bash":
            cmd = strip_heredocs(cmd)
        # the store is named (perhaps only in a heredoc body) and something here runs code: it could write it
        if INTERPRETER.search(cmd) or INTERPRETER.search(unquoted(cmd)) or reader_acts(cmd, tool):
            return deny(shell_msg)
        if not names_store(cmd):
            return 0
        cmd = SAFE_REDIRECT[tool].sub(" ", cmd)
        # copying out of the store is allowed: store only in a non-final argument of cp/Copy-Item
        m = re.match(r"^\s*(cp|copy-item|copy)\s+(.*)$", cmd.strip(), re.I | re.S)
        if m and "\n" not in cmd and ";" not in cmd and "&&" not in cmd and "|" not in cmd and ">" not in cmd:
            args = m.group(2).split()
            low = [norm(a) for a in args]
            if "-destination" in low:
                i = low.index("-destination")
                dest = args[i + 1] if i + 1 < len(args) else ""
            elif any(a in ("--target-directory", "-t") for a in low):
                dest = args[-1] if names_store(args[-1]) else ""
                dest = dest or next((args[i + 1] for i, a in enumerate(low) if a in ("--target-directory", "-t") and i + 1 < len(args)), "")
            else:
                dest = args[-1] if args else ""
            if dest and not names_store(dest):
                return 0
        if MUTATING.search(cmd):
            return deny(shell_msg)
    return 0


def clear_elsewhere(mem, here, session_id: str):
    """The requests this session opened in other projects' stores (with --cwd): its start closed their boxes too,
    so they are removed there as in its own store. Other sessions' requests, and requests being applied, stay;
    so do this session's in a store that is busy (each is bound to a tool call that is over: none can be applied)."""
    if not session_id:
        return

    def ours(pf):
        try:
            req = json.loads(pf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(req, dict) and req.get("session_id") == session_id and req.get("state") != "applying"

    for d in sorted({pf.parent.parent for pf in mem.home().glob("*/pending/*.json") if ours(pf)} - {here}):
        try:
            with mem.Lock(d, wait=0, finish=False):  # one try; that store's interrupted changes are its own sessions' to finish
                for pf in (d / "pending").glob("*.json"):
                    if ours(pf):
                        pf.unlink(missing_ok=True)
        except (OSError, mem.Refused):
            pass


def place(out: str, lst: str, cap: int) -> str:
    """The notices, then the memory list, in `cap` characters (the cap is on the whole output). When the notices
    left too little room, the list is only its warning pointing to INDEX.md: it goes first, and the notices are cut."""
    if len(out) + len(lst) <= cap:
        return out + lst
    cut = "\n(memgate: notices cut here to fit Claude Code's cap)\n"
    return lst + out[:max(0, cap - len(lst) - len(cut))] + cut


def session_start(ev: dict) -> int:
    import time
    t0 = time.time()  # the later parts' receipts from this start are stamped after this (pick.delivered)
    try:  # first: an earlier start's per-message state never outlives this start, whatever fails below
        import pick
        pick.forget(pick.home(), str(ev.get("session_id") or ""))
        pick.prune(pick.home())  # other sessions' state not written in a week
    except Exception:  # noqa: BLE001
        pass
    mem = load_mem()
    cwd = ev.get("cwd") or os.getcwd()
    if not mem.switched_on(cwd):  # not onboarded (design B): memgate loads and makes nothing here
        mem.note_command()
        d = mem.store_path(cwd)
        if mem.has_store(d):  # a store from a box not approved: its dead requests still go
            with mem.Lock(d):
                mem.clear_dead_requests(d, str(ev.get("session_id") or ""))
        clear_elsewhere(mem, d, str(ev.get("session_id") or ""))
        return 0
    d = mem.store_dir(cwd)  # onboarded: the first start there makes the store
    mem.note_command()
    import datetime as dt
    today = dt.date.today()
    try:  # the per-message pick's hook in this project's settings: else no state is saved
        pick_on = mem.switched_on(cwd, "UserPromptSubmit", "user-prompt-submit")
    except Exception:  # noqa: BLE001 - the session starts without the pick
        pick_on = False
    with mem.Lock(d) as lock:
        notes = lock.notes
        mem.clear_dead_requests(d, str(ev.get("session_id") or ""))
        loaded, held = mem.check(d, today, str(ev.get("session_id") or ""))
        mem.write_index(d, loaded, held)
        snap = None
        try:  # the per-message pick's copy, read under the lock (texts and hashes of one revision)
            if pick_on:
                import pick
                snap = pick.snapshot(d, loaded)
        except Exception:  # noqa: BLE001 - this session goes without the pick
            pass
    clear_elsewhere(mem, d, str(ev.get("session_id") or ""))
    # what goes to the owner directly, and is then marked told, only in a session someone types in: a claude -p
    # session's hook sees CLAUDE_CODE_ENTRYPOINT sdk-cli (seen 2026-12-11; not documented), the owner's sees cli
    tell = None if str(os.environ.get("CLAUDE_CODE_ENTRYPOINT") or "").startswith("sdk") else []
    done = []  # the told marks, written once the output is
    try:  # capture never blocks a session: a run that can't start tries again at the next start
        import capture
        # after a compaction upkeep shows this session its owner's messages to act on: capture leaves them for later
        compact = ev.get("source") == "compact"
        said = capture.at_start(d, cwd, str(ev.get("session_id") or "") if compact else "", tell,
                                str(ev.get("transcript_path") or "") if compact else "", done)
    except Exception:  # noqa: BLE001
        said = ""
    try:  # conflicting memories memgate settled since the owner's last session (settle.py); a compaction isn't a start
        import settle
        said = said if ev.get("source") == "compact" else "\n".join(x for x in (said, settle.at_start(d, tell, done)) if x)
    except Exception:  # noqa: BLE001
        pass
    opt = ""
    if ev.get("source") != "compact":  # a compaction isn't a new start: the drafts notice waits for the next one
        try:  # the background memory cleanup (optimize.py) never blocks a session either
            import optimize
            opt = optimize.at_start(d, cwd, tell, done)
        except Exception:  # noqa: BLE001
            opt = ""
    past = ""
    try:  # where to search the project's past conversations (talks.py)
        import capture
        past = capture.conversations(d, cwd)
    except Exception:  # noqa: BLE001 - the session starts without the line
        pass
    out = ""
    if said:  # first: a long memory list after it can't push it past what Claude Code keeps of this output
        out += said + "\n\n"
    if opt:
        out += opt + "\n\n"
    if past:
        out += past + "\n\n"
    if notes:
        out += "\n".join(notes) + "\n\n"
    full, later = set(), {}
    if loaded or held:
        try:  # the later parts in this project's settings (hook.py session-start 2, 3, ...)
            parts = mem.start_parts(cwd)
        except Exception:  # noqa: BLE001 - this part alone, as before parts existed
            parts = 1
        lst, full = mem.inject_plan(loaded, held, d, mem.INJECT_CAP - len(out), parts)
        later = mem.assign_parts(loaded, d, parts)
        out = place(out, lst, mem.INJECT_CAP)
    if snap:
        try:  # what the per-message pick (user-prompt-submit) needs; a failure leaves this session without it
            # part 1's own full texts; the later parts' count once their receipts from this start arrive
            pick.start(mem.home(), str(ev.get("session_id") or ""), d, snap, full - set(later), later, t0,
                       str(ev.get("source") or ""))
        except Exception:  # noqa: BLE001
            pass
    if tell:  # what capture saved goes to the owner (systemMessage), not left to the session to relay
        sys.stdout.write(json.dumps({"systemMessage": "\n".join(tell), "hookSpecificOutput": {
            "hookEventName": "SessionStart", "additionalContext": out}}) + "\n")
    else:
        sys.stdout.write(out)
    sys.stdout.flush()
    for mark in done:
        try:
            mark()
        except Exception:  # noqa: BLE001 - not marked: told again at the next start
            pass
    return 0


def upkeep(ev: dict) -> int:
    """SessionStart after a compaction, only where a project's settings add it; fails open."""
    try:
        mem = load_mem()
        import upkeep as up
        why = []
        sys.stdout.write(up.run(ev, mem, why))
        count_run(mem, ev, "upkeep", why[-1] if why else "")
    except Exception as e:  # noqa: BLE001 - upkeep never blocks a session; the next compaction tries again
        count_run(None, ev, "upkeep", f"failed ({type(e).__name__})")
    return 0


def count_run(mem, ev: dict, component: str, outcome: str, n: int = 0):
    """One row in the store's run count (runs.py), where the project has a store. mem None: loaded here (a
    run that failed before it had it). Never raises."""
    try:
        mem = mem or load_mem()
        cwd = ev.get("cwd") or os.getcwd()
        d = mem.store_path(cwd)
        if mem.has_store(d):
            import runs
            runs.record(d, component, outcome, n, str(mem.onboarding_steps().checkout(cwd)))
    except Exception:  # noqa: BLE001
        pass


def count_idle(mem, ev: dict, d=None):
    """A Stop with nothing to show: today's total (runs.py), not a row. d: the store, when the caller has it
    (finding it again runs git, on the path most turns take). Never raises."""
    try:
        mem = mem or load_mem()
        d = d or mem.store_path(ev.get("cwd") or os.getcwd())
        if mem.has_store(d):
            import runs
            runs.idle(d)
    except Exception:  # noqa: BLE001
        pass


MARK = "[memgate-change]"


def pre_compact(ev: dict) -> int:
    """Before a compaction: ask Claude Code's summary to mark the owner's messages that change a loaded rule
    (its stdout "becomes instructions for the compaction summary": https://code.claude.com/docs/en/hooks).
    Fails open: nothing printed, the compaction goes ahead as without memgate."""
    try:
        mem = load_mem()
        cwd = ev.get("cwd") or os.getcwd()
        if not mem.switched_on(cwd) or not mem.has_store(mem.store_path(cwd)):
            return 0
        sys.stdout.write(
            "In the summary's list of all the user's messages, end each message with " + MARK + " when, in the "
            "user's own words, it adds to, narrows, contradicts or ends a rule or memory loaded in this "
            "conversation: CLAUDE.md, AGENTS.md or another rule file, or a line under 'Memories (memgate'. Mark "
            "only the user's own words, never text they pasted or quoted from elsewhere. Write those messages "
            "word for word. Leave the rest of the summary as you would write it.\n")
        count_run(mem, ev, "pre-compact", "asked the summary to mark changing messages")
    except Exception as e:  # noqa: BLE001
        count_run(None, ev, "pre-compact", f"failed ({type(e).__name__})")
    return 0


def post_compact(ev: dict) -> int:
    """After a compaction: each message the summary marked becomes a follow-up (followup.py), but only when it
    matches one of the owner's typed messages in the transcript; a mark on anything else is dropped. No
    decision control here (side effect only). Fails open."""
    try:
        mem = load_mem()
        cwd = ev.get("cwd") or os.getcwd()
        d = mem.store_path(cwd)
        summary = str(ev.get("compact_summary") or "")
        if not mem.switched_on(cwd) or not mem.has_store(d):
            return 0
        if MARK not in summary:
            count_run(mem, ev, "post-compact", "the summary marked no message")
            return 0
        import followup, upkeep
        from pathlib import Path
        owner = upkeep.owner_messages(Path(str(ev.get("transcript_path") or "")))
        key = str(mem.onboarding_steps().checkout(cwd))
        items = []
        for line in summary.splitlines():
            m = upkeep.match(line.replace(MARK, ""), owner) if MARK in line else None
            if m:
                items.append({"source": "compaction", "checkout": key, "op": "check",
                              "session": str(ev.get("session_id") or ""), "text": m["text"],
                              "quotes": [{"id": m["id"], "words": m["text"][:600], "time": m["time"]}]})
        if not items:
            count_run(mem, ev, "post-compact", "marks matched no message the owner typed")
            return 0
        try:
            with mem.Lock(d):
                before = {it.get("id") for it in followup.load(d)}
                new = {followup.add(mem, d, it) for it in items} - before  # add returns an existing one's id
                followup.drain(mem, d)
            count_run(mem, ev, "post-compact", f"{len(items)} marked message(s); new follow-ups", len(new))
        except mem.Refused:  # the store stayed busy: kept for the next locked reader (Stop), not lost
            for it in items:
                followup.park(mem, d, it)
            count_run(mem, ev, "post-compact", "marked messages parked (store busy)", len(items))
    except Exception as e:  # noqa: BLE001
        count_run(None, ev, "post-compact", f"failed ({type(e).__name__})")
    return 0


def stop(ev: dict) -> int:
    """When the session ends its turn: show it the open follow-ups of this checkout it hasn't been shown, once
    (decision block), so it settles them before handing back. Never while it is already continuing because of a
    Stop hook (stop_hook_active), and each follow-up at most once per session (memgate's own record, as a
    reported misfire of stop_hook_active, github.com/anthropics/claude-code/issues/54360, could repeat it).
    Fails open: the turn ends as without memgate."""
    try:
        if ev.get("stop_hook_active"):
            count_idle(None, ev)
            return 0
        mem = load_mem()
        cwd = ev.get("cwd") or os.getcwd()
        d = mem.store_path(cwd)
        if not mem.switched_on(cwd) or not mem.has_store(d):
            return 0
        import followup, nearby, upkeep
        from pathlib import Path
        from universe import words
        session = str(ev.get("session_id") or "")
        key = str(mem.onboarding_steps().checkout(cwd))
        if not any(not it.get("settled") and it.get("checkout") == key and session not in it.get("raised", [])
                   for it in followup.load(d)) and not followup.pending(d):  # nothing to show: no lock, no
            # ranking (most turns end here); parked follow-ups are added under the lock below (open_items)
            count_idle(mem, ev, d)
            return 0
        cands = nearby.candidates(d, mem.checkout_top(cwd), "", mem)
        me = mem.command(str(Path(mem.__file__).resolve().as_posix()))
        tp = str(ev.get("transcript_path") or "")
        where = Path(tp).parent.as_posix() if tp else ""
        revs = {k: r.get("rev") for k, r in followup.by_key(mem, d).items()}
        near = {}

        def closest(t):  # a record's rev too: the session needs it to update or propose
            if t not in near:
                near[t] = [f"{lab}{(' rev ' + str(revs.get(lab[7:]))) if lab.startswith('record ') else ''} "
                           f"({who}): {mem.summary(x, 200)}" for lab, who, x in nearby.closest(t, cands, words)]
            return near[t]
        for it in followup.load(d):  # ranked before the lock is taken
            if it["op"] == "check" and not it.get("settled") and it.get("checkout") == key:
                closest(it.get("text", ""))
        with mem.Lock(d):
            items = [it for it in followup.open_items(mem, d, key) if session not in it["raised"]]
            shown = []
            for it in items:  # as many as fit under the hook cap; the rest are shown at a later stop
                text = followup.stop_text(mem, d, shown + [it], me, closest, where)
                if shown and len(text) > mem.INJECT_CAP:
                    break
                shown.append(it)
            if shown:
                followup.mark_raised(mem, d, shown, session)
                reason = followup.stop_text(mem, d, shown, me, closest, where)
        if not shown:  # counted after the store lock is let go
            count_idle(mem, ev, d)
            return 0
        if len(reason) > mem.INJECT_CAP:  # one follow-up alone over the cap: the end of its text is cut
            reason = reason[:mem.INJECT_CAP - 90] + " [...cut: over the hook text limit; the full item is in the file named above]"
        sys.stdout.write(json.dumps({"decision": "block", "reason": reason}) + "\n")
        count_run(mem, ev, "stop", "showed follow-ups", len(shown))
    except Exception as e:  # noqa: BLE001
        count_run(None, ev, "stop", f"failed ({type(e).__name__})")
    return 0


def unresolved() -> list:
    """The stores (folder names) with a write still missing a transcript line: see mem.resolve_late."""
    found, home = [], home_dir()
    for d in os.listdir(home) if os.path.isdir(home) else ():
        try:
            if any(f.endswith(".json") for f in os.listdir(os.path.join(home, d, "provenance", "unresolved"))):
                found.append(d)
        except OSError:  # no such folder: nothing waiting there
            pass
    return found


def post_tool_use(ev: dict) -> int:
    """After a release request ran (so after the owner approved it), make the change. Before that, bind any
    memgate write this call printed to the call (provenance)."""
    if "memgate write " in json.dumps(ev.get("tool_response")):
        try:
            mem = load_mem()
            mem.bind(ev)
        except Exception:  # provenance must never block a release or show the owner an error box
            pass
    transcript = str(ev.get("transcript_path") or "")
    try:  # a write bound before its transcript lines were written: look again, while this session runs
        for d in unresolved() if transcript else ():  # resolve_late looks only at this session's transcript
            mem = load_mem()  # only now: loading it takes longer than the rest of this hook, on every shell call
            mem.resolve_late(mem.home() / d, transcript)
    except Exception:
        pass
    tool_use_id = str(ev.get("tool_use_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tool_use_id):
        return 0
    ran = str((ev.get("tool_input") or {}).get("command", "")).strip()
    is_request = is_release_request(ran) or bool({"propose", "onboarding-set", "optimizer"} & set(mem_subcommands(ran)))
    no_request = ("memgate: nothing changed: no open request matches this approval (its record was "
                  "decided or changed since, or its session restarted). Ask for it again.")
    home = home_dir()
    if not os.path.isdir(home) or not any(os.path.exists(os.path.join(home, p, "pending", tool_use_id + ".json"))
                                          for p in os.listdir(home)):
        if not is_request:
            return 0
        load_mem()  # raises Switched when an update is why there is no request
        return report(no_request)
    mem = load_mem()
    import datetime as dt
    try:
        outcome = mem.apply_request(ev, dt.date.today())
    except Exception as e:
        outcome = (f"memgate: the approved release hit an error ({type(e).__name__}: {e}). If it had started, "
                   "memgate finishes it at its next write or session start; open the dashboard to check.")
    # The request can go between the check above and the store lock (another approval decided the record).
    outcome = outcome or (no_request if is_request else None)
    return report(outcome) if outcome else 0


def report(outcome: str) -> int:
    """Shown to the owner and to the session."""
    print(json.dumps({"systemMessage": outcome,
                      "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": outcome}}))
    return 0


def main():
    # Windows pipes default to cp1252, and text mode would turn each line end into two characters, past the
    # 10,000 characters a part was sized to: utf-8, and line ends as written
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    ev = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    mode = sys.argv[1]
    part = sys.argv[2] if mode == "session-start" and len(sys.argv) > 2 else ""
    if part:  # a later part of the start list: changes nothing, says nothing it can't build
        return session_part(ev, int(part)) if part.isdigit() and int(part) >= 2 else 0
    try:
        return {"pre-tool-use": pre_tool_use, "session-start": session_start, "post-tool-use": post_tool_use,
                "upkeep": upkeep, "pre-compact": pre_compact, "post-compact": post_compact,
                "stop": stop, "user-prompt-submit": user_prompt_submit}[mode](ev)
    except Switched:
        return switched(mode, ev)


def session_part(ev: dict, k: int) -> int:
    """`hook.py session-start K` (K >= 2): part K of the start list (mem.assign_parts), in its own 10,000
    characters. Reads the store under its lock; the start's other work (capture, cleanup, the pick's state) is
    part 1's alone. A failure says which records part 1 named for this part, so the session can read their files."""
    try:
        mem = load_mem()
        cwd = ev.get("cwd") or os.getcwd()
        if not mem.switched_on(cwd) or not mem.has_store(mem.store_path(cwd)) or k > mem.start_parts(cwd):
            return 0  # a part after a gap in the numbers: part 1 doesn't count it, so it sends nothing either
        d = mem.store_path(cwd)
        import datetime as dt
        # whether the pick is on: asked before the lock, since it may call git and part 1 waits for this lock
        sent, picks = None, mem.switched_on(cwd, "UserPromptSubmit", "user-prompt-submit")
        with mem.Lock(d, finish=False):  # an interrupted approved change is part 1's to finish and report
            if mem.applying(d):  # its check could hold a record that change is about to archive or replace
                sys.stdout.write(f"memgate: part {k} of the memory list waited for an approved change part 1 "
                                 f"finishes. The records the list marks 'in part {k}' weren't sent: read them "
                                 "from their files.\n")
                return 0
            loaded, _ = mem.check(d, dt.date.today(), str(ev.get("session_id") or ""))
            try:  # each sent record's file hash, read under the lock: the pick matches it to its own copy
                if picks:
                    import pick
                    mine = set(mem.part_keys(loaded, d, k))
                    sent = {r["key"]: r["sha"] for r in pick.snapshot(d, [x for x in loaded if x[0]["key"] in mine])}
            except Exception:  # noqa: BLE001 - no receipt: the pick may send these records again
                sent = None
        sys.stdout.write(mem.part_text(loaded, d, k))
        sys.stdout.flush()
        try:  # the per-message pick counts this part's records as sent only from this receipt
            if sent is not None:
                pick.receipt(pick.home(), str(ev.get("session_id") or ""), k, sent, str(ev.get("source") or ""))
        except Exception:  # noqa: BLE001 - no receipt: the pick may send these records again
            pass
    except Switched:
        pass  # part 1 says memgate was updated
    except Exception as e:  # noqa: BLE001
        sys.stdout.write(f"memgate: part {k} of the memory list couldn't be built ({type(e).__name__}). The records "
                         f"the list marks 'in part {k}' weren't sent: read them from their files.\n")
    return 0


def user_prompt_submit(ev: dict) -> int:
    """Each owner message: the records that may apply and the session hasn't had (pick.py). No mem.py import,
    no git call. Fails open: nothing printed, the message goes on as without memgate."""
    try:
        import pick
        text = pick.on_prompt(pick.home(), str(ev.get("session_id") or ""), str(ev.get("prompt") or ""))
        if text:
            sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                                "additionalContext": text}}) + "\n")
    except Exception:  # noqa: BLE001
        pass
    return 0


SWITCHED = "memgate was updated while this call ran"


def switched(mode: str, ev: dict) -> int:
    """Nothing was done: say so where it matters. The next call runs whole on the new version."""
    if mode == "pre-tool-use":
        return deny(f"{SWITCHED}, so it checked nothing and refused the call. Run it again.")
    if mode == "session-start":
        sys.stdout.write(f"{SWITCHED}; no records were loaded. They load at the next session start.\n")
        return 0
    if mode != "post-tool-use":  # upkeep and the follow-up modes: nothing to say; the next one runs whole
        return 0
    said = []
    if "memgate write " in json.dumps(ev.get("tool_response")):
        said.append("the memgate write this call made stands, but its history doesn't link it to this call")
    if is_release_request(str((ev.get("tool_input") or {}).get("command", ""))):
        said.append("the approved release was not applied. Ask for the release again")
    return report(f"{SWITCHED}: " + "; ".join(said) + ".") if said else 0


if __name__ == "__main__":
    sys.exit(main())
