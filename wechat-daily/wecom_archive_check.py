"""Check active members in the WeCom archive authorization for a self-built app."""

from getpass import getpass
import json
import sys
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

from daily import NoRedirect, request_json


API_ROOT = "https://qyapi.weixin.qq.com/cgi-bin"


def check_response(response, operation):
    if not isinstance(response, dict) or type(response.get("errcode")) is not int:
        raise ValueError(f"{operation}返回格式异常。")
    if response["errcode"] != 0:
        raise ValueError(f"{operation}失败（企微错误码 {response['errcode']}）。")


def fetch_app_token(corp_id, app_secret):
    query = urlencode({"corpid": corp_id, "corpsecret": app_secret})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(f"{API_ROOT}/gettoken?{query}", timeout=15) as source:
        response = json.load(source)
    check_response(response, "自建应用认证")
    token = response.get("access_token")
    if not isinstance(token, str) or not token:
        raise ValueError("企微未返回应用访问凭证。")
    return token


def count_active_members(token):
    url = f"{API_ROOT}/chatdata/get_auth_user_list?{urlencode({'access_token': token})}"
    members = set()
    seen_cursors = set()
    payload = {"limit": 200}
    while True:
        response = request_json(url, payload, 15)
        check_response(response, "查询存档授权")
        records = response.get("auth_user_list", [])
        if not isinstance(records, list):
            raise ValueError("企微返回的授权成员列表格式异常。")
        for record in records:
            user_id = record.get("userid") if isinstance(record, dict) else None
            if not isinstance(user_id, str) or not user_id:
                raise ValueError("企微返回的授权成员记录格式异常。")
            members.add(user_id)
        if not response.get("has_more"):
            return len(members)
        cursor = response.get("next_cursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError("企微的授权成员分页未前进。")
        seen_cursors.add(cursor)
        payload["cursor"] = cursor


def main():
    if not sys.stdin.isatty():
        print("请在本机交互式终端运行，以隐藏 Secret 输入。", file=sys.stderr)
        return 2
    try:
        corp_id = input("企业 ID（CorpID）：").strip()
        app_secret = getpass("自建应用 Secret（输入时隐藏）：").strip()
        if not corp_id or not app_secret:
            raise ValueError("请填写企业 ID 和已授权自建应用的 Secret。")
        members = count_active_members(fetch_app_token(corp_id, app_secret))
    except KeyboardInterrupt:
        return 130
    except EOFError:
        print("输入结束，请重新运行。", file=sys.stderr)
        return 2
    except (OSError, json.JSONDecodeError):
        print("企微接口连接失败或返回无法解析，请检查终端网络。", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"企微存档授权接口可用。已生效成员：{members} 人。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
