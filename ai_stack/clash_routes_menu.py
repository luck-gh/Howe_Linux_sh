"""Clash 服务包编辑器. 只在最终保存时调用一次受锁的生成器 CLI."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import unicodedata

import yaml

from doc import clash_subs as packs


KEYS = list(packs.PACK_LABELS)
CHANNELS = list(packs.CHANNELS)


def number(value, maximum):
    if not value.isascii() or not value.isdecimal() or len(value) > 6 or not 1 <= int(value) <= maximum:
        raise ValueError(f"编号应在 1 到 {maximum} 之间")
    return int(value) - 1


class Editor:
    def __init__(self, base, name):
        self.base, self.name = base, name
        defs, _, named = packs.route_scope(base, name)
        self.view = packs.route_view(base, defs, named)
        self.routes = dict(self.view["pack_routes"])
        self.rules = dict(self.view["pack_rules"])
        self.pack = None
        self.cursor = 0
        self.edit = None
        self.discard = False
        self.done = False
        self.status = ""
        self.validate(self.rules)

    def validate(self, rules):
        try:
            packs.resolve_pack_rules({"pack_rules": rules}, {"pack_rules": self.view["parent_rules"]})
        except SystemExit as exc:
            raise ValueError(str(exc)) from None

    def route(self, key):
        return self.routes.get(key, self.view["parent_routes"][key])

    def entries(self):
        return self.rules.get(self.pack, self.view["parent_rules"][self.pack])

    def changed(self, key):
        return (self.routes.get(key) != self.view["pack_routes"].get(key)
                or self.rules.get(key) != self.view["pack_rules"].get(key))

    def dirty(self):
        return any(self.changed(key) for key in KEYS)

    def size(self):
        return len(self.entries()) if self.pack else len(KEYS)

    def render(self):
        scope = self.name or "全局默认"
        title = f"Clash 分流 / {scope}" + ("   * 未保存" if self.dirty() else "")
        if self.pack:
            channel = self.route(self.pack)
            inherited = "继承" if self.pack not in self.rules else "自定义"
            title += f" / {packs.PACK_LABELS[self.pack]} → {packs.CHANNELS[channel]} ({inherited})"
            source = self.view["pack_rules"].get(self.pack, self.view["parent_rules"][self.pack])
            rows = [(f"{i:>3}   {entry}", i > len(source) or entry != source[i - 1])
                    for i, entry in enumerate(self.entries(), 1)]
            head = [title, "D 精确域名   S 后缀   K 关键词   4 IPv4 CIDR   6 IPv6 CIDR",
                    f"共 {len(rows)} 条    编号 / 类型 / 匹配值"]
            help_line = "5 E 编辑   5 K 改类型   5 S 域名   A S 域名   5 X 删除"
        else:
            counts = Counter(self.route(key) for key in KEYS)
            labels = [f"{packs.CHANNELS[c]}({i}) {counts[c]}包" for i, c in enumerate(CHANNELS, 1)]
            head = [title, "  ".join(labels[:3]), "  ".join(labels[3:])]
            if self.view["unavailable"]:
                head += ["不可用  " + "、".join(packs.CHANNELS[c] for c in self.view["unavailable"])
                         + "  ·  保留编号，沿用可用路由"]
            head += ["  编号与服务包名           渠道"]
            rows = []
            for i, key in enumerate(KEYS, 1):
                label = packs.PACK_LABELS[key]
                padding = " " * (22 - width(label))
                rows.append((f"{i:>3}   {label}{padding}{CHANNELS.index(self.route(key)) + 1}",
                             self.changed(key)))
            help_line = "5 1 改渠道   2 E 编辑包内规则   2 R 恢复该包"
        reset = "恢复继承" if self.name else "恢复内置"
        foot = [help_line, f"↑↓ 移动   回车编辑   Esc 取消   S 保存全部   R {reset}   0 返回",
                self.status]
        return head, rows, foot

    def prompt(self):
        if self.discard:
            return "有未保存修改，确认丢弃？[y/N] "
        if self.edit is not None:
            return f"[{self.edit + 1}] " + ("类型和值 > " if self.pack else "渠道 1–5 或 E > ")
        return "> "

    def begin(self, index):
        self.edit = index
        self.cursor = index

    def cancel(self):
        self.edit = None
        self.discard = False
        self.status = "已取消当前输入"

    def back(self):
        if self.pack:
            self.cursor, self.pack = KEYS.index(self.pack), None
        elif self.dirty():
            self.discard = True
        else:
            self.done = True

    def save(self):
        if not self.dirty():
            self.status = "没有暂存修改"
            return
        payload = {"revision": self.view["revision"], "pack_routes": self.routes, "pack_rules": self.rules}
        cmd = [sys.executable, "-B", str(Path(self.base) / "clash_subs.py"), "--base", self.base,
               "pack-routes", "--save"]
        if self.name is not None:
            cmd.extend(["--name", self.name])
        result = subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True)
        if result.returncode:
            raise ValueError(result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "保存失败")
        self.view["pack_routes"] = dict(self.routes)
        self.view["pack_rules"] = dict(self.rules)
        self.view["revision"] = result.stdout.strip()
        self.status = "已保存并更新订阅规则"

    def change_rules(self, new):
        self.validate(new)
        self.rules = new
        self.cursor = max(0, min(self.cursor, self.size() - 1))

    def command(self, line):
        self.status = ""
        fields = line.upper().split()
        if self.discard:
            self.discard = False
            self.done = fields == ["Y"]
            return
        if self.edit is not None:
            index, self.edit = self.edit, None
            if not fields:
                return
            fields.insert(0, str(index + 1))
        if not fields:
            if self.size():
                self.begin(self.cursor)
            else:
                self.status = "空列表，可用 A 添加规则"
            return
        if fields == ["0"]:
            self.back()
        elif fields == ["S"]:
            self.save()
        elif fields == ["R"]:
            if self.pack:
                new = dict(self.rules)
                new.pop(self.pack, None)
                self.change_rules(new)
            else:
                self.routes, self.rules = {}, {}
        elif self.pack and fields[0] == "A":
            item = packs.parse_pack_rule(" ".join(fields[1:]))
            self.change_rules({**self.rules, self.pack: [*self.entries(), item]})
            self.cursor = self.size() - 1
        else:
            index = number(fields[0], self.size())
            self.cursor = index
            if len(fields) == 1:
                self.begin(index)
            elif self.pack:
                self.rule_command(index, fields[1:])
            elif len(fields) == 2:
                self.pack_command(KEYS[index], fields[1])
            else:
                raise ValueError("请输入包编号及渠道编号，或编号 E / R")

    def pack_command(self, key, action):
        if action == "E":
            self.pack, self.cursor = key, 0
        elif action == "R":
            new = dict(self.rules)
            new.pop(key, None)
            self.validate(new)
            self.rules = new
            self.routes.pop(key, None)
        else:
            target = CHANNELS[number(action, len(CHANNELS))]
            if target in self.view["unavailable"]:
                raise ValueError(f"{packs.CHANNELS[target]} 不可用，未暂存")
            self.routes[key] = target

    def rule_command(self, index, args):
        if args == ["E"]:
            self.begin(index)
            return
        rows = list(self.entries())
        if args == ["X"]:
            rows.pop(index)
        else:
            if len(args) == 1 and args[0] in packs.RULE_TYPES:
                args.append(rows[index].split()[1])
            rows[index] = packs.parse_pack_rule(" ".join(args))
        if rows != self.entries():
            self.change_rules({**self.rules, self.pack: rows})

    def enter(self, text):
        try:
            self.command(text)
        except ValueError as exc:
            self.status = f"错误  {exc}"


def width(text):
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text)


def plain(editor):
    # 按行读取, 不预读外层 Bash 菜单的下一条命令.
    while not editor.done:
        head, rows, foot = editor.render()
        print(*head, *[("* " if dirty else "  ") + value for value, dirty in rows], *foot, sep="\n")
        print(editor.prompt(), flush=True)
        line = bytearray()
        while True:
            char = os.read(0, 1)
            if not char:
                if editor.dirty():
                    raise SystemExit("输入中断，未保存暂存修改")
                return
            if char == b"\n":
                break
            line.extend(char)
        editor.enter(line.decode("utf8"))


def screen(win, editor, curses):
    """交给 ncurses 做屏幕差分. 无按键时阻塞, 不刷新状态、不启动子进程."""
    curses.set_escdelay(90)
    modified = curses.A_BOLD
    if curses.has_colors():
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_YELLOW, -1)
        modified |= curses.color_pair(1)
    top = 0
    line, pos = "", 0
    while not editor.done:
        height, cols = win.getmaxyx()
        head, rows, foot = editor.render()
        page = max(1, height - len(head) - len(foot) - 1)
        top = max(0, min(top, editor.cursor, len(rows) - page))
        if editor.cursor >= top + page:
            top = editor.cursor - page + 1

        def draw(y, text, attr=0):
            if y < 0 or y >= height or cols < 2:
                return
            text = "".join(c for c in text if c.isprintable())
            while width(text) >= cols:
                text = text[:-1]
            win.addstr(y, 0, text, attr)

        win.erase()
        for y, value in enumerate(head):
            draw(y, value, curses.A_BOLD if not y else 0)
        for index in range(top, min(len(rows), top + page)):
            value, dirty = rows[index]
            attr = modified if dirty else 0
            if index == editor.cursor:
                attr |= curses.A_REVERSE
            draw(index - top + len(head), ("* " if dirty else "  ") + value, attr)
        for y, value in enumerate(foot):
            draw(height - len(foot) - 1 + y, value, modified if y == 2 else 0)
        prompt = editor.prompt()
        start = max(0, pos - max(1, cols - width(prompt) - 2))
        draw(height - 1, prompt + line[start:])
        win.move(height - 1, min(cols - 1, width(prompt) + pos - start))
        win.refresh()
        key = win.get_wch()
        if key == curses.KEY_RESIZE:
            continue
        if key == "\x1b":
            editor.cancel()
            line, pos = "", 0
        elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_NPAGE, curses.KEY_PPAGE):
            if editor.edit is None and not editor.discard and not line:
                step = {curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                        curses.KEY_NPAGE: page, curses.KEY_PPAGE: -page}[key]
                editor.cursor = max(0, min(editor.size() - 1, editor.cursor + step))
        elif key in ("\r", "\n", curses.KEY_ENTER):
            editor.enter(line)
            line = editor.entries()[editor.edit] if editor.pack and editor.edit is not None else ""
            pos = len(line)
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            if pos:
                line = line[:pos - 1] + line[pos:]
                pos -= 1
        elif key == curses.KEY_DC:
            line = line[:pos] + line[pos + 1:]
        elif key in (curses.KEY_HOME, "\x01"):
            pos = 0
        elif key in (curses.KEY_END, "\x05"):
            pos = len(line)
        elif key == curses.KEY_LEFT:
            pos = max(0, pos - 1)
        elif key == curses.KEY_RIGHT:
            pos = min(pos + 1, len(line))
        elif key == "\x15":
            line, pos = "", 0
        elif isinstance(key, str) and key.isascii() and key.isprintable() and len(line) < 300:
            line = line[:pos] + key + line[pos:]
            pos += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--name")
    args = parser.parse_args()
    editor = Editor(args.base, args.name)
    if sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb":
        import curses
        curses.wrapper(screen, editor, curses)
    else:
        plain(editor)


if __name__ == "__main__":
    try:
        main()
    except (OSError, UnicodeError, yaml.YAMLError, ValueError) as exc:
        sys.exit(f"分流编辑未完成，请检查配置或终端 ({type(exc).__name__})")
    except KeyboardInterrupt:
        sys.exit("已取消分流编辑")
