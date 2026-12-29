#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""multisession — сторож размера сессии и сторож архива для скилла «мультисессия».

  multisession.py install [--auto-start on|off] [--auto-archive on|off]
                               подключить сторожей в settings.json (с копией рядом)
  multisession.py uninstall    отключить сторожей; чужие хуки не трогает
  multisession.py allow [--auto-start on|off] [--auto-archive on|off]
                               записать, что пользователь разрешил делать без вопросов
  multisession.py status       размер текущей сессии, пороги, разрешения
  multisession.py selftest     самотест на искусственных журналах, настоящие файлы не трогает

Служебные режимы (их зовёт Claude Code): hook-tokens, hook-archive.
Сеть не использует, ничего никуда не отправляет. Python 3.9+, только стандартная библиотека.
"""
from __future__ import annotations

import calendar
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ARCHIVE_TOOL = "mcp__ccd_session_mgmt__archive_session"
DEFAULTS = {"enabled": True, "add": 200_000, "cap": 360_000, "yellow_gap": 50_000,
            "heavy_input": 250_000, "input_step": 15, "repeat_step": 30_000,
            "auto_start": False, "auto_archive": False}


def claude_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def base_dir():
    return os.path.join(claude_dir(), "multisession")


def config_path():
    return os.path.join(base_dir(), "config.json")


def cards_root():
    """Папка с карточками сессий приложения Claude."""
    if os.environ.get("MULTISESSION_CARDS"):
        return os.environ["MULTISESSION_CARDS"]
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        app = os.path.join(home, "Library", "Application Support", "Claude")
    elif os.name == "nt":
        app = os.path.join(os.environ.get("APPDATA") or home, "Claude")
    else:
        app = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "Claude")
    return os.path.join(app, "claude-code-sessions")


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(config_path(), encoding="utf-8") as f:
            user = json.load(f)
    except (OSError, ValueError):
        return cfg
    for key, default in DEFAULTS.items():
        val = user.get(key) if isinstance(user, dict) else None
        if isinstance(default, bool):
            if isinstance(val, bool):
                cfg[key] = val
        elif isinstance(val, int) and not isinstance(val, bool) and val > 0:
            cfg[key] = val
    return cfg


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def k(tokens):
    return "%dK" % round(tokens / 1000)


# ------------------------------------------------------------ размер сессии

def tail_lines(path, max_bytes):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        start = 0 if max_bytes is None else max(0, f.tell() - max_bytes)
        f.seek(start)
        lines = f.read().split(b"\n")
    return (lines[1:] if start else lines), start == 0


def scan_tokens(lines):
    for raw in reversed(lines):
        if b'"usage"' not in raw and b"compact_boundary" not in raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
            post = (row.get("compactMetadata") or {}).get("postTokens")
            return post if isinstance(post, int) and post > 0 else 0
        if row.get("type") != "assistant" or row.get("isSidechain"):
            continue
        usage = (row.get("message") or {}).get("usage") or {}
        total = sum(usage.get(key) or 0 for key in (
            "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"))
        if total > 0:
            return total
    return None


def session_tokens(path):
    """Размер контекста по журналу сессии: usage последнего ответа или размер после сжатия."""
    if not path or not os.path.isfile(path):
        return None
    for step in (2 * 1024 * 1024, 16 * 1024 * 1024, None):
        lines, whole = tail_lines(path, step)
        found = scan_tokens(lines)
        if found is not None or whole:
            return found
    return None


def session_input(path, step):
    """Вход: контекст на step-м ответе от начала или от последнего сжатия. None — рано судить."""
    ids, found = set(), None
    with open(path, "rb") as f:
        for raw in f:
            if b'"usage"' not in raw and b"compact_boundary" not in raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
                ids, found = set(), None
            elif found is None and row.get("type") == "assistant":
                total = scan_tokens([raw])
                if total:
                    ids.add((row.get("message") or {}).get("id") or len(ids))
                    if len(ids) >= step:
                        found = total
    return found


def limits(start, cfg):
    """(жёлтая, красная) этой сессии. Красной нет — передача не нужна или вход ещё не известен."""
    if start is None:
        return None, None
    if start >= cfg["heavy_input"]:
        return max(start, cfg["cap"] - 20_000), None
    red = min(start + cfg["add"], cfg["cap"])
    return max(start, red - cfg["yellow_gap"]), red


def payback_steps(tokens, start):
    """Через сколько шагов окупится передача. Счёт в чтениях из кэша: запись в кэш в 40 раз дороже
    чтения, ≈37K новая сессия берёт из общего кэша, 12 шагов разгона, 6 шагов на саму передачу."""
    ready = min(37_000, start)
    price = (start - ready) * 40 + ready + 12 * (min(100_000, start) + start) / 2 + 6 * tokens + 600_000
    return round(price / max(tokens - start, 1))


def state_path(session_id):
    safe = re.sub(r"[^A-Za-z0-9_-]", "", session_id)[:64] or "unknown"
    return os.path.join(base_dir(), "state", safe + ".json")


def tokens_text(tokens, cfg, start, mid_turn):
    yellow, red = limits(start, cfg)
    if red is None:
        return ("[multisession] Контекст ≈ %s, вход этой сессии %s — тяжёлый: передача не окупится, работай здесь "
                "дальше. Запиши в ~/.claude/handoffs просьбу пользователя дословно, решения и остаток: приложение "
                "скоро сожмёт переписку, детали могут потеряться." % (k(tokens), k(start)))
    if tokens < red:
        return ("[multisession] Контекст ≈ %s — жёлтая зона (%s–%s). Заканчивай текущую просьбу без лишних чтений "
                "больших файлов. Если это ход пользователя, а дальше много работы без него, передай её в новую "
                "сессию сейчас (скилл multisession): позже приложение может не дать запуск."
                % (k(tokens), k(yellow), k(red)))
    launch = ("Пользователь разрешил запускать новую сессию без вопроса." if cfg["auto_start"] else
             "Запускать новую сессию без вопроса пользователь не разрешал: предложи её карточкой, а если карточка "
             "уже висит, вторую не создавай.")
    arch = ("Архивировать переданную сессию без вопроса он разрешил." if cfg["auto_archive"] else
            "Архивировать переданную сессию без вопроса он не разрешал.")
    step = ("Передаёшь — сначала доведи текущий шаг до целого состояния."
            if mid_turn else
            "Короткий ответ без инструментов дай здесь. "
            "Пользователь прямо сказал продолжать здесь — продолжай.")
    return ("[multisession] Контекст ≈ %s — красная зона (порог этой сессии %s: вход %s + %s, не выше %s). "
            "Передача окупится, если осталось не меньше ≈%d шагов (шаг — один твой ответ с инструментами). Прикинь "
            "остаток: меньше — доделай здесь, назови размер одной строкой и сохрани копию передачи на случай сжатия; "
            "столько или больше — передай по скиллу multisession. %s %s %s Приложение отказало в запуске — "
            "продолжай работу здесь." % (k(tokens), k(red), k(start), k(cfg["add"]), k(cfg["cap"]),
                                         payback_steps(tokens, start), launch, arch, step))


def hook_tokens(data):
    cfg = load_config()
    event = data.get("hook_event_name") or ""
    if not cfg["enabled"] or data.get("agent_id") or event not in ("UserPromptSubmit", "PostToolUse"):
        return ""
    tokens = session_tokens(str(data.get("transcript_path") or ""))
    if tokens is None:
        return ""
    path = state_path(str(data.get("session_id") or ""))
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    seen = state.get("seen") or 0
    if tokens == 0 or seen - tokens > 60_000:  # было сжатие: вход считается заново
        state, seen = {}, 0
    start = state.get("input")
    if start is None and tokens:
        start = session_input(data["transcript_path"], cfg["input_step"])
    if start != state.get("input") or tokens - seen > 10_000 or not state:
        state.update(input=start, seen=tokens)
        write_json(path, state)
    yellow, red = limits(start, cfg)
    text = ""
    if yellow is None or tokens < yellow:
        return ""
    if red is None or tokens < red:
        if not state.get("yellow"):
            text = tokens_text(tokens, cfg, start, False)
            state["yellow"] = True
    else:
        last = state.get("red") or 0
        mid = event == "PostToolUse"
        if not mid or not last or tokens - last >= cfg["repeat_step"]:
            text = tokens_text(tokens, cfg, start, mid)
            state["red"] = tokens
    if not text:
        return ""
    write_json(path, state)
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}},
                      ensure_ascii=False)


# ------------------------------------------------------------ сторож архива

def field(rx, blob):
    m = re.search(rx, blob)
    return m.group(1).decode("utf-8", "replace") if m else None


def read_card(path):
    """Карточка бывает большой, поэтому читаются только начало и конец файла."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(0)
        head = f.read(4096)
        f.seek(max(0, size - 65536))
        tail = f.read()
    sid = field(rb'"sessionId":\s*"(local_[^"]+)"', head)
    if not sid:
        return None
    title = field(rb'"title":\s*"((?:[^"\\]|\\.)*)"', head) or ""
    try:
        title = json.loads('"%s"' % title)
    except ValueError:
        pass
    return {"id": sid, "title": title,
            "cli": (field(rb'"cliSessionId":\s*"([^"]+)"', head),
                    field(rb'"lastAssistantCliSessionId":\s*"([^"]+)"', tail)),
            "archived": field(rb'"isArchived":\s*(true|false)', head) == "true",
            "created": int(field(rb'"createdAt":\s*(\d+)', head) or 0),
            "detached": field(rb'"lineageDetached":\s*(true|false)', tail) == "true",
            "scheduled": bool(field(rb'"scheduledTaskId":\s*"([^"]+)"', tail)),
            "parent": field(rb'"spawnedFrom":\s*\{\s*"sessionId":\s*"(local_[^"]+)"', tail)}


