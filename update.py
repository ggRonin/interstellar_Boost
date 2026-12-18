"""Self-update from GitHub before a bot starts. Every module calls start() first thing, before its other imports.

Git clone: `git fetch`; if GitHub has new commits, fast-forward to them. ZIP copy (no .git): the VERSION file is
compared with GitHub's; if GitHub's is newer, the archive of the main branch is downloaded and unpacked over.
Then requirements.txt is installed again if it changed, and the same command runs again on the new code.

Settings live in the code (config.py, the top of Boost.py / Quest.py...), so the values you changed are carried
over: a top-level `NAME = value` that differs from the version you had keeps your value in the new file. The
file as it was is copied to backups/ first. In a git clone, if you edited the code itself in a file the update
changes, the update is skipped with a warning; your own commits are never touched either.
Data files (wallets, proxies, sessions...) are not in the repository, so they are never touched.

No internet / GitHub does not answer: the bot works on the version it has.
Switch off: AUTO_UPDATE = 0 in config.py, or --no-update for one run. Only the standard library is used here:
a new version may need packages that are not installed yet."""
import ast
import io
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from contextlib import contextmanager

REPO = "ggRonin/interstellar_Boost"
BRANCH = "main"
ROOT = os.path.dirname(os.path.abspath(__file__))
ENV_FLAG = "DACHAIN_BOT_UPDATED"
PROTECTED = {"accounts.txt", "wallet.txt", "boost.txt", "proxy.txt", "code.txt", "ref.txt", "token.txt"}


class Skip(Exception):
    """The update can not be applied; the message says why."""


def say(msg):
    print(f"[update] {msg}", flush=True)


def _path(name):
    return os.path.join(ROOT, *name.split("/"))


def _read(name):
    """Text of a project file with \\n line ends, or None."""
    try:
        with open(_path(name), encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _write(name, data):
    """Text or bytes, atomically."""
    path = _path(name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.update.tmp"
    with open(tmp, "wb") as f:
        f.write(data.encode("utf-8") if isinstance(data, str) else data)
    for i in range(25):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:      # Windows: open in an editor, antivirus
            if i == 24:
                raise
            time.sleep(0.2)


# ---------------------------------------------------------------- your settings in the new code

def _settings(text):
    """{NAME: value node} of the top-level `NAME = value` lines."""
    return {n.targets[0].id: n.value for n in ast.parse(text).body
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)}


def _is_literal(node):
    try:
        ast.literal_eval(node)
        return True
    except ValueError:
        return False


def _put(text, values):
    """`text` with the values of the given settings replaced: {NAME: source of the value}."""
    data = text.encode("utf-8")
    starts = [0]
    for line in data.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    spots = [(starts[n.lineno - 1] + n.col_offset, starts[n.end_lineno - 1] + n.end_col_offset, values[name])
             for name, n in _settings(text).items() if name in values]
    for a, b, src in sorted(spots, reverse=True):
        data = data[:a] + src.encode("utf-8") + data[b:]
    return data.decode("utf-8")


def carry(base, mine, new):
    """Your settings moved into the new code. base: the released text you started from, mine: your file.
    Returns (text, names kept, only_settings): only_settings is False when you changed more than values."""
    b, m, n = _settings(base), _settings(mine), _settings(new)
    changed = {k: ast.get_source_segment(mine, v) for k, v in m.items()
               if k in b and _is_literal(v) and ast.dump(v) != ast.dump(b[k])}
    only = ast.dump(ast.parse(_put(base, changed))) == ast.dump(ast.parse(mine))
    keep = {k: v for k, v in changed.items() if k in n}
    text = _put(new, keep)
    ast.parse(text)
    return text, sorted(keep), only


def _backup(names):
    folder = time.strftime("backups/update_%Y%m%d_%H%M%S")
    for name in names:
        dst = _path(f"{folder}/{name}")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(_path(name), dst)
    return folder


# ---------------------------------------------------------------- git clone

def _git(*args, timeout=60):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-C", ROOT, "-c", "core.quotepath=off", *args], capture_output=True,
                          timeout=timeout, env=env, stdin=subprocess.DEVNULL)


