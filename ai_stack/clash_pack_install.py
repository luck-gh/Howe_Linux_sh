"""在私有副本校验服务包订阅, 按已核对的源码基线安装菜单、生成器及客户端 YAML."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import yaml


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def replace_file(source, dest):
    """在目标文件系统原子替换, 保留线上用户、权限."""
    stat = dest.stat()
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
        scratch = Path(tmp.name)
    try:
        shutil.copyfile(source, scratch)
        os.chown(scratch, stat.st_uid, stat.st_gid)
        os.chmod(scratch, stat.st_mode & 0o7777)
        scratch.replace(dest)
    finally:
        scratch.unlink(missing_ok=True)


def verify_pack_layout(before, after, groups):
    """核对初始化服务包时允许修改的节点说明与出口组."""
    proxies_before, proxies_after = (doc.pop("proxies") for doc in (before, after))
    if len(proxies_before) != len(proxies_after):
        raise ValueError("候选配置改变了节点数量")
    for old, new in zip(proxies_before, proxies_after):
        if old["name"].startswith("[静态] 服务包: ") and new["name"].startswith("[静态] 服务包: "):
            old.pop("name")
            new.pop("name")
        if old != new:
            raise ValueError("候选配置改变了节点定义")
    before.pop("proxy-groups")
    after.pop("proxy-groups")
    expected = ["VPS 节点"] + [name for name in ("静态IP", "外购") if name in groups]
    if groups["高速"]["proxies"] != expected or before != after:
        raise ValueError("高速组候选或订阅配置边界校验失败")


def verify_output(original, candidate, core, core_dir, rules_only):
    """逐份核对允许变动的字段, 并用 Mihomo 解析候选配置."""
    before, after = (yaml.safe_load(p.read_bytes()) for p in (original, candidate))
    rules_changed = before.pop("rules") != after.pop("rules")
    groups = {g["name"]: g for g in after["proxy-groups"]}
    if rules_only:
        # 规范化后比较保留 YAML 类型, 避免把 true 与 1 等值看待.
        if yaml.safe_dump(before) != yaml.safe_dump(after):
            raise ValueError("仅规则发布的候选改变了 rules 以外的字段")
    else:
        verify_pack_layout(before, after, groups)
    subprocess.run([core, "-t", "-d", core_dir, "-f", candidate], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return "静态IP" in groups, "外购" in groups, rules_changed


def install(args):
    sources = Path(__file__).resolve().parent
    base = args.base.resolve()
    repository = args.repository.resolve()
    menu, generator = sources / "clash.sh", sources / "doc/clash_subs.py"
    changes = [(repository / "ai_stack/clash.sh", menu),
               (repository / "ai_stack/doc/clash_subs.py", generator),
               (base / "clash_subs.py", generator)]
    expected = json.loads(args.baseline.read_text())
    if [digest(path) for path, _ in changes] != expected:
        raise ValueError("服务器源码与已核对基线不一致")
    if (base / ".clash-publish").exists():
        raise ValueError("未完成的发布需要先恢复")
    if args.rules_only and digest(menu) != expected[0]:
        raise ValueError("仅规则发布要求菜单候选与线上菜单完全相同")
    subprocess.run(["bash", "-n", menu], check=True)
    args.backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pack-candidate-", dir=args.backups) as tmp:
        stage = Path(tmp) / "clash"
        stage.mkdir(mode=0o700)
        host_input = Path(str(base) + ".ssh-ipv4.yaml")
        if host_input.is_symlink() or not host_input.is_file():
            raise ValueError("请先确认本机管理入口")
        candidate_input = Path(str(stage) + ".ssh-ipv4.yaml")
        shutil.copyfile(host_input, candidate_input)
        for name in ("template.yaml", "defaults.yaml", "subs.yaml"):
            shutil.copyfile(base / name, stage / name)
        subs = yaml.safe_load((stage / "subs.yaml").read_bytes())["subscriptions"]
        originals = {p: digest(p) for p, _ in changes}
        inputs = {base / n: digest(stage / n) for n in ("template.yaml", "defaults.yaml", "subs.yaml")}
        inputs[host_input] = digest(candidate_input)
        outputs = []
        for sub in subs:
            token = sub["token"]
            if not token or Path(token).name != token or token in (".", ".."):
                raise ValueError("订阅目录名无效")
            ref = Path("output") / token / "clash.yaml"
            current, target = base / ref, stage / ref
            target.parent.mkdir(parents=True)
            shutil.copyfile(current, target)
            originals[current] = digest(target)
            outputs.append((current, target))
        if not outputs:
            raise ValueError("没有可发布的已登记订阅")
        subprocess.run([sys.executable, generator, "--base", stage, "pack-routes", "--apply"],
                       check=True, stdout=subprocess.DEVNULL)
        counts = [verify_output(old, new, args.core, args.core_dir, args.rules_only) for old, new in outputs]
        print(f"CHECKED={len(counts)} STATIC={sum(x for x, _, _ in counts)} "
              f"EXTERNAL={sum(y for _, y, _ in counts)}", flush=True)
        if args.rules_only:
            if any(originals[dest] != digest(src) for dest, src in changes[1:]):
                raise ValueError("仅规则发布不能覆盖生成器, 请先完成三脚本差异审阅及合并")
            changes = []
            outputs = [pair for pair, (_, _, changed) in zip(outputs, counts) if changed]
            print(f"CHANGED_GENERATORS={len(changes)} CHANGED_SUBSCRIPTIONS={len(outputs)}", flush=True)
        if not args.publish:
            return
        changes.extend(outputs)
        if any(digest(path) != value for path, value in (originals | inputs).items()):
            raise ValueError("准备期间线上配置或源码已改变, 请重新核对")
        if not changes:
            print("PUBLISHED=0 BACKUP=none")
            return
        backup = Path(tempfile.mkdtemp(prefix="pack-before-", dir=args.backups))
        for i, (dest, _) in enumerate(changes):
            shutil.copyfile(dest, backup / str(i))
        (backup / "files.json").write_text(json.dumps([
            [str(dest), digest(source), originals[dest]] for dest, source in changes
        ]))
        with contextlib.ExitStack() as undo:
            for i, (dest, source) in enumerate(changes):
                replace_file(source, dest)
                undo.callback(replace_file, backup / str(i), dest)
                if digest(dest) != digest(source):
                    raise ValueError("发布后摘要校验失败")
            undo.pop_all()
        print(f"PUBLISHED={len(outputs)} BACKUP={backup.name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True,
                        help="JSON 数组, 依次为原菜单、仓库生成器、运行生成器的 SHA-256")
    parser.add_argument("--backups", type=Path, required=True)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--core-dir", type=Path, required=True)
    parser.add_argument("--rules-only", action="store_true",
                        help="仅发布规则已变化的订阅, 禁止替换生成器、节点和分组")
    parser.add_argument("--publish", action="store_true", help="验证通过后发布, 默认只验证")
    args = parser.parse_args()
    os.umask(0o077)
    with open("/run/clash_subs.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        directory = os.open(args.base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            install(args)
        finally:
            os.close(directory)


if __name__ == "__main__":
    main()