def load_cards():
    out = []
    for path in glob.glob(os.path.join(glob.escape(cards_root()), "**", "local_*.json"), recursive=True):
        try:
            card = read_card(path)
        except OSError:
            continue
        if card:
            out.append(card)
    return out


SAID_RE = re.compile(r"(?<![а-яё])(?:за)?архивируй(?:те)?(?![а-яё])"
                     r"|(?:отправь|убери|перенеси|закинь)(?:те)?\s[^.!?\n]{0,40}?в\s+архив(?![а-яё])"
                     r"|^\W*(?:да\W+)?(?:можно\s+|надо\s+)?(?:за)?архивировать\W*$", re.I)
SAID_NO_RE = re.compile(r"(?<![а-яё])не\s+(?:\w+\s+)?(?:за)?архив", re.I)
HANDED_RE = re.compile(r"передан|передал|продолж", re.I)
WAIT_RE = re.compile(r"(?<!\w)жд[её]т\s+(?:твоего|вашего|твоей|вашей|тебя|вас|ответ|решени|подтвержд)"
                     r"|(?<!\w)жду\s+(?:твоего|вашего|ответ|решени|подтвержд)"
                     r"|(?<!\w)(?:выбери|ответь|подтверди)(?:те)?(?!\w)", re.I)
ASKED_RE = re.compile(r"архивировать[^.!?\n]{0,40}\?\W*$", re.I)
YES_RE = re.compile(r"^\W*(?:да|ага|ок|окей|давай|можно|конечно)\W*$", re.I)
REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def said_archive(text):
    """Пользователь сам велел архивировать. Цитаты и длинные тексты — не команда."""
    text = "\n".join(ln for ln in (text or "").splitlines() if not ln.lstrip().startswith(">")).strip()
    return bool(text) and len(text) <= 300 and not text.endswith("?") \
        and bool(SAID_RE.search(text)) and not SAID_NO_RE.search(text)


