#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Ravencoin 네트워크 크롤러 (GitHub Actions용)
=============================================
ravencoin_node_crawler.py를 서버 자동 실행용으로 다듬은 버전입니다.
- 콘솔 출력 대신 docs/data/latest.json 파일로 결과를 저장합니다.
- 국가별 분포뿐 아니라, 핸드셰이크 중 받는 클라이언트 버전(subver)도 함께 집계합니다.
- GitHub Actions 워크플로우(.github/workflows/crawl.yml)가 이 스크립트를 주기적으로 실행하고,
  결과 JSON을 자동으로 커밋/푸시합니다.
"""

import os
import re
import ipaddress
import socket
import struct
import hashlib
import time
import random
import json
import urllib.request
import urllib.error
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

# ── 설정 ────────────────────────────────────────────────────────────
MAX_ROUNDS = 8
MAX_WORKERS = 60
CONNECT_TIMEOUT = 20
ADDR_WAIT = 6
NODE_CAP = 8000
STAGGER_MAX = 0.3
OUTPUT_JSON = os.path.join(os.path.dirname(__file__), "docs", "data", "latest.json")
STATUS_JSON = os.path.join(os.path.dirname(__file__), "docs", "data", "status.json")
STATUS_SCHEMA_VERSION = 1
SITE_URL = "https://rusiper1000.github.io/Ravencoin-Nodes/"
HISTORY_JSON = os.path.join(os.path.dirname(__file__), "docs", "data", "history.json")
NODE_STATS_JSON = os.path.join(os.path.dirname(__file__), "docs", "data", "node_stats.json")
PATCH_HISTORY_JSON = os.path.join(os.path.dirname(__file__), "docs", "data", "patch_history.json")
NODE_HISTORY_JSON = os.path.join(os.path.dirname(__file__), "docs", "data", "node_history.json")
MAX_NODE_HISTORY_DAYS = 800   # 날짜별 노드 수·국가 기록 보관 일수
MAX_PATCH_HISTORY_DAYS = 800   # 하루 1건 요약 → 800건 ≈ 2년 반치 (용량은 수십 KB 수준)
MAX_HISTORY = 400   # 약 4시간마다 1개씩 쌓이므로 400개 ≈ 2개월치
NODE_STATS_RETENTION_DAYS = 60   # 이만큼 오래 안 잡힌 노드는 통계에서 정리

MAGIC = bytes.fromhex("5241564e")   # Ravencoin mainnet magic ("RAVN")
PORT = 8767
DNS_SEEDS = ["seed-raven.ravencoin.org", "seed-raven.bitactivate.com"]
PROTOCOL_VERSION = 70028            # 실제 네트워크가 요구하는 최소 버전 확인됨 (낮으면 OBSOLETE로 거부됨)

# 알려진 안정 노드 (시드 DNS가 불안정할 때를 대비한 보강용)
KNOWN_GOOD_SEEDS = [
    "165.232.147.4", "98.94.236.125", "154.38.163.235", "152.53.127.98",
    "95.111.241.136", "162.55.88.217", "5.161.192.113", "5.196.79.95",
    "159.195.65.196", "213.91.128.133", "5.78.64.99", "18.144.182.93",
]


# ── P2P 메시지 유틸 ──────────────────────────────────────────────────

def checksum(payload: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]


def make_message(command: str, payload: bytes) -> bytes:
    cmd = command.encode("ascii") + b"\x00" * (12 - len(command))
    return MAGIC + cmd + struct.pack("<I", len(payload)) + checksum(payload) + payload


def encode_varint(n: int) -> bytes:
    if n < 0xfd:
        return struct.pack("<B", n)
    elif n <= 0xffff:
        return b"\xfd" + struct.pack("<H", n)
    elif n <= 0xffffffff:
        return b"\xfe" + struct.pack("<I", n)
    return b"\xff" + struct.pack("<Q", n)


def read_varint(data: bytes, pos: int):
    if pos >= len(data):
        raise ValueError(f"read_varint: 읽을 데이터 부족 (pos={pos}, len={len(data)})")
    first = data[pos]
    pos += 1
    if first < 0xfd:
        return first, pos
    elif first == 0xfd:
        need = 2
    elif first == 0xfe:
        need = 4
    else:
        need = 8
    if pos + need > len(data):
        raise ValueError(f"read_varint: 잘린 패킷 (pos={pos}, need={need}, len={len(data)})")
    fmt = {2: "<H", 4: "<I", 8: "<Q"}[need]
    return struct.unpack(fmt, data[pos:pos + need])[0], pos + need


def encode_varstr(s: bytes) -> bytes:
    return encode_varint(len(s)) + s


def net_addr(ip: str, port: int, services: int = 0) -> bytes:
    try:
        packed = socket.inet_pton(socket.AF_INET, ip)
        ip16 = b"\x00" * 10 + b"\xff\xff" + packed
    except OSError:
        ip16 = socket.inet_pton(socket.AF_INET6, ip)
    return struct.pack("<Q", services) + ip16 + struct.pack(">H", port)


def version_payload(peer_ip: str, peer_port: int) -> bytes:
    addr_recv = net_addr(peer_ip, peer_port, services=1)
    addr_from = net_addr("0.0.0.0", 0, services=0)
    return (
        struct.pack("<iQq", PROTOCOL_VERSION, 0, int(time.time()))
        + addr_recv + addr_from
        + struct.pack("<Q", random.getrandbits(64))
        + encode_varstr(b"/ravencrawler:0.2/")
        + struct.pack("<i", 0)
        + b"\x00"
    )


SUBVER_MAX_LEN = 80
_SUBVER_UNSAFE = re.compile(r"[^A-Za-z0-9 .:/_+()\-,;@~#]")


def sanitize_subver(raw: str) -> str:
    """상대 노드가 보낸 user agent는 신뢰할 수 없는 값이므로, 안전한 문자만 남기고 길이를 제한한다.
    (화면·CSV에 그대로 출력돼도 HTML/스크립트/수식 주입이 되지 않도록 크롤러 단계에서 차단)"""
    return _SUBVER_UNSAFE.sub("?", raw)[:SUBVER_MAX_LEN]


def parse_version_payload(payload: bytes):
    """상대가 보낸 version 메시지에서 subver(클라이언트 버전), start_height를 뽑아냄."""
    try:
        pos = 4 + 8 + 8 + 26 + 26 + 8  # version+services+timestamp+addr_recv+addr_from+nonce
        length, pos = read_varint(payload, pos)
        subver = sanitize_subver(payload[pos:pos + length].decode("ascii", errors="ignore"))
        pos += length
        start_height = struct.unpack("<i", payload[pos:pos + 4])[0] if len(payload) >= pos + 4 else None
        return subver, start_height
    except Exception:
        return None, None


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("연결 종료됨")
        buf += chunk
    return buf


def read_message(sock: socket.socket):
    header = recv_exact(sock, 24)
    if header[0:4] != MAGIC:
        raise ValueError("잘못된 매직 바이트")
    command = header[4:16].rstrip(b"\x00").decode("ascii", errors="ignore")
    length = struct.unpack("<I", header[16:20])[0]
    payload = recv_exact(sock, length) if length else b""
    return command, payload


def is_routable(ip: str) -> bool:
    """사설망(10.0.0.0/8 등)/루프백/링크로컬 등 비공인 주소는 크롤링 대상에서 제외."""
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def parse_addr_payload(payload: bytes):
    count, pos = read_varint(payload, 0)
    results = []
    for _ in range(count):
        entry = payload[pos:pos + 30]
        if len(entry) < 30:
            break
        pos += 30
        ip_bytes = entry[12:28]
        port = struct.unpack(">H", entry[28:30])[0]
        if ip_bytes[:12] == b"\x00" * 10 + b"\xff\xff":
            ip = socket.inet_ntoa(ip_bytes[12:16])
        else:
            ip = socket.inet_ntop(socket.AF_INET6, ip_bytes)
        if is_routable(ip):
            results.append((ip, port))
    return results


def handshake(ip: str, port: int, timeout: float):
    sock = socket.create_connection((ip, port), timeout=timeout)
    sock.settimeout(timeout)
    sock.sendall(make_message("version", version_payload(ip, port)))
    got_version = got_verack = False
    subver = None
    height = None
    deadline = time.time() + timeout
    while time.time() < deadline and not (got_version and got_verack):
        cmd, payload = read_message(sock)
        if cmd == "version":
            got_version = True
            subver, height = parse_version_payload(payload)
            sock.sendall(make_message("verack", b""))
        elif cmd == "verack":
            got_verack = True
        elif cmd == "reject":
            raise ConnectionError(f"거부됨(reject): {payload[:60]}")
    if not (got_version and got_verack):
        sock.close()
        raise ConnectionError("핸드셰이크 미완료")
    return sock, subver, height


def request_addrs(sock: socket.socket, wait_seconds: float):
    sock.sendall(make_message("getaddr", b""))
    addrs = []
    deadline = time.time() + wait_seconds
    sock.settimeout(2)
    while time.time() < deadline:
        try:
            cmd, payload = read_message(sock)
        except socket.timeout:
            continue
        except (ConnectionError, OSError, ValueError):
            break
        if cmd == "addr":
            addrs.extend(parse_addr_payload(payload))
        elif cmd == "ping":
            try:
                sock.sendall(make_message("pong", payload))
            except OSError:
                pass
    return addrs


def crawl_peer(ip: str, port: int):
    time.sleep(random.uniform(0, STAGGER_MAX))
    try:
        sock, subver, height = handshake(ip, port, CONNECT_TIMEOUT)
    except Exception as e:
        return False, [], None, None, f"{type(e).__name__}: {e}"
    try:
        addrs = request_addrs(sock, ADDR_WAIT)
    except Exception:
        addrs = []
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return True, addrs, subver, height, None


def resolve_seeds():
    seeds = {(ip, PORT) for ip in KNOWN_GOOD_SEEDS}
    for host in DNS_SEEDS:
        try:
            for info in socket.getaddrinfo(host, PORT, proto=socket.IPPROTO_TCP):
                ip = info[4][0]
                if ":" not in ip:
                    seeds.add((ip, PORT))
        except Exception as e:
            print(f"  ! DNS 시드 조회 실패 ({host}): {e}")
    return seeds


def check_ipv6_available() -> bool:
    """지금 이 순간 IPv6로 나가는 경로가 살아있는지 빠르게 확인 (3초 이내).
    막혀있으면 이번 크롤링에서만 IPv6 주소를 건너뛰어 시간 낭비/대량 오류를 방지."""
    known_ipv6_hosts = [("2606:4700:4700::1111", 53), ("2001:4860:4860::8888", 53)]  # Cloudflare, Google DNS
    for host, port in known_ipv6_hosts:
        try:
            sock = socket.create_connection((host, port), timeout=3)
            sock.close()
            return True
        except Exception:
            continue
    return False


def crawl():
    frontier = resolve_seeds()
    visited = set()
    reachable = {}   # ip -> {"subver":..., "height":...}
    total_attempted = 0
    total_failed = 0
    fail_reasons_all = Counter()
    fail_samples = {}   # 카테고리 -> 실제 에러 메시지 샘플 최대 3개

    ipv6_ok = check_ipv6_available()
    print(f"IPv6 연결 상태: {'정상' if ipv6_ok else '불가 (이번 크롤링에서는 IPv6 주소를 건너뜁니다)'}")

    for round_num in range(1, MAX_ROUNDS + 1):
        frontier = {a for a in frontier if a not in visited}
        if not frontier:
            print("더 이상 새로 발견된 주소가 없어 종료합니다.")
            break
        batch = list(frontier)[:NODE_CAP]
        print(f"[라운드 {round_num}] {len(batch)}개 주소에 접속 시도 중...")

        new_addrs = set()
        round_fail_reasons = Counter()
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futures = {ex.submit(crawl_peer, ip, port): (ip, port) for ip, port in batch}
            for fut in as_completed(futures):
                ip, port = futures[fut]
                visited.add((ip, port))
                total_attempted += 1
                try:
                    ok, addrs, subver, height, err = fut.result()
                except Exception as e:
                    ok, addrs, subver, height, err = False, [], None, None, f"{type(e).__name__}: {e}"
                if ok:
                    reachable[ip] = {"subver": subver or "알 수 없음", "height": height}
                    for a in addrs:
                        a_ip = a[0]
                        if a in visited:
                            continue
                        if not ipv6_ok and ":" in a_ip:
                            continue   # IPv6가 막혀있으면 애초에 시도해봐야 실패하니 건너뜀
                        new_addrs.add(a)
                else:
                    total_failed += 1
                    full_reason = err or "Unknown: Unknown"
                    category = full_reason.split(":", 1)[0].strip()
                    round_fail_reasons[category] += 1
                    fail_reasons_all[category] += 1
                    samples = fail_samples.setdefault(category, [])
                    if len(samples) < 3:
                        samples.append(f"{ip}:{port} -> {full_reason}")

        print(f"  -> 누적 도달 가능 노드: {len(reachable)}개 / 새로 발견된 주소: {len(new_addrs)}개")
        if round_fail_reasons:
            reason_str = ", ".join(f"{k}:{v}" for k, v in round_fail_reasons.most_common())
            print(f"  -> 이번 라운드 실패 사유: {reason_str}")
        frontier = new_addrs

    # 이번 크롤링 전체가 유난히 낮게 나온 경우, 원인 추적을 위해 실패 사유 전체 요약을 남김
    fail_rate = (total_failed / total_attempted * 100) if total_attempted else 0
    ipv6_count = sum(1 for ip in reachable if ":" in ip)
    print(f"[요약] 도달 가능 노드 중 IPv4={len(reachable) - ipv6_count}개, IPv6={ipv6_count}개")
    print(f"[요약] 총 시도 {total_attempted}회 중 실패 {total_failed}회 ({fail_rate:.1f}%)")
    if fail_reasons_all:
        print(f"[요약] 전체 실패 사유 분포: {dict(fail_reasons_all.most_common())}")
        print("[요약] 사유별 실제 에러 메시지 샘플:")
        for category, _ in fail_reasons_all.most_common():
            for s in fail_samples.get(category, []):
                print(f"    [{category}] {s}")

    return reachable


# ── GeoIP (ip-api.com, 무료) ──────────────────────────────────────

def load_previous_geo():
    """직전 측정(latest.json)에 저장된 노드별 위치 정보를 불러온다 (위치 조회 실패 시 대체용, '알 수 없음'은 제외)."""
    if not os.path.exists(OUTPUT_JSON):
        return {}
    try:
        with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    prev = {}
    for n in data.get("nodes", []):
        ip = n.get("ip")
        country = n.get("country")
        if not ip or not country or country == "알 수 없음":
            continue
        prev[ip] = {
            "country": country,
            "countryCode": (n.get("country_code") or "").upper(),
            "isp": n.get("isp") or "알 수 없음",
            "lat": n.get("lat"),
            "lon": n.get("lon"),
        }
    return prev


def resolve_geo(ips):
    """이미 위치를 아는 IP는 직전 결과를 재사용하고, 새 IP만 조회한다.
    조회가 실패(요청 제한·네트워크 오류)해도 직전 값으로 대체하므로 화면 전체가 '알 수 없음'이 되지 않는다."""
    prev = load_previous_geo()
    need = [ip for ip in ips if ip not in prev]
    fresh = geolocate(need) if need else {}
    geo = {}
    failed = 0
    for ip in ips:
        info = fresh.get(ip)
        if info and info.get("country") != "알 수 없음":
            geo[ip] = info
        elif ip in prev:
            geo[ip] = prev[ip]
        else:
            failed += 1
    print(f"[위치] 재사용 {sum(1 for ip in ips if ip in prev)}개, 새로 조회 {len(need)}개, 위치 확인 실패 {failed}개")
    return geo


def geolocate(ips):
    results = {}
    ip_list = list(ips)
    MAX_RETRIES = 3

    for i in range(0, len(ip_list), 100):
        chunk = ip_list[i:i + 100]
        body = json.dumps(
            [{"query": ip, "fields": "status,country,countryCode,lat,lon,isp,query"} for ip in chunk]
        ).encode("utf-8")
        req = urllib.request.Request(
            "http://ip-api.com/batch", data=body,
            headers={"Content-Type": "application/json"}
        )

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                for entry in data:
                    q = entry.get("query")
                    if entry.get("status") == "success":
                        results[q] = {
                            "country": entry.get("country", "알 수 없음"),
                            "countryCode": entry.get("countryCode", ""),
                            "isp": entry.get("isp", "알 수 없음"),
                            "lat": entry.get("lat"),
                            "lon": entry.get("lon"),
                        }
                    else:
                        results[q] = {"country": "알 수 없음", "countryCode": "", "isp": "알 수 없음", "lat": None, "lon": None}
                break   # 성공했으니 재시도 루프 탈출
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < MAX_RETRIES:
                    wait = 60 * attempt   # 60초, 120초로 점점 늘려가며 대기
                    print(f"  ! GeoIP 요청 제한(429) - {wait}초 대기 후 재시도 ({attempt}/{MAX_RETRIES})")
                    time.sleep(wait)
                    continue
                print(f"  ! GeoIP 조회 일부 실패 (HTTP {e.code}): {e}")
                break
            except Exception as e:
                print(f"  ! GeoIP 조회 일부 실패: {e}")
                break

        time.sleep(1.5)
    return results


def load_node_stats():
    if os.path.exists(NODE_STATS_JSON):
        try:
            with open(NODE_STATS_JSON, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"run_count": 0, "nodes": {}}


def update_node_stats(reachable_ips, now_iso):
    stats = load_node_stats()
    stats["run_count"] = stats.get("run_count", 0) + 1
    run_count = stats["run_count"]
    nodes = stats.setdefault("nodes", {})

    for ip in reachable_ips:
        entry = nodes.get(ip)
        if entry is None:
            nodes[ip] = {
                "first_seen": now_iso,
                "first_seen_run": run_count,
                "last_seen": now_iso,
                "seen_count": 1,
            }
        else:
            entry["last_seen"] = now_iso
            entry["seen_count"] = entry.get("seen_count", 0) + 1

    # 오랫동안 안 잡힌 노드는 통계 파일에서 정리 (파일 크기 제한)
    now_dt = datetime.now(timezone.utc)
    cutoff = now_dt.timestamp() - NODE_STATS_RETENTION_DAYS * 86400
    for ip in list(nodes.keys()):
        try:
            last_seen_dt = datetime.fromisoformat(nodes[ip]["last_seen"])
            if last_seen_dt.timestamp() < cutoff:
                del nodes[ip]
        except Exception:
            pass

    with open(NODE_STATS_JSON, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)

    return stats


def compute_node_meta(ip, stats, now_dt):
    """개별 노드의 '처음 발견' 라벨과 신뢰도(%)를 계산."""
    entry = stats.get("nodes", {}).get(ip)
    if not entry:
        return {"age_label": "신규 발견", "reachability_pct": 100.0, "seen_count": 1, "checks": 1}

    run_count = stats.get("run_count", 1)
    first_seen_run = entry.get("first_seen_run", run_count)
    checks = max(run_count - first_seen_run + 1, 1)
    seen_count = entry.get("seen_count", 1)
    reachability_pct = round(seen_count / checks * 100, 1)

    try:
        first_seen_dt = datetime.fromisoformat(entry["first_seen"])
        delta = now_dt - first_seen_dt
        if delta.days >= 1:
            age_label = f"{delta.days}일 전 처음 발견"
        elif delta.seconds >= 3600:
            age_label = f"{delta.seconds // 3600}시간 전 처음 발견"
        else:
            age_label = "신규 발견"
    except Exception:
        age_label = "신규 발견"

    return {
        "age_label": age_label,
        "reachability_pct": reachability_pct,
        "seen_count": seen_count,
        "checks": checks,
    }


def top_list(counter: Counter, n=None, code_map=None):
    total = sum(counter.values())
    items = counter.most_common(n) if n else counter.most_common()
    result = []
    for name, cnt in items:
        entry = {"name": name, "count": cnt, "pct": round(cnt / total * 100, 2) if total else 0}
        if code_map is not None:
            entry["code"] = code_map.get(name, "").lower()
        result.append(entry)
    return result


def update_history(total_nodes: int, generated_at: str):
    history = []
    if os.path.exists(HISTORY_JSON):
        try:
            with open(HISTORY_JSON, "r", encoding="utf-8") as f:
                history = json.load(f)
        except Exception:
            history = []
    history.append({"t": generated_at, "total": total_nodes})
    if len(history) > MAX_HISTORY:
        history = history[-MAX_HISTORY:]
    with open(HISTORY_JSON, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


SYNC_TOLERANCE_BLOCKS = 50    # 기준 높이 대비 이 블록 수 이내면 "동기화 완료" (크롤링 소요시간 15~20분 동안 쌓이는 자연스러운 오차를 흡수)
STALLED_THRESHOLD_BLOCKS = 500   # 기준 높이보다 이만큼 이상 뒤처지면 "정지된 노드"(사실상 죽은 노드)로 간주. 그 사이는 "지연 중"


def _robust_median(heights):
    """정지된(극단적으로 뒤처진) 노드가 섞여 있어도 기준 높이가 흔들리지 않도록,
    1차 중앙값 근처(±1000블록)로 한 번 걸러낸 뒤 그 안에서 중앙값을 다시 계산."""
    def median_of(values):
        s = sorted(values)
        n = len(s)
        return s[n // 2] if n % 2 == 1 else (s[n // 2 - 1] + s[n // 2]) // 2

    first_pass = median_of(heights)
    filtered = [h for h in heights if abs(h - first_pass) <= 1000]
    if len(filtered) >= max(3, len(heights) * 0.2):
        return median_of(filtered)
    return first_pass   # 필터링 후 표본이 너무 적으면 1차 값을 그대로 사용


MIN_SAMPLE_FOR_REFERENCE = 3     # 기준 버전으로 채택하려면 최소 이 정도 노드 수는 있어야 함 (노이즈/버그성 버전 문자열 방지)
MIN_SHARE_FOR_REFERENCE = 0.05   # + 높이 정보 있는 전체 노드의 이 비율(5%) 이상도 함께 요구 (소수의 가짜 노드가 기준을 조작하는 것 방지)


def _parse_subver_version(subver):
    """'/Ravencoin:4.8.0/' 같은 문자열에서 (4,8,0) 형태의 버전 튜플을 뽑아냄. 실패하면 None."""
    if not subver:
        return None
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", subver)
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


def compute_network_health(reachable):
    """자체 크롤링 결과만으로 (외부 API 의존 없이) 동기화 상태를 3단계로 계산.

    기준 높이는 "가장 인기 많은 버전"이 아니라, 표본이 충분한(최소 개수 및 전체 대비 최소
    비율을 모두 만족하는) 버전들 중 버전 번호가 가장 높은(=최신) 클라이언트의 높이로 계산한다.
    롤백 이후 방치된 구버전(예: 4.6.x)이 세부 버전 하나에 몰려서 개수로는 다수가 되더라도,
    "숫자가 더 큰 최신 버전"이 있다면 그쪽을 기준으로 삼아 착시를 방지한다. 비율 조건은
    소수의 가짜/이상 노드가 조작된 버전 문자열로 기준을 흔드는 것도 함께 막아준다.
    최신 버전 문자열을 아예 파싱할 수 없는 경우에만, 표본이 가장 많은 버전으로 대체한다.

    - 동기화 완료(synced): 기준 높이 ±50블록 이내 — 정상
    - 지연 중(lagging): 그보다는 뒤처졌지만 아직 500블록 미만 — 막 따라잡는 중일 가능성
    - 정지(stalled): 기준 높이보다 500블록 이상 뒤처짐 — 응답만 하고 사실상 죽은 노드
    """
    version_heights = {}
    for v in reachable.values():
        h = v.get("height")
        if isinstance(h, int) and h > 0:
            version_heights.setdefault(v.get("subver") or "알 수 없음", []).append(h)

    if not version_heights:
        return {"reference_height": None, "reference_version": None, "synced": 0, "lagging": 0, "stalled": 0, "unknown": len(reachable), "stalled_versions": []}

    total_with_height = sum(len(h) for h in version_heights.values())
    min_needed = max(MIN_SAMPLE_FOR_REFERENCE, total_with_height * MIN_SHARE_FOR_REFERENCE)

    # 1순위: 표본이 충분한(개수·비율 둘 다 만족) 버전들 중 버전 번호가 가장 높은 것
    parsable = [
        (ver, heights, _parse_subver_version(ver))
        for ver, heights in version_heights.items()
        if len(heights) >= min_needed and _parse_subver_version(ver) is not None
    ]
    if parsable:
        reference_version, dominant_heights, _ = max(parsable, key=lambda item: item[2])
    else:
        # 2순위(대체): 버전 파싱이 다 실패하면 표본이 가장 많은 버전으로
        reference_version, dominant_heights = max(version_heights.items(), key=lambda kv: len(kv[1]))

    median = _robust_median(dominant_heights)

    synced = lagging = stalled = 0
    stalled_version_counter = Counter()
    for v in reachable.values():
        h = v.get("height")
        if not isinstance(h, int) or h <= 0:
            continue
        behind = median - h   # 양수면 기준 높이보다 뒤처진 것
        if abs(h - median) <= SYNC_TOLERANCE_BLOCKS:
            synced += 1
        elif behind >= STALLED_THRESHOLD_BLOCKS:
            stalled += 1
            stalled_version_counter[v.get("subver") or "알 수 없음"] += 1
        else:
            lagging += 1
    unknown = len(reachable) - synced - lagging - stalled

    return {
        "reference_height": median,
        "reference_version": reference_version,
        "synced": synced,
        "lagging": lagging,
        "stalled": stalled,
        "unknown": unknown,
        "stalled_versions": top_list(stalled_version_counter, None) if stalled else [],
    }


# ── 패치 현황 분류 ───────────────────────────────────────────────────
# 근거: 2Miners 2026-08 공지 및 Ravencoin v4.8.0 릴리스 노트
#  - v4.8.0 이상: KAWPOW 헤더 검증 수정 + 자산 수량 오버플로 수정 (둘 다)
#  - 4.6.1.1-hf1 : 헤더 검증(높이 불일치 블록 거부)만 수정, 자산 오버플로는 미수정
#  - 4.7.0       : 자산 오버플로만 수정, 헤더 검증 취약점은 그대로 → "업데이트 필요"
# user agent는 운영자가 바꿀 수 있어 어디까지나 참고값이다.
PATCH_RULES_VERSION = 1
PATCH_STATUSES = ("patched", "partial", "outdated", "test", "unknown")
PATCHED_MIN_VERSION = (4, 8, 0)
_TEST_MARKERS = ("rc", "beta", "alpha", "test", "dev", "snapshot")
_SUBVER_NUM = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?")


_UA_COMMENT = re.compile(r"\([^)]*\)?")


def base_subver(subver):
    """'/Ravencoin:4.8.0(임의문구)/' → '/Ravencoin:4.8.0/'. 괄호 안은 운영자가 마음대로 쓰는 문구(uacomment)라
    버전 판정과 집계에서 제외한다. (주소 같은 임의 문자열에 'rc', 'dev', 'hf'가 우연히 들어 있어도 오분류되지 않게)"""
    if not subver:
        return subver
    out = _UA_COMMENT.sub("", subver)
    if out.startswith("/") and not out.endswith("/"):   # 길이 제한으로 잘린 문자열도 같은 항목으로 묶는다
        out += "/"
    return out


def classify_subver(subver):
    """subver 문자열 → 'patched' | 'partial' | 'outdated' | 'test' | 'unknown'"""
    if not subver or subver == "알 수 없음":
        return "unknown"
    subver = base_subver(subver)
    m = _SUBVER_NUM.search(subver)
    if not m:
        return "unknown"
    major, minor, patch, extra = m.groups()
    ver = (int(major), int(minor), int(patch))
    low = subver.lower()
    # 4.6.1.1-hf1 (2Miners 긴급 패치) — 문자열 표기가 달라도 4.6.1 + hf 표시면 부분 패치로 본다
    if ver == (4, 6, 1) and ("hf" in low or (extra is not None and int(extra) >= 1)):
        return "partial"
    # 5.x 이상 또는 rc/beta/test 등 표시가 붙은 것은 정식 배포본으로 확인되지 않은 버전
    if ver[0] >= 5 or any(mk in low for mk in _TEST_MARKERS):
        return "test"
    if ver >= PATCHED_MIN_VERSION:
        return "patched"
    return "outdated"


def build_patch_summary(reachable):
    """관측된 노드의 버전별 패치 상태 집계. 개별 IP는 포함하지 않는다. 합계는 항상 관측 노드 수와 같다."""
    by_version = Counter(base_subver(v.get("subver")) or "알 수 없음" for v in reachable.values())
    counts = {k: 0 for k in PATCH_STATUSES}
    versions = []
    for name, cnt in by_version.most_common():
        status = classify_subver(name)
        counts[status] += cnt
        versions.append({"name": name, "count": cnt, "status": status})
    total = len(reachable)
    assert sum(counts.values()) == total, "버전별 합계가 관측 노드 수와 다릅니다"
    return {
        "rules_version": PATCH_RULES_VERSION,
        "total": total,
        "counts": counts,
        "patched_pct": round(counts["patched"] / total * 100, 1) if total else None,
        "versions": versions,
    }


def build_status_summary(result: dict) -> dict:
    """거래소·채굴자·다른 도구가 가져다 쓰기 쉬운 작은 요약. 노드 목록·IP는 넣지 않는다.
    필드를 바꾸거나 빼면 STATUS_SCHEMA_VERSION을 올린다(기존 사용자가 깨지지 않게)."""
    ps = result.get("patch_summary")
    patch = None
    if ps and ps.get("total"):
        c = ps.get("counts", {})
        patch = {
            "rules_version": ps.get("rules_version"),
            "observed": ps["total"],
            "patched": c.get("patched", 0), "partial": c.get("partial", 0), "outdated": c.get("outdated", 0),
            "test": c.get("test", 0), "unknown": c.get("unknown", 0),
            "patched_pct": ps.get("patched_pct"),
            "patched_means": "client version >= 4.8.0 (fixes the Aug 2026 KAWPOW header and asset-transfer overflow bugs)",
        }

    cs = result.get("chain_status") or {}
    chain_src = cs if cs.get("ok") else (cs.get("last_ok") or None)
    chain = None
    if chain_src:
        cps = [v.get("match") for v in (chain_src.get("checkpoints") or {}).values()]
        tips = chain_src.get("chain_tips") or {}
        chain = {
            "ok": bool(cs.get("ok")),        # false면 이번 측정은 실패했고 아래는 마지막 성공 값
            "as_of": chain_src.get("checked_at"),
            "height": chain_src.get("height"),
            "synced": chain_src.get("synced"),
            "checkpoints_match": bool(cps) and all(v is True for v in cps),
            "invalid_branches": tips.get("invalid"),
            "branches_crossing_incident": tips.get("crossing_incident"),
            "vantage": "one operator-run v4.8.0 full node",
        }
    elif cs:
        chain = {"ok": False, "as_of": cs.get("checked_at"), "vantage": "one operator-run v4.8.0 full node"}

    ms = result.get("mining_status") or {}
    mine_src = ms if ms.get("ok") else (ms.get("last_ok") or None)
    mining = None
    if mine_src:
        hr = mine_src.get("net_hashrate_ghs") or {}
        mining = {
            "ok": bool(ms.get("ok")),
            "as_of": mine_src.get("checked_at"),
            "window_blocks": mine_src.get("window_blocks"),
            "top1_share_pct": mine_src.get("top1_share"),
            "top3_share_pct": mine_src.get("top3_share"),
            "nakamoto_coefficient_by_address": mine_src.get("nakamoto"),
            "top1_over_50pct": bool(mine_src.get("warning")),
            "net_hashrate_ghs_24h_estimate": hr.get("1440"),
            "basis": "coinbase payout address; a lower bound on concentration. Pool share is not the same as hash control.",
        }
    elif ms:
        mining = {"ok": False, "as_of": ms.get("checked_at")}

    countries = [c for c in (result.get("countries") or []) if c.get("name") != "알 수 없음"]
    return {
        "schema_version": STATUS_SCHEMA_VERSION,
        "generated_at": result.get("generated_at"),
        "site": SITE_URL,
        "nodes": {"reachable": result.get("total_nodes"), "countries": len(countries)},
        "patch": patch,
        "chain": chain,
        "mining": mining,
        "limits": [
            "nodes: reachable nodes found by this project's own P2P crawl; not the true total number of nodes.",
            "patch: based on the user-agent strings nodes report about themselves, which operators can change.",
            "chain: what one operator-run full node sees; it does not vouch for the whole network.",
            "mining: block producers identified by payout address over the stated window.",
        ],
    }


def write_status_summary(result: dict):
    status = build_status_summary(result)
    tmp = STATUS_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATUS_JSON)   # 읽는 쪽이 쓰다 만 파일을 보지 않도록 한 번에 교체


def update_patch_history(summary, generated_at: str):
    """날짜(한국시간)별로 그날의 마지막 측정값 1건만 남겨 파일이 계속 커지지 않게 한다. 수집 실패(0개)는 기록하지 않는다."""
    if not summary or not summary.get("total"):
        print("[패치 이력] 관측 노드가 0개라 이번 값은 기록하지 않습니다 (0으로 덮어쓰지 않음).")
        return
    kst_date = (datetime.fromisoformat(generated_at) + timedelta(hours=9)).strftime("%Y-%m-%d")
    entry = {"d": kst_date, "t": generated_at, "total": summary["total"], **summary["counts"]}
    history = []
    if os.path.exists(PATCH_HISTORY_JSON):
        try:
            with open(PATCH_HISTORY_JSON, "r", encoding="utf-8") as f:
                history = json.load(f)
            if not isinstance(history, list):
                history = []
        except Exception:
            history = []
    if history and history[-1].get("d") == kst_date:
        history[-1] = entry
    else:
        history.append(entry)
    history = history[-MAX_PATCH_HISTORY_DAYS:]
    with open(PATCH_HISTORY_JSON, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=1)


def _kst_date(iso_ts: str) -> str:
    return (datetime.fromisoformat(iso_ts) + timedelta(hours=9)).strftime("%Y-%m-%d")


def _backfill_node_history():
    """node_history.json이 처음 만들어질 때, 기존 history.json(측정 때마다의 총 노드 수)으로 날짜별 총계만 채운다.
    국가별 값은 그때 기록이 없으므로 비워 두고(None) 지어내지 않는다."""
    days = {}
    try:
        with open(HISTORY_JSON, "r", encoding="utf-8") as f:
            runs = json.load(f)
        for r in runs:
            total, t = r.get("total"), r.get("t")
            if not isinstance(total, int) or total <= 0 or not t:
                continue
            d = _kst_date(t)
            e = days.setdefault(d, {"d": d, "t": t, "total": total, "min": total, "max": total, "runs": 0, "countries": None})
            e["t"], e["total"] = t, total          # 하루 중 마지막 측정값
            e["min"], e["max"] = min(e["min"], total), max(e["max"], total)
            e["runs"] += 1
    except Exception:
        return []
    return [days[k] for k in sorted(days)]


def update_node_history(total_nodes: int, countries, generated_at: str):
    """날짜(한국시간)별 1건: 그날 마지막 측정의 총 노드 수·국가별 노드 수, 그리고 그날 측정들의 최소/최대 총계.
    위치 조회가 대부분 실패한 측정은 국가별 값을 기록하지 않는다(총계만 기록). 수집 실패(0개)는 아예 기록하지 않는다."""
    if not total_nodes:
        print("[노드 이력] 관측 노드가 0개라 이번 값은 기록하지 않습니다.")
        return
    d = _kst_date(generated_at)
    by_code = {}
    for c in countries or []:
        code = (c.get("code") or "").lower()
        if code and c.get("count"):
            by_code[code] = by_code.get(code, 0) + int(c["count"])
    known = sum(by_code.values())
    country_map = by_code if known >= total_nodes * 0.5 else None   # 절반 미만만 위치 확인이 되면 국가 비율을 믿을 수 없음

    history = None
    if os.path.exists(NODE_HISTORY_JSON):
        try:
            with open(NODE_HISTORY_JSON, "r", encoding="utf-8") as f:
                history = json.load(f)
            if not isinstance(history, list):
                history = None
        except Exception:
            history = None
    if history is None:
        history = _backfill_node_history()
        if history:
            print(f"[노드 이력] 기존 history.json에서 날짜별 총계 {len(history)}일치를 채웠습니다 (국가별은 지금부터 기록).")
            if history[-1].get("d") == d:      # history.json에는 이번 측정이 이미 들어 있으니 아래 병합에서 두 번 세지 않게 뺀다
                history[-1]["runs"] = max(0, int(history[-1].get("runs", 1)) - 1)

    entry = {"d": d, "t": generated_at, "total": total_nodes, "min": total_nodes, "max": total_nodes, "runs": 1, "countries": country_map}
    if history and history[-1].get("d") == d:
        prev = history[-1]
        entry["min"] = min(prev.get("min", total_nodes), total_nodes)
        entry["max"] = max(prev.get("max", total_nodes), total_nodes)
        entry["runs"] = int(prev.get("runs", 1)) + 1
        if country_map is None and prev.get("countries"):
            entry["countries"] = prev["countries"]    # 이번엔 위치 조회가 실패했으니 그날 앞선 값 유지
        history[-1] = entry
    else:
        history.append(entry)
    history = history[-MAX_NODE_HISTORY_DAYS:]
    with open(NODE_HISTORY_JSON, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, separators=(",", ":"))


# ── 체인 정합성 (운영자 풀노드 RPC) ─────────────────────────────────
# 크롤러가 도는 PC의 풀노드(raven-qt/ravend)에 로컬 RPC로 "조회 명령만" 보낸다.
# 인증은 노드가 만드는 쿠키 파일을 읽어서 하므로 비밀번호를 저장소/코드에 두지 않는다.
# 노드 설정: %APPDATA%\Raven\raven.conf 에 server=1 (RPC는 기본적으로 이 PC에서만 접속됨)
RPC_URL = os.environ.get("RAVEN_RPC_URL", "http://127.0.0.1:8766")
RPC_TIMEOUT = 15
CHAIN_RECENT_WINDOW = 1000   # "최근 가지"로 볼 블록 수
INCIDENT_HEIGHT = 4487776    # 2026-08-07 첫 위조 블록 높이 (이 높이 직전이 마지막 정상 블록)
# 기준 해시: 운영자 풀노드(v4.8.0)의 getblockhash 값. 2026-12-24 운영자가 외부 탐색기(cryptoscope.io) 1곳과 수동 대조했고, 화면에도 출처와 범위를 밝힌다.
CHECKPOINTS = {
    4487775: "000000000002d64509e06e76ddbbe418c725291687ec62b41ecfc40386a091fd",
    4487776: "0000000000042bb50281ebb2f68d3f9143980b041178849015d95b067d52a841",
}


class RpcError(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _rpc_credentials():
    user, pw = os.environ.get("RAVEN_RPC_USER"), os.environ.get("RAVEN_RPC_PASS")
    if user and pw:
        return user, pw
    cookie = os.environ.get("RAVEN_RPC_COOKIE")
    if not cookie:
        base = os.environ.get("RAVEN_DATADIR") or os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "Raven")
        cookie = os.path.join(base, ".cookie")
    try:
        with open(cookie, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except OSError:
        raise RpcError("no_cookie", "노드의 .cookie 파일을 읽지 못했습니다 (server=1 설정 후 노드 재시작 필요)")
    if ":" not in raw:
        raise RpcError("bad_cookie")
    user, pw = raw.split(":", 1)
    return user, pw


_rpc_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 로컬 접속이므로 시스템 프록시 무시


def rpc_call(method, params=None, creds=None):
    user, pw = creds or _rpc_credentials()
    body = json.dumps({"jsonrpc": "1.0", "id": "crawler", "method": method, "params": params or []}).encode()
    req = urllib.request.Request(RPC_URL, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode(),
    })
    try:
        with _rpc_opener.open(req, timeout=RPC_TIMEOUT) as r:
            payload = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RpcError("auth_failed", f"HTTP {e.code}")
        # JSON-RPC 오류는 HTTP 500 + 본문으로 오는 경우가 있음
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except Exception:
            raise RpcError("http_error", f"HTTP {e.code}")
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        raise RpcError("unreachable", type(e).__name__)
    except ValueError:
        raise RpcError("bad_response")
    if payload.get("error"):
        raise RpcError("rpc_error", str(payload["error"].get("message", ""))[:80])
    return payload.get("result")


def summarize_chaintips(tips, best_height):
    """getchaintips 결과를 요약한다. 개별 해시는 싣지 않고 개수만 센다."""
    counts = Counter(t.get("status", "unknown") for t in tips)
    crossing = sum(1 for t in tips if t.get("status") != "active"
                   and t["height"] - t.get("branchlen", 0) < INCIDENT_HEIGHT <= t["height"])
    recent = [t for t in tips if t.get("status") != "active"
              and t["height"] >= best_height - CHAIN_RECENT_WINDOW and t.get("branchlen", 0) >= 2]
    return {
        "total_tips": len(tips),
        "active": counts.get("active", 0),
        "invalid": counts.get("invalid", 0),
        "valid_fork": counts.get("valid-fork", 0),
        "valid_headers": counts.get("valid-headers", 0),
        "crossing_incident": crossing,                 # 8월 사고 지점을 가로지르는 대체 가지 수
        "recent_deep_forks": len(recent),              # 최근 N블록 안의 2블록 이상 가지 수
        "recent_window": CHAIN_RECENT_WINDOW,
        "longest_branch": max([t.get("branchlen", 0) for t in tips if t.get("status") != "active"] or [0]),
    }


def collect_chain_status():
    """풀노드에서 체인 상태를 읽어 dict로 돌려준다. 실패하면 RpcError."""
    creds = _rpc_credentials()
    info = rpc_call("getblockchaininfo", creds=creds)
    if info.get("chain") != "main":
        raise RpcError("wrong_chain", str(info.get("chain")))
    net = rpc_call("getnetworkinfo", creds=creds)
    best_hash = info["bestblockhash"]
    header = rpc_call("getblockheader", [best_hash], creds=creds)
    tips = rpc_call("getchaintips", creds=creds)

    cps = {}
    for h, expected in CHECKPOINTS.items():
        try:
            actual = rpc_call("getblockhash", [h], creds=creds)
        except RpcError:
            actual = None
        cps[str(h)] = {"expected": expected, "actual": actual, "match": (actual == expected) if actual else None}

    forks = (info.get("bip9_softforks") or {})
    tf = forks.get("transfer_overflow") or {}
    progress = float(info.get("verificationprogress") or 0)
    blocks, headers = int(info["blocks"]), int(info["headers"])
    return {
        "ok": True,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "height": blocks,
        "headers": headers,
        "sync_pct": round(progress * 100, 3),
        "synced": bool(blocks >= headers - 2 and progress > 0.9999),
        "best_hash": best_hash,
        "tip_time": datetime.fromtimestamp(int(header["time"]), tz=timezone.utc).isoformat(),
        "difficulty": info.get("difficulty"),
        "pruned": bool(info.get("pruned")),
        "node_version": str(net.get("subversion", ""))[:SUBVER_MAX_LEN],
        "connections": net.get("connections"),
        "checkpoints": cps,
        "chain_tips": summarize_chaintips(tips, blocks),
        "transfer_overflow": {"status": tf.get("status"), "since": tf.get("since")} if tf else None,
        "reference_note": "reference hashes come from the operator's own v4.8.0 full node; checked by hand against cryptoscope.io on 2026-12-24 (one explorer, manual check)",
    }


def build_chain_status(previous):
    """수집에 성공하면 새 값, 실패하면 오류 사유와 '마지막 정상값'을 함께 돌려준다 (0이나 빈 값으로 덮어쓰지 않음)."""
    try:
        status = collect_chain_status()
        print(f"[체인] 높이 {status['height']} 동기화 {status['sync_pct']}% 체크포인트 "
              f"{[v['match'] for v in status['checkpoints'].values()]} 가지 {status['chain_tips']}")
        return status
    except Exception as e:
        code = e.code if isinstance(e, RpcError) else type(e).__name__
        print(f"[체인] 풀노드 RPC 확인 불가: {e}")
        prev = previous if isinstance(previous, dict) else {}
        last_ok = prev if prev.get("ok") else prev.get("last_ok")
        return {"ok": False, "checked_at": datetime.now(timezone.utc).isoformat(), "error": code, "last_ok": last_ok}


def load_previous_chain_status():
    try:
        with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
            return json.load(f).get("chain_status")
    except Exception:
        return None


# ── 채굴 집중도 (풀노드의 블록 데이터를 직접 집계) ─────────────────────
# 최근 N블록의 coinbase(블록 보상) 수취 주소와 coinbase 태그를 읽어 "누가 블록을 만들었는지" 비중을 계산한다.
#  - 블록 수·수취 주소는 체인에 기록된 확인된 값이다. 외부 풀 API를 쓰지 않아 출처가 서로 어긋나지 않는다.
#  - 한 운영자가 여러 주소를 쓰면 집중도가 실제보다 낮게 보일 수 있다(하한값).
#  - 풀 이름은 운영자가 확인한 것만 pool_labels.json 에 적어 붙인다(없으면 주소·태그만 표시).
MINING_WINDOW_BLOCKS = 1440      # 약 24시간 (목표 블록 간격 1분)
MINING_BATCH = 100
MINING_TOP_N = 10
MINING_WARN_SHARE = 50.0         # 한 주체가 이 비율 이상이면 경고 표시
MINING_HISTORY_JSON = os.path.join(os.path.dirname(__file__), "docs", "data", "mining_history.json")
POOL_LABELS_JSON = os.path.join(os.path.dirname(__file__), "pool_labels.json")
MAX_MINING_HISTORY_DAYS = 800
_TAG_SAFE = re.compile(r"[^A-Za-z0-9 ._/:+\-]")


def rpc_batch(calls, creds=None):
    """JSON-RPC 배치 호출. calls = [(method, params), ...] → 결과 리스트(오류 항목은 None)."""
    user, pw = creds or _rpc_credentials()
    body = json.dumps([{"jsonrpc": "1.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]).encode()
    req = urllib.request.Request(RPC_URL, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode(),
    })
    try:
        with _rpc_opener.open(req, timeout=RPC_TIMEOUT * 4) as r:
            payload = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RpcError("auth_failed" if e.code in (401, 403) else "http_error", f"HTTP {e.code}")
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        raise RpcError("unreachable", type(e).__name__)
    except ValueError:
        raise RpcError("bad_response")
    if not isinstance(payload, list):
        raise RpcError("bad_response", "배치 응답 형식이 아님")
    out = [None] * len(calls)
    for item in payload:
        if isinstance(item, dict) and isinstance(item.get("id"), int) and 0 <= item["id"] < len(calls) and not item.get("error"):
            out[item["id"]] = item.get("result")
    return out


def extract_coinbase_info(block):
    """블록(verbosity 2)에서 (수취 주소, coinbase 태그)를 뽑는다. 못 찾으면 해당 값은 None."""
    try:
        cb = block["tx"][0]
        hexstr = cb["vin"][0].get("coinbase") or ""
        raw = bytes.fromhex(hexstr)
    except Exception:
        return None, None
    # coinbase 맨 앞은 블록 높이를 담은 스크립트 푸시(길이 1바이트 + 높이)다. 높이 바이트가 우연히 글자 범위에 들면
    # 태그와 붙어 버리므로, 푸시 부분을 건너뛰고 나머지에서 태그를 찾는다.
    if raw and 1 <= raw[0] <= 8 and len(raw) > raw[0]:
        raw = raw[1 + raw[0]:]
    runs = re.findall(rb"[\x20-\x7e]{4,}", raw)
    tag = _TAG_SAFE.sub("", max(runs, key=len).decode("ascii", "ignore")).strip()[:32] if runs else ""
    best_addr, best_val = None, -1.0
    for vout in cb.get("vout", []):
        addrs = (vout.get("scriptPubKey") or {}).get("addresses") or []
        val = vout.get("value") or 0
        if addrs and val > best_val:       # 보상은 가장 큰 주소 출력으로 본다 (OP_RETURN·커밋먼트 출력은 주소가 없어 제외)
            best_addr, best_val = str(addrs[0])[:64], val
    return best_addr, (tag or None)


def load_pool_labels():
    try:
        with open(POOL_LABELS_JSON, "r", encoding="utf-8") as f:
            d = json.load(f)
        return (d.get("addresses") or {}), {k.lower(): v for k, v in (d.get("tags") or {}).items()}
    except Exception:
        return {}, {}


def summarize_mining(infos, times, hashrates):
    """infos = [(addr, tag), ...] (블록 순서 무관) → 요약 dict. 순수 함수라 단독 테스트 가능."""
    total = len(infos)
    addr_labels, tag_labels = load_pool_labels()
    by_addr, tags = Counter(), {}
    for addr, tag in infos:
        key = addr or "(주소 없음)"
        by_addr[key] += 1
        if tag:
            tags.setdefault(key, Counter())[tag] += 1
    groups = []
    for key, cnt in by_addr.most_common():
        tag = tags[key].most_common(1)[0][0] if key in tags else None
        label = addr_labels.get(key)
        if not label and tag:
            low = tag.lower()
            label = next((name for sub, name in tag_labels.items() if sub in low), None)
        groups.append({"address": key, "label": label, "tag": tag, "blocks": cnt, "share": round(cnt / total * 100, 2)})
    cum, nakamoto = 0, None
    for i, g in enumerate(groups, 1):
        cum += g["blocks"]
        if cum * 2 > total:
            nakamoto = i
            break
    top = groups[:MINING_TOP_N]
    rest = groups[MINING_TOP_N:]
    span_h = round((max(times) - min(times)) / 3600, 1) if len(times) >= 2 else None
    top1 = groups[0]["share"] if groups else None
    return {
        "window_blocks": total,
        "span_hours": span_h,
        "groups_total": len(groups),
        "groups": top,
        "others": {"groups": len(rest), "blocks": sum(g["blocks"] for g in rest),
                   "share": round(sum(g["blocks"] for g in rest) / total * 100, 2)} if rest else None,
        "top1_share": top1,
        "top3_share": round(sum(g["blocks"] for g in groups[:3]) / total * 100, 2) if groups else None,
        "nakamoto": nakamoto,
        "warn_share": MINING_WARN_SHARE,
        "warning": bool(top1 is not None and top1 >= MINING_WARN_SHARE),
        "no_address_blocks": by_addr.get("(주소 없음)", 0),
        "net_hashrate_ghs": hashrates,       # 노드의 getnetworkhashps 추정치 (확인값이 아니라 추정)
    }


def collect_mining_status():
    creds = _rpc_credentials()
    info = rpc_call("getblockchaininfo", creds=creds)
    if info.get("chain") != "main":
        raise RpcError("wrong_chain", str(info.get("chain")))
    tip = int(info["blocks"])
    heights = list(range(tip - MINING_WINDOW_BLOCKS + 1, tip + 1))
    infos, times = [], []
    for i in range(0, len(heights), MINING_BATCH):
        chunk = heights[i:i + MINING_BATCH]
        hashes = rpc_batch([("getblockhash", [h]) for h in chunk], creds)
        ok_hashes = [h for h in hashes if h]
        blocks = rpc_batch([("getblock", [h, 2]) for h in ok_hashes], creds) if ok_hashes else []
        for b in blocks:
            if not b:
                continue
            infos.append(extract_coinbase_info(b))
            times.append(int(b.get("time", 0)))
    if len(infos) < MINING_WINDOW_BLOCKS * 0.95:      # 대부분 못 읽었으면 일부만으로 점유율을 내지 않는다
        raise RpcError("incomplete", f"{len(infos)}/{MINING_WINDOW_BLOCKS}")
    hr = {}
    for n in (120, MINING_WINDOW_BLOCKS):
        try:
            hr[str(n)] = round(float(rpc_call("getnetworkhashps", [n], creds=creds)) / 1e9, 1)
        except Exception:
            hr[str(n)] = None
    status = summarize_mining(infos, times, hr)
    status.update({"ok": True, "checked_at": datetime.now(timezone.utc).isoformat(), "from_height": heights[0], "to_height": tip})
    return status


def build_mining_status(previous):
    try:
        st = collect_mining_status()
        print(f"[채굴] {st['window_blocks']}블록 / 주체 {st['groups_total']}개 / 1위 {st['top1_share']}% / 상위3 {st['top3_share']}% / 나카모토 {st['nakamoto']}")
        return st
    except Exception as e:
        code = e.code if isinstance(e, RpcError) else type(e).__name__
        print(f"[채굴] 집계 불가: {e}")
        prev = previous if isinstance(previous, dict) else {}
        return {"ok": False, "checked_at": datetime.now(timezone.utc).isoformat(), "error": code,
                "last_ok": prev if prev.get("ok") else prev.get("last_ok")}


def update_mining_history(status, generated_at):
    """날짜(KST)별 1건. 집계에 실패한 회차는 기록하지 않는다."""
    if not status or not status.get("ok"):
        return
    d = (datetime.fromisoformat(generated_at) + timedelta(hours=9)).strftime("%Y-%m-%d")
    hr = (status.get("net_hashrate_ghs") or {}).get(str(MINING_WINDOW_BLOCKS))
    entry = {"d": d, "t": generated_at, "top1": status["top1_share"], "top3": status["top3_share"],
             "nakamoto": status["nakamoto"], "groups": status["groups_total"], "ghs": hr}
    hist = []
    if os.path.exists(MINING_HISTORY_JSON):
        try:
            with open(MINING_HISTORY_JSON, "r", encoding="utf-8") as f:
                hist = json.load(f)
            if not isinstance(hist, list):
                hist = []
        except Exception:
            hist = []
    if hist and hist[-1].get("d") == d:
        hist[-1] = entry
    else:
        hist.append(entry)
    with open(MINING_HISTORY_JSON, "w", encoding="utf-8") as f:
        json.dump(hist[-MAX_MINING_HISTORY_DAYS:], f, ensure_ascii=False, indent=1)


def load_previous_mining_status():
    try:
        with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
            return json.load(f).get("mining_status")
    except Exception:
        return None


RETRY_THRESHOLD_RATIO = 0.5   # 최근 평균의 이 비율보다 낮으면 "비정상적으로 낮다"고 판단해 재시도
RETRY_DELAY_SECONDS = 180     # 재시도 전 대기 시간 (일시적 회선 문제가 풀릴 시간을 줌)
HISTORY_AVG_WINDOW = 10       # 최근 몇 회 측정의 평균을 기준선으로 삼을지


def get_recent_average(limit=HISTORY_AVG_WINDOW):
    """history.json의 최근 측정값 평균을 기준선으로 사용 (외부 API 의존 없이 자체 데이터로만 판단)."""
    if not os.path.exists(HISTORY_JSON):
        return None
    try:
        with open(HISTORY_JSON, "r", encoding="utf-8") as f:
            history = json.load(f)
    except Exception:
        return None
    recent = [h.get("total") for h in history[-limit:] if isinstance(h.get("total"), int) and h.get("total") > 0]
    if len(recent) < 3:   # 표본이 너무 적으면 판단하지 않음 (운영 초기 등)
        return None
    return sum(recent) / len(recent)


MIN_INTERVAL_HOURS = 3.0   # schedule 이벤트일 때 직전 측정이 이보다 최근이면 건너뜀


def should_skip_scheduled_run():
    """2시간마다 깨어나되, 직전 측정이 충분히 최근이면 예약 실행을 생략 (누락된 슬롯을 보완하면서 약 4시간 주기 유지)."""
    if os.environ.get("GITHUB_EVENT_NAME") != "schedule":
        return False
    if not os.path.exists(OUTPUT_JSON):
        return False
    try:
        with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = data.get("generated_at")
        if not ts:
            return False
        last = datetime.fromisoformat(ts)
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        age_h = (datetime.now(timezone.utc) - last).total_seconds() / 3600
    except Exception:
        return False
    if age_h < MIN_INTERVAL_HOURS:
        print(f"[건너뜀] 직전 측정이 {age_h:.1f}시간 전이라 이번 예약 실행은 생략합니다 (기준 {MIN_INTERVAL_HOURS}시간).")
        return True
    return False


def main():
    if should_skip_scheduled_run():
        return
    print("Ravencoin 네트워크 크롤링 시작...")
    reachable = crawl()  # ip -> {"subver":..., "height":...}
    print(f"총 도달 가능 노드: {len(reachable)}개")

    baseline = get_recent_average()
    if baseline and len(reachable) < baseline * RETRY_THRESHOLD_RATIO:
        print(f"[경고] 이번 결과({len(reachable)}개)가 최근 평균({baseline:.0f}개)의 "
              f"{RETRY_THRESHOLD_RATIO*100:.0f}% 미만입니다. 일시적인 네트워크 문제일 수 있어 "
              f"{RETRY_DELAY_SECONDS}초 대기 후 한 번 더 시도합니다...")
        time.sleep(RETRY_DELAY_SECONDS)
        reachable_retry = crawl()
        print(f"재시도 결과: {len(reachable_retry)}개 (최초 결과: {len(reachable)}개)")
        if len(reachable_retry) > len(reachable):
            print("재시도 결과가 더 나아서 이걸로 채택합니다.")
            reachable = reachable_retry
        else:
            print("재시도해도 나아지지 않아 최초 결과를 그대로 사용합니다.")

    geo = resolve_geo(list(reachable.keys())) if reachable else {}
    health = compute_network_health(reachable)
    print(f"네트워크 상태: 기준 높이={health['reference_height']} 동기화={health['synced']} 지연={health['lagging']} 정지={health['stalled']} 알수없음={health['unknown']}")

    country_counter = Counter()
    isp_counter = Counter()
    version_counter = Counter()
    country_code_map = {}   # 국가명 -> ISO 코드 (국기 표시용)
    for ip, node_info in reachable.items():
        info = geo.get(ip, {"country": "알 수 없음", "countryCode": "", "isp": "알 수 없음"})
        country_counter[info["country"]] += 1
        isp_counter[info["isp"]] += 1
        version_counter[node_info["subver"]] += 1
        if info["country"] not in country_code_map:
            country_code_map[info["country"]] = info.get("countryCode", "")

    generated_at = datetime.now(timezone.utc).isoformat()
    node_stats = update_node_stats(reachable.keys(), generated_at)
    now_dt = datetime.now(timezone.utc)

    ref_height = health["reference_height"]
    node_list = []
    for ip, node_info in sorted(reachable.items()):
        info = geo.get(ip, {"country": "알 수 없음", "countryCode": "", "isp": "알 수 없음", "lat": None, "lon": None})
        meta = compute_node_meta(ip, node_stats, now_dt)
        height = node_info.get("height")
        sync_status = "unknown"
        if isinstance(height, int) and height > 0 and ref_height is not None:
            behind = ref_height - height
            if abs(height - ref_height) <= SYNC_TOLERANCE_BLOCKS:
                sync_status = "synced"
            elif behind >= STALLED_THRESHOLD_BLOCKS:
                sync_status = "stalled"
            else:
                sync_status = "lagging"
        node_list.append({
            "ip": ip,
            "port": PORT,
            "country": info["country"],
            "country_code": info.get("countryCode", "").lower(),
            "isp": info["isp"],
            "version": node_info["subver"],
            "height": height,
            "sync_status": sync_status,
            "lat": info.get("lat"),
            "lon": info.get("lon"),
            "age_label": meta["age_label"],
            "reachability_pct": meta["reachability_pct"],
            "checks": meta["checks"],
        })

    try:
        patch_summary = build_patch_summary(reachable)
        print(f"[패치 현황] {patch_summary['counts']} (패치됨 {patch_summary['patched_pct']}%)")
    except Exception as e:   # 신규 기능이 실패해도 기존 지도/통계 출력은 그대로 유지
        print(f"[경고] 패치 현황 집계 실패: {type(e).__name__}: {e}")
        patch_summary = None

    chain_status = build_chain_status(load_previous_chain_status())
    mining_status = build_mining_status(load_previous_mining_status())

    result = {
        "generated_at": generated_at,
        "total_nodes": len(reachable),   # 전체 도달 가능 노드 수 (기존 지표, 변경 없음)
        "network_health": health,        # 부가 지표: 동기화 상태 (신규)
        "countries": top_list(country_counter, None, code_map=country_code_map),   # 전체 국가 (1개짜리도 포함)
        "isps": top_list(isp_counter, 15),
        "versions": top_list(version_counter, 15),
        "patch_summary": patch_summary,   # 신규: 패치 상태 집계 (IP 없음)
        "chain_status": chain_status,     # 신규: 운영자 풀노드 기준 체인 상태 (단일 관측점, IP 없음)
        "mining_status": mining_status,   # 신규: 최근 24시간 블록 생성 주체 집계 (체인 데이터 기반)
        "nodes": node_list,   # 개별 노드 검색용 (IP로 내 노드가 잡혔는지 확인 가능)
    }

    os.makedirs(os.path.dirname(OUTPUT_JSON), exist_ok=True)
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    try:
        write_status_summary(result)
    except Exception as e:
        print(f"[경고] status.json 작성 실패: {type(e).__name__}: {e}")

    update_history(result["total_nodes"], result["generated_at"])
    try:
        update_mining_history(mining_status, result["generated_at"])
    except Exception as e:
        print(f"[경고] 채굴 이력 기록 실패: {type(e).__name__}: {e}")
    try:
        update_node_history(result["total_nodes"], result["countries"], result["generated_at"])
    except Exception as e:
        print(f"[경고] 노드 이력 기록 실패: {type(e).__name__}: {e}")
    try:
        update_patch_history(patch_summary, result["generated_at"])
    except Exception as e:
        print(f"[경고] 패치 이력 기록 실패: {type(e).__name__}: {e}")

    print(f"결과를 {OUTPUT_JSON} 에 저장했습니다.")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
