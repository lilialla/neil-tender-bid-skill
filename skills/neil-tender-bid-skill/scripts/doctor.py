"""One-shot, local, read-only diagnostics. Output only categories and times, never raw logs."""
from datetime import date, datetime, time, timedelta
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def kickoff():
    """Brief local reminder only. A broken or unavailable diagnostic never gates drafting."""
    from argparse import Namespace
    reminder = "先保存当前工作，应用更新留到空闲时安装。关键阶段保持网络出口稳定，每一分项完成即登记进度。"
    try:
        info = run(Namespace(zone=None, date=None, start=None, end=None, log_root=None, proxy_log=None))
    except (OSError, ValueError, RuntimeError, ImportError):
        return {"reminder": reminder, "available": False}
    return {"reminder": reminder, "available": bool(info["observed_span"]),
            "window_minutes": 45, "abnormal_closes": info["abnormal_closes"],
            "update_installations": info["events"].get("updates", {}).get("count", 0),
            "pre_tls_resets": info["events"].get("pre_tls_resets", {}).get("count", 0),
            "advice": info["advice"]}


def _prefs():
    # Application preferences, not evidence that an installer actually ran.
    states = {}
    if sys.platform == "darwin":
        for key in ("SUEnableAutomaticChecks", "SUAutomaticallyUpdate"):
            try:
                result = subprocess.run(["/usr/bin/defaults", "read", "com.openai.codex", key],
                                        capture_output=True, text=True, timeout=3)
                states[key] = {"1": "开", "0": "关"}.get(result.stdout.strip(), "未读到明确偏好")
            except (OSError, subprocess.TimeoutExpired):
                states[key] = "不可读"
    return states