def wants_answer(text):
    text = (text or "").strip()
    return bool(text) and (bool(WAIT_RE.search(text[-900:])) or text.splitlines()[-1].strip().endswith("?"))


def to_ms(stamp):
    try:
        return calendar.timegm(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S")) * 1000
    except ValueError:
        return 0


def scan_dialog(path):
    """Последнее сообщение самого пользователя и что было после него."""
    out = {"text": "", "ts": 0, "button": False, "pending": False, "last": "", "sent": []}
    asks = set()
    with open(path, "rb") as f:
        for raw in f:
            try:
                e = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("isSidechain") or e.get("type") not in ("user", "assistant"):
                continue
            content = (e.get("message") or {}).get("content")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else \
                [b for b in (content or []) if isinstance(b, dict)]
            if e["type"] == "assistant":
                for b in blocks:
                    if b.get("type") == "text" and (b.get("text") or "").strip():
                        out["last"] = b["text"]
                    elif b.get("type") == "tool_use":
                        name, inp = str(b.get("name")), b.get("input") or {}
                        if name == "AskUserQuestion":
                            asks.add(b.get("id"))
                            out["pending"] = True
                        elif name.endswith(("SendMessage", "__send_message")):
                            out["sent"].append(str(inp.get("to") or inp.get("session_id") or ""))
                continue
            for b in blocks:
                if b.get("type") == "tool_result" and b.get("tool_use_id") in asks:
                    out["pending"] = False
                    out["last"] = ""
                    if re.search(r'=\\*"(?:За)?архивируй', json.dumps(b.get("content"), ensure_ascii=False), re.I):
                        out["button"] = True
            origin = e.get("origin")
            if not (isinstance(origin, dict) and origin.get("kind") == "human") or e.get("isMeta"):
                continue
            text = REMINDER_RE.sub("", " ".join(b.get("text") or "" for b in blocks if b.get("type") == "text")).strip()
            if text and not text.startswith("[Request interrupted"):
                agreed = bool(YES_RE.match(text)) and "?" not in text and bool(ASKED_RE.search(out["last"].strip()))
                out.update(text=text, ts=to_ms(e.get("timestamp")), button=agreed, pending=False, last="", sent=[])
    return out


def archive_problems(data, cards, dialog, cfg):
    inp = data.get("tool_input") or {}
    target, reason = str(inp.get("session_id") or "self"), str(inp.get("reason") or "")
    is_self = target == "self"
    host = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID")
    keys = [x for x in ((host, data.get("session_id")) if is_self else (target,)) if x]
    me = next((c for key in keys for c in cards if c["id"] == key or key in c["cli"]), None)
    out = []
    kids = [c for c in cards if me and c["parent"] == me["id"] and not c["archived"] and not c["detached"]]
    if kids:
        out.append("есть неотцепленные сессии: %s. Сначала отцепи их (mcp__ccd_session_mgmt__detach_session), "
                   "иначе архив может забрать их с собой."
                   % "; ".join("«%s» (%s)" % (c["title"][:60], c["id"]) for c in kids[:6]))
    if is_self and dialog["pending"]:
        out.append("пользователю задан вопрос, ответа ещё нет.")
    if dialog["button"] or said_archive(dialog["text"]):
        return out
    if is_self and not dialog["pending"] and wants_answer(dialog["last"]):
        out.append("последний текст просит ответа пользователя. Дождись его.")
    if me and me["scheduled"] and (not is_self or not dialog["text"]):
        return out
    since, sent = (dialog["ts"], dialog["sent"]) if is_self else (0, [])
    named = bool(HANDED_RE.search(reason))
    handed = any(
        (me and c["parent"] == me["id"] and c["detached"] and (c["created"] >= since or c["id"] in sent)
         and (named or c["title"].lower().startswith("продолжение")))
        or (named and not c["archived"] and (c["id"] in reason or c["id"] in sent))
        for c in cards if c is not me)
    if not handed:
        out.append("работа не передана в новую сессию, значит эта — последняя в цепочке. Последнюю архивирует только "
                   "пользователь. Оставь её открытой и закончи обычным ответом. Напишет «Архивируй» — тогда архивируй.")
    elif not cfg["auto_archive"]:
        out.append("пользователь не разрешал архивировать переданные сессии без вопроса. Спроси его: "
                   "«Заархивировать эту сессию?»")
    return out


def hook_archive(data):
    if data.get("tool_name") and not str(data["tool_name"]).endswith("archive_session"):
        return ""
    try:
        problems = archive_problems(data, load_cards(), scan_dialog(str(data.get("transcript_path") or "")), load_config())
    except Exception as ex:  # не смог проверить — не архивируем
        problems = ["сторож не смог проверить сессию (%r). Оставь её открытой: пользователь может заархивировать её "
                    "сам в боковой панели." % (ex,)]
    if not problems:
        return ""
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": "[multisession] Архив отклонён: " + " ".join(problems)}}, ensure_ascii=False)


# ------------------------------------------------------------ установка

def find_python():
    for cand in ("/usr/bin/python3", shutil.which("python3"), sys.executable):
        if cand and os.path.exists(cand):
            try:
                ok = subprocess.run([cand, "-c", "import sys; sys.exit(sys.version_info < (3, 9))"],
                                    capture_output=True, timeout=20).returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
            if ok:
                return cand
    return sys.executable


def is_ours(hook):
    line = " ".join([str(hook.get("command") or "")] + [str(a) for a in hook.get("args") or []])
    return "multisession.py" in line and ("hook-tokens" in line or "hook-archive" in line)


def strip_ours(settings):
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event in list(hooks):
        groups = []
        for group in hooks[event]:
            before = group.get("hooks") or []
            left = [h for h in before if not is_ours(h)]
            if left or not before:
                groups.append(dict(group, hooks=left) if before else group)
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if not hooks:
        del settings["hooks"]


def edit_settings(add):
    path = os.path.join(claude_dir(), "settings.json")
    settings = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        try:
            settings = json.loads(text) if text.strip() else {}
            assert isinstance(settings, dict) and isinstance(settings.get("hooks", {}), dict)
        except (ValueError, AssertionError):
            print("Файл %s не читается как настройки. Ничего не изменено: исправь его и повтори." % path)
            return False
        backup = path + ".bak-multisession-" + time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, backup)
        print("Копия прежних настроек: %s" % backup)
    strip_ours(settings)
    if add:
        py, me = find_python(), os.path.abspath(__file__)
        hooks = settings.setdefault("hooks", {})
        for event, matcher, mode, timeout in (("UserPromptSubmit", None, "hook-tokens", 10),
                                              ("PostToolUse", "*", "hook-tokens", 10),
                                              ("PreToolUse", ARCHIVE_TOOL, "hook-archive", 30)):
            group = {"matcher": matcher} if matcher else {}
            group["hooks"] = [{"type": "command", "command": py, "args": [me, mode], "timeout": timeout}]
            hooks.setdefault(event, []).append(group)
    write_json(path, settings)
    return True


