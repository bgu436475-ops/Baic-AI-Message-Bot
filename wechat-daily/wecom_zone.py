"""Call an authorized WeCom Data and Intelligence Zone program."""

import json
from urllib.parse import urlencode

from daily import request_json
from wecom_archive_check import API_ROOT, check_response


class ZoneError(ValueError):
    """Report Zone errors without including archive metadata or credentials."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _check_response(response, operation):
    try:
        check_response(response, operation)
    except ValueError as exc:
        code = response.get("errcode") if isinstance(response, dict) else None
        raise ZoneError(str(exc), code if type(code) is int else None) from None


class ZoneClient:
    """Use the JSON envelope documented for the official Java sample image."""

    def __init__(self, token, program_id):
        self._url = f"{API_ROOT}/chatdata/sync_call_program?{urlencode({'access_token': token})}"
        self._program_id = program_id

    def call(self, name, request):
        payload = {
            "program_id": self._program_id,
            "ability_id": f"invoke_{name}",
            "request_data": json.dumps(request, ensure_ascii=False),
        }
        try:
            response = request_json(self._url, payload, 15)
        except (OSError, ValueError):
            raise ZoneError("专区程序连接失败或返回无法解析。") from None
        _check_response(response, "调用专区程序")
        serialized = response.get("response_data")
        if not isinstance(serialized, str):
            raise ZoneError("企微未返回专区程序的 JSON 结果。")
        try:
            result = json.loads(serialized)
        except ValueError:
            raise ZoneError("专区程序的 JSON 结果无法解析。") from None
        _check_response(result, "执行专区能力")
        return result


def find_archive_group(client, query):
    """Resolve a uniquely matching named group, without exposing other matches."""
    query = query.strip()
    if len(query) < 2:
        raise ZoneError("企微存档群名至少填写两个字符。")
    request = {"query_word": query, "limit": 100}
    chat_ids = set()
    seen_cursors = set()
    while True:
        response = client.call("search_chat", request)
        chats = response.get("chat_list", [])
        if not isinstance(chats, list):
            raise ZoneError("专区的群聊搜索结果格式异常。")
        for chat in chats:
            chat_id = chat.get("chatid") if isinstance(chat, dict) else None
            if not isinstance(chat_id, str) or not chat_id.strip():
                raise ZoneError("专区的群聊搜索记录缺少群 ID。")
            chat_ids.add(chat_id)
        if len(chat_ids) > 1:
            raise ZoneError("存档搜索匹配到多个群，请改用更具体的群名。")
        has_more = response.get("has_more", 0)
        if type(has_more) not in (int, bool) or has_more not in (0, 1):
            raise ZoneError("专区的群聊搜索分页格式异常。")
        if not has_more:
            break
        cursor = response.get("next_cursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ZoneError("专区的群聊搜索分页未前进。")
        seen_cursors.add(cursor)
        request = {**request, "cursor": cursor}
    if not chat_ids:
        raise ZoneError("存档未搜到该群，请核对群名和生效成员范围。")
    return chat_ids.pop()


def _check_model_records(response):
    failures = response.get("fail_list", [])
    if not isinstance(failures, list):
        raise ZoneError("专区模型返回的失败消息列表格式异常。")
    if failures:
        code = failures[0].get("errcode") if isinstance(failures[0], dict) else None
        code = code if type(code) is int and code else None
        suffix = f"（企微错误码 {code}）" if code else ""
        raise ZoneError(f"专区模型未处理全部消息{suffix}。", code)


def create_model_task(client, records, model_id=None):
    if not 1 <= len(records) <= 1000:
        raise ZoneError("每次专区模型任务须包含 1 至 1000 条消息。")
    payload = {"msg_list": records, "need_think_result": False}
    if model_id:
        payload["model_id"] = model_id
    response = client.call("create_ww_model_task", payload)
    _check_model_records(response)
    job_id = response.get("jobid")
    if not isinstance(job_id, str) or not job_id.strip():
        raise ZoneError("企微未返回专区模型任务 ID。")
    return job_id


def read_model_task(client, job_id):
    response = client.call("get_ww_model_result", {"jobid": job_id})
    _check_model_records(response)
    status = response.get("status")
    if type(status) is not int or status not in (0, 1, 2):
        raise ZoneError("专区模型返回未知任务状态。")
    if status == 0:
        return None
    if status == 2:
        raise ZoneError("专区模型任务执行失败。")
    result = response.get("response_data")
    if not isinstance(result, str) or not result.strip():
        raise ZoneError("专区模型未返回可用日报。")
    return result.strip()
