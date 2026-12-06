"""核对和清理迁移脚本留下的重复 pre-migrate 备份点. 仅接受内容逐文件一致的旧副本."""
import argparse
import hashlib
from pathlib import Path
import re
import shutil
import stat


POINT = re.compile(r"(\d{8}-\d{6})(?:\.pre-migrate\.(\d+))?")
ROOT = Path("/var/backups/howe")


def manifest(directory):
    """返回历史点内普通文件的名称和摘要. 不跟随链接, 不遍历子目录."""
    digests = {}
    for path in sorted(directory.iterdir()):
        if not stat.S_ISREG(path.lstat().st_mode) or path.is_mount():
            return None
        with path.open("rb") as content:
            digests[path.name] = hashlib.file_digest(content, "sha256").hexdigest()
    if not {"manifest.json", "migrate-manifest.json", "migration.json"} <= digests.keys():
        return None
    return tuple(digests.items())


def duplicates(root):
    """同一时间戳中优先保留正式点, 缺正式点时保留最近的同内容副本."""
    if root.resolve(strict=True) != root:
        raise ValueError("备份根目录经过符号链接")
    groups = {}
    for path in root.iterdir():
        name = POINT.fullmatch(path.name)
        if name and stat.S_ISDIR(path.lstat().st_mode) and not path.is_mount():
            groups.setdefault(name[1], []).append((name[2], path))
    for items in groups.values():
        if len(items) < 2:
            continue
        seen = {}
        for attempt, path in sorted(items, key=lambda item: (item[0] is None, int(item[0] or 0)), reverse=True):
            signature = manifest(path)
            if signature is None:
                continue
            if attempt and signature in seen:
                yield path, seen[signature]
            else:
                seen[signature] = path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["inspect", "clean-duplicates"])
    args = parser.parse_args()
    before = shutil.disk_usage(ROOT).free
    count = 0
    for path, kept in duplicates(ROOT):
        print(f"duplicate={path.name} retained={kept.name}", flush=True)
        if args.action == "clean-duplicates":
            for member in path.iterdir():
                member.unlink()
            path.rmdir()
        count += 1
    print(f"duplicate_points={count} free_before={before} free_after={shutil.disk_usage(ROOT).free}")


if __name__ == "__main__":
    main()
