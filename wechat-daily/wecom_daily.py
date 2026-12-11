"""Generate a daily report from one authorized WeCom group."""

import argparse
import asyncio
import base64
from contextlib import closing, contextmanager
from datetime import date, datetime, time as clock_time, timedelta
import fcntl
from getpass import getpass
import hashlib
from importlib.util import find_spec
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

from daily import (RETRY_INTERVAL, SHANGHAI, Rejected, day_window, deliver_once,
                   delivery_state, open_db, post_feishu)
from wecom_archive_check import count_active_members, fetch_app_token
from wecom_smoke import (QuietLogger, connect_test_client, read_credentials,
                         send_group_markdown, validate_group_id)
from wecom_zone import (ZoneClient, ZoneError, create_model_task, find_archive_group,
                        read_model_task)


DEFAULT_CONFIG = Path.home() / ".wecom-archive" / "digest.json"
SECTIONS = ("进展", "已确认", "待跟进")
SENSITIVE_TEXT = re.compile(
    r"""https?\s*[:：]|www\.|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|"""
    r"""(?<!\d)(?:1[3-9]\d{9}|\d{17}[\dXx])(?!\d)|"""
    r"""(?:secret|token|api[_ -]?key|密码|验证码|私钥|密钥)\s*[:：=]|"""
    r"""-----BEGIN |<[^>]+>|[\u201c\u201d「」]""",
    re.IGNORECASE,
)


def checked_config(config):
    for key in ("corp_id", "app_secret", "program_id", "model_id", "archive_group_id",
                "bot_group_id", "bot_id", "bot_secret", "private_key", "report_time"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise ValueError(f"企微日报缺少配置项 {key}。")
    if type(config.get("public_key_version")) is not int or config["public_key_version"] < 1:
        raise ValueError("公钥版本号应为正整数。")
    validate_group_id(config["bot_group_id"])
    config["report_time"] = datetime.strptime(config["report_time"], "%H:%M").strftime("%H:%M")
    private_key = Path(config["private_key"]).expanduser()
    if not private_key.is_file() or private_key.stat().st_mode & 0o077:
        raise ValueError("本机存档私钥缺失或权限过宽。请核对路径并将文件权限设为 600。")
    config["private_key"] = str(private_key)
    webhook = config.get("feishu_webhook", "")
    if not isinstance(webhook, str):
        raise ValueError("飞书 Webhook 应为文本。")
    if webhook:
        url = urlsplit(webhook)
        if (url.scheme, url.netloc) != ("https", "open.feishu.cn") or not url.path.startswith(
                "/open-apis/bot/v2/hook/"):
            raise ValueError("飞书需要签名模式下的官方自定义机器人 Webhook。")
        if not isinstance(config.get("feishu_signing_secret"), str) or not config["feishu_signing_secret"]:
            raise ValueError("请填写飞书自定义机器人的签名密钥。")
    return config


def initialize(path):
    if not sys.stdin.isatty():
        raise ValueError("请在本机交互式终端初始化，以隐藏 Secret 输入。")
    if path.exists():
        raise ValueError("此路径已有日报配置。重新配置请指定新的 --config 路径。")
    config = {
        "corp_id": input("企业 ID：").strip(),
        "app_secret": getpass("「消息推送」应用 Secret：").strip(),
        "program_id": input("Java 专区程序 ID：").strip(),
        "model_id": input("配置了日报提示词的模型 ID：").strip(),
    }
    if not all(config.values()):
        raise ValueError("请填写企业、应用、程序和模型信息。")
    token = fetch_app_token(config["corp_id"], config["app_secret"])
    members = count_active_members(token)
    if not members:
        raise ValueError("存档授权成员为 0，请先核对已生效的成员范围。")
    print(f"存档授权已通过（{members} 人）。")
    config["archive_group_id"] = find_archive_group(
        ZoneClient(token, config["program_id"]), input("存档目标群的唯一群名："))
    print("已定位存档目标群。请输入同一个群通过 LKAI 测试获取的群 ID。")
    config["bot_group_id"] = input("LKAI 主动发消息用的群 ID：").strip()
    config["bot_id"], config["bot_secret"] = read_credentials()
    config["private_key"] = input("存档私钥路径（回车使用 ~/.wecom-archive/private.pem）：").strip() or str(
        DEFAULT_CONFIG.with_name("private.pem"))
    config["public_key_version"] = int(input("后台公钥版本号（回车使用 1）：").strip() or "1")
    config["report_time"] = input("日报发送时间（北京时间，回车使用 00:10）：").strip() or "00:10"
    config["feishu_webhook"] = getpass("飞书签名机器人 Webhook（仅发企微可直接回车）：").strip()
    if config["feishu_webhook"]:
        config["feishu_signing_secret"] = getpass("飞书机器人签名密钥：").strip()
    checked_config(config)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
                   encoding="utf-8") as output:
        json.dump(config, output, ensure_ascii=False, indent=2)
        output.write("\n")
    print("配置已保存在本机。可运行 check 和 preview 测试。")