def _versions():
    packages = {}
    for name in ("pypdf", "python-docx"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    packages["office_renderer"] = bool(shutil.which("soffice") or
        Path("/Applications/LibreOffice.app/Contents/MacOS/soffice").is_file())
    packages["python"] = platform.python_version()
    return packages


def _when(value, default):
    stamps = time.fromisoformat(value) if value else default
    if stamps.tzinfo is not None:
        raise ValueError("时钟时间不应另含时区")
    return stamps


def _dirs(root, start, end):
    # Desktop file dates are UTC; include adjacent days for machines using local rotation.
    seen = set()
    for day in (start.date(), end.date()):
        for shift in (-1, 0, 1):
            folder = root / (day + timedelta(days=shift)).strftime("%Y/%m/%d")
            if folder in seen:
                continue
            seen.add(folder)
            for path in folder.glob("codex-desktop-*.log"):
                if not path.is_symlink() and path.is_file() and path.stat().st_size:
                    yield path


def diagnose(root, start, end, proxy=None):
    codes = {"updates": [], "starts": [], "heartbeat": [], "offline": [], "dns_errors": [],
             "connection_closed": [], "proxy_change": [], "dns_change": [],
             "pre_tls_resets": [], "other_connect_failures": []}
    incidents, unreadable, last, first = [], 0, None, None
    for path in _dirs(root, start, end):
        try:
            with path.open(errors="replace") as f:
                for line in f:
                    try:
                        t = datetime.fromisoformat(line[:24].replace("Z", "+00:00")).astimezone(start.tzinfo)
                    except ValueError:
                        continue
                    if t < start or t > end:
                        continue
                    last = max(last or t, t)
                    first = min(first or t, t)
                    if "action=install_started" in line and "sparkle" in line.lower():
                        codes["updates"].append(t)
                    elif "Launching app " in line:
                        codes["starts"].append(t)
                    elif "app_server_connection.closed " in line and "code=1006 " in line and "hostKind=durable" in line:
                        incidents.append((t, "close", path.name))
                    elif "app_server_connection.connection_failed_before_ready " in line:
                        bucket = "pre_tls_resets" if "before secure TLS connection was established" in line else "other_connect_failures"
                        codes[bucket].append(t)
                    elif "cause=post_initialize_connection_state" in line and "hostId=durable" in line:
                        incidents.append((t, "open", path.name))
                    elif "Local Work executor incident captured" in line and "pong_timeout" in line.split("request_id", 1)[0]:
                        codes["heartbeat"].append(t)
                    elif "ERR_INTERNET_DISCONNECTED" in line:
                        codes["offline"].append(t)
                    elif "getaddrinfo ENOTFOUND" in line:
                        codes["dns_errors"].append(t)
                    elif "ERR_CONNECTION_CLOSED" in line:
                        codes["connection_closed"].append(t)
        except OSError:
            unreadable += 1
    if proxy:
        # A separate optional, explicitly named log. Do not emit URLs, node labels or profile details.
        if not proxy.is_file() or proxy.is_symlink() or proxy.suffix != ".log":
            raise ValueError("请明确指定现有的本地代理 .log 文件")
        for line in _local_lines(proxy):
            try:
                t = datetime.fromisoformat(line[1:24]).replace(tzinfo=start.tzinfo)
            except ValueError:
                continue
            if start <= t <= end:
                if "Selected node for proxy:" in line:
                    codes["proxy_change"].append(t)
                elif "set system dns successfully" in line:
                    codes["dns_change"].append(t)
    interrupted, pending = [], {}
    for when, kind, stream in sorted(incidents):
        if kind == "close":
            near = any(abs((when - t).total_seconds()) <= 3
                       for t in codes["proxy_change"] + codes["dns_change"])
            index = len(interrupted)
            interrupted.append({"time": when.strftime("%H:%M:%S"), "reconnected_seconds": None,
                                "proxy_event_within_3s": near})
            pending[stream] = (index, when)
        elif stream in pending:
            index, closed = pending.pop(stream)
            interrupted[index]["reconnected_seconds"] = round((when - closed).total_seconds(), 2)
    output = {key: {"count": len(times), "times": [x.strftime("%H:%M:%S") for x in sorted(times)[:10]]}
              for key, times in codes.items() if times}
    return {"observed_span": [first.strftime("%H:%M:%S"), last.strftime("%H:%M:%S")] if first else None,
            "unreadable_log_count": unreadable, "events": output, "abnormal_closes": len(interrupted),
            "connections": interrupted[:60]}


def _local_lines(path):
    with path.open(errors="replace") as file:
        for line in file:
            if line.startswith("[") and len(line) >= 25:
                yield line


def run(args):
    try:
        zone = ZoneInfo(args.zone) if args.zone else datetime.now().astimezone().tzinfo
    except ZoneInfoNotFoundError as exc:
        raise ValueError("未知时区，使用标准 IANA 名称") from exc
    now = datetime.now(zone)
    day = date.fromisoformat(args.date) if args.date else now.date()
    lo = datetime.combine(day, _when(args.start, time.min), tzinfo=zone)
    hi = datetime.combine(day, _when(args.end, time.max), tzinfo=zone)
    if not any((args.date, args.start, args.end)):
        lo, hi = now - timedelta(minutes=45), now
    if lo > hi:
        raise ValueError("起始时间不得晚于截止时间")
    root = args.log_root or Path.home() / "Library/Logs/com.openai.codex"
    report = diagnose(root, lo, hi, args.proxy_log)
    hints = []
    if not report["observed_span"]:
        hints.append("时段内无可读日志，不能据此认定稳定。")
    if report["unreadable_log_count"]:
        hints.append("部分日志不可读。")
    flags = report["events"]
    if "updates" in flags:
        hints.append("记录到安装开始。先接续最近已保存的工作，空闲时完成更新。")
    if report["abnormal_closes"] or any(k in flags for k in ("heartbeat", "offline", "dns_errors", "connection_closed", "pre_tls_resets", "other_connect_failures")):
        hints.append("连接有中断线索。保护当前成果，检查稳定网络和长连接策略，外部取件失败时先处理本地资料。")
    if any(row["proxy_event_within_3s"] for row in report["connections"]):
        hints.append("代理或DNS事件与断开相近，未确定因果。避免在关键步骤切换出口。")
    if flags.get("pre_tls_resets"):
        hints.append("建立安全连接前反复断开，先检查网络出口和代理稳定性。不要关闭TLS验证。")
    installed = _versions()
    if not installed["pypdf"] or not installed["python-docx"]:
        hints.append("部分文档依赖缺失，先做不依赖它们的步骤。")
    prefs = _prefs()
    return {**report, "status": "partial" if hints else "ok", "start": lo.isoformat(timespec="seconds"),
            "end": hi.isoformat(timespec="seconds"), "runtime_now": installed, "preferences_now": prefs,
            "advice": hints, "scope": "仅本机运行记录。时间点最多列前10条，断开详情最多60条。断开不等于崩溃，重连不证明业务恢复。无外发、无常驻进程。"}


def register(sub):
    parser = sub.add_parser("doctor", help="只读检查依赖、更新和连接事件，默认最近45分钟")
    parser.add_argument("--log-root", type=Path, help="备选桌面日志根目录，按 YYYY/MM/DD 轮转")
    parser.add_argument("--proxy-log", type=Path, help="可选本地代理日志，仅提取配置变化时间")
    parser.add_argument("--zone", help="例如 Asia/Shanghai，默认本机当前时区偏移")
    parser.add_argument("--date", help="YYYY-MM-DD")
    parser.add_argument("--start", help="HH:MM[:SS]")
    parser.add_argument("--end", help="HH:MM[:SS]")
    parser.set_defaults(handler=run)
