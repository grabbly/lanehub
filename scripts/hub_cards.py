#!/usr/bin/env python3
"""Dev cards from the command line (docs/CARDS.md). Stdlib only.

Use this file from a git checkout of LaneHub, never one downloaded from a hub:
it is what checks that a card was signed on this computer.

Author (writes and reviews cards):
  hub_cards.py new <repo> <slug> "<title>" [base] [high|normal|low]
  hub_cards.py publish <id>                    sign the filled draft and put it in the queue
  hub_cards.py answer <id> "<text>"            answer a question, card goes back to todo
  hub_cards.py review <id> approve|rework "<text>"
  hub_cards.py release|cancel <id> "<reason>"
  hub_cards.py show <id>
  hub_cards.py init-secret                     create the signing secret (once)

Worker (does the work in the card's own branch):
  hub_cards.py take <id>                       verify, claim, write cards/doing/<id>.md
  hub_cards.py set <id> <percent> <minutes left> "<what I am doing>"
  hub_cards.py block <id> "<question>"
  hub_cards.py submit <id> <report file | ->

Anyone:
  hub_cards.py status                          the queue
  hub_cards.py progress [id]                   progress, forecast and NEXT_CHECK_MIN=<n> | ALL_DONE
  hub_cards.py check <id>                      files changed outside the card's bounds

Settings: KEY=VALUE lines in ~/.lanehub/cards.env (or $CARDS_CONFIG); the
environment wins over the file.
  CARDS_HUB            https://hub.example.com
  CARDS_ROOT           folder with cards/{draft,doing,done}/ (the local queue)
  CARDS_AUTHOR_KEY     file with an author key  (chmod 600)
  CARDS_WORKER_KEY     file with a worker key   (chmod 600)
  CARDS_SIGN_SECRET    file with the signing secret (chmod 600), default ~/.lanehub/cards-sign.key
  CARDS_WORKTREES      where card worktrees live, default ~/git/card-worktrees
  CARDS_BRANCH_PREFIX  default "cards/"
  CARDS_WORKER_NAME    default "worker"

Exit codes: 0 done, 1 refused (wrong state, signature, bounds), 2 usage or
settings, 3 the hub could not be reached. `set` reports a lost connection but
exits 0, so a hiccup never stops the work; every other call is safe to repeat.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cards_sign  # noqa: E402

FIRST_FORECAST_MIN = 5   # no forecast this long after the card was taken → say so
STALE_MIN = 15           # no update this long → stale
MIN_CHECK, IDLE_CHECK, STALE_CHECK = 1, 3, 5

SECTIONS = {"Задача": "task", "Контекст": "context", "Можно трогать": "allowed",
            "Нельзя трогать": "forbidden", "Готово, когда": "checks"}
PLACEHOLDER = "‹заполнить›"
STANDARD_RULES = """\
- Работать только в worktree из шапки, в ветке из шапки. Не в основной копии репо.
- Не читать и не менять `.env`, ключи, токены, пароли; не печатать их.
- Не деплоить, не пушить, не мержить, не менять удалённые серверы и базы.
- Не трогать другие фичи и файлы вне «Можно трогать» — если без этого нельзя, задать вопрос (`block`) и остановиться.
- Зависимости ставить заново в worktree, не симлинкать из основной копии.
- Фейковые секреты в тестах: без литерала рядом с именем `password/token/secret/api_key`
  (собирать в рантайме: `['test','only'].join('-')`), без случайных «настоящих» строк, без PEM-ключей в файлах.
