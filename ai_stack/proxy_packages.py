"""准备并验证代理候选软件包和回退软件包."""

import hashlib
import io
import json
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen


SING_BOX = Path("/usr/local/bin/sing-box")
CADDY = Path("/usr/bin/caddy")
APT_ARCHIVES = Path("/var/cache/apt/archives")
RELEASE = "https://github.com/SagerNet/sing-box/releases/download"
API = "https://api.github.com/repos/SagerNet/sing-box/releases/tags"
MAX_ARCHIVE = 96 << 20


class PackageError(RuntimeError):
    """代理软件包未通过准备或验证."""


def command(label, *args, cwd=None):
    try:
        return subprocess.run(
            args, cwd=cwd, check=True, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=120,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise PackageError(f"{label}失败") from None


def fetch(url, limit):
    try:
        with urlopen(url, timeout=45) as response:
            result = response.read(limit + 1)
    except (OSError, URLError):
        raise PackageError("读取 sing-box 官方发布资源失败") from None
    if len(result) > limit:
        raise PackageError("sing-box 发布资源超过大小限制")
    return result


def verify_digest(data, expected, label):
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise PackageError(f"{label}缺少有效的官方 SHA256")
    if hashlib.sha256(data).hexdigest() != expected:
        raise PackageError(f"{label} SHA256 不匹配")


def sing_box_binary(version):
    tag = f"v{version}"
    folder = f"sing-box-{version}-linux-amd64"
    archive = f"{folder}.tar.gz"
    url = f"{RELEASE}/{tag}/{archive}"
    try:
        metadata = json.loads(fetch(f"{API}/{tag}", 1 << 20))
        asset, = [item for item in metadata["assets"] if item["name"] == archive]
        if metadata["tag_name"] != tag or metadata["draft"] or metadata["prerelease"]:
            raise ValueError
        if asset["browser_download_url"] != url or not 0 < asset["size"] <= MAX_ARCHIVE:
            raise ValueError
        digest = asset["digest"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError
    except (KeyError, TypeError, UnicodeError, ValueError):
        raise PackageError("sing-box 官方发布元数据无效或缺少摘要") from None
    data = fetch(url, asset["size"])
    if len(data) != asset["size"]:
        raise PackageError("sing-box 发布包长度与官方记录不符")
    verify_digest(data, digest[7:], "sing-box 发布包")
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as bundle:
            member, = [item for item in bundle.getmembers() if item.name == f"{folder}/sing-box"]
            if not member.isfile() or not 0 < member.size <= MAX_ARCHIVE:
                raise ValueError
            return bundle.extractfile(member).read()
    except (EOFError, OSError, ValueError, tarfile.TarError):
        raise PackageError("sing-box 发布包内的二进制成员无效") from None


def caddy_digest(version):
    output = command("查询 Caddy apt 版本摘要", "apt-cache", "show", f"caddy={version}")
    digests = {
        digest.decode()
        for record in output.split(b"\n\n")
        if re.search(rb"(?m)^Version: " + re.escape(version.encode()) + rb"$", record)
        and re.search(rb"(?m)^Architecture: amd64$", record)
        for digest in re.findall(rb"(?m)^SHA256: ([0-9a-f]{64})$", record)
    }
    if len(digests) != 1:
        raise PackageError("Caddy apt 版本缺少唯一的官方 SHA256")
    return digests.pop()


def caddy_package(version):
    expected = caddy_digest(version)
    candidates = list(APT_ARCHIVES.glob(f"caddy_{version}_amd64*.deb"))
    if not candidates:
        with tempfile.TemporaryDirectory(prefix="howe-caddy-") as directory:
            command("下载 Caddy 软件包", "apt-get", "download", f"caddy={version}", cwd=directory)
            return checked_package(list(Path(directory).glob("*.deb")), expected)
    return checked_package(candidates, expected)


def checked_package(candidates, expected):
    if len(candidates) != 1 or candidates[0].is_symlink() or not candidates[0].is_file():
        raise PackageError("未找到唯一的 Caddy 本地软件包")
    data = candidates[0].read_bytes()
    verify_digest(data, expected, "Caddy 软件包")
    return data


def check_versions(current, target):
    for versions in (current, target):
        for name in ("sing-box", "caddy"):
            if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", versions[name]):
                raise PackageError(f"{name} 版本格式无效")


def stage(directory: Path, current: dict[str, str], target: dict[str, str]) -> None:
    """在私有事务目录准备本轮候选包和回退包."""
    check_versions(current, target)
    try:
        versions = {"old": current, "new": target}
        artifacts = {
            "sing-box.old": SING_BOX.read_bytes(),
            "sing-box.new": sing_box_binary(target["sing-box"]),
            **{f"caddy.{role}.deb": caddy_package(value["caddy"]) for role, value in versions.items()},
        }
        for name, data in artifacts.items():
            path = directory / name
            with path.open("xb") as output:
                path.chmod(0o700 if name.startswith("sing-box") else 0o600)
                output.write(data)
    except OSError:
        raise PackageError("写入代理软件包或读取当前二进制失败") from None


def verify_binary(binary, version, *, sing_box):
    name = "sing-box" if sing_box else "Caddy"
    output = command(f"读取 {name} 候选版本", binary, "version")
    pattern = rb"^sing-box version " if sing_box else rb"^v"
    if not re.match(pattern + re.escape(version.encode()) + rb"(?:\s|$)", output):
        raise PackageError(f"{name} 二进制程序版本与软件包不符")
    if sing_box:
        command("验证 sing-box 配置", binary, "check", "-c", "/etc/sing-box/config.json")
    else:
        command("验证 Caddy 配置", binary, "validate", "--config", "/etc/caddy/Caddyfile", cwd="/etc/caddy")


def verify(directory: Path, current: dict[str, str], target: dict[str, str]) -> None:
    """核对旧二进制及四个产物版本, 分别验证两个代理的新旧配置兼容性."""
    check_versions(current, target)
    try:
        if (directory / "sing-box.old").read_bytes() != SING_BOX.read_bytes():
            raise PackageError("sing-box 回退二进制与当前安装不一致")
        for role, versions in (("old", current), ("new", target)):
            verify_binary(directory / f"sing-box.{role}", versions["sing-box"], sing_box=True)
            package = directory / f"caddy.{role}.deb"
            checked_package([package], caddy_digest(versions["caddy"]))
            package_version = command("核对 Caddy 包版本", "dpkg-deb", "--field", package, "Version")
            if package_version.strip() != versions["caddy"].encode():
                raise PackageError("Caddy 软件包版本与预期不符")
            with tempfile.TemporaryDirectory(prefix="howe-caddy-check-") as unpacked:
                command("解包 Caddy 以验证配置", "dpkg-deb", "--extract", package, unpacked)
                binary = Path(unpacked) / "usr/bin/caddy"
                if binary.is_symlink() or not binary.is_file():
                    raise PackageError("Caddy 软件包缺少常规程序文件")
                if role == "old" and binary.read_bytes() != CADDY.read_bytes():
                    raise PackageError("Caddy 回退软件包与当前安装不一致")
                verify_binary(binary, versions["caddy"], sing_box=False)
    except OSError:
        raise PackageError("读取待验证的代理软件包失败") from None