def load_config(path):
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("日报配置缺失或权限过宽。请先运行 init，配置的文件权限应为 600。")
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("日报配置应为 JSON 对象。")
    return checked_config(config)


def state_dir(path):
    state = path.with_name(path.name + ".state")
    state.mkdir(mode=0o700, exist_ok=True)
    if state.stat().st_mode & 0o077:
        raise ValueError("存档日报状态目录的权限应为 700。")
    return state


@contextmanager
def locked_state(path, config):
    state = state_dir(path)
    with (state / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("另一个日报进程正在使用这份配置。") from None
        with closing(open_db(state / "archive.sqlite3")) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS archive_messages (
                    id TEXT PRIMARY KEY, at INTEGER NOT NULL,
                    key_version INTEGER NOT NULL, encrypted_key TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS archive_messages_by_time ON archive_messages(at);
                CREATE TABLE IF NOT EXISTS archive_reports (day TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS archive_jobs (
                    fingerprint TEXT PRIMARY KEY, job_id TEXT NOT NULL, at INTEGER NOT NULL
                );
            """)
            binding = hashlib.sha256(json.dumps([
                config["corp_id"], config["archive_group_id"], config["bot_id"],
                config["bot_group_id"], config.get("feishu_webhook", "")
            ]).encode()).hexdigest()
            with db:
                db.execute("INSERT OR IGNORE INTO settings VALUES ('archive_binding', ?)", (binding,))
                previous = db.execute("SELECT value FROM settings WHERE key = 'archive_binding'").fetchone()
                if previous[0] != binding:
                    raise ValueError("存档群、LKAI 群或飞书目标已变更。请用新的 --config 初始化。")
            yield db


def sync_archive(db, client, group_id):
    row = db.execute("SELECT value FROM settings WHERE key = 'archive_cursor'").fetchone()
    cursor = row[0] if row else ""
    seen = {cursor}
    cutoff, _ = day_window(datetime.now(SHANGHAI).date() - timedelta(days=5))
    for _ in range(200):
        request = {"limit": 200, "mode": 0}
        if cursor:
            request["cursor"] = cursor
        page = client.call("sync_msg", request)
        records = page.get("msg_list", [])
        more = page.get("has_more", 0)
        next_cursor = page.get("next_cursor", "")
        if (not isinstance(records, list) or type(more) not in (bool, int) or more not in (0, 1)
                or not isinstance(next_cursor, str)):
            raise ZoneError("存档分页格式异常。")
        if (more or records) and (not next_cursor or next_cursor in seen):
            raise ZoneError("存档分页未前进。")
        selected = []
        for record in records:
            if not isinstance(record, dict):
                raise ZoneError("存档消息记录格式异常。")
            if record.get("chatid") != group_id or record.get("msgtype") != 1:
                continue
            sender = record.get("sender")
            if isinstance(sender, dict) and sender.get("type") == 3:
                continue
            at = record.get("send_time")
            msg_id = record.get("msgid")
            encrypted = record.get("service_encrypt_info")
            if type(at) is not int or not isinstance(msg_id, str) or not msg_id or not isinstance(encrypted, dict):
                raise ZoneError("目标群有文本记录缺少时间、消息 ID 或密钥。")
            version = encrypted.get("public_key_ver")
            key = encrypted.get("encrypted_secret_key")
            if type(version) is not int or not isinstance(key, str) or not key:
                raise ZoneError("目标群有文本记录缺少有效加密信息。")
            if at >= cutoff:
                selected.append((msg_id, at, version, key))
        with db:
            db.executemany("INSERT OR IGNORE INTO archive_messages VALUES (?, ?, ?, ?)", selected)
            if next_cursor:
                db.execute("INSERT OR REPLACE INTO settings VALUES ('archive_cursor', ?)", (next_cursor,))
            if not more:
                db.execute("INSERT OR REPLACE INTO settings VALUES ('archive_synced_at', ?)",
                           (str(int(time.time())),))
                db.execute("DELETE FROM archive_messages WHERE at < ?", (cutoff,))
                db.execute("DELETE FROM archive_reports WHERE day < ?",
                           (datetime.fromtimestamp(cutoff, SHANGHAI).date().isoformat(),))
                db.execute("DELETE FROM archive_jobs WHERE at < ?", (cutoff,))
        if not more:
            return
        cursor = next_cursor
        seen.add(cursor)
    raise ZoneError("存档还有未拉取的分页，已保存进度，请继续运行。")


def decrypt_key(encoded, private_key):
    try:
        result = subprocess.run(
            ["openssl", "pkeyutl", "-decrypt", "-inkey", private_key, "-passin", "pass:",
             "-pkeyopt", "rsa_padding_mode:pkcs1"],
            input=base64.b64decode(encoded, validate=True), capture_output=True, timeout=10, check=True)
        key = result.stdout.decode("utf-8")
        if not key or not key.isprintable():
            raise ValueError
        return key
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("解密消息密钥失败。请核对本机私钥与企微后台公钥是否配对。") from None


def parse_model_output(output):
    if len(output) > 600:
        raise ValueError("专区模型日报超过约定长度，请核对模型提示词。")
    try:
        data = json.loads(output)
    except ValueError:
        raise ValueError("专区模型没有返回约定的 JSON 日报，请核对提示词。") from None
    if not isinstance(data, dict) or set(data) != set(SECTIONS):
        raise ValueError("专区模型日报栏目不匹配，请核对提示词。")
    for items in data.values():
        if not isinstance(items, list) or len(items) > 5:
            raise ValueError("专区模型日报条目格式异常。")
        for item in items:
            if (not isinstance(item, str) or not 0 < len(item.strip()) <= 80
                    or not item.isprintable() or SENSITIVE_TEXT.search(item)):
                raise ValueError("专区模型返回不合规的条目，请核对提示词后重试。")
    return data


def model_result(db, client, model_id, payload):
    fingerprint = hashlib.sha256(json.dumps([model_id, [row["msgid"] for row in payload]],
                                             ensure_ascii=False).encode()).hexdigest()
    row = db.execute("SELECT job_id, at FROM archive_jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()
    if row is None or time.time() - row[1] >= 86400:
        job_id = create_model_task(client, payload, model_id)
        with db:
            db.execute("INSERT OR REPLACE INTO archive_jobs VALUES (?, ?, ?)",
                       (fingerprint, job_id, int(time.time())))
    else:
        job_id = row[0]
    deadline = time.monotonic() + 90
    while True:
        try:
            output = read_model_task(client, job_id)
            if output is not None:
                return parse_model_output(output)
        except ValueError:
            with db:
                db.execute("DELETE FROM archive_jobs WHERE fingerprint = ?", (fingerprint,))
            raise
        if time.monotonic() >= deadline:
            raise ZoneError("专区模型仍在生成日报，稍后重新运行会继续查询该任务。")
        time.sleep(5)


def summarize(db, client, config, records):
    try:
        return [model_result(db, client, config["model_id"], records)]
    except ZoneError as exc:
        if exc.code != 790040 or len(records) < 2:
            raise
    middle = len(records) // 2
    return summarize(db, client, config, records[:middle]) + summarize(
        db, client, config, records[middle:])


def generate_report(db, client, config, day):
    now = datetime.now(SHANGHAI).date()
    if not now - timedelta(days=4) <= day <= now:
        raise ValueError("请选择最近 4 天至今天的北京时间日期，以覆盖一个自然日。")
    start, end = day_window(day)
    downloaded = db.execute("SELECT value FROM settings WHERE key = 'archive_synced_at'").fetchone()
    if downloaded and int(downloaded[0]) < time.time() - 5 * 86400:
        raise ValueError("存档同步中断超过企微可拉取期限，请用新的 --config 初始化后复测。")
    sync_archive(db, client, config["archive_group_id"])
    rows = db.execute(
        "SELECT id, key_version, encrypted_key FROM archive_messages WHERE at >= ? AND at < ? "
        "ORDER BY at, id", (start, end)).fetchall()
    if not rows:
        return None
    if any(version != config["public_key_version"] for _, version, _ in rows):
        raise ValueError("当天记录使用的公钥版本与配置不符，请核对公钥版本和本机私钥。")
    payload = [
        {"msgid": msg_id, "encrypt_info": {"secret_key": decrypt_key(key, config["private_key"])}}
        for msg_id, _, key in rows
    ]
    sections = {section: [] for section in SECTIONS}
    for start in range(0, len(payload), 1000):
        for result in summarize(db, client, config, payload[start:start + 1000]):
            for section, items in result.items():
                for item in items:
                    if item not in sections[section]:
                        sections[section].append(item)
    lines = [f"**工作群日报｜{day.isoformat()}**"]
    for section, items in sections.items():
        if items:
            lines.extend(["", f"**{section}**", *(f"- {item}" for item in items)])
    if len(lines) == 1:
        lines.extend(["", "归档文本中未提取到需要记录的工作事项。"])
    lines.extend(["", f"依据企微已归档的 {len(rows)} 条普通文本生成。"])
    return "\n".join(lines)


def new_client(config):
    token = fetch_app_token(config["corp_id"], config["app_secret"])
    return ZoneClient(token, config["program_id"])


async def send_lkai(config, message):
    try:
        from aibot import WSClient, WSClientOptions
    except ImportError:
        raise Rejected("当前 Python 环境未安装 wecom-aibot-python-sdk。") from None
    client = WSClient(WSClientOptions(bot_id=config["bot_id"], secret=config["bot_secret"],
                                     logger=QuietLogger(), max_reconnect_attempts=0))
    try:
        if not await connect_test_client(client):
            raise Rejected("LKAI 尚未认证，日报未发送。")
        await send_group_markdown(client, config["bot_group_id"], message)
    finally:
        client.disconnect()


def publish_lkai(config, message):
    asyncio.run(send_lkai(config, message))


def publish_report(db, config, day, *, test=False):
    today = datetime.now(SHANGHAI).date()
    if day > today or (day == today and not test):
        raise ValueError("正式日报只发送已结束的日期。发送当天预览请使用 send --test。")
    report_key = f"{day}:test" if test else day.isoformat()
    targets = [("LKAI", publish_lkai)]
    if config.get("feishu_webhook"):
        targets.append(("飞书", post_feishu))
    pending = [(name, publisher) for name, publisher in targets
               if delivery_state(db, f"archive:{name}:{report_key}") is None]
    if pending:
        saved = db.execute("SELECT body FROM archive_reports WHERE day = ?", (report_key,)).fetchone()
        message = saved[0] if saved else generate_report(db, new_client(config), config, day)
        if message is None:
            print("目标群该日期暂无已归档的普通文本。")
            return False
        if test and not saved:
            message = f"**日报推送测试**\n\n{message}"
        if len(message.encode("utf-8")) > 16000:
            raise ValueError("日报超过统一投递长度，请预览后处理。")
        with db:
            db.execute("INSERT OR IGNORE INTO archive_reports VALUES (?, ?)", (report_key, message))
        for name, publisher in pending:
            try:
                deliver_once(db, f"archive:{name}:{report_key}", config, message, publisher=publisher)
            except RuntimeError as exc:
                print(f"{name}｜{exc}", file=sys.stderr)
    all_sent = True
    for name, _ in targets:
        state = delivery_state(db, f"archive:{name}:{report_key}")
        if state == "sent":
            print(f"{name} 已确认接收 {day} 日报。")
        else:
            all_sent = False
            if state in ("sending", "uncertain"):
                print(f"{name} 的送达状态待核对（{day}）。", file=sys.stderr)
    return all_sent


def serve(path, config):
    report_time = clock_time.fromisoformat(config["report_time"])
    next_attempt = 0
    checked_day = None
    complete = False
    print(f"企微日报运行中。每天北京时间 {report_time:%H:%M} 处理前一天。", flush=True)
    while True:
        now = datetime.now(SHANGHAI)
        if now.date() != checked_day:
            checked_day = now.date()
            next_attempt = 0
            complete = False
        if now.time() >= report_time and not complete and time.monotonic() >= next_attempt:
            next_attempt = time.monotonic() + RETRY_INTERVAL
            try:
                with locked_state(path, config) as db:
                    complete = publish_report(db, config, checked_day - timedelta(days=1))
            except (OSError, ValueError, RuntimeError) as exc:
                print_error(exc)
        time.sleep(30)


def install_service(path):
    if sys.platform != "darwin":
        raise ValueError("请在运行日报的 Mac 上执行 install-service。")
    if find_spec("aibot") is None:
        raise ValueError("请使用已经安装企微机器人 SDK 的 Python 环境。")
    state = state_dir(path)
    label = "com.baic.wecom-daily." + hashlib.sha256(os.fsencode(path)).hexdigest()[:12]
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    launch_file = agents / f"{label}.plist"
    domain = f"gui/{os.getuid()}"
    status = subprocess.run(
        ["/bin/launchctl", "print", f"{domain}/{label}"],
        capture_output=True, timeout=15,
    )
    if status.returncode == 0:
        print(f"企微日报后台服务已加载。运行日志在 {state / 'service.log'}")
        return
    service = {
        "Label": label,
        "ProgramArguments": [sys.executable, "-uB", str(Path(__file__).resolve()),
                             "--config", str(path), "serve"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 60,
        "StandardOutPath": str(state / "service.log"),
        "StandardErrorPath": str(state / "service.log"),
    }
    expected = plistlib.dumps(service)
    try:
        with os.fdopen(os.open(launch_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                       "wb") as output:
            output.write(expected)
    except FileExistsError:
        if launch_file.read_bytes() != expected:
            raise ValueError(f"已有不同的启动配置，请核对 {launch_file}。") from None
    result = subprocess.run(
        ["/bin/launchctl", "bootstrap", domain, str(launch_file)],
        capture_output=True, timeout=15,
    )
    if result.returncode != 0:
        raise ValueError(f"后台服务未能加载（退出码 {result.returncode}）。请在已登录的 Mac 用户会话中运行。")
    print(f"企微日报后台服务已加载。运行日志在 {state / 'service.log'}")


def print_error(exc):
    if isinstance(exc, ZoneError):
        print(exc, file=sys.stderr)
    elif isinstance(exc, (OSError, json.JSONDecodeError, subprocess.SubprocessError)):
        print("本机文件或企微连接打开失败，请核对路径、文件权限和网络。", file=sys.stderr)
    else:
        print(exc, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "check", "serve", "install-service"):
        commands.add_parser(name)
    commands.add_parser("preview").add_argument("--day", type=date.fromisoformat)
    send = commands.add_parser("send")
    send.add_argument("--day", type=date.fromisoformat)
    send.add_argument("--test", action="store_true", help="发送标注为测试的日报，默认使用当天。")
    args = parser.parse_args()
    path = args.config.expanduser().resolve()
    try:
        if args.command == "init":
            initialize(path)
            return 0
        config = load_config(path)
        if args.command == "install-service":
            install_service(path)
            return 0
        if args.command == "serve":
            serve(path, config)
            return 0
        today = datetime.now(SHANGHAI).date()
        with locked_state(path, config) as db:
            if args.command == "check":
                token = fetch_app_token(config["corp_id"], config["app_secret"])
                members = count_active_members(token)
                if not members:
                    raise ValueError("存档授权成员为 0，请核对生效范围。")
                sync_archive(db, ZoneClient(token, config["program_id"]), config["archive_group_id"])
                start, end = day_window(today)
                count = db.execute("SELECT COUNT(*) FROM archive_messages WHERE at >= ? AND at < ?",
                                   (start, end)).fetchone()[0]
                print(f"存档授权已生效（{members} 人），目标群今天已拉取 {count} 条普通文本。")
                return 0
            if args.command == "preview":
                day = args.day or today
                message = generate_report(db, new_client(config), config, day)
                print(message or "目标群该日期暂无已归档的普通文本。")
                return 0 if message else 1
            day = args.day or (today if args.test else today - timedelta(days=1))
            return 0 if publish_report(db, config, day, test=args.test) else 1
    except KeyboardInterrupt:
        return 130
    except EOFError:
        print("输入已结束，请重新运行。", file=sys.stderr)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print_error(exc)
    return 1


if __name__ == "__main__":
    sys.exit(main())
