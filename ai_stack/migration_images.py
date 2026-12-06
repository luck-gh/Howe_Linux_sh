"""全服务迁移的镜像清单与目标端预下载. 从容器读取实际运行版本, 按 digest 在目标端下载."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys


SERVICES = ("new-api", "sub2api", "9router", "kiro-rs", "ai-db", "ai-redis")
DIGEST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}")


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def running_images():
    """仅读取容器镜像 ID 和镜像仓库摘要, 不输出环境变量."""
    images = {}
    for name in SERVICES:
        image_id = docker("container", "inspect", "--format", "{{.Image}}", name)
        digests = json.loads(docker("image", "inspect", "--format", "{{json .RepoDigests}}", image_id))
        if not digests or any(not DIGEST.fullmatch(value) for value in digests):
            raise ValueError(f"{name} 缺少可从仓库下载的镜像摘要")
        images[name] = sorted(digests)[0]
    return images


def cache(images, byte_budget):
    """核对源清单, 在目标的 Docker 数据盘上按摘要逐个下载."""
    if set(images) != set(SERVICES) or any(not DIGEST.fullmatch(images[name]) for name in SERVICES):
        raise ValueError("镜像清单必须包含六个服务的完整仓库摘要")
    root = Path(docker("info", "--format", "{{.DockerRootDir}}"))
    if byte_budget <= 0 or shutil.disk_usage(root).free < 2 * byte_budget + 1024**3:
        raise ValueError("目标磁盘无法覆盖源镜像逻辑大小两倍及 1 GiB 预留")
    for name in SERVICES:
        ref = images[name]
        cached = docker("image", "ls", "--quiet", "--no-trunc", ref)
        if not cached:
            subprocess.run(["docker", "pull", ref], check=True, stdout=subprocess.DEVNULL)
        actual = json.loads(docker("image", "inspect", "--format", "{{json .RepoDigests}}", ref))
        if ref not in actual:
            raise ValueError(f"{name} 本地镜像与源清单摘要不符")
        print(f"{name} {'cached' if cached else 'downloaded'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    target = commands.add_parser("cache")
    target.add_argument("logical_bytes", type=int)
    args = parser.parse_args()
    if args.command == "list":
        print(json.dumps(running_images()))
    else:
        cache(json.load(sys.stdin), args.logical_bytes)


if __name__ == "__main__":
    main()
