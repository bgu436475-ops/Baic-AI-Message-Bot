from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

import daily
from wecom_zone import ZoneClient, ZoneError, create_model_task, find_archive_group, read_model_task


class WecomZoneTest(unittest.TestCase):
    def test_java_envelope(self):
        client = ZoneClient("test+token", "test-program")
        request = {"query_word": "测试群", "limit": 100}
        result = {"errcode": 0, "chat_list": [{"chatid": "test-group"}]}
        response = {"errcode": 0, "response_data": json.dumps(result)}
        with patch("wecom_zone.request_json", return_value=response) as post:
            self.assertEqual(client.call("search_chat", request), result)
        url, payload, timeout = post.call_args.args
        self.assertEqual(
            url, "https://qyapi.weixin.qq.com/cgi-bin/chatdata/sync_call_program?access_token=test%2Btoken",
        )
        self.assertEqual(timeout, 15)
        self.assertEqual(payload, {
            "program_id": "test-program",
            "ability_id": "invoke_search_chat",
            "request_data": json.dumps(request, ensure_ascii=False),
        })

    def test_java_envelope_rejects_both_error_layers_without_service_details(self):
        client = ZoneClient("test-token", "test-program")
        service_error = {"errcode": 48002, "errmsg": "synthetic-service-detail"}
        cases = (
            (service_error, "调用专区程序", 48002),
            ({"errcode": 0, "response_data": json.dumps(service_error)}, "执行专区能力", 48002),
            ({"errcode": 0, "response_data": {}}, "未返回", None),
            ({"errcode": 0, "response_data": "invalid JSON"}, "无法解析", None),
        )
        for response, message, code in cases:
            with self.subTest(message=message), patch("wecom_zone.request_json", return_value=response):
                with self.assertRaisesRegex(ZoneError, message) as error:
                    client.call("search_chat", {})
                self.assertEqual(error.exception.code, code)
                self.assertNotIn("synthetic-service-detail", str(error.exception))

    def test_group_search_checks_every_page_for_one_distinct_group(self):
        client = Mock(spec=ZoneClient)
        first = {"chat_list": [{"chatid": "test-group"}], "has_more": 1, "next_cursor": "test-cursor"}
        client.call.side_effect = [first, {"chat_list": [{"chatid": "test-group"}], "has_more": 0}]
        self.assertEqual(find_archive_group(client, " 测试群 "), "test-group")
        self.assertEqual(client.call.call_args_list, [
            call("search_chat", {"query_word": "测试群", "limit": 100}),
            call("search_chat", {"query_word": "测试群", "limit": 100, "cursor": "test-cursor"}),
        ])

        client.call.side_effect = [first, {"chat_list": [{"chatid": "another-group"}], "has_more": 0}]
        with self.assertRaisesRegex(ZoneError, "多个群") as error:
            find_archive_group(client, "测试群")
        self.assertNotIn("another-group", str(error.exception))

        client.call.side_effect = [first, first]
        with self.assertRaisesRegex(ZoneError, "分页未前进"):
            find_archive_group(client, "测试群")

    def test_model_creation_and_result_polling(self):
        client = Mock(spec=ZoneClient)
        records = [{"msgid": "test-message", "encrypt_info": {"secret_key": "test-key"}}]
        client.call.side_effect = [
            {"jobid": "test-job", "fail_list": []},
            {"status": 0},
            {"status": 1, "response_data": " 测试日报 "},
            {"status": 2},
        ]
        self.assertEqual(create_model_task(client, records, "test-model"), "test-job")
        self.assertIsNone(read_model_task(client, "test-job"))
        self.assertEqual(read_model_task(client, "test-job"), "测试日报")
        with self.assertRaisesRegex(ZoneError, "任务执行失败"):
            read_model_task(client, "test-job")
        poll = call("get_ww_model_result", {"jobid": "test-job"})
        self.assertEqual(client.call.call_args_list, [
            call("create_ww_model_task", {"msg_list": records, "need_think_result": False, "model_id": "test-model"}),
            poll, poll, poll,
        ])

    def test_model_rejects_partial_creation_and_partial_results(self):
        client = Mock(spec=ZoneClient)
        failures = [{"errcode": 790040, "msgid": "test-private-id", "secret_key": "test-private-key"}]
        client.call.side_effect = [
            {"jobid": "test-job", "fail_list": failures},
            {"status": 1, "response_data": "测试日报", "fail_list": failures},
        ]
        records = [{"msgid": "test-message", "encrypt_info": {"secret_key": "test-key"}}]
        for operation in (lambda: create_model_task(client, records), lambda: read_model_task(client, "test-job")):
            with self.assertRaisesRegex(ZoneError, "未处理全部消息") as error:
                operation()
            self.assertEqual(error.exception.code, 790040)
            self.assertNotIn("test-private", str(error.exception))


class DestinationDeliveryTest(unittest.TestCase):
    def test_retries_only_the_explicitly_rejected_destination(self):
        bot = Mock()
        feishu = Mock(side_effect=[daily.Rejected("明确拒绝"), RuntimeError("送达未知")])
        with TemporaryDirectory() as directory, closing(daily.open_db(Path(directory) / "delivery.sqlite3")) as db:
            bot_key, feishu_key = "lkai-2026-12-10", "feishu-2026-12-10"
            daily.deliver_once(db, bot_key, {}, "测试日报", publisher=bot)
            with self.assertRaises(daily.Rejected):
                daily.deliver_once(db, feishu_key, {}, "测试日报", publisher=feishu)
            self.assertIsNone(daily.delivery_state(db, feishu_key))
            daily.deliver_once(db, bot_key, {}, "测试日报", publisher=bot)
            with self.assertRaises(RuntimeError):
                daily.deliver_once(db, feishu_key, {}, "测试日报", publisher=feishu)
            self.assertEqual(daily.delivery_state(db, bot_key), "sent")
            self.assertEqual(daily.delivery_state(db, feishu_key), "uncertain")
            daily.deliver_once(db, feishu_key, {}, "测试日报", publisher=feishu)
            bot.assert_called_once_with({}, "测试日报")
            self.assertEqual(feishu.call_args_list, [call({}, "测试日报"), call({}, "测试日报")])


if __name__ == "__main__":
    unittest.main()
