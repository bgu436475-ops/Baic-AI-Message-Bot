"""Verify authentication, receipt, and sending for a WeCom test bot."""

import argparse
import asyncio
from getpass import getpass
import os
import re
import secrets
import sys
from unicodedata import normalize

from daily import Rejected


MAX_MARKDOWN_BYTES = 20_480


class QuietLogger:
    def debug(self, message, *args):
        pass

    info = debug
    warn = debug
    error = debug


def read_credentials():
    bot_id = os.environ.get("WECHAT_BOT_ID", "").strip()
    secret = os.environ.get("WECHAT_BOT_SECRET", "").strip()
    if sys.stdin.isatty():
        if not bot_id:
            bot_id = input("Bot ID：").strip()
        if not secret:
            secret = getpass("Secret（输入时隐藏）：").strip()
    if not bot_id or not secret:
        raise ValueError("请在本机终端输入 Bot ID 和 Secret。")
    return bot_id, secret


async def connect_test_client(client):
    authenticated = asyncio.get_running_loop().create_future()

    @client.on("authenticated")
    def on_authenticated():
        if not authenticated.done():
            authenticated.set_result(True)

    @client.on("error")
    @client.on("disconnected")
    def on_connection_closed(_):
        if not authenticated.done():
            authenticated.set_result(False)

    try:
        await asyncio.wait_for(client.connect(), timeout=15)
        if await asyncio.wait_for(authenticated, timeout=15):
            return True
    except (asyncio.TimeoutError, OSError):
        pass
    print("认证未通过。检查机器人是否使用长连接，以及 Bot ID、Secret 和网络。", file=sys.stderr)
    return False


async def receive_test_message(client, chat_type, reply=False, show_group_id=False):
    received = asyncio.get_running_loop().create_future()
    saw_text = False
    challenge = f"{secrets.randbelow(1_000_000):06d}"
    challenge_pattern = re.compile(rf"(?<![0-9]){challenge}(?![0-9])")

    @client.on("message.text")
    def on_text(frame):
        nonlocal saw_text
        body = frame.get("body", {})
        content = body.get("text", {}).get("content", "")
        if isinstance(content, str) and body.get("chattype") == chat_type:
            saw_text = True
            if not received.done() and challenge_pattern.search(normalize("NFKC", content)):
                received.set_result(frame)

    @client.on("error")
    @client.on("disconnected")
    def on_connection_closed(_):
        if not received.done():
            received.set_result(False)

    try:
        if not await connect_test_client(client):
            return 1

        where = "在企微内部测试群里先 @ 机器人，再发送" if chat_type == "group" else "打开企微与机器人的单聊，发送"
        print(f"认证成功。请在 90 秒内{where}下方的 6 位数字。", flush=True)
        print(challenge, flush=True)

        try:
            frame = await asyncio.wait_for(received, timeout=90)
        except asyncio.TimeoutError:
            if saw_text:
                print("已收到文本，但没有匹配本次的 6 位数字。请重跑脚本并使用新测试码。", file=sys.stderr)
            else:
                print("认证通过，90 秒内未收到该会话类型的文本。检查可使用成员范围，群聊请从 @ 名单选中机器人。", file=sys.stderr)
            return 1
        if not frame:
            print("认证成功后连接中断。请查看机器人是否被另一进程接入。", file=sys.stderr)
            return 1

        print(f"收到{'群聊' if chat_type == 'group' else '单聊'}测试消息，长连接收消息正常。", flush=True)
        if show_group_id:
            chat_id = frame["body"].get("chatid")
            if not isinstance(chat_id, str) or not chat_id.strip():
                print("已收到群聊测试消息，但企微回调未提供群 ID。", file=sys.stderr)
                return 1
            print("测试群 ID（复制下一行到本机终端）：", flush=True)
            print(chat_id, flush=True)
        if reply:
            try:
                await asyncio.wait_for(
                    client.reply_stream(
                        frame, "stream_" + secrets.token_hex(8), "已收到测试消息，企微连通正常。",
                        finish=True,
                    ),
                    timeout=10,
                )
            except Exception as exc:
                print(f"已收到测试消息，但回复未获确认（{type(exc).__name__}）。", file=sys.stderr)
                return 1
            print("企微已确认测试回复。", flush=True)
        return 0
    finally:
        client.disconnect()