def _out(*args):
    r = _git(*args)
    if r.returncode:
        raise Skip(f"git {args[0]}: {r.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return r.stdout.decode("utf-8", "replace").replace("\r\n", "\n")


def _update_git():
    remote = f"origin/{BRANCH}"
    if _out("rev-parse", "--abbrev-ref", "HEAD").strip() != BRANCH:
        raise Skip(f"открыта не ветка {BRANCH}")
    _out("fetch", "-q", "origin", BRANCH)
    if not int(_out("rev-list", "--count", f"HEAD..{remote}")):
        return False
    if int(_out("rev-list", "--count", f"{remote}..HEAD")):
        raise Skip("на GitHub есть новая версия, но здесь свои коммиты: сделай git pull сам")
    incoming = set(_out("diff", "--name-only", "HEAD", remote).splitlines())
    both = sorted(incoming & set(_out("diff", "--name-only", "HEAD").splitlines()))
    merged, kept = {}, []
    for name in both:
        mine = _read(name)
        if mine is None or not name.endswith(".py"):
            raise Skip(f"на GitHub есть новая версия, но файл {name} изменён здесь: сделай git pull сам")
        try:
            text, names, only = carry(_out("show", f"HEAD:{name}"), mine, _out("show", f"{remote}:{name}"))
        except (SyntaxError, Skip) as e:
            raise Skip(f"не удалось перенести настройки {name}: {e}")
        if not only:
            raise Skip(f"на GitHub есть новая версия, но в {name} изменён сам код (не только настройки): "
                       f"сделай git pull сам")
        merged[name] = text
        kept += [f"{name}: {k}" for k in names]
    folder = _backup(both) if both else None
    try:
        if both:
            _out("checkout", "-q", "HEAD", "--", *both)
        _out("merge", "-q", "--ff-only", remote)
    except BaseException:
        for name in both:            # as it was
            shutil.copy2(_path(f"{folder}/{name}"), _path(name))
        raise
    for name, text in merged.items():
        _write(name, text)
    _report(kept, folder)
    return True


# ---------------------------------------------------------------- ZIP copy

def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "self-update"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _vtuple(v):
    return tuple(int("".join(ch for ch in p if ch.isdigit()) or 0) for p in v.strip().lstrip("v").split("."))


def _archive(ref):
    """{path: bytes} of the repository at a commit."""
    out = {}
    with zipfile.ZipFile(io.BytesIO(_get(f"https://codeload.github.com/{REPO}/zip/{ref}", timeout=120))) as z:
        for info in z.infolist():
            name = info.filename.partition("/")[2]
            if name and not info.is_dir() and ".." not in name.split("/") and name.lower() not in PROTECTED:
                out[name] = z.read(info)
    return out


def _released(version):
    """The repository at the commit that set VERSION to `version`, or None."""
    for c in json.loads(_get(f"https://api.github.com/repos/{REPO}/commits?sha={BRANCH}&path=VERSION&per_page=100")):
        raw = _get(f"https://raw.githubusercontent.com/{REPO}/{c['sha']}/VERSION")
        if raw.decode("utf-8", "replace").strip() == version:
            return _archive(c["sha"])
    return None


def _text(data):
    return data.decode("utf-8").replace("\r\n", "\n")


def _update_zip():
    local = version()
    remote = _get(f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/VERSION").decode("utf-8", "replace").strip()
    if _vtuple(remote) <= _vtuple(local):
        return False
    say(f"на GitHub версия {remote} (здесь {local}) — скачиваю")
    new, base = _archive(f"refs/heads/{BRANCH}"), _released(local)
    if base is None:
        raise Skip(f"версия {local} не найдена на GitHub, настройки не перенести: скачай архив заново сам")
    files, kept, touched = {}, [], []
    for name, data in new.items():
        files[name] = data
        mine = _read(name) if name.endswith(".py") else None
        if mine is None or name not in base or mine == _text(base[name]):
            continue
        touched.append(name)
        try:
            text, names, only = carry(_text(base[name]), mine, _text(data))
        except SyntaxError as e:
            raise Skip(f"не удалось перенести настройки {name}: {e}")
        if not only:
            say(f"{name}: твои правки кода заменены новой версией (старый файл — в backups/)")
        files[name] = text
        kept += [f"{name}: {k}" for k in names]
    folder = _backup(touched) if touched else None
    last = files.pop("VERSION")      # written last: an interrupted update starts over
    for name, data in files.items():
        _write(name, data)
    _write("VERSION", last)
    _report(kept, folder)
    return True


# ---------------------------------------------------------------- start

def version():
    return (_read("VERSION") or "0").strip()


def _report(kept, folder):
    say(f"обновлено до версии {version()}")
    if kept:
        say("твои настройки сохранены — " + ", ".join(kept))
    if folder:
        say(f"прежние файлы: {folder}")


def _state():
    """What tells one version of the code from another."""
    if os.path.isdir(_path(".git")) and shutil.which("git"):
        return _git("rev-parse", "HEAD").stdout
    return version()


@contextmanager
def _lock(timeout=180):
    """One update at a time: several bots may be started together."""
    with open(_path(".update.lock"), "a+b") as f:
        end = time.monotonic() + timeout
        while True:
            try:
                f.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > end:
                    raise Skip("другой бот обновляется слишком долго")
                time.sleep(0.2)
        yield                        # closing the file releases the lock


def check():
    """Brings the code up to date. True when it changed since this process started."""
    before, req = _state(), _read("requirements.txt")
    try:
        with _lock():
            if os.path.isdir(_path(".git")):
                if not shutil.which("git"):
                    raise Skip("git не найден")
                updated = _update_git()
            else:
                updated = _update_zip()
            if updated and _read("requirements.txt") != req:
                say("изменился requirements.txt — ставлю пакеты")
                if subprocess.call([sys.executable, "-m", "pip", "install", "-q", "-r", _path("requirements.txt")]):
                    say("pip завершился с ошибкой: поставь пакеты сам (install.bat)")
    except Skip as e:
        say(f"{e}. Работаю на версии {version()}")
    except Exception as e:
        say(f"проверить обновление не удалось, работаю на версии {version()}: {type(e).__name__}: {str(e)[:150]}")
    return _state() != before        # also when another bot updated the code while this one waited


def _enabled():
    """AUTO_UPDATE of config.py, read without running it."""
    try:
        node = _settings(_read("config.py") or "").get("AUTO_UPDATE")
        return node is None or bool(ast.literal_eval(node))
    except (SyntaxError, ValueError):
        return True


def start():
    """Call before anything else. After an update runs the same command on the new code and exits with its code."""
    off = "--no-update" in sys.argv
    if off:
        sys.argv.remove("--no-update")
    if off or os.environ.get(ENV_FLAG) or not _enabled():
        return
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not check():
        say(f"версия {version()}")
        return
    say("запускаю новую версию")
    p = subprocess.Popen([sys.executable, *sys.argv], env=dict(os.environ, **{ENV_FLAG: "1"}))
    while True:
        try:
            sys.exit(p.wait())
        except KeyboardInterrupt:    # Ctrl+C reaches the bot too: let it finish its own way
            continue