- Не писать «протестировано», если команда проверки не запускалась. В отчёт — реальный вывод."""
JUNK = ("__pycache__", ".pytest_cache", "node_modules", ".env", ".DS_Store")
ID_RE = re.compile(r"[0-9]{8}-[0-9]{4}-[a-z0-9-]{1,80}")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")


class Refused(Exception):
    """The hub or a local check said no (exit 1)."""


class Usage(Exception):
    """Wrong arguments or settings (exit 2)."""


class Offline(Exception):
    """The hub could not be reached (exit 3)."""


# --- settings --------------------------------------------------------------


def load_settings(env: dict | None = None) -> dict:
    env = dict(os.environ if env is None else env)
    path = os.path.expanduser(env.get("CARDS_CONFIG", "~/.lanehub/cards.env"))
    conf: dict[str, str] = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    conf[k.strip()] = v.strip().strip("'\"")
    conf.update({k: v for k, v in env.items() if k.startswith("CARDS_")})
    conf.setdefault("CARDS_SIGN_SECRET", "~/.lanehub/cards-sign.key")
    conf.setdefault("CARDS_WORKTREES", "~/git/card-worktrees")
    conf.setdefault("CARDS_BRANCH_PREFIX", "cards/")
    conf.setdefault("CARDS_WORKER_NAME", "worker")
    return conf


def need(conf: dict, name: str) -> str:
    value = conf.get(name, "").strip()
    if not value:
        raise Usage(f"{name} is not set (in ~/.lanehub/cards.env or the environment)")
    return os.path.expanduser(value) if name != "CARDS_HUB" else value.rstrip("/")


def private_file(path: str) -> str:
    """The stripped content of a file only its owner can read."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        raise Usage(f"no file {path}")
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise Usage(f"{path} must be a regular file only its owner can read (chmod 600)")
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


# --- hub -------------------------------------------------------------------


Sender = Callable[[str, str, dict, bytes | None], tuple[int, bytes]]


