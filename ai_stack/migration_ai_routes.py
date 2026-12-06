#!/usr/bin/env python3
"""从已签封 Caddy 围栏 JSON 提取 AI 入口和同域风险, 不访问运行服务."""

import argparse
import json
from pathlib import Path
import re

import migration_caddyfile as fence


AI = {"127.0.0.1:13000": "New-API", "127.0.0.1:13001": "Sub2API",
      "127.0.0.1:13002": "kiro-rs", "127.0.0.1:13003": "9router"}
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
PUBLIC_PATHS = {"/", "/*", "/api/*", "/v1/*"}
MIDDLEWARE = {"encode", "headers", "vars", "rewrite", "log_append", "request_body"}
OTHER_ENDPOINT = {"reverse_proxy", "file_server", "static_response"}


def matches(pattern, host):
    return host.endswith(pattern[1:]) if pattern.startswith("*.") else pattern == host


def possible(groups, host):
    return all(any(matches(pattern, host) for pattern in group) for group in groups)


def walk(routes, hosts=(), paths=(), uncertain=False):
    for route in routes:
        for matcher in route.get("match", [{}]) or [{}]:
            host_group = tuple(value.lower() for value in matcher.get("host", ()))
            path_group = tuple(matcher.get("path", ()))
            host_exact = all(HOST.fullmatch(value.removeprefix("*.")) for value in host_group)
            current_hosts = hosts + ((host_group,) if host_group and host_exact else ())
            current_paths = paths + ((path_group,) if path_group else ())
            unknown = uncertain or not host_exact or bool(matcher.keys() - {"host", "path"})
            for handler in route.get("handle", []):
                kind = handler["handler"]
                if kind == "subroute":
                    yield from walk(handler.get("routes", []), current_hosts, current_paths, unknown)
                    if handler.get("errors"):
                        yield "unknown", current_hosts, (), True
                    continue
                if kind == "reverse_proxy":
                    upstream = handler.get("upstreams", [])
                    service = AI.get(upstream[0].get("dial")) if len(upstream) == 1 else None
                    if service is not None:
                        yield service, current_hosts, current_paths, unknown
                        continue
                if kind in OTHER_ENDPOINT:
                    uncertain_endpoint = unknown or any(
                        value.startswith("*.") for group in current_hosts for value in group
                    ) or not current_hosts
                    yield "other", current_hosts, (), uncertain_endpoint
                elif kind not in MIDDLEWARE:
                    yield "unknown", current_hosts, (), True


def routes_report(servers, redact):
    routes = []
    for server in servers.values():
        routes.extend(walk(server.get("routes", [])))
        if server.get("errors"):
            routes.append(("unknown", (), (), True))
    others = [route for route in routes if route[0] in {"other", "unknown"}]
    records = {}
    all_hosts = set()
    staged = []
    for service, host_groups, path_groups, uncertain in routes:
        if service in {"other", "unknown"}:
            continue
        candidates = {pattern for group in host_groups for pattern in group if "*" not in pattern}
        exact = sorted(host for host in candidates if possible(host_groups, host)
                       and any(all("*" not in pattern for pattern in group) for group in host_groups))
        all_hosts.update(exact)
        staged.append((service, exact, path_groups, uncertain))
    labels = {host: f"host_{index}" for index, host in enumerate(sorted(all_hosts), 1)}
    for service, exact, path_groups, uncertain in staged:
        path_known = all(path in PUBLIC_PATHS for group in path_groups for path in group)
        for host in exact or [None]:
            other = "not_detected"
            if host is None:
                other = "needs_review"
            else:
                overlapping = [item for item in others if possible(item[1], host)]
                if any(item[0] == "other" and not item[3] for item in overlapping):
                    other = "detected"
                elif overlapping:
                    other = "needs_review"
            review = uncertain or not path_known or host is None
            record = {
                "service": service,
                "host": labels[host] if redact and host is not None else host,
                "path_match_groups": [list(group) for group in path_groups] if path_known else None,
                "matcher_review": review,
                "other_routes_on_host": other,
                "whole_host_cutover": "shared_host" if other == "detected" else (
                    "needs_review" if review or other == "needs_review" else "no_other_route_detected_in_config"),
            }
            records[json.dumps(record, sort_keys=True)] = record
    return list(records.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="现有 Caddy 围栏准备包")
    parser.add_argument("--redact", action="store_true", help="以稳定编号替换 AI 主机名")
    args = parser.parse_args()
    try:
        fence.check(args.directory)
        baseline = json.loads(fence.bounded_read(args.directory / "baseline.json"))
        records = routes_report(baseline["apps"]["http"]["servers"], args.redact)
        fence.require({row["service"] for row in records} == set(AI.values()), "未能完整解析四个 AI 服务的路由")
    except (ValueError, OSError, KeyError, TypeError, AttributeError, fence.FenceError):
        parser.exit(1, "AI 域名盘点失败：围栏包或路由格式无法安全解析\n")
    print(json.dumps({"routes": records}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