def set_permissions(argv):
    cfg = {}
    try:
        with open(config_path(), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        pass
    for flag, key in (("--auto-start", "auto_start"), ("--auto-archive", "auto_archive")):
        if flag in argv:
            val = argv[argv.index(flag) + 1] if argv.index(flag) + 1 < len(argv) else ""
            if val not in ("on", "off"):
                print("%s: нужно on или off" % flag)
                return False
            cfg[key] = val == "on"
    write_json(config_path(), dict(DEFAULTS, **cfg))
    return True


def show_permissions():
    cfg = load_config()
    word = {True: "да", False: "нет"}
    print("Запускать новую сессию без вопроса: %s. Архивировать переданную без вопроса: %s."
          % (word[cfg["auto_start"]], word[cfg["auto_archive"]]))
    print("Порог передачи: вход сессии + %s, не выше %s; вход от %s — не передавать. Файл: %s"
          % (k(cfg["add"]), k(cfg["cap"]), k(cfg["heavy_input"]), config_path()))


def cmd_status():
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    found = glob.glob(os.path.join(glob.escape(os.path.join(claude_dir(), "projects")), "*", sid + ".jsonl")) if sid else []
    tokens = session_tokens(found[0]) if found else None
    print("Размер сессии: %s" % (k(tokens) if tokens else "неизвестен (запусти из сессии Claude Code)"))
    if tokens:
        cfg = load_config()
        start = session_input(found[0], cfg["input_step"])
        red = limits(start, cfg)[1]
        print("Вход: ещё не измерен, нужно %d шагов" % cfg["input_step"] if start is None else
              "Вход: %s — тяжёлый, передача не нужна" % k(start) if red is None else
              "Вход: %s, передавать от %s%s" % (k(start), k(red), "" if tokens - start < 20_000 else
                                                ", сейчас окупится за ≈%d шагов" % payback_steps(tokens, start)))
    try:
        with open(os.path.join(claude_dir(), "settings.json"), encoding="utf-8") as f:
            groups = [g for gs in json.load(f).get("hooks", {}).values() for g in gs]
        on = any(is_ours(h) for g in groups for h in g.get("hooks") or [])
    except (OSError, ValueError, AttributeError):
        on = False
    print("Сторожа подключены: %s" % ("да" if on else "нет"))
    print("Разрешения записаны: %s" % ("да" if os.path.exists(config_path()) else "нет, спроси пользователя"))
    show_permissions()
    return 0


# ------------------------------------------------------------ самотест

def selftest():
    fails = []

    def check(name, ok):
        print(("ок      " if ok else "ОШИБКА  ") + name)
        if not ok:
            fails.append(name)

    old = {key: os.environ.get(key) for key in ("CLAUDE_CONFIG_DIR", "MULTISESSION_CARDS", "CLAUDE_CODE_HOST_SESSION_ID")}
    with tempfile.TemporaryDirectory() as tmp:
        try:
            os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(tmp, "c d")
            os.environ["MULTISESSION_CARDS"] = os.path.join(tmp, "cards")
            os.environ.pop("CLAUDE_CODE_HOST_SESSION_ID", None)
            os.makedirs(os.environ["CLAUDE_CONFIG_DIR"])
            count = [0]

            def log(*rows):
                count[0] += 1
                path = os.path.join(tmp, "t%d.jsonl" % count[0])
                with open(path, "w", encoding="utf-8") as f:
                    f.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
                return path

            def ans(tokens, side=False):
                return {"type": "assistant", "isSidechain": side, "message": {
                    "content": [], "usage": {"input_tokens": 10, "cache_read_input_tokens": tokens - 10}}}

            def tok(path, event="UserPromptSubmit", sid="s", **extra):
                return hook_tokens(dict({"hook_event_name": event, "session_id": sid, "transcript_path": path}, **extra))

            check("берётся последний ответ, ветка помощника не в счёт", session_tokens(log(ans(5000), ans(90000), ans(400000, True))) == 90000)
            check("после сжатия — размер после сжатия", session_tokens(log(ans(360000), {
                "type": "system", "subtype": "compact_boundary", "compactMetadata": {"postTokens": 45000}})) == 45000)
            def grown(start, now, n=15):
                return log(*([ans(start)] * n + [ans(now)]))

            base = dict(DEFAULTS)
            check("порог = вход + 200K, не выше 360K",
                  [limits(v * 1000, base)[1] for v in (120, 150, 200, 240)] == [320000, 350000, 360000, 360000])
            check("окупаемость: вход 159K, сейчас 300K — 63 шага", payback_steps(300000, 159000) == 63)
            check("меньше 15 шагов молчит", tok(grown(200000, 355000, 5), sid="n") == "")
            check("300K при входе 150K — не красная", "красная" not in tok(grown(150000, 305000), sid="m"))
            heavy = tok(grown(255000, 350000), sid="h")
            check("тяжёлый вход: не передавать, записать", "не окупится" in heavy and "handoffs" in heavy)
            check("после сжатия вход заново", session_input(log(*([ans(120000)] * 15 + [{
                "type": "system", "subtype": "compact_boundary", "compactMetadata": {"postTokens": 130000}}]
                + [ans(180000)] * 15)), 15) == 180000)
            red = grown(100000, 310000)
            check("красная называет вход и окупаемость", "вход 100K" in tok(red, sid="p") and "окупится" in tok(red, sid="p"))
            check("зелёная зона молчит", tok(log(ans(100000))) == "")
            yellow = grown(100000, 260000)
            check("жёлтая говорит один раз", "жёлтая" in tok(yellow, sid="y") and tok(yellow, sid="y") == "")
            check("красная без разрешения предлагает карточку", "не разрешал: предложи" in tok(red, sid="r"))
            check("посреди хода без роста молчит", tok(red, "PostToolUse", "r") == "")
            check("посреди хода после роста говорит", "красная" in tok(grown(100000, 345000), "PostToolUse", "r"))
            check("внутри помощника молчит", tok(red, sid="a", agent_id="x") == "")

            set_permissions(["--auto-start", "on", "--auto-archive", "on"])
            check("разрешение видно сторожу", "разрешил запускать" in tok(red, sid="r2"))

            def card(sid, cli=None, title="", created=0, detached=False, parent=None, archived=False, sched=None):
                d = {"sessionId": sid, "cliSessionId": cli, "createdAt": created, "isArchived": archived, "title": title,
                     "pad": "ж" * 100000, "lineageDetached": detached}
                if parent:
                    d["spawnedFrom"] = {"sessionId": parent}
                if sched:
                    d["scheduledTaskId"] = sched
                return d

            def human(text, kind="human"):
                return {"type": "user", "origin": {"kind": kind}, "timestamp": "2026-01-01T10:00:00.000Z",
                        "message": {"content": [{"type": "text", "text": text}]}}

            def say(text):
                return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}

            ask = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "AskUserQuestion", "id": "q", "input": {}}]}}
            press = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "q", "content": '"Заархивировать?"="Архивируй"'}]}}
            before, after = to_ms("2026-01-01T09:00:00"), to_ms("2026-01-01T11:00:00")
            given = "Работа передана в «Продолжение: тест»"

            def arch(rows, cards, reason="Всё готово", target="self"):
                shutil.rmtree(os.environ["MULTISESSION_CARDS"], ignore_errors=True)
                folder = os.path.join(os.environ["MULTISESSION_CARDS"], "a", "b")
                os.makedirs(folder)
                for c in cards:
                    with open(os.path.join(folder, c["sessionId"] + ".json"), "w", encoding="utf-8") as f:
                        json.dump(c, f, ensure_ascii=False)
                return hook_archive({"session_id": "cli-a", "tool_name": ARCHIVE_TOOL, "transcript_path": log(*rows),
                                     "tool_input": {"session_id": target, "reason": reason}})

            me = card("local_a", "cli-a", "Начало")
            done = [human("сделай"), say("Всё готово")]

            def heir(**extra):
                return card("local_b", title="Продолжение: тест", parent="local_a", **extra)

            check("последнюю не архивирует", "последняя в цепочке" in arch(done, [me]))
            check("«Архивируй» пропускает", arch(done + [human("Архивируй")], [me]) == "")
            check("«не архивируй» не пропускает", arch([human("не архивируй пока")], [me]) != "")
            check("«Архивируй» от другой сессии не считается", arch(done + [human("Архивируй", "peer")], [me]) != "")
            check("старое «Архивируй» перед новой просьбой не считается", arch([human("Архивируй"), human("поправь"), say("Готово")], [me]) != "")
            check("вопрос «можно архивировать?» — не приказ", arch(done + [human("можно архивировать?")], [me]) != "")
            asked = [human("сделай"), say("Всё готово.\n\nЗаархивировать эту сессию?")]
            check("«да» на вопрос об архиве пропускает", arch(asked + [human("да")], [me]) == "")
            check("«да» на другой вопрос не пропускает", arch([human("сделай"), say("Взять вариант Б?"), human("да")], [me]) != "")
            check("кнопка «Архивируй» пропускает", arch([human("сделай"), ask, press], [me]) == "")
            check("вопрос без ответа держит", "ответа ещё нет" in arch([human("Архивируй"), ask], [me]))
            check("переданную архивирует", arch(done, [me, heir(created=after, detached=True)], given) == "")
            check("новая просьба после передачи держит", arch(done, [me, heir(created=before, detached=True)], given) != "")
            check("неотцепленная держит и названа", "local_b" in arch(done, [me, heir(created=after)], given))
            check("неотцепленная держит даже после «Архивируй»", "local_b" in arch([human("Архивируй")], [me, heir(created=after)]))
            check("вопрос в последнем тексте держит", arch([human("сделай"), say("Какой вариант?")], [me, heir(created=after, detached=True)], given) != "")
            check("запуск по расписанию без человека архивирует", arch([say("Готово")], [card("local_a", "cli-a", sched="t")]) == "")
            check("чужую последнюю не архивирует", arch(done, [me, card("local_c")], target="local_c") != "")
            check("нет журнала — держит", '"deny"' in hook_archive({"tool_name": ARCHIVE_TOOL, "transcript_path": "/нет"}))
            set_permissions(["--auto-archive", "off"])
            check("без разрешения переданную не архивирует", "не разрешал" in arch(done, [me, heir(created=after, detached=True)], given))

            path = os.path.join(claude_dir(), "settings.json")
            alien = {"model": "x", "hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "чужой"}]}]}}
            write_json(path, alien)
            edit_settings(True)
            edit_settings(True)
            with open(path, encoding="utf-8") as f:
                got = json.load(f)
            ours = [h for gs in got["hooks"].values() for g in gs for h in g["hooks"] if is_ours(h)]
            check("установка дважды — три сторожа, чужое цело", len(ours) == 3 and got["hooks"]["PostToolUse"][0] == alien["hooks"]["PostToolUse"][0] and got["model"] == "x")
            hook = got["hooks"]["PreToolUse"][0]["hooks"][0]
            run = subprocess.run([hook["command"]] + hook["args"], input="{}".encode(), capture_output=True, timeout=30)
            check("подключённая команда запускается", run.returncode == 0 and b"deny" in run.stdout)
            edit_settings(False)
            with open(path, encoding="utf-8") as f:
                check("удаление возвращает как было", json.load(f) == alien)
            with open(path, "w", encoding="utf-8") as f:
                f.write("{битый")
            check("битые настройки не трогает", edit_settings(True) is False and open(path, encoding="utf-8").read() == "{битый")
        finally:
            for key, val in old.items():
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val
    print("САМОТЕСТ: " + ("ПРОВАЛ: " + "; ".join(fails) if fails else "пройден"))
    return 1 if fails else 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd in ("hook-tokens", "hook-archive"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8")
        try:
            data = json.loads(sys.stdin.read())
        except ValueError:
            data = None
        if isinstance(data, dict):
            try:
                sys.stdout.write((hook_tokens if cmd == "hook-tokens" else hook_archive)(data))
            except Exception:  # сторож размера не должен ронять ход
                pass
        return 0
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if cmd == "install":
        if not set_permissions(argv) or not edit_settings(True):
            return 1
        print("Сторожа подключены. Действуют с новой сессии.")
        show_permissions()
        return 0
    if cmd == "uninstall":
        if not edit_settings(False):
            return 1
        print("Сторожа отключены. Папку скилла и %s можно удалить." % base_dir())
        return 0
    if cmd == "allow":
        if not set_permissions(argv):
            return 1
        show_permissions()
        return 0
    if cmd == "status":
        return cmd_status()
    if cmd == "selftest":
        return selftest()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
