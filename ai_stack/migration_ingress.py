#!/usr/bin/env python3
"""只读检查源 AI 监听、Docker 写入者和可疑的旁路代理."""

import ipaddress
import json
import os
import re
import subprocess
import sys
from collections import Counter


APP_PORTS = {"new-api": 13000, "sub2api": 13001, "kiro-rs": 13002, "9router": 13003}
SERVICES = set(APP_PORTS) | {"ai-db", "ai-redis"}
KNOWN_PUBLIC_TCP = {"caddy", "sing-box", "sshd", "frps"}
PROXY_PROCESSES = {"frpc", "nginx", "haproxy", "traefik", "envoy", "cloudflared",
                   "socat", "autossh", "stunnel", "stunnel4", "rinetd", "tinyproxy", "xinetd"}
SAFE_NAME = re.compile(r"[A-Za-z0-9_.@-]{1,100}")


def command(*args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise ValueError(f"{args[0]} 只读查询失败")
    return result.stdout


def require(condition, message):
    if not condition:
        raise ValueError(message)


def names(values):
    return ",".join(sorted(name if SAFE_NAME.fullmatch(name) else "unrecognized-name" for name in values))


def docker_checks():
    active = set(command("docker", "ps", "--format", "{{.Names}}").splitlines())
    require(active == SERVICES,
            f"Docker 运行容器不匹配 extra={names(active - SERVICES)} missing={names(SERVICES - active)}")
    containers = {item["Name"].lstrip("/"): item
                  for item in json.loads(command("docker", "inspect", *sorted(SERVICES)))}
    require(set(containers) == SERVICES, "Docker 容器详情与运行清单不一致")
    networks = set()
    for name, item in containers.items():
        config = item["HostConfig"]
        require(item["State"]["Running"] and config["RestartPolicy"]["Name"] in {"no", "unless-stopped"},
                f"容器运行状态或重启策略不满足停写: {name}")
        bindings = config["PortBindings"] or {}
        ports = [(bind["HostIp"], bind["HostPort"]) for values in bindings.values() for bind in values]
        if name in APP_PORTS:
            require(ports and all(ip in {"127.0.0.1", "::1"} and port == str(APP_PORTS[name])
                                  for ip, port in ports), f"AI 容器存在未经覆盖的发布端口: {name}")
        else:
            require(not ports, f"数据库或 Redis 发布到宿主机: {name}")
        network = item["NetworkSettings"]["Networks"]
        require(len(network) == 1, f"AI 容器加入非预期网络数量: {name}")
        networks.update(network)
    require(len(networks) == 1, "AI 容器分属多个 Docker 网络")
    output = json.loads(command("docker", "network", "inspect", next(iter(networks))))
    attached = {item["Name"] for item in (output[0]["Containers"] or {}).values()}
    require(attached == SERVICES, f"Docker 网络出现额外成员 extra={names(attached - SERVICES)} missing={names(SERVICES - attached)}")


def ssh_socket_active():
    output = command("systemctl", "show", "ssh.socket", "-p", "ActiveState", "-p", "Listen")
    if "ActiveState=active" not in output.splitlines():
        return False
    for line in output.splitlines():
        if not line.startswith("Listen="):
            continue
        for endpoint in re.findall(r"(\S+) \(Stream\)", line.removeprefix("Listen=")):
            if endpoint == "22" or endpoint.rpartition(":")[2] == "22":
                return True
    return False


def listener_checks():
    loopback = set()
    unknown = set()
    frps = False
    socket_activation = None
    ports = set(APP_PORTS.values())
    for row in command("ss", "-H", "-ltnp").splitlines():
        fields = row.split(maxsplit=5)
        require(len(fields) >= 5, "TCP 监听查询返回无法识别的记录")
        address, separator, port_text = fields[3].rpartition(":")
        require(separator and port_text.isdigit(), "TCP 监听查询的本地端口无法识别")
        port = int(port_text)
        host = address.strip("[]").split("%", 1)[0]
        try:
            local = host != "*" and ipaddress.ip_address(host).is_loopback
        except ValueError:
            raise ValueError("TCP 监听查询的本地地址格式无法识别") from None
        owners = re.findall(r'\("([^"]+)",pid=(\d+)', fields[5]) if len(fields) == 6 else []
        processes = {name for name, _ in owners}
        if port in ports:
            require(host in {"127.0.0.1", "::1"}, f"AI 端口未绑定指定回环: tcp/{port}")
            loopback.add(port)
        if not local:
            unknown_processes = processes - KNOWN_PUBLIC_TCP if processes else {"unknown-owner"}
            systemd_owners = {pid for name, pid in owners if name == "systemd"}
            if port == 22 and systemd_owners == {"1"}:
                if socket_activation is None:
                    socket_activation = ssh_socket_active()
                if socket_activation:
                    unknown_processes.discard("systemd")
            for process in unknown_processes:
                unknown.add(f"{names([process])}/tcp/{port}/non-loopback")
        frps |= "frps" in processes
    require(not unknown, "发现待核对的非回环 TCP 监听: " + ",".join(sorted(unknown)))
    require(loopback == ports, "缺少 AI 回环 TCP 监听: " + ",".join(map(str, sorted(ports - loopback))))
    process_rows = [row.split(maxsplit=1) for row in command("ps", "-e", "-o", "pid=,comm=").splitlines()]
    process_names = {name for _, name in process_rows}
    require(not process_names & PROXY_PROCESSES, "发现待核对的旁路代理进程: " + names(process_names & PROXY_PROCESSES))
    if frps or "frps" in process_names:
        require(command("systemctl", "show", "frps.service", "-p", "ActiveState", "--value").strip() == "active",
                "发现 frps 进程，但不属于已确认的 frps.service")
        pid = command("systemctl", "show", "frps.service", "-p", "MainPID", "--value").strip()
        require({active_pid for active_pid, name in process_rows if name == "frps"} == {pid},
                "发现不属于已确认 frps.service 的 FRP 进程")
        print("FRP_SERVER_PRESENT_NO_LOCAL_FRPC")
    else:
        print("FRP_SERVER_NOT_OBSERVED")


def main():
    try:
        require(os.geteuid() == 0, "检查 TCP 监听进程和 Docker 网络需要 root")
        if sys.argv[1:] == ['--connections']:
            # 仅输出连接 AI 回环端口的客户端进程类别, 不输出对端地址、PID 或请求内容.
            expression = '( ' + ' or '.join(f'dport = :{port}' for port in APP_PORTS.values()) + ' )'
            counts = Counter()
            for line in command('ss', '-Hntp', 'state', 'established', expression).splitlines():
                fields = line.split(maxsplit=4)
                require(len(fields) >= 4, '无法解析 AI 连接')
                port = int(fields[3].rpartition(':')[2])
                require(port in APP_PORTS.values(), '查询返回其他目标端口')
                owners = re.findall(r'\("([^"]+)",pid=', fields[4]) if len(fields) == 5 else []
                owner = ','.join(sorted(set(owners) & {'caddy', 'sshd', 'docker-proxy'})) or 'other'
                counts[port, owner] += 1
            print('ai_client_connections=' + str(sum(counts.values())))
            for (port, owner), count in sorted(counts.items()):
                print(f'port={port} process={owner} connections={count}')
            return 0
        require(not sys.argv[1:], '仅接受 --connections 或无参数')
        docker_checks()
        listener_checks()
        print("AI_INGRESS_LOCAL_VERIFIED_RUNNING_DOCKER_SIX_LOOPBACK_FOUR")
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"AI 入口核查失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