def urllib_send(method: str, url: str, headers: dict, data: bytes | None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Offline(f"hub unreachable: {exc}")


class Hub:
    def __init__(self, base: str, key: str, send: Sender = urllib_send):
        self.base, self.key, self.send = base, key, send

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        headers = {"X-Cards-Key": self.key, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, raw = self.send(method, self.base + "/api/cards" + path, headers, data)
        try:
            out = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            out = {"detail": raw[:200].decode("utf-8", "replace")}
        if status >= 400:
            detail = out.get("detail")
            card = out.get("card")
            where = f" (card is {card['status']}, held by {card['claimedBy'] or 'nobody'})" if card else ""
            raise Refused(f"hub said {status}: {detail}{where}")
        return out


class Cli:
    def __init__(self, conf: dict, send: Sender = urllib_send, out=None, now: Callable[[], dt.datetime] | None = None):
        self.conf, self.send = conf, send
        self.out = out or sys.stdout
        self.now = now or dt.datetime.now

    def say(self, *lines: str) -> None:
        for line in lines:
            print(line, file=self.out)

    def hub(self, role: str) -> Hub:
        return Hub(need(self.conf, "CARDS_HUB"), private_file(need(self.conf, f"CARDS_{role.upper()}_KEY")), self.send)

    def reader(self) -> Hub:
        for role in ("author", "worker"):
            if self.conf.get(f"CARDS_{role.upper()}_KEY"):
                return self.hub(role)
        raise Usage("set CARDS_AUTHOR_KEY or CARDS_WORKER_KEY")

    def secret(self) -> bytes:
        try:
            return cards_sign.load_secret(need(self.conf, "CARDS_SIGN_SECRET"))
        except FileNotFoundError:
            raise Usage("no signing secret yet: run `hub_cards.py init-secret` on the author's computer")
        except cards_sign.SignatureError as exc:
            raise Usage(str(exc))

    def root(self, *parts: str) -> str:
        return os.path.join(need(self.conf, "CARDS_ROOT"), "cards", *parts)

    def resolve(self, ref: str) -> str:
        """A full card id, from a full id or a unique part of one."""
        if ID_RE.fullmatch(ref):
            return ref
        hits = [c["id"] for c in self.reader()("GET", "?status=all")["cards"] if ref and ref in c["id"]]
        if len(hits) != 1:
            raise Usage(f"card not found or ambiguous: {ref} → {hits}")
        return hits[0]


# --- local card files --------------------------------------------------------


def read_card_file(path: str) -> tuple[dict, dict]:
    """(header, {section title: text}) of a card file."""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not m:
        raise Usage(f"{path} has no header")
    head = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            head[k.strip()] = v.strip()
    sections, current = {}, None
    for line in text[m.end():].splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return head, {k: "\n".join(v).strip() for k, v in sections.items()}


def header_value(value: object) -> str:
    """A value for the header of a local card: one line, whatever it held."""
    return re.sub(r"[\x00-\x1f\x7f  \x85]+", " ", str(value if value is not None else "")).strip()


def write_card_file(path: str, head: dict, sections: list[tuple[str, str]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = ["---", *(f"{k}: {header_value(v)}" for k, v in head.items()), "---", ""]
    for title, body in sections:
        lines += [f"## {title}", body.rstrip(), ""]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    os.replace(tmp, path)


def stamp(ts: int | None) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def git(*args: str) -> str:
    proc = subprocess.run(["git", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise Refused(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


# --- author ------------------------------------------------------------------


def cmd_init_secret(cli: Cli, a) -> int:
    path = need(cli.conf, "CARDS_SIGN_SECRET")
    try:
        cards_sign.create_secret(path)
    except FileExistsError:
        raise Refused(f"{path} exists already; replacing it would void every signed card")
    cli.say(f"created {path} — keep it on this computer only, never on the hub")
    return 0


def cmd_new(cli: Cli, a) -> int:
    repo = os.path.realpath(os.path.expanduser(a.repo))
    git("-C", repo, "rev-parse", "--verify", "-q", a.base + "^{commit}")
    if not SLUG_RE.fullmatch(a.slug):
        raise Usage("slug: lowercase letters, digits and dashes")
    project = os.path.basename(repo)
    card_id = f"{cli.now():%Y%m%d-%H%M}-{re.sub(r'[^a-z0-9-]', '-', project.lower())}-{a.slug}"
    branch = cli.conf["CARDS_BRANCH_PREFIX"] + card_id
    path = cli.root("draft", card_id + ".md")
    if os.path.exists(path):
        raise Refused(f"exists: {path}")
    card = cli.hub("author")("POST", "", {"id": card_id, "project": project, "title": a.title, "repo": repo,
                                          "base": a.base, "branch": branch, "priority": a.priority})
    write_card_file(path, {"id": card_id, "title": a.title, "project": project, "repo": repo, "base": a.base,
                           "branch": branch, "priority": a.priority, "version": card["version"]}, [
        ("Задача", f"{PLACEHOLDER} Что сделать и зачем — 2–5 предложений."),
        ("Контекст", "Что уже есть и не переписывать, ссылки на файлы и документы."),
        ("Можно трогать", f"- `{PLACEHOLDER}`"),
        ("Нельзя трогать", "- всё, что не перечислено выше;"),
        ("Готово, когда", f"- [ ] {PLACEHOLDER} проверяемый критерий с командой"),
    ])
    cli.say(path)
    return 0


def card_fields(head: dict, sections: dict) -> dict:
    fields = {"id": head.get("id", ""), "project": head.get("project", "")}
    for name in ("title", "repo", "base", "branch"):
        fields[name] = head.get(name, "")
    for title, name in SECTIONS.items():
        fields[name] = sections.get(title, "")
    return fields


def cmd_publish(cli: Cli, a) -> int:
    card_id = a.id
    path = cli.root("draft", card_id + ".md")
    head, sections = read_card_file(path)
    fields = card_fields(head, sections)
    unfilled = [t for t, n in SECTIONS.items() if PLACEHOLDER in fields[n]]
    empty = [t for t in ("Задача", "Можно трогать", "Готово, когда") if not fields[SECTIONS[t]].strip()]
    if unfilled or empty or PLACEHOLDER in fields["title"]:
        raise Refused(f"the card isn't filled in: {', '.join(unfilled + empty) or 'title'}")
    if fields["id"] != card_id:
        raise Refused(f"{path} says id {fields['id']}")
    secret = cli.secret()
    hub = cli.hub("author")
    current = hub("GET", f"/{card_id}")
    edits = {k: v for k, v in fields.items() if k not in ("id", "project")}
    if head.get("priority"):
        edits["priority"] = head["priority"]
    card = hub("PATCH", f"/{card_id}", {"version": current["version"], **edits})
    signature = cards_sign.sign_card(secret, fields)
    try:
        cards_sign.verify_card(secret, {**card, "signature": signature})
    except cards_sign.SignatureError:
        raise Refused("the hub stored the card differently from this file; not publishing")
    hub("POST", f"/{card_id}/publish", {"version": card["version"], "signature": signature})
    os.remove(path)
    cli.say(f"published {card_id}: in the queue now")
    return 0


def cmd_answer(cli: Cli, a) -> int:
    card_id = cli.resolve(a.id)
    sig = cards_sign.sign_action(cli.secret(), card_id, "answer", a.text)
    cli.hub("author")("POST", f"/{card_id}/answer", {"text": a.text, "signature": sig})
    cli.say(f"{card_id}: answered, back in the queue")
    return 0


def cmd_review(cli: Cli, a) -> int:
    card_id = cli.resolve(a.id)
    hub = cli.hub("author")
    version = hub("GET", f"/{card_id}")["version"]
    body = {"version": version, "decision": a.decision, "text": a.text}
    if a.decision == "rework":
        body["signature"] = cards_sign.sign_action(cli.secret(), card_id, "rework", a.text)
    card = hub("POST", f"/{card_id}/review", body)
    cli.say(f"{card_id}: {card['status']}")
    return 0


def cmd_release_cancel(cli: Cli, a) -> int:
    card_id = cli.resolve(a.id)
    card = cli.hub("author")("POST", f"/{card_id}/{a.cmd}", {"reason": a.reason})
    cli.say(f"{card_id}: {card['status']}")
    return 0


def cmd_show(cli: Cli, a) -> int:
    card = cli.reader()("GET", f"/{cli.resolve(a.id)}")
    cli.say(json.dumps(card, ensure_ascii=False, indent=2))
    return 0


# --- worker ------------------------------------------------------------------


def snapshot_path(cli: Cli, ref: str) -> str:
    folder = cli.root("doing")
    names = [n for n in (os.listdir(folder) if os.path.isdir(folder) else []) if n.endswith(".md") and ref in n]
    if len(names) != 1:
        raise Usage(f"no card of yours in {folder} matching {ref} → {names} (take it first)")
    return os.path.join(folder, names[0])


def cmd_take(cli: Cli, a) -> int:
    card_id = cli.resolve(a.id)
    if os.path.exists(cli.root("done", card_id + ".md")):
        raise Refused(f"{card_id} is already in the local done/ folder; not taking it again")
    secret = cli.secret()
    hub = cli.hub("worker")
    card = hub("GET", f"/{card_id}")
    try:
        cards_sign.verify_card(secret, card)
        notes = cards_sign.trusted_notes(secret, card)
    except cards_sign.SignatureError as exc:
        raise Refused(f"{exc}. Tell the card's author; do not start this card.")
    # The name is kept before claiming: if the hub's answer gets lost, running
    # `take` again repeats the same claim instead of losing the card to a name
    # nobody knows.
    pending = cli.root("doing", card_id + ".claim")
    os.makedirs(os.path.dirname(pending), exist_ok=True)
    if os.path.exists(pending):
        with open(pending, encoding="utf-8") as fh:
            worker = fh.read().strip()
    else:
        worker = f"{cli.conf['CARDS_WORKER_NAME']}-{secrets.token_hex(3)}"
        with open(pending, "w", encoding="utf-8") as fh:
            fh.write(worker)
    claimed = hub("POST", f"/{card_id}/claim", {"worker": worker})
    worktree = os.path.join(need(cli.conf, "CARDS_WORKTREES"), card["project"], card_id)
    head = {"id": card_id, "title": card["title"], "project": card["project"], "repo": card["repo"],
            "base": card["base"], "branch": card["branch"], "worktree": worktree,
            "created": stamp(card["createdAt"]), "author": "hub", "priority": card["priority"]
            if card["priority"] in ("high", "normal", "low") else "normal",
            "worker": worker, "progress": 0, "eta_min": "", "updated": "", "now": ""}
    q = f"`{os.path.abspath(sys.argv[0])}`"
    notes_text = "\n\n".join(f"### {'Ответ на вопрос' if n['action'] == 'answer' else 'Замечания ревью'} "
                             f"{stamp(n['at'])}\n{n['text']}" for n in notes) or "(нет)"
    write_card_file(snapshot_path_for(cli, card_id), head, [
        ("Задача", card["task"]), ("Контекст", card["context"] or "(нет)"), ("Можно трогать", card["allowed"]),
        ("Нельзя трогать", card["forbidden"] or "- всё, что не перечислено выше;"),
        ("Готово, когда", card["checks"]), ("Стандартные запреты (не удалять)", STANDARD_RULES),
        ("Ответы и замечания автора", notes_text),
        ("Как отчитываться", f"- ход: {q} set {card_id} <процент> <минут осталось> \"<что делаю>\"\n"
                             f"- вопрос: {q} block {card_id} \"<вопрос>\"\n"
                             f"- проверка границ: {q} check {card_id}\n"
                             f"- сдать: {q} submit {card_id} <файл с отчётом>"),
        ("Ход работы", ""),
    ])
    os.remove(pending)
    cli.say(f"took {card_id} as {worker} (version {claimed['version']}): {snapshot_path_for(cli, card_id)}")
    return 0


def snapshot_path_for(cli: Cli, card_id: str) -> str:
    return cli.root("doing", card_id + ".md")


def cmd_set(cli: Cli, a) -> int:
    path = snapshot_path(cli, a.id)
    head, _ = read_card_file(path)
    if not (a.percent.isdigit() and 0 <= int(a.percent) <= 100):
        raise Usage("percent must be 0..100")
    if not a.minutes.isdigit():
        raise Usage("minutes left must be a whole number (0 when finished)")
    doing = header_value(a.now)
    if not doing:
        raise Usage("say what you are doing now")
    when = cli.now().strftime("%Y-%m-%d %H:%M")
    line = f"- {when[11:]} — {a.percent}% — осталось ~{a.minutes} мин — {doing}"
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    for k, v in (("progress", a.percent), ("eta_min", a.minutes), ("updated", when), ("now", doing)):
        text = re.sub(rf"^{k}:.*$", lambda _m: f"{k}: {v}", text, count=1, flags=re.M)
    text = text.rstrip("\n") + "\n" + line + "\n"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    try:
        cli.hub("worker")("POST", f"/{head['id']}/progress", {"worker": head["worker"], "progress": int(a.percent),
                                                               "etaMin": int(a.minutes), "now": doing})
    except Offline as exc:
        cli.say(f"warning: {exc}; noted locally, keep working and set again later")
        return 0
    cli.say(f"ok: {head['id']} {line[2:]}")
    return 0


def cmd_block(cli: Cli, a) -> int:
    path = snapshot_path(cli, a.id)
    head, _ = read_card_file(path)
    cli.hub("worker")("POST", f"/{head['id']}/block", {"worker": head["worker"], "question": a.question})
    os.remove(path)
    cli.say(f"{head['id']}: blocked, question sent. Stop work on this card.")
    return 0


def cmd_submit(cli: Cli, a) -> int:
    path = snapshot_path(cli, a.id)
    head, _ = read_card_file(path)
    report = sys.stdin.read() if a.report == "-" else open(a.report, encoding="utf-8").read()
    commits = []
    if os.path.isdir(head.get("worktree", "")):
        commits = [c[:300] for c in git("-C", head["worktree"], "log", "--oneline",
                                        f"{head['base']}..HEAD").splitlines()][:200]
    cli.hub("worker")("POST", f"/{head['id']}/submit",
                      {"worker": head["worker"], "report": report, "commits": commits})
    os.remove(path)
    cli.say(f"{head['id']}: in review ({len(commits)} commits)")
    return 0


# --- anyone ------------------------------------------------------------------


def cmd_status(cli: Cli, a) -> int:
    cards = cli.reader()("GET", "?status=all")["cards"]
    for st in ("draft", "todo", "doing", "blocked", "review", "done"):
        mine = [c for c in cards if c["status"] == st]
        cli.say(f"{st}: {len(mine)}")
        if st != "done":
            for c in mine:
                cli.say(f"  {c['id']} | {c['project']} | {c['priority']} | {c['title']}")
    return 0


def progress_lines(cards: list[dict], server_now: int, events: dict[str, str]) -> list[str]:
    """The report of progress.py, computed from the hub."""
    lines, waits = [], []
    order = {"doing": 0, "todo": 1, "blocked": 2, "review": 3}
    for c in sorted((c for c in cards if c["status"] in order), key=lambda c: (order[c["status"]], c["id"])):
        cid = c["id"]
        if c["status"] == "review":
            lines.append(f"{cid}: ГОТОВО, ждёт проверки автора")
        elif c["status"] == "blocked":
            question = header_value(events.get(cid, ""))[:200]
            lines.append(f"{cid}: ВОПРОС — нужен ответ: {question}")
        elif c["status"] == "todo":
            lines.append(f"{cid}: в очереди, не начата")
            waits.append(IDLE_CHECK)
        elif c["progressAt"] is None or c["etaMin"] is None:
            mins = max(0, (server_now - (c["claimedAt"] or server_now)) // 60)
            flag = " — ПРОГНОЗА НЕТ, напомнить исполнителю" if mins >= FIRST_FORECAST_MIN else ""
            lines.append(f"{cid}: в работе, прогноза ещё нет (взята ~{mins} мин назад){flag}")
            waits.append(IDLE_CHECK)
        else:
            age = max(0, (server_now - c["progressAt"]) // 60)
            left = max(0, c["etaMin"] - age)
            stale = f" — НЕТ ОБНОВЛЕНИЙ {age} мин, возможно завис: спросить владельца" if age >= STALE_MIN else ""
            nxt = STALE_CHECK if stale else max(MIN_CHECK, round(left / 2))
            lines.append(f"{cid}: {c['progress']}%, прогноз ~{c['etaMin']} мин на {stamp(c['progressAt'])[11:]} "
                         f"(обновлено {age} мин назад, осталось ~{left} мин), сейчас: {header_value(c['now'])}{stale}")
            waits.append(nxt)
    lines.append(f"NEXT_CHECK_MIN={min(waits)}" if waits else "ALL_DONE")
    return lines


def cmd_progress(cli: Cli, a) -> int:
    hub = cli.reader()
    listing = hub("GET", "?status=todo,doing,blocked,review")
    cards = [c for c in listing["cards"] if not a.id or a.id in c["id"]]
    questions = {}
    for c in cards:
        if c["status"] == "blocked":
            asked = [e for e in hub("GET", f"/{c['id']}")["events"] if e["action"] == "blocked"]
            questions[c["id"]] = asked[-1]["text"] if asked else ""
    cli.say(*progress_lines(cards, listing["serverNow"], questions))
    return 0


def _covered(path: str, allowed: list[str]) -> bool:
    for rule in allowed:
        rule = rule.rstrip("/")
        if path == rule or path.startswith(rule + "/") or fnmatch.fnmatch(path, rule):
            return True
    return False


def bounds(allowed_md: str, worktree: str) -> tuple[list[str], list[str]]:
    """(paths inside the repo, lines to check by eye) from «Можно трогать»."""
    paths, by_eye = [], []
    for line in allowed_md.splitlines():
        if not line.strip():
            continue
        m = re.match(r"\s*[-*]\s*`([^`]+)`", line)
        if not m:
            by_eye.append(line.strip())
            continue
        p = os.path.expanduser(m.group(1).strip())
        if os.path.isabs(p):
            rel = os.path.relpath(os.path.realpath(p), os.path.realpath(worktree))
            if rel.startswith(".."):
                by_eye.append(line.strip())
                continue
            p = rel
        paths.append(p.removeprefix("./"))
    return paths, by_eye


def changed_files(worktree: str, base: str) -> list[str]:
    files = set(git("-C", worktree, "diff", "--name-only", f"{base}...HEAD").split("\n"))
    for line in git("-C", worktree, "status", "--porcelain", "--untracked-files=all").splitlines():
        name = line[3:]
        files.update(n.strip('"') for n in name.split(" -> "))
    return sorted(f for f in files if f)


def cmd_check(cli: Cli, a) -> int:
    try:
        head, sections = read_card_file(snapshot_path(cli, a.id))
        allowed_md, worktree, base = sections.get("Можно трогать", ""), head["worktree"], head["base"]
    except Usage:
        card = cli.reader()("GET", f"/{cli.resolve(a.id)}")  # reviewing: the card has left doing/
        allowed_md, base = card["allowed"], card["base"]
        worktree = os.path.join(need(cli.conf, "CARDS_WORKTREES"), card["project"], card["id"])
    if not os.path.isdir(worktree):
        raise Refused(f"no worktree {worktree}")
    paths, by_eye = bounds(allowed_md, worktree)
    changed = changed_files(worktree, base)
    outside = [f for f in changed if not _covered(f, paths)]
    junk = [f for f in changed if any(part in JUNK or (part.startswith(".env.") and part != ".env.example")
                                      for part in f.split("/"))]
    for title, items in (("ВНЕ ГРАНИЦ", outside), ("ЛИШНЕЕ", junk), ("ПРОВЕРИТЬ ГЛАЗАМИ", by_eye)):
        if items:
            cli.say(f"{title}:", *(f"  {i}" for i in items))
    if outside or junk:
        return 1
    cli.say(f"OK: {len(changed)} changed files, all within bounds")
    return 0


# --- entry -------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hub_cards.py", description="Dev cards on a LaneHub hub.")
    sub = p.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new")
    n.add_argument("repo"), n.add_argument("slug"), n.add_argument("title")
    n.add_argument("base", nargs="?", default="main")
    n.add_argument("priority", nargs="?", default="normal", choices=("high", "normal", "low"))
    for name in ("publish", "take", "show"):
        sub.add_parser(name).add_argument("id")
    ans = sub.add_parser("answer")
    ans.add_argument("id"), ans.add_argument("text")
    rv = sub.add_parser("review")
    rv.add_argument("id"), rv.add_argument("decision", choices=("approve", "rework")), rv.add_argument("text")
    for name in ("release", "cancel"):
        x = sub.add_parser(name)
        x.add_argument("id"), x.add_argument("reason")
    s = sub.add_parser("set")
    s.add_argument("id"), s.add_argument("percent"), s.add_argument("minutes"), s.add_argument("now")
    b = sub.add_parser("block")
    b.add_argument("id"), b.add_argument("question")
    sb = sub.add_parser("submit")
    sb.add_argument("id"), sb.add_argument("report")
    sub.add_parser("status"), sub.add_parser("init-secret")
    sub.add_parser("progress").add_argument("id", nargs="?", default="")
    sub.add_parser("check").add_argument("id")
    return p


COMMANDS = {"new": cmd_new, "publish": cmd_publish, "answer": cmd_answer, "review": cmd_review,
            "release": cmd_release_cancel, "cancel": cmd_release_cancel, "show": cmd_show, "take": cmd_take,
            "set": cmd_set, "block": cmd_block, "submit": cmd_submit, "status": cmd_status,
            "progress": cmd_progress, "check": cmd_check, "init-secret": cmd_init_secret}


def run(argv: list[str], cli: Cli) -> int:
    a = parser().parse_args(argv)
    try:
        return COMMANDS[a.cmd](cli, a)
    except Usage as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except Offline as exc:
        print(f"error: {exc} — safe to run the same command again", file=sys.stderr)
        return 3
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:], Cli(load_settings())))