def validate_group_id(chat_id):
    if (not isinstance(chat_id, str) or not chat_id or not chat_id.isprintable()
            or chat_id.startswith("group:") or any(char.isspace() for char in chat_id)):
        raise ValueError("请输入企微返回的原始群 ID。")


async def send_group_markdown(client, chat_id, message):
    """Send one message over an authenticated connection and wait for its acknowledgement."""
    try:
        validate_group_id(chat_id)
    except ValueError as exc:
        raise Rejected(str(exc)) from None
    if not isinstance(message, str) or not message.strip():
        raise Rejected("企微群消息不能为空。")
    try:
        size = len(message.encode("utf-8"))
    except UnicodeEncodeError:
        raise Rejected("企微群消息必须使用 UTF-8 编码。") from None
    if size > MAX_MARKDOWN_BYTES:
        raise Rejected(f"企微群消息不能超过 {MAX_MARKDOWN_BYTES} 字节。")

    payload = {"chat_type": 2, "msgtype": "markdown", "markdown": {"content": message}}
    uncertain = "主动推送未获确认。请先在目标群核对，再决定是否重试。"
    try:
        response = await asyncio.wait_for(client.send_message(chat_id, payload), timeout=15)
    except Exception as exc:
        # The SDK raises RuntimeError for an explicit negative acknowledgement.
        error_code = None
        if isinstance(exc, RuntimeError):
            error_code = re.match(r"Reply ack error: errcode=(-?[0-9]+), errmsg=", str(exc))
        if error_code and int(error_code[1]) != 0:
            raise Rejected(f"企微拒绝主动推送（错误码 {error_code[1]}）。") from None
        raise RuntimeError(uncertain) from None
    error_code = response.get("errcode") if isinstance(response, dict) else None
    if type(error_code) is not int:
        raise RuntimeError(uncertain)
    if error_code != 0:
        raise Rejected(f"企微拒绝主动推送（错误码 {error_code}）。")


async def push_group_test(client, chat_id):
    try:
        if not await connect_test_client(client):
            return 1
        try:
            await send_group_markdown(client, chat_id, "群日报主动推送测试｜收到这条消息即表示机器人可以主动发群消息。")
        except Rejected as exc:
            print(exc, file=sys.stderr)
            return 1
        except RuntimeError:
            print("主动推送未获确认。请先在测试群核对，再决定是否重试。", file=sys.stderr)
            return 1
        print("企微已接受主动推送，请在测试群核对。", flush=True)
        return 0
    finally:
        client.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chat", choices=("single", "group"), default="single")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reply", action="store_true", help="收到匹配的测试码后，在同一会话回复一条确认。")
    mode.add_argument("--show-group-id", action="store_true", help="收到群聊测试码后，显示测试群 ID。")
    mode.add_argument("--push-group", action="store_true", help="输入测试群 ID，主动发送一条固定测试消息。")
    args = parser.parse_args()

    try:
        from aibot import WSClient, WSClientOptions
    except ImportError:
        print("请先在测试环境安装 wecom-aibot-python-sdk。", file=sys.stderr)
        return 2
    try:
        bot_id, secret = read_credentials()
        if args.push_group:
            chat_id = input("测试群 ID（粘贴上一步复制的整行）：").strip()
            validate_group_id(chat_id)
    except KeyboardInterrupt:
        return 130
    except (ValueError, EOFError) as exc:
        print(str(exc) if isinstance(exc, ValueError) else "输入已结束，请重新运行测试。", file=sys.stderr)
        return 2
    try:
        client = WSClient(WSClientOptions(bot_id=bot_id, secret=secret, logger=QuietLogger(),
                                         max_reconnect_attempts=0))
        if args.push_group:
            return asyncio.run(push_group_test(client, chat_id))
        chat_type = "group" if args.show_group_id else args.chat
        return asyncio.run(receive_test_message(
            client, chat_type, reply=args.reply, show_group_id=args.show_group_id,
        ))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"测试进程遇到错误（{type(exc).__name__}）。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
