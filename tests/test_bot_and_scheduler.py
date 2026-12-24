import os
import time
import logging
import tempfile
import threading
import unittest
from datetime import datetime
from unittest.mock import Mock, patch
from gvw_bot.heartbeat import HeartbeatManager
from gvw_bot.main import CredentialRedactionFilter
from gvw_bot.bot_handler import PUBLIC_REPLY_KEYBOARD, REPLY_KEYBOARD, TelegramBotHandler
from gvw_bot.scheduler import GVWScheduler, ScheduledJob
from src.state.ai_access import AIAnalysisAccessStore
from src.state.ai_provider import AIProviderPreferenceStore
from src.state.alert_subscribers import AlertSubscriptionStore

class TestBotAndScheduler(unittest.TestCase):

    def test_log_filter_redacts_telegram_and_openai_credentials(self):
        record = logging.LogRecord(
            "test",
            logging.ERROR,
            __file__,
            1,
            "request failed: %s %s %s",
            (
                "https://api.telegram.org/bot123456:telegram-secret/sendMessage",
                "Bearer openai-secret",
                "sk-proj-openai-secret",
            ),
            None,
        )

        self.assertTrue(CredentialRedactionFilter().filter(record))
        self.assertNotIn("telegram-secret", record.getMessage())
        self.assertNotIn("openai-secret", record.getMessage())
        self.assertIn("[REDACTED]", record.getMessage())

    def test_startup_modules_import(self):
        import importlib
        self.assertIsNotNone(importlib.import_module("gvw_bot.bot_handler"))

    def test_bot_sends_persistent_keyboard(self):
        bot = TelegramBotHandler(token="test-token")
        response = Mock(status_code=200)

        with patch("gvw_bot.bot_handler.requests.post", return_value=response) as post:
            self.assertTrue(bot.send_message(123, "Menu"))

        self.assertEqual(post.call_args.kwargs["json"]["reply_markup"], PUBLIC_REPLY_KEYBOARD)

    def test_owner_receives_system_keyboard(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="123")
        response = Mock(status_code=200)

        with patch("gvw_bot.bot_handler.requests.post", return_value=response) as post:
            self.assertTrue(bot.send_message(123, "Menu"))

        # Owner receives same clean keyboard layout as regular users (with AI analysis enabled)
        self.assertEqual(post.call_args.kwargs["json"]["reply_markup"], REPLY_KEYBOARD)

    def test_send_message_multi_chunk_omits_null_reply_markup(self):
        bot = TelegramBotHandler(token="test-token")
        response = Mock(status_code=200)

        with patch("gvw_bot.bot_handler.requests.post", return_value=response) as post:
            self.assertTrue(bot.send_message(123, "A" * 4000))

        self.assertEqual(post.call_count, 2)
        first_payload = post.call_args_list[0].kwargs["json"]
        second_payload = post.call_args_list[1].kwargs["json"]
        self.assertNotIn("reply_markup", first_payload)
        self.assertEqual(second_payload["reply_markup"], PUBLIC_REPLY_KEYBOARD)

    def test_command_menu_limits_system_commands_to_owner(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="123")
        response = Mock()
        response.raise_for_status = Mock()
        response.json.return_value = {"ok": True}

        with patch("gvw_bot.bot_handler.requests.post", return_value=response) as post:
            bot.register_commands()

        calls = post.call_args_list
        urls = [c.args[0] for c in calls]
        # Public scope deletes commands and resets menu button
        self.assertTrue(any("deleteMyCommands" in u for u in urls))
        self.assertTrue(any("setChatMenuButton" in u for u in urls))
        # Owner chat scope gets full BOT_COMMANDS
        self.assertTrue(any("setMyCommands" in u for u in urls))
        owner_payload = next(c.kwargs["json"] for c in calls if "setMyCommands" in c.args[0])
        self.assertEqual(owner_payload["scope"], {"type": "chat", "chat_id": 123})
        registered_cmds = [command["command"] for command in owner_payload["commands"]]
        self.assertIn("ask", registered_cmds)
        self.assertIn("status", registered_cmds)
        self.assertIn("report", registered_cmds)
        self.assertIn("ai", registered_cmds)

    def test_polling_routes_keyboard_button_text(self):
        bot = TelegramBotHandler(token="test-token")
        bot.handle_command = Mock()
        response = Mock(
            status_code=200,
            json=lambda: {
                "result": [{
                    "update_id": 1,
                    "message": {
                        "text": "📊 選股報告 / Top 10",
                        "chat": {"id": 123, "type": "private"},
                        "from": {"id": 456},
                    },
                }]
            },
        )

        with patch("gvw_bot.bot_handler.requests.get", return_value=response):
            bot.poll_once()

        bot.handle_command.assert_called_once_with(
            123,
            "📊 選股報告 / Top 10",
            "📊 選股報告 / Top 10",
            user_id=456,
            chat_type="private",
            user={"id": 456},
        )

    def test_restarted_bot_skips_telegram_update_backlog(self):
        # Issue #125: after a restart last_update_id is 0, Telegram still returns
        # buffered updates, and the fresh process answers the same message twice.
        buffered = [{
            "update_id": 7,
            "message": {
                "text": "為什麼 2330 沒有數據",
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 999},
            },
        }]

        def fake_get(url, params=None, timeout=None, **kw):
            offset = (params or {}).get("offset", 1)
            return Mock(status_code=200, json=lambda: {"result": [
                u for u in buffered if u["update_id"] >= offset
            ]})

        bot = TelegramBotHandler(token="test-token", owner_user_id="999")
        bot.send_message = Mock()
        bot._handle_maintenance_query = Mock()
        with patch("gvw_bot.bot_handler.requests.get", side_effect=fake_get):
            bot.poll_once()
        prompts = [c.args[1] for c in bot.send_message.call_args_list if "正在分析" in c.args[1]]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(bot.last_update_id, 7)

        restarted = TelegramBotHandler(token="test-token", owner_user_id="999")
        restarted.send_message = Mock()
        restarted._handle_maintenance_query = Mock()
        with patch("gvw_bot.bot_handler.requests.get", side_effect=fake_get):
            restarted._skip_backlog()
            restarted.poll_once()
        self.assertEqual(restarted.send_message.call_count, 0)

    def test_ai_analysis_keyboard_prompts_for_ticker_then_analyzes_it(self):
        self.ai_store.request(123, 123)
        self.ai_store.decide(123, approved=True)
        bot = TelegramBotHandler(token="test-token", ai_access_store=self.ai_store)
        bot.send_message = Mock()

        with patch("gvw_bot.bot_handler.analyze_stock", return_value="多空分析") as analyze:
            bot.handle_command(123, "🤖 AI 個股分析", "🤖 AI 個股分析", user_id=123)

            analyze.assert_not_called()

        self.assertIn(123, bot.pending_analysis_chats)
        self.assertIn("請輸入 4 至 6 位數", bot.send_message.call_args.args[1])

        response = Mock(
            status_code=200,
            json=lambda: {
                "result": [{
                    "update_id": 1,
                    "message": {
                        "text": "2330",
                        "chat": {"id": 123, "type": "private"},
                        "from": {"id": 123},
                    },
                }]
            },
        )
        with (
            patch("gvw_bot.bot_handler.analyze_stock", return_value="1. **資料概要**：多空分析") as analyze,
            patch("gvw_bot.bot_handler.requests.get", return_value=response),
        ):
            bot.poll_once()

        analyze.assert_called_once_with("2330")
        self.assertNotIn(123, bot.pending_analysis_chats)
        self.assertIn("1. <b>資料概要</b>：多空分析", bot.send_message.call_args.args[1])
        self.assertIn("非投資建議", bot.send_message.call_args.args[1])

    def test_ai_analysis_rejects_chat_not_in_allowlist(self):
        bot = TelegramBotHandler(
            token="test-token",
            owner_user_id="999",
            ai_access_store=self.ai_store,
        )
        bot.send_message = Mock()

        with patch("gvw_bot.bot_handler.analyze_stock") as analyze:
            bot.handle_command(
                123,
                "🤖 AI 個股分析",
                "🤖 AI 個股分析",
                user_id=123,
                user={"id": 123, "first_name": "Applicant"},
            )

        analyze.assert_not_called()
        self.assertNotIn(123, bot.pending_analysis_chats)
        self.assertTrue(self.ai_store.get_request(123))

    def test_ai_analysis_application_notifies_owner_and_owner_can_approve(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AIAnalysisAccessStore(f"{temp_dir}/access.json")
            bot = TelegramBotHandler(
                token="test-token",
                owner_user_id="10",
                ai_access_store=store,
            )
            bot.send_message = Mock(return_value=True)

            bot.handle_command(
                20,
                "🤖 AI 個股分析",
                "🤖 AI 個股分析",
                user_id=20,
                user={"id": 20, "username": "applicant", "first_name": "Test"},
            )

            self.assertEqual(store.get_request(20)["status"], "pending")
            owner_notification = next(
                call for call in bot.send_message.call_args_list if call.args[0] == "10"
            )
            self.assertEqual(owner_notification.args[0], "10")
            approval_button = owner_notification.kwargs["reply_markup"]["inline_keyboard"][0][0]
            self.assertEqual(approval_button["callback_data"], "ai_access:approve:20")

            callback_update = Mock(
                status_code=200,
                json=lambda: {
                    "result": [{
                        "update_id": 2,
                        "callback_query": {
                            "id": "callback-1",
                            "from": {"id": 10},
                            "data": "ai_access:approve:20",
                        },
                    }]
                },
            )
            with (
                patch("gvw_bot.bot_handler.requests.get", return_value=callback_update),
                patch("gvw_bot.bot_handler.requests.post") as post,
            ):
                bot.poll_once()

            self.assertTrue(store.is_approved(20))
            self.assertIn("已核准", bot.send_message.call_args.args[1])
            post.assert_called_once()

    def test_owner_does_not_need_to_apply_for_ai_access(self):
        bot = TelegramBotHandler(
            token="test-token",
            owner_user_id="10",
            ai_access_store=self.ai_store,
        )
        bot.send_message = Mock()

        bot.handle_command(10, "/request_ai", "/request_ai", user_id=10)

        self.assertIsNone(self.ai_store.get_request(10))
        bot.send_message.assert_called_once()
        self.assertIn("系統負責人", bot.send_message.call_args.args[1])

    def test_ai_request_from_non_private_chat_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AIAnalysisAccessStore(f"{temp_dir}/access.json")
            bot = TelegramBotHandler(
                token="test-token",
                owner_user_id="10",
                ai_access_store=store,
            )
            bot.send_message = Mock()

            bot.handle_command(
                -100,
                "/request_ai",
                "/request_ai",
                user_id=20,
                chat_type="group",
            )

            self.assertIsNone(store.get_request(20))
            self.assertIn("私訊", bot.send_message.call_args.args[1])

    def test_non_owner_cannot_run_system_commands(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        bot.send_message = Mock()

        with patch("gvw_bot.bot_handler.Orchestrator") as orchestrator:
            bot.handle_command(20, "/collect", "/collect", user_id=20)

        orchestrator.assert_not_called()
        self.assertIn("僅限系統負責人", bot.send_message.call_args.args[1])

    def test_owner_can_run_system_commands(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        bot.send_message = Mock()

        with patch("gvw_bot.bot_handler.run_ranking", return_value={"data": []}) as rank:
            bot.handle_command(10, "/rank", "/rank", user_id=10)

        rank.assert_called_once_with()
        self.assertIn("排名計算完成", bot.send_message.call_args.args[1])

    def test_non_owner_can_run_report_and_top10(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        bot.send_message = Mock()

        with patch("gvw_bot.bot_handler.generate_daily_report", return_value="Daily Report Content"):
            bot.handle_command(20, "/report", "/report", user_id=20)
            bot.handle_command(20, "/today", "/today", user_id=20)
            bot.handle_command(20, "/top10", "/top10", user_id=20)
            bot.handle_command(20, "🏆 Top 10 選股", "🏆 Top 10 選股", user_id=20)

        self.assertEqual(bot.send_message.call_count, 8)
        for call in bot.send_message.call_args_list:
            self.assertNotIn("僅限系統負責人", call.args[1])

    def test_toggle_monitor_subscribes_and_unsubscribes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AlertSubscriptionStore(f"{temp_dir}/alerts.json")
            bot = TelegramBotHandler(token="test-token", alert_store=store)
            bot.send_message = Mock()

            # 1. Toggle ON
            bot.handle_command(123, "/toggle_monitor", "/toggle_monitor", user_id=123)
            self.assertTrue(store.is_subscribed(123))
            self.assertIn("已開啟盤中監控", bot.send_message.call_args.args[1])

            # 2. Toggle OFF via button text
            bot.handle_command(123, "🔔 盤中監控", "🔔 盤中監控", user_id=123)
            self.assertFalse(store.is_subscribed(123))
            self.assertIn("已關閉盤中監控", bot.send_message.call_args.args[1])

    def test_dynamic_keyboard_generation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            alert_store = AlertSubscriptionStore(f"{temp_dir}/alerts.json")
            ai_store = AIAnalysisAccessStore(f"{temp_dir}/access.json")
            bot = TelegramBotHandler(
                token="test-token",
                owner_user_id="10",
                alert_store=alert_store,
                ai_access_store=ai_store,
            )

            # Unapproved regular user (not subscribed)
            kb = bot._keyboard_for_chat(20, user_id=20)
            self.assertEqual(kb["keyboard"], [
                ["🏆 Top 10 選股", "🔕 盤中監控"],
                ["📝 申請 AI 分析", "⚠️ 問題回報"],
            ])

            # Subscribed regular user
            alert_store.subscribe(20)
            kb = bot._keyboard_for_chat(20, user_id=20)
            self.assertEqual(kb["keyboard"], [
                ["🏆 Top 10 選股", "🔔 盤中監控"],
                ["📝 申請 AI 分析", "⚠️ 問題回報"],
            ])

            # Approved user
            ai_store.request(20, 20)
            ai_store.decide(20, approved=True)
            kb = bot._keyboard_for_chat(20, user_id=20)
            self.assertEqual(kb["keyboard"], [
                ["🏆 Top 10 選股", "🔔 盤中監控"],
                ["🤖 AI 個股分析", "⚠️ 問題回報"],
            ])

            # Owner
            kb = bot._keyboard_for_chat(10, user_id=10)
            self.assertEqual(kb["keyboard"], [
                ["🏆 Top 10 選股", "🔕 盤中監控"],
                ["🤖 AI 個股分析", "⚠️ 問題回報"],
            ])

    def test_only_owner_can_decide_an_ai_access_request(self):
        self.ai_store.request(20, 20, first_name="Applicant")
        bot = TelegramBotHandler(
            token="test-token",
            owner_user_id="10",
            ai_access_store=self.ai_store,
        )
        bot.send_message = Mock()

        with patch("gvw_bot.bot_handler.requests.post") as post:
            bot.handle_callback_query({
                "id": "callback-1",
                "from": {"id": 30},
                "data": "ai_access:approve:20",
            })

        self.assertFalse(self.ai_store.is_approved(20))
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["json"]["text"], "僅限系統負責人操作。")

    def test_ai_analysis_command_surfaces_provider_configuration_error(self):
        self.ai_store.request(123, 123)
        self.ai_store.decide(123, approved=True)
        bot = TelegramBotHandler(token="test-token", ai_access_store=self.ai_store)
        bot.send_message = Mock()

        with (
            patch(
                "gvw_bot.bot_handler.analyze_stock",
                side_effect=RuntimeError("尚未設定 OPENAI_API_KEY"),
            ) as analyze,
        ):
            bot.handle_command(123, "/analyze", "/analyze 2330", user_id=123)

        analyze.assert_called_once_with("2330")
        self.assertIn("OPENAI_API_KEY", bot.send_message.call_args.args[1])

    def _owner_bot_with_provider_store(self):
        provider_store = AIProviderPreferenceStore(f"{self.ai_temp_dir.name}/provider.json")
        bot = TelegramBotHandler(
            token="test-token", owner_user_id="10", ai_provider_store=provider_store
        )
        bot.send_message = Mock()
        return bot, provider_store

    def test_non_owner_cannot_change_ai_provider(self):
        bot, provider_store = self._owner_bot_with_provider_store()
        before = provider_store.get_chain()

        bot.handle_command(20, "/ai_set", "/ai_set gemma/gemma-3-27b-it", user_id=20)

        self.assertEqual(provider_store.get_chain(), before)
        self.assertIn("僅限系統負責人", bot.send_message.call_args.args[1])

    def test_owner_can_manage_ai_provider_model_chain(self):
        bot, provider_store = self._owner_bot_with_provider_store()

        bot.handle_command(
            10, "/ai_set", "/ai_set gemma/gemma-3-27b-it openai/gpt-4o", user_id=10
        )
        self.assertEqual(provider_store.get_chain(), ["gemma/gemma-3-27b-it", "openai/gpt-4o"])
        self.assertIn("gemma/gemma-3-27b-it", bot.send_message.call_args.args[1])

        bot.handle_command(10, "/ai_add", "/ai_add openai/gpt-4o-mini 2", user_id=10)
        self.assertEqual(
            provider_store.get_chain(),
            ["gemma/gemma-3-27b-it", "openai/gpt-4o-mini", "openai/gpt-4o"],
        )

        bot.handle_command(10, "/ai_remove", "/ai_remove 1", user_id=10)
        self.assertEqual(provider_store.get_chain(), ["openai/gpt-4o-mini", "openai/gpt-4o"])

        bot.handle_command(10, "/ai_set", "/ai_set openai/not-a-model", user_id=10)
        self.assertEqual(provider_store.get_chain(), ["openai/gpt-4o-mini", "openai/gpt-4o"])
        self.assertIn("不支援 model", bot.send_message.call_args.args[1])

        with patch("src.analysis.model_prober.probe_available_models", return_value=(False, [], "mocked")), \
             patch("gvw_bot.bot_handler._provider_key", return_value=""):
            bot.handle_command(10, "/ai_models", "/ai_models", user_id=10)
        self.assertIn("gemma/gemma-3-27b-it", bot.send_message.call_args.args[1])

        bot.handle_command(10, "/ai_status", "/ai_status", user_id=10)
        self.assertIn("1. <code>openai/gpt-4o-mini</code>（主力）", bot.send_message.call_args.args[1])

    def test_ai_check_moves_healthy_entries_first_when_primary_is_down(self):
        bot, provider_store = self._owner_bot_with_provider_store()
        results = [
            {"entry": "openai/gpt-4o-mini", "ok": False, "detail": "HTTP 429"},
            {"entry": "gemma/gemma-3-27b-it", "ok": True, "detail": "120ms"},
        ]

        with patch("gvw_bot.bot_handler.check_providers", return_value=results):
            bot.handle_command(10, "/ai_check", "/ai_check", user_id=10)

        self.assertEqual(
            provider_store.get_chain(), ["gemma/gemma-3-27b-it", "openai/gpt-4o-mini"]
        )
        self.assertIn("新主力", bot.send_message.call_args.args[1])

    def test_ai_check_formats_two_tier_and_probing_details(self):
        bot, provider_store = self._owner_bot_with_provider_store()
        results = [
            {
                "entry": "openai/gpt-4o",
                "label": "OpenAI",
                "ok": False,
                "detail": "HTTP 401",
                "probe_status": "HTTP 401 (認證失敗，金鑰無效)",
                "tier1_results": [{"model": "gpt-4o", "ok": False, "detail": "HTTP 401"}],
            },
            {
                "entry": "gemma/gemma-3-27b-it",
                "label": "Google Gemma",
                "ok": True,
                "detail": "150ms",
                "probe_status": "探測成功 (3 個可用模型)",
                "tier1_results": [
                    {"model": "gemini-1.5-flash", "ok": True, "detail": "150ms"}
                ],
            },
        ]

        with patch("gvw_bot.bot_handler.check_providers", return_value=results):
            bot.handle_command(10, "/ai_check", "/ai_check", user_id=10)

        response_text = bot.send_message.call_args.args[1]
        self.assertIn("模型探測", response_text)
        self.assertIn("第一層 (內部模型備援)", response_text)
        self.assertIn("gemini-1.5-flash", response_text)
        self.assertIn("新主力", response_text)

    def test_owner_can_select_ai_model_via_callback_query(self):
        bot, provider_store = self._owner_bot_with_provider_store()
        bot._answer_callback_query = Mock()

        bot.handle_callback_query({
            "id": "cb-ai-select",
            "from": {"id": 10},
            "data": "ai_select:local/deepseek/deepseek-r1-0528-qwen3-8b",
        })

        self.assertEqual(provider_store.get_chain()[0], "local/deepseek/deepseek-r1-0528-qwen3-8b")
        bot._answer_callback_query.assert_called_once()
        self.assertIn("已將主力 AI 模型切換為", bot.send_message.call_args.args[1])

    def test_owner_can_view_and_set_local_ai_endpoint(self):
        bot, provider_store = self._owner_bot_with_provider_store()

        bot.handle_command(10, "/ai_local", "/ai_local", user_id=10)
        self.assertIn("地端 LM-Studio 端點", bot.send_message.call_args.args[1])
        self.assertIn("目前設定", bot.send_message.call_args.args[1])

        bot.handle_command(10, "/ai_local", "/ai_local http://192.168.1.100:1234/v1", user_id=10)
        self.assertEqual(provider_store.get_local_base_url(), "http://192.168.1.100:1234/v1")
        self.assertIn("已更新", bot.send_message.call_args.args[1])

        bot.handle_command(20, "/ai_local", "/ai_local http://bad.com", user_id=20)
        self.assertEqual(provider_store.get_local_base_url(), "http://192.168.1.100:1234/v1")
        self.assertIn("僅限系統負責人", bot.send_message.call_args.args[1])

    def test_ai_local_subcommand_invalid_url_sends_warning(self):
        bot, _ = self._owner_bot_with_provider_store()

        bot.handle_command(10, "/ai", "/ai local invalid-url", user_id=10)
        self.assertIn("⚠️", bot.send_message.call_args.args[1])

    def test_non_owner_cannot_run_update(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        bot.send_message = Mock()

        bot.handle_command(20, "/update", "/update", user_id=20)
        self.assertIn("僅限系統負責人", bot.send_message.call_args.args[1])
        self.assertFalse(bot._updating)

    def test_owner_update_when_already_latest(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        bot.send_message = Mock()

        with patch("gvw_bot.bot_handler.subprocess.run") as mock_run, \
             patch("gvw_bot.bot_handler.subprocess.check_output") as mock_check_output:
            mock_run.return_value = Mock(returncode=0, stderr="")
            mock_check_output.side_effect = [
                "1234567abcdef",  # local_rev
                "1234567abcdef",  # remote_rev
            ]

            bot._execute_system_update(10)

        calls = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("最新版本" in c for c in calls))
        self.assertFalse(bot._updating)

    def test_owner_update_pulls_and_restarts(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        bot.send_message = Mock()

        with patch("gvw_bot.bot_handler.subprocess.run") as mock_run, \
             patch("gvw_bot.bot_handler.subprocess.check_output") as mock_check_output, \
             patch("gvw_bot.bot_handler.subprocess.Popen") as mock_popen, \
             patch("gvw_bot.bot_handler.time.sleep"), \
             patch("gvw_bot.bot_handler.os.path.exists", return_value=False), \
             patch.object(bot, "_resolve_systemd_service_name", return_value="gvw"):
            mock_run.return_value = Mock(returncode=0, stderr="")
            mock_check_output.side_effect = [
                "1111111oldrev",  # local_rev
                "2222222newrev",  # remote_rev
                "2222222 feat: new update",  # git log
                "2222222newrev",  # new HEAD
            ]

            bot._execute_system_update(10)

        calls = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("系統代碼更新成功" in c for c in calls))
        self.assertTrue(any("正在重啟" in c for c in calls))
        git_cmds = [c.args[0] for c in mock_run.call_args_list]
        self.assertIn(["git", "fetch", "origin", "main"], git_cmds)
        self.assertIn(["git", "checkout", "-f", "main"], git_cmds)
        self.assertIn(["git", "reset", "--hard", "origin/main"], git_cmds)
        mock_popen.assert_called_once_with(["systemctl", "--user", "restart", "gvw"])
        self.assertFalse(bot._updating)

    def test_owner_update_handles_missing_pip_gracefully_and_still_restarts(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        bot.send_message = Mock()

        def run_side_effect(cmd, **kwargs):
            if "-m" in cmd and "pip" in cmd:
                raise FileNotFoundError(2, "No such file or directory")
            return Mock(returncode=0, stderr="")

        with patch("gvw_bot.bot_handler.subprocess.run", side_effect=run_side_effect), \
             patch("gvw_bot.bot_handler.subprocess.check_output") as mock_check_output, \
             patch("gvw_bot.bot_handler.subprocess.Popen") as mock_popen, \
             patch("gvw_bot.bot_handler.time.sleep"), \
             patch("gvw_bot.bot_handler.os.path.exists", return_value=True), \
             patch.object(bot, "_resolve_systemd_service_name", return_value="gvw"):
            mock_check_output.side_effect = [
                "1111111oldrev",
                "2222222newrev",
                "2222222 feat: new update",
                "2222222newrev",
            ]

            bot._execute_system_update(10)

        calls = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("系統代碼更新成功" in c for c in calls))
        self.assertFalse(any("更新程序異常" in c for c in calls))
        mock_popen.assert_called_once_with(["systemctl", "--user", "restart", "gvw"])
        self.assertFalse(bot._updating)

    def test_owner_update_handles_git_fetch_failure(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        bot.send_message = Mock()

        with patch("gvw_bot.bot_handler.subprocess.run") as mock_run:
            mock_run.return_value = Mock(returncode=1, stderr="fatal: unable to access")

            bot._execute_system_update(10)

        calls = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("Git fetch 失敗" in c for c in calls))
        self.assertFalse(bot._updating)

    def test_resolve_systemd_service_name_prefers_self_cgroup(self):
        cgroup_data = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/gvw_bot.service\n"
        with patch("builtins.open", unittest.mock.mock_open(read_data=cgroup_data)), \
             patch("gvw_bot.bot_handler.subprocess.run") as mock_run:
            name = TelegramBotHandler._resolve_systemd_service_name()
        self.assertEqual(name, "gvw_bot")
        mock_run.assert_not_called()

    def test_get_git_commit_hash(self):
        from gvw_bot.main import get_git_commit_hash
        with patch("gvw_bot.main.subprocess.check_output", return_value="abcdef123456\n"):
            self.assertEqual(get_git_commit_hash(), "abcdef1")
        with patch("gvw_bot.main.subprocess.check_output", side_effect=Exception("git error")):
            self.assertEqual(get_git_commit_hash(), "unknown")

    def setUp(self):
        self.test_hb_file = os.path.join(os.path.dirname(__file__), "test_heartbeat.json")
        self.hb = HeartbeatManager(heartbeat_file=self.test_hb_file)
        self.ai_temp_dir = tempfile.TemporaryDirectory()
        self.ai_store = AIAnalysisAccessStore(f"{self.ai_temp_dir.name}/access.json")

    def tearDown(self):
        self.ai_temp_dir.cleanup()
        if os.path.exists(self.test_hb_file):
            try:
                os.remove(self.test_hb_file)
            except Exception:
                # Ignore cleanup error if file was already removed
                pass

    def test_heartbeat_lifecycle(self):
        self.hb.write_heartbeat(status="running")
        status = self.hb.check_health(max_lag_seconds=60)
        self.assertTrue(status.get("healthy"))
        self.assertEqual(status["data"]["status"], "running")

    def test_job_trigger_logic(self):
        job = ScheduledJob(
            name="test_job",
            func=lambda: True,
            interval_minutes=5,
            weekdays_only=False
        )
        now = datetime.now()
        # Should run because last_run is None
        self.assertTrue(job.should_run(now))

        job.last_run = now
        # Should not run immediately after
        self.assertFalse(job.should_run(now))

    def test_job_trigger_logic_daily_time(self):
        job = ScheduledJob(
            name="daily_test",
            func=lambda: True,
            daily_time="14:00",
            weekdays_only=True,
            grace_minutes=30
        )
        # Wednesday 13:59:00: before target time
        t_before = datetime(2026, 10, 21, 13, 59, 0)
        self.assertFalse(job.should_run(t_before))

        # Wednesday 14:00:00: target time
        t_exact = datetime(2026, 10, 21, 14, 0, 0)
        self.assertTrue(job.should_run(t_exact))

        # Wednesday 14:15:00: within grace window (not yet run today)
        t_grace = datetime(2026, 10, 21, 14, 15, 0)
        self.assertTrue(job.should_run(t_grace))

        # If already run earlier today: should not run
        job.last_run = datetime(2026, 10, 21, 14, 0, 10)
        self.assertFalse(job.should_run(t_grace))

        # Wednesday 14:31:00: past grace window
        job.last_run = None
        t_past = datetime(2026, 10, 21, 14, 31, 0)
        self.assertFalse(job.should_run(t_past))

        # Saturday 14:10:00: weekend with weekdays_only=True
        t_weekend = datetime(2026, 10, 24, 14, 10, 0)
        self.assertFalse(job.should_run(t_weekend))

    def test_job_is_running_guard(self):
        job = ScheduledJob(
            name="test_guard",
            func=lambda: True,
            interval_minutes=5,
            weekdays_only=False
        )
        now = datetime.now()
        self.assertTrue(job.should_run(now))

        job.is_running = True
        self.assertFalse(job.should_run(now))

    def _wait_for_job_completion(self, job: ScheduledJob, timeout: float = 2.0) -> None:
        """Wait until an async scheduled job clears its running flag or timeout expires."""
        deadline = time.monotonic() + timeout
        while job.is_running and time.monotonic() < deadline:
            time.sleep(0.005)

    def test_trigger_job_async_execution(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        executed = threading.Event()

        def fake_job():
            executed.set()

        job = ScheduledJob(name="async_job", func=fake_job, interval_minutes=5)
        triggered = scheduler.trigger_job_async(job)
        self.assertTrue(triggered)
        self.assertTrue(executed.wait(timeout=2.0))
        # Small wait for thread to finish finally block
        self._wait_for_job_completion(job)
        self.assertFalse(job.is_running)
        self.assertIsNotNone(job.last_run)

    def test_trigger_job_async_handles_exception(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        failed = threading.Event()

        def bad_job():
            failed.set()
            raise RuntimeError("Job crash")

        job = ScheduledJob(name="failing_job", func=bad_job, interval_minutes=5)
        triggered = scheduler.trigger_job_async(job)
        self.assertTrue(triggered)
        self.assertTrue(failed.wait(timeout=2.0))
        self._wait_for_job_completion(job)
        self.assertFalse(job.is_running)
        self.assertEqual(self.hb.jobs_status["failing_job"]["status"], "error")

    def test_jobs_command_shows_status(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        bot = TelegramBotHandler(token="test-token", owner_user_id="10", scheduler=scheduler)
        bot.send_message = Mock()
        bot.handle_command(10, "/jobs", "/jobs", user_id=10)
        bot.send_message.assert_called_once()
        msg = bot.send_message.call_args.args[1]
        self.assertIn("intraday_monitor", msg)
        self.assertIn("daily_collection", msg)
        self.assertIn("尚未執行", msg)

    def test_status_command_renders_buttons_and_callbacks(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        bot = TelegramBotHandler(token="test-token", owner_user_id="10", scheduler=scheduler)
        bot.send_message = Mock()
        bot._answer_callback_query = Mock()

        bot.handle_command(10, "/status", "/status", user_id=10)
        bot.send_message.assert_called_once()
        args = bot.send_message.call_args
        self.assertIn("GVW Bot 服務運行狀態", args.args[1])
        reply_markup = args.kwargs.get("reply_markup", {})
        inline_keyboard = reply_markup.get("inline_keyboard", [])
        self.assertTrue(any(b["callback_data"] == "status_jobs" for row in inline_keyboard for b in row))

        # Test callback query routing
        bot.handle_command = Mock()
        bot.handle_callback_query({
            "id": "cb1",
            "from": {"id": 10},
            "message": {"chat": {"id": 10}},
            "data": "status_jobs",
        })
        bot.handle_command.assert_called_with(10, "/jobs", "/jobs", user_id=10)

    def test_scheduler_jobs_setup(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        job_names = [j.name for j in scheduler.jobs]
        self.assertIn("intraday_monitor", job_names)
        self.assertIn("daily_collection", job_names)
        self.assertIn("daily_ranking", job_names)
        self.assertIn("morning_briefing", job_names)
        self.assertNotIn("daily_report", job_names)

        daily_collection = next(job for job in scheduler.jobs if job.name == "daily_collection")
        self.assertEqual(daily_collection.grace_minutes, 45)

        morning_briefing = next(job for job in scheduler.jobs if job.name == "morning_briefing")
        self.assertEqual(morning_briefing.daily_time, "08:30")

        periodic_sync = next(job for job in scheduler.jobs if job.name == "periodic_sync")
        self.assertEqual(periodic_sync.interval_minutes, 60)
        self.assertIsNotNone(periodic_sync.last_run)
        self.assertFalse(periodic_sync.should_run(datetime.now()))

    def test_intraday_monitor_broadcasts_to_subscribers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AlertSubscriptionStore(f"{temp_dir}/alerts.json")
            store.subscribe("100")
            store.subscribe("200")

            scheduler = GVWScheduler(heartbeat_mgr=self.hb, alert_store=store)
            with (
                patch("gvw_bot.scheduler.run_intraday_monitoring", return_value=["🚀 2330 突破!"]),
                patch("gvw_bot.scheduler.send_telegram_message") as mock_send,
            ):
                scheduler.job_intraday_monitor()

            calls = mock_send.call_args_list
            # 盤中監控不得推播至預設頻道，僅推播給有開啟盤中監控的使用者
            home_calls = [c for c in calls if "chat_id" not in c.kwargs or c.kwargs["chat_id"] is None]
            self.assertEqual(len(home_calls), 0)

            sub_targets = {str(c.kwargs.get("chat_id")) for c in calls if c.kwargs.get("chat_id") is not None}
            self.assertEqual(sub_targets, {"100", "200"})

    def test_plain_ticker_triggers_stock_lookup_for_regular_user(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10", ai_access_store=self.ai_store)
        bot.send_message = Mock()
        bot._send_trade_chart = Mock()

        fake_stock = {
            "ticker": "2330",
            "name": "台積電",
            "basic_info": {"name": "台積電", "pe": 20.0, "pb": 5.0, "yield": 1.8, "roe": 25.0},
            "financials": {"income_statement": {"net_income": 100}, "balance_sheet": {"total_equity": 100}},
            "prices": [{"date": "2026-12-01", "close": 1000.0}],
        }
        fake_state = Mock()
        fake_state.get_stock_data.return_value = fake_stock
        fake_state.get_ranks.return_value = {"data": []}

        with patch("gvw_bot.bot_handler.StateManager", return_value=fake_state), \
             patch("gvw_bot.bot_handler.get_suggested_price", return_value="950.0 ~ 1020.0"):
            bot.handle_command(123, "2330", "2330", user_id=123, chat_type="private")

        calls = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("正在查詢 2330" in c for c in calls))
        self.assertTrue(any("個股行情與財務估值" in c for c in calls))

    def test_regular_user_can_use_callback_query_to_request_ai(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10", ai_access_store=self.ai_store)
        bot._answer_callback_query = Mock()
        bot.send_message = Mock()

        bot.handle_callback_query({
            "id": "cb-ai-req",
            "from": {"id": 123, "first_name": "Alice"},
            "message": {"chat": {"id": 123}},
            "data": "ai_request_access:123",
        })

        bot._answer_callback_query.assert_called_once_with("cb-ai-req", "已送出 AI 申請")

    def test_job_trigger_logic_weekly_day(self):
        # Weekly job set for Sunday at 20:00
        job = ScheduledJob(
            name="weekly_audit_test",
            func=lambda: True,
            daily_time="20:00",
            weekly_day=6,  # Sunday
            weekdays_only=False,
            grace_minutes=60,
        )
        # 2026-10-25 is a Sunday (weekday = 6)
        # Sunday 19:55:00: before target time
        t_before = datetime(2026, 10, 25, 19, 55, 0)
        self.assertFalse(job.should_run(t_before))

        # Sunday 20:00:00: exact time
        t_exact = datetime(2026, 10, 25, 20, 0, 0)
        self.assertTrue(job.should_run(t_exact))

        # Sunday 20:45:00: within grace window
        t_grace = datetime(2026, 10, 25, 20, 45, 0)
        self.assertTrue(job.should_run(t_grace))

        # Sunday 20:45:00 if already run today: should not run again
        job.last_run = datetime(2026, 10, 25, 20, 0, 5)
        self.assertFalse(job.should_run(t_grace))

        # Sunday 21:05:00: past grace window
        job.last_run = None
        t_past = datetime(2026, 10, 25, 21, 5, 0)
        self.assertFalse(job.should_run(t_past))

        # Monday 20:10:00 (weekday = 0): wrong day of week
        t_monday = datetime(2026, 10, 26, 20, 10, 0)
        self.assertFalse(job.should_run(t_monday))

    def test_weekly_github_audit_creates_issue_when_problems_found(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AlertSubscriptionStore(f"{temp_dir}/alerts.json")
            store.subscribe("12345")
            scheduler = GVWScheduler(heartbeat_mgr=self.hb, alert_store=store)

            fake_audit_result = {
                "has_problems": True,
                "summary": {"alerts_count": 2, "failures_count": 1, "open_issues_count": 0},
                "alerts": [{"rule_id": "py/test", "severity": "high"}],
                "workflow_failures": [{"name": "CI", "url": "https://github.com/test"}],
                "open_issues": [],
                "week_tag": "2026-W43",
            }

            with (
                patch("src.diagnostics.github_auditor.GitHubAuditor.run_full_audit", return_value=fake_audit_result),
                patch("src.diagnostics.github_auditor.GitHubAuditor.create_or_update_weekly_issue", return_value=(True, "https://github.com/test/issues/100")) as mock_issue,
                patch("gvw_bot.scheduler.send_telegram_message", return_value=True) as mock_send,
            ):
                scheduler.job_weekly_github_audit()

            mock_issue.assert_called_once()
            self.assertTrue(mock_send.called)
            sent_text = mock_send.call_args[0][0]
            self.assertIn("https://github.com/test/issues/100", sent_text)
            self.assertIn("CodeQL 弱點警報: <b>2</b>", sent_text)

    def test_weekly_github_audit_greenlight_when_no_problems(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AlertSubscriptionStore(f"{temp_dir}/alerts.json")
            store.subscribe("12345")
            scheduler = GVWScheduler(heartbeat_mgr=self.hb, alert_store=store)

            fake_audit_result = {
                "has_problems": False,
                "summary": {"alerts_count": 0, "failures_count": 0, "open_issues_count": 0},
                "alerts": [],
                "workflow_failures": [],
                "open_issues": [],
                "week_tag": "2026-W43",
            }

            with (
                patch("src.diagnostics.github_auditor.GitHubAuditor.run_full_audit", return_value=fake_audit_result),
                patch("src.diagnostics.github_auditor.GitHubAuditor.create_or_update_weekly_issue") as mock_issue,
                patch("gvw_bot.scheduler.send_telegram_message", return_value=True) as mock_send,
            ):
                scheduler.job_weekly_github_audit()

            # Should not create any issue
            mock_issue.assert_not_called()
            self.assertTrue(mock_send.called)
            sent_text = mock_send.call_args[0][0]
            self.assertIn("本週系統與程式碼庫檢查全數正常", sent_text)

    def test_bot_handles_audit_command(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="999")
        bot.send_message = Mock()

        fake_audit_result = {
            "has_problems": False,
            "summary": {"alerts_count": 0, "failures_count": 0, "open_issues_count": 0},
            "alerts": [],
            "workflow_failures": [],
            "open_issues": [],
            "week_tag": "2026-W43",
        }

        with patch("src.diagnostics.github_auditor.GitHubAuditor.run_full_audit", return_value=fake_audit_result):
            bot._execute_github_audit("999")

        bot.send_message.assert_called()
        self.assertIn("專案健康狀態優良", bot.send_message.call_args[0][1])

    def test_morning_briefing_broadcasts_to_subscribers_when_available(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AlertSubscriptionStore(f"{temp_dir}/alerts.json")
            store.subscribe("100")
            store.subscribe("200")

            scheduler = GVWScheduler(heartbeat_mgr=self.hb, alert_store=store)
            with (
                patch("gvw_bot.scheduler.generate_daily_report", return_value="Daily Report Text"),
                patch("gvw_bot.scheduler.send_telegram_message", return_value=True) as mock_send,
            ):
                scheduler.job_morning_briefing()

            calls = mock_send.call_args_list
            sub_targets = {str(c.kwargs.get("chat_id")) for c in calls if c.kwargs.get("chat_id") is not None}
            self.assertEqual(sub_targets, {"100", "200"})

    def test_render_ai_models_includes_copyable_ai_set_presets_and_buttons(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="999")
        bot.send_message = Mock()

        bot._render_ai_models("999")
        bot.send_message.assert_called_once()
        text = bot.send_message.call_args[0][1]
        markup = bot.send_message.call_args[1].get("reply_markup", {})

        # Verify copyable /ai_set presets are in message text
        self.assertIn("一鍵複製 /ai_set 模型順序模板", text)
        self.assertIn("/ai_set gemma/gemini-3.5-flash-lite", text)
        self.assertIn("local/active", text)

        # Verify inline keyboard has preset buttons
        all_cb = [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]
        self.assertIn("ai_preset:lite_ladder", all_cb)
        self.assertIn("ai_preset:standard", all_cb)
        self.assertIn("ai_preset:local_first", all_cb)

    def test_callback_query_applies_ai_preset(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AIProviderPreferenceStore(f"{temp_dir}/ai_pref.json")
            bot = TelegramBotHandler(token="test-token", owner_user_id="999", ai_provider_store=store)
            bot._answer_callback_query = Mock()
            bot.send_message = Mock()

            bot.handle_callback_query({
                "id": "cb-preset-1",
                "from": {"id": 999},
                "data": "ai_preset:lite_ladder",
            })

            chain = store.get_chain()
            self.assertEqual(chain[0], "gemma/gemini-3.5-flash-lite")
            self.assertIn("local/active", chain)
            bot._answer_callback_query.assert_called_once_with("cb-preset-1", "已套用：⚡ Gemini Lite 梯隊備援鏈")
            bot.send_message.assert_called_once()
            self.assertIn("已套用推薦模型順序", bot.send_message.call_args[0][1])

    def test_ai_set_accepts_flash_lite_ladder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AIProviderPreferenceStore(f"{temp_dir}/ai_pref.json")
            bot = TelegramBotHandler(token="test-token", owner_user_id="999", ai_provider_store=store)

            user_cmd_text = "/ai_set gemma/gemini-3.5-flash-lite gemma/gemini-3.1-flash-lite gemma/gemini-2.5-flash-lite gemma/gemini-3.5-flash local/active"
            args = user_cmd_text.split()[1:]
            resp = bot._update_ai_chain("/ai_set", args)

            self.assertIn("✅ 已更新", resp)
            chain = store.get_chain()
            self.assertEqual(chain, [
                "gemma/gemini-3.5-flash-lite",
                "gemma/gemini-3.1-flash-lite",
                "gemma/gemini-2.5-flash-lite",
                "gemma/gemini-3.5-flash",
                "local/active",
            ])

    def test_ai_dashboard_and_policy_switch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AIProviderPreferenceStore(f"{temp_dir}/ai_pref.json")
            bot = TelegramBotHandler(token="test-token", owner_user_id="999", ai_provider_store=store)
            bot.send_message = Mock()

            # Non-owner blocked
            bot.handle_command(10, "/ai", "/ai", user_id=10)
            self.assertIn("僅限系統負責人", bot.send_message.call_args[0][1])

            # Owner views dashboard
            bot.send_message.reset_mock()
            bot.handle_command(999, "/ai", "/ai", user_id=999)
            bot.send_message.assert_called_once()
            dashboard_text = bot.send_message.call_args[0][1]
            markup = bot.send_message.call_args[1].get("reply_markup", {})
            self.assertIn("GVW AI 智慧控制中心", dashboard_text)
            self.assertIn("當前策略", dashboard_text)
            self.assertTrue(any("ai_policy:auto" in str(row) for row in markup.get("inline_keyboard", [])))

            # Owner switches policy via command: /ai gemini
            bot.send_message.reset_mock()
            bot.handle_command(999, "/ai", "/ai gemini", user_id=999)
            self.assertEqual(store.get_policy(), "gemini")
            self.assertIn("Gemini 優先階梯", bot.send_message.call_args[0][1])

            # Callback query switches policy to openai
            bot.send_message.reset_mock()
            bot._answer_callback_query = Mock()
            bot.handle_callback_query({
                "id": "cb-policy-1",
                "from": {"id": 999},
                "data": "ai_policy:openai",
                "message": {"chat": {"id": 999}},
            })
            self.assertEqual(store.get_policy(), "openai")
            bot._answer_callback_query.assert_called_once_with("cb-policy-1", "已套用：⚡ OpenAI 優先階梯")
            self.assertIn("OpenAI 優先階梯", bot.send_message.call_args[0][1])

    def test_feedback_button_captures_previous_three_bot_replies_and_user_input(self):
        from src.state.feedback_queue import FeedbackQueueStore
        with tempfile.TemporaryDirectory() as temp_dir:
            fb_store = FeedbackQueueStore(f"{temp_dir}/feedback.json")
            bot = TelegramBotHandler(token="test-token", owner_user_id="10", feedback_store=fb_store)
            response = Mock(status_code=200)

            with patch("gvw_bot.bot_handler.requests.post", return_value=response):
                bot.send_message(123, "第一筆回覆：請輸入代號")
                bot.send_message(123, "第二筆回覆：📊 2330 台積電 基本資料")
                bot.send_message(123, "第三筆回覆：🤖 2330 AI 評估結果")
                bot.last_user_inputs[123] = "2330"
                bot.handle_command(123, "⚠️ 問題回報", "⚠️ 問題回報", user_id=123, chat_type="private")

            pending = fb_store.pending_reports()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["user_input"], "2330")
            self.assertEqual(pending[0]["ticker"], "2330")
            self.assertEqual(len(pending[0]["bot_replies"]), 3)
            self.assertIn("第一筆回覆", pending[0]["bot_replies"][0])
            self.assertIn("第二筆回覆", pending[0]["bot_replies"][1])
            self.assertIn("第三筆回覆", pending[0]["bot_replies"][2])
            self.assertIn("第三筆回覆", pending[0]["bot_reply"])

    def test_feedback_queue_store_monotonic_ids_past_200_limit(self):
        from src.state.feedback_queue import FeedbackQueueStore
        with tempfile.TemporaryDirectory() as temp_dir:
            fb_store = FeedbackQueueStore(f"{temp_dir}/feedback.json")
            created_ids = [
                fb_store.add_report(chat_id=1, user_id=1, note=f"err-{i}")["id"]
                for i in range(1, 206)
            ]
            self.assertEqual(created_ids[-5:], [201, 202, 203, 204, 205])
            self.assertEqual(len(fb_store.pending_reports()), 200)

            self.assertTrue(fb_store.mark_resolved(205, "resolved", "fixed"))
            resolved = fb_store.reports_with_status("resolved")
            self.assertEqual([r["id"] for r in resolved], [205])
            pending_ids = {r["id"] for r in fb_store.pending_reports()}
            self.assertNotIn(205, pending_ids)
            self.assertIn(201, pending_ids)

    def test_poll_once_handles_authorized_photo_and_cleans_up(self):
        bot = TelegramBotHandler(
            token="test-token",
            owner_user_id="10",
            natural_language_user_ids="6726746995",
        )
        bot.send_message = Mock()
        captured_paths = []

        def fake_ask(question, session_id=None, image_paths=None):
            captured_paths.extend(image_paths or [])
            for p in image_paths or []:
                self.assertTrue(os.path.exists(p))
            return "圖片分析完成"

        bot.maintenance_agent.ask = Mock(side_effect=fake_ask)

        def fake_get(url, params=None, timeout=None, **kw):
            if url.endswith("/getUpdates"):
                return Mock(status_code=200, json=lambda: {
                    "result": [{
                        "update_id": 101,
                        "message": {
                            "photo": [{"file_id": "small"}, {"file_id": "large-id"}],
                            "caption": "請幫我看這張圖",
                            "chat": {"id": 6726746995, "type": "private"},
                            "from": {"id": 6726746995},
                        },
                    }]
                })
            if url.endswith("/getFile"):
                return Mock(status_code=200, json=lambda: {
                    "result": {"file_path": "photos/file_1.jpg"}
                })
            if "/file/bottest-token/photos/file_1.jpg" in url:
                return Mock(status_code=200, content=b"\xff\xd8\xff\xe0test-jpg")
            raise AssertionError(f"Unexpected GET url: {url}")

        with patch("gvw_bot.bot_handler.requests.get", side_effect=fake_get):
            bot.poll_once()
            time.sleep(0.15)

        bot.maintenance_agent.ask.assert_called_once()
        self.assertEqual(bot.maintenance_agent.ask.call_args.args[0], "請幫我看這張圖")
        self.assertEqual(len(captured_paths), 1)
        self.assertFalse(os.path.exists(captured_paths[0]))
        self.assertFalse(os.path.exists(os.path.dirname(captured_paths[0])))

    def test_poll_once_rejects_unauthorized_private_photo(self):
        bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        bot.send_message = Mock()
        bot.maintenance_agent.ask = Mock()

        def fake_get(url, params=None, timeout=None, **kw):
            if url.endswith("/getUpdates"):
                return Mock(status_code=200, json=lambda: {
                    "result": [{
                        "update_id": 102,
                        "message": {
                            "document": {
                                "file_id": "img-doc-1",
                                "file_name": "shot.png",
                                "mime_type": "image/png",
                            },
                            "chat": {"id": 555, "type": "private"},
                            "from": {"id": 555},
                        },
                    }]
                })
            raise AssertionError(f"Should not download unauthorized image: {url}")

        with patch("gvw_bot.bot_handler.requests.get", side_effect=fake_get):
            bot.poll_once()

        bot.maintenance_agent.ask.assert_not_called()
        self.assertIn("僅開放給已授權使用者", bot.send_message.call_args.args[1])

    def test_poll_once_handles_authorized_document_file_and_cleans_up(self):
        bot = TelegramBotHandler(
            token="test-token",
            owner_user_id="10",
            natural_language_user_ids="6726746995",
        )
        bot.send_message = Mock()
        captured_paths = []

        def fake_ask(question, session_id=None, file_paths=None):
            captured_paths.extend(file_paths or [])
            for p in file_paths or []:
                self.assertTrue(os.path.exists(p))
                self.assertTrue(p.endswith("盈再表範本.xlsx"))
            return "檔案解析完成"

        bot.maintenance_agent.ask = Mock(side_effect=fake_ask)

        def fake_get(url, params=None, timeout=None, **kw):
            if url.endswith("/getUpdates"):
                return Mock(status_code=200, json=lambda: {
                    "result": [{
                        "update_id": 103,
                        "message": {
                            "document": {
                                "file_id": "doc-xlsx-1",
                                "file_name": "盈再表範本.xlsx",
                                "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            },
                            "chat": {"id": 6726746995, "type": "private"},
                            "from": {"id": 6726746995},
                        },
                    }]
                })
            if url.endswith("/getFile"):
                return Mock(status_code=200, json=lambda: {
                    "result": {"file_path": "documents/file_2.xlsx"}
                })
            if "/file/bottest-token/documents/file_2.xlsx" in url:
                return Mock(status_code=200, content=b"PK\x03\x04fake-xlsx")
            raise AssertionError(f"Unexpected GET url: {url}")

        with patch("gvw_bot.bot_handler.requests.get", side_effect=fake_get):
            bot.poll_once()
            time.sleep(0.15)

        bot.maintenance_agent.ask.assert_called_once()
        self.assertIn("盈再表範本.xlsx", bot.maintenance_agent.ask.call_args.args[0])
        self.assertEqual(len(captured_paths), 1)
        self.assertFalse(os.path.exists(captured_paths[0]))
        self.assertFalse(os.path.exists(os.path.dirname(captured_paths[0])))

    def test_us_stock_lookup_and_analyze_commands(self):
        from src.analysis.ai_analyst import is_supported_ticker

        self.assertTrue(is_supported_ticker("AAPL"))
        self.assertTrue(is_supported_ticker("BRK.B"))
        self.assertTrue(is_supported_ticker("2330"))
        self.assertFalse(is_supported_ticker("123"))
        self.assertFalse(is_supported_ticker("TOOLONGTICKER"))

        self.ai_store.request(123, 123)
        self.ai_store.decide(123, approved=True)
        bot = TelegramBotHandler(token="test-token", ai_access_store=self.ai_store)
        bot.send_message = Mock()
        bot._send_trade_chart = Mock()

        fake_stock = {
            "ticker": "AAPL",
            "name": "Apple Inc.",
            "basic_info": {"name": "Apple Inc.", "pe": 30.0, "pb": 40.0, "yield": 0.5, "roe": 140.0},
            "financials": {"income_statement": {"net_income": 100}, "balance_sheet": {"total_equity": 100}},
            "prices": [{"date": "2026-12-01", "close": 230.5}],
        }
        fake_state = Mock()
        fake_state.get_stock_data.return_value = fake_stock
        fake_state.get_ranks.return_value = {"data": []}

        with patch("gvw_bot.bot_handler.StateManager", return_value=fake_state), \
             patch("gvw_bot.bot_handler.get_suggested_price", return_value="220.0 ~ 235.0"):
            bot.handle_command(123, "AAPL", "AAPL", user_id=123)

        sent_msgs = [call.args[1] for call in bot.send_message.call_args_list]
        self.assertTrue(any("Apple Inc. (AAPL) 🇺🇸" in m and "230.50 美元 (USD)" in m for m in sent_msgs), sent_msgs)

        bot.send_message.reset_mock()
        with patch("gvw_bot.bot_handler.StateManager", return_value=fake_state), \
             patch("gvw_bot.bot_handler.analyze_stock", return_value="美股多空分析") as mock_analyze:
            bot.handle_command(123, "/analyze", "/analyze aapl", user_id=123)

        mock_analyze.assert_called_once_with("AAPL")
        self.assertIn("AAPL 個股 AI 評估", bot.send_message.call_args_list[-1].args[1])

    def test_job_premarket_data_check_updates_heartbeat(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        scheduler.autopilot = Mock()
        scheduler.autopilot.premarket_check.return_value = {
            "after": {"stale": 2, "total": 100},
            "refreshed": 5,
        }

        scheduler.job_premarket_data_check()

        scheduler.autopilot.premarket_check.assert_called_once_with()
        status = self.hb.jobs_status["premarket_data_check"]
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["message"], "stale 2/100 refreshed=5")

    def test_job_autopilot_guard_updates_heartbeat_ok_and_warning(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        scheduler.autopilot = Mock()

        scheduler.autopilot.intraday_guard.return_value = {"issues": []}
        scheduler.job_autopilot_guard()
        scheduler.autopilot.intraday_guard.assert_called_with(light=True)
        self.assertEqual(self.hb.jobs_status["autopilot_guard"]["status"], "ok")
        self.assertEqual(self.hb.jobs_status["autopilot_guard"]["message"], "healthy")

        scheduler.autopilot.intraday_guard.return_value = {"issues": ["db lock", "stale data"]}
        scheduler.job_autopilot_guard()
        self.assertEqual(self.hb.jobs_status["autopilot_guard"]["status"], "warning")
        self.assertEqual(self.hb.jobs_status["autopilot_guard"]["message"], "db lock; stale data")

    def test_job_postmarket_review_updates_heartbeat(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        scheduler.autopilot = Mock()
        scheduler.autopilot.postmarket_review.return_value = {"recorded": 10, "filled": 3}

        scheduler.job_postmarket_review()

        scheduler.autopilot.postmarket_review.assert_called_once_with()
        status = self.hb.jobs_status["postmarket_review"]
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["message"], "recorded=10 outcomes+=3")

    def test_job_nightly_maintenance_truncates_and_updates_heartbeat(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        scheduler.autopilot = Mock()
        long_action = "vacuum:" + ("x" * 220)
        scheduler.autopilot.nightly_maintenance.return_value = ["rotate_logs", long_action]

        scheduler.job_nightly_maintenance()

        scheduler.autopilot.nightly_maintenance.assert_called_once_with()
        status = self.hb.jobs_status["nightly_maintenance"]
        self.assertEqual(status["status"], "ok")
        expected_msg = f"rotate_logs; {long_action}"[:200]
        self.assertEqual(status["message"], expected_msg)
        self.assertEqual(len(status["message"]), 200)

    def test_job_portfolio_check_sends_alerts_and_updates_heartbeat(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        fake_state = Mock()
        price_alerts = [{"chat_id": "101", "message": "2330 hit target"}]
        div_alerts = [{"chat_id": "202", "message": "2412 ex-dividend tomorrow"}]

        with (
            patch("gvw_bot.scheduler.StateManager", return_value=fake_state),
            patch("gvw_bot.scheduler.check_portfolio", return_value=price_alerts) as mock_port,
            patch("gvw_bot.scheduler.check_dividend_alerts", return_value=div_alerts) as mock_div,
            patch("gvw_bot.scheduler.send_telegram_message") as mock_send,
        ):
            scheduler.job_portfolio_check()

        mock_port.assert_called_once_with(scheduler.portfolio_store, fake_state)
        mock_div.assert_called_once_with(scheduler.portfolio_store, scheduler.yahoo_dividends)
        self.assertEqual(mock_send.call_count, 2)
        mock_send.assert_any_call("2330 hit target", chat_id="101")
        mock_send.assert_any_call("2412 ex-dividend tomorrow", chat_id="202")
        status = self.hb.jobs_status["portfolio_check"]
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["message"], "Generated 2 alerts")

    def test_job_ipo_check_broadcasts_to_home_channel_and_updates_heartbeat(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        ipo_alerts = [{"message": "New IPO 6789"}, {"message": "New IPO 7890"}]

        with (
            patch("gvw_bot.scheduler.TELEGRAM_HOME_CHANNEL", "-100999"),
            patch("gvw_bot.scheduler.fetch_ipo_alerts", return_value=ipo_alerts) as mock_ipo,
            patch("gvw_bot.scheduler.send_telegram_message") as mock_send,
        ):
            scheduler.job_ipo_check()

        mock_ipo.assert_called_once_with()
        self.assertEqual(mock_send.call_count, 2)
        mock_send.assert_any_call("New IPO 6789", chat_id="-100999")
        mock_send.assert_any_call("New IPO 7890", chat_id="-100999")
        status = self.hb.jobs_status["ipo_check"]
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["message"], "2 new IPO alerts")

    def test_job_daily_collection_runs_full_cycle_and_updates_heartbeat(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        scheduler.orchestrator = Mock()
        scheduler.orchestrator.run_collection_cycle.return_value = {"updated": 50}

        scheduler.job_daily_collection()

        scheduler.orchestrator.run_collection_cycle.assert_called_once_with(batch_ratio=1.0, force=False)
        status = self.hb.jobs_status["daily_collection"]
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["message"], "Fetched: {'updated': 50}")

    def test_job_daily_ranking_runs_ranking_and_updates_heartbeat(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)

        with patch("gvw_bot.scheduler.run_ranking", return_value={"data": [{"ticker": "2330"}, {"ticker": "2317"}]}) as mock_rank:
            scheduler.job_daily_ranking()

        mock_rank.assert_called_once_with()
        status = self.hb.jobs_status["daily_ranking"]
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["message"], "Ranked 2 stocks")

    def test_job_periodic_sync_runs_partial_cycle_and_updates_heartbeat(self):
        scheduler = GVWScheduler(heartbeat_mgr=self.hb)
        scheduler.orchestrator = Mock()
        scheduler.orchestrator.run_collection_cycle.return_value = {"updated": 10}

        scheduler.job_periodic_sync()

        scheduler.orchestrator.run_collection_cycle.assert_called_once_with(batch_ratio=0.1, force=False)
        status = self.hb.jobs_status["periodic_sync"]
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["message"], "Sync stats: {'updated': 10}")


if __name__ == "__main__":
    unittest.main()
