import os
import json
import time
import tempfile
import unittest
from unittest.mock import Mock, patch, MagicMock

from src.agent.maintenance_agent import MaintenanceAgent
from src.agent.tool_registry import ToolRegistry
from src.agent.session_context import SessionContext
from src.providers.twse_adapter import TWSEAdapter
from src.providers.valuation_service import ValuationService
from src.providers.factory import DataProviderFactory
from src.reporting.report_engine import get_financials
from src.analysis.ai_analyst import _stock_snapshot
from gvw_bot.bot_handler import TelegramBotHandler, format_telegram_html
from src.state.state_manager import StateManager
from src.state.ai_provider import AIProviderPreferenceStore


class TestMaintenanceAgent(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.temp_dir.name, "data")
        self.logs_dir = os.path.join(self.temp_dir.name, "logs")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.logs_dir, exist_ok=True)

        self.state = StateManager(data_dir=self.data_dir)
        self.ai_store = AIProviderPreferenceStore(os.path.join(self.data_dir, "ai.json"))
        self.agent = MaintenanceAgent(
            state_manager=self.state,
            ai_provider_store=self.ai_store,
            logs_dir=self.logs_dir,
            data_dir=self.data_dir,
        )
        agy_patcher = patch.object(MaintenanceAgent, "_find_agy_bin", return_value=None)
        agy_patcher.start()
        self.addCleanup(agy_patcher.stop)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_tool_inspect_stock_not_found(self):
        res = self.agent.tool_inspect_stock("9999")
        self.assertFalse(res["found"])
        self.assertIn("無 9999", res["message"])

    def test_tool_inspect_stock_found(self):
        self.state.save_stock_data("2330", {
            "ticker": "2330",
            "source": "twse",
            "basic_info": {"name": "台積電", "industry": "半導體", "pe": 28.5},
            "financials": {"income_statement": {"net_income": 300000000}},
            "prices": [{"date": "2026-10-21", "close": 1050}],
        })
        res = self.agent.tool_inspect_stock("2330")
        self.assertTrue(res["found"])
        self.assertEqual(res["ticker"], "2330")
        self.assertEqual(res["prices_count"], 1)
        self.assertEqual(res["basic_info"]["name"], "台積電")

    def test_tool_search_logs(self):
        log_file = os.path.join(self.logs_dir, "gvw_bot.log")
        with open(log_file, "w", encoding="utf-8") as f:
            f.write("2026-10-21 INFO Starting collection\n")
            f.write("2026-10-21 ERROR TWSE endpoint timeout\n")
            f.write("2026-10-21 INFO Finished ranking\n")

        res = self.agent.tool_search_logs(keyword="TWSE", max_lines=5)
        self.assertIn("TWSE endpoint timeout", res)
        self.assertNotIn("Finished ranking", res)

    def test_tool_get_provider_endpoints(self):
        endpoints = self.agent.tool_get_provider_endpoints()
        self.assertIn("twse", endpoints)
        self.assertIn("finmind", endpoints)
        self.assertIn("BWIBBU_d", endpoints["twse"]["endpoints"]["valuation"])

    def test_ask_react_tool_calling_loop(self):
        # Turn 1: LLM decides to call inspect_stock("2330")
        # Turn 2: LLM receives observation and returns final_answer
        responses = [
            json.dumps({"action": "inspect_stock", "args": {"ticker": "2330"}}),
            json.dumps({"action": "final_answer", "answer": "經過查證，2330 的資料庫記錄存在。"}),
        ]
        with patch.object(self.agent, "_call_llm", side_effect=responses):
            ans = self.agent.ask("為什麼 2330 沒資料？")
            self.assertIn("2330 的資料庫記錄存在", ans)

    def test_ask_multi_turn_session_continuity(self):
        # Turn 1
        resp1 = json.dumps({"action": "final_answer", "answer": "台積電 2330 狀態正常。"})
        # Turn 2 (LLM receives previous session history)
        resp2 = json.dumps({"action": "final_answer", "answer": "聯發科 2454 狀態也已查詢。"})
        with patch.object(self.agent, "_call_llm", side_effect=[resp1, resp2]) as mock_call:
            ans1 = self.agent.ask("台積電狀況？", session_id="chat-1")
            self.assertIn("2330 狀態正常", ans1)

            ans2 = self.agent.ask("那聯發科呢？", session_id="chat-1")
            self.assertIn("2454", ans2)

            # Check that the second call's messages contained the first question
            second_call_messages = mock_call.call_args_list[1][0][0]
            contents = [m["content"] for m in second_call_messages]
            self.assertTrue(any("台積電狀況？" in c for c in contents))

        # Clear session
        self.agent.clear_session("chat-1")
        session = self.agent.get_or_create_session("chat-1")
        self.assertEqual(len(session.history), 0)

    def test_parse_json_response_with_inner_code_blocks(self):
        raw_json_with_code = (
            '{\n'
            '  "action": "final_answer",\n'
            '  "answer": "報告負責人：\\n1. **重啟指令**：\\n```bash\\nsudo systemctl --user restart gvw_bot\\n```\\n2. 請檢查 `.env`。"\n'
            '}'
        )
        parsed = self.agent._parse_json_response(raw_json_with_code)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["action"], "final_answer")
        self.assertIn("sudo systemctl --user restart gvw_bot", parsed["answer"])

    def test_parse_json_response_wrapped_in_outer_fence(self):
        wrapped = (
            '```json\n'
            '{\n'
            '  "action": "final_answer",\n'
            '  "answer": "系統健康狀態良好。"\n'
            '}\n'
            '```'
        )
        parsed = self.agent._parse_json_response(wrapped)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["action"], "final_answer")
        self.assertEqual(parsed["answer"], "系統健康狀態良好。")

    def test_parse_json_response_auto_repairs_malformed_args(self):
        malformed = '{\n  "action": "bash",\n  "args": {\n    "uptime"\n  }\n}'
        parsed = self.agent._parse_json_response(malformed)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["action"], "bash")
        self.assertEqual(parsed["args"].get("command"), "uptime")

    def test_ask_handles_malformed_action_json_without_protocol_leak(self):
        responses = [
            '{\n  "action": "bash",\n  "args": {\n    "uptime"\n  }\n}',
            '{\n  "action": "final_answer",\n  "answer": "系統運作正常，負載良好。"\n}',
        ]
        with patch.object(self.agent, "_call_llm", side_effect=responses), \
             patch.object(self.agent, "_execute_tool", return_value={"output": "13:00 up 2 days, load average: 0.15"}):
            ans = self.agent.ask("檢查目前架構")
            self.assertNotIn('"action": "bash"', ans)
            self.assertEqual(ans, "系統運作正常，負載良好。")

    def test_ask_unwraps_malformed_json_fallback(self):
        malformed = (
            '{"action": "final_answer", "answer": "請重啟服務：\\n```bash\\nsudo systemctl restart gvw_bot\\n```"}'
        )
        with patch.object(self.agent, "_call_llm", return_value=malformed):
            ans = self.agent.ask("如何重啟？")
            self.assertNotIn('{"action": "final_answer"', ans)
            self.assertIn("sudo systemctl restart gvw_bot", ans)

    def test_format_telegram_html(self):
        markdown_text = (
            "報告負責人：\n\n"
            "1. **關於 .env 設定**：\n"
            "   - 經檢查 `/home/pi/.env` 存在\n"
            "   - 延遲小於 <500ms 正常\n"
            "2. **執行指令**：\n"
            "```bash\n"
            "sudo systemctl --user restart gvw_bot\n"
            "```\n"
        )
        html_out = format_telegram_html(markdown_text)
        self.assertIn("<b>關於 .env 設定</b>", html_out)
        self.assertIn("<code>/home/pi/.env</code>", html_out)
        self.assertIn("&lt;500ms", html_out)
        self.assertIn("<pre><code>sudo systemctl --user restart gvw_bot</code></pre>", html_out)

    def test_format_telegram_html_unwraps_raw_json(self):
        raw_json_text = (
            '{\n'
            '  "action": "final_answer",\n'
            '  "answer": "系統排查完畢，**一切正常**。"\n'
            '}'
        )
        html_out = format_telegram_html(raw_json_text)
        self.assertNotIn('"action"', html_out)
        self.assertIn("<b>一切正常</b>", html_out)

    def test_tool_inspect_scheduler_jobs(self):
        mock_job = Mock()
        mock_job.name = "test_intraday_job"
        mock_job.interval_minutes = 15
        mock_job.daily_time = None
        mock_job.weekdays_only = True
        mock_job.is_running = False
        mock_job.last_run = None

        mock_scheduler = Mock()
        mock_scheduler.jobs = [mock_job]

        agent_with_sched = MaintenanceAgent(
            state_manager=self.state,
            ai_provider_store=self.ai_store,
            scheduler=mock_scheduler,
            logs_dir=self.logs_dir,
            data_dir=self.data_dir,
        )
        res = agent_with_sched.tool_inspect_scheduler_jobs()
        self.assertTrue(res["available"])
        self.assertEqual(res["job_count"], 1)
        self.assertEqual(res["jobs"][0]["name"], "test_intraday_job")

    def test_tool_inspect_ai_config(self):
        res = self.agent.tool_inspect_ai_config()
        self.assertIn("provider_chain", res)
        self.assertIn("primary_provider", res)

    def test_tool_inspect_system_load(self):
        res = self.agent.tool_inspect_system_load()
        self.assertIn("load_average_1m_5m_15m", res)
        self.assertIn("blocked_io_processes_count", res)
        self.assertIn("cpu_active_processes_count", res)

    def test_tool_inspect_log2ram_and_disk(self):
        res = self.agent.tool_inspect_log2ram_and_disk()
        self.assertIn("has_log2ram", res)
        self.assertIn("log2ram_usage_pct", res)
        self.assertIn("is_critical", res)

    def test_tool_clean_system_logs(self):
        with patch.object(self.agent.shell, "bash", return_value={"exit_code": 0, "stdout": "vacuumed"}) as mock_bash:
            res = self.agent.tool_clean_system_logs(max_size_mb=20)
            self.assertTrue(res["success"])
            self.assertEqual(res["output"], "vacuumed")
            self.assertIn("--vacuum-size=20M", mock_bash.call_args[0][0])

    def test_tool_clean_system_logs_clamps_bounds(self):
        with patch.object(self.agent.shell, "bash", return_value={"exit_code": 0, "stdout": "ok"}) as mock_bash:
            self.agent.tool_clean_system_logs(max_size_mb=-10)
            self.assertIn("--vacuum-size=1M", mock_bash.call_args[0][0])

            self.agent.tool_clean_system_logs(max_size_mb=9999)
            self.assertIn("--vacuum-size=500M", mock_bash.call_args[0][0])

            self.agent.tool_clean_system_logs(max_size_mb="30")
            self.assertIn("--vacuum-size=30M", mock_bash.call_args[0][0])

    def test_tool_clean_system_logs_rejects_invalid_and_injection_inputs(self):
        for bad_value in ("20; rm -rf /", "20M && id", None, True, ["20"]):
            with patch.object(self.agent.shell, "bash") as mock_bash:
                res = self.agent.tool_clean_system_logs(max_size_mb=bad_value)
                self.assertFalse(res["success"])
                self.assertIn("Invalid max_size_mb", res["output"])
                mock_bash.assert_not_called()

    def test_tool_check_service_health(self):
        with patch.object(self.agent.shell, "bash", return_value={"exit_code": 0, "stdout": "unit.service failed\n---\n"}):
            res = self.agent.tool_check_service_health()
            self.assertTrue(res["has_failed_units"])
            self.assertIn("unit.service failed", res["system_failed_units"])

    def test_tool_agy_agent_execution(self):
        with patch.object(self.agent, "_find_agy_bin", return_value="/home/pi/.local/bin/agy"), \
             patch("os.path.exists", return_value=True), \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="agy analysis complete", stderr="")
            res = self.agent.tool_agy_agent("help me analyze")
            self.assertTrue(res["success"])
            self.assertIn("agy analysis complete", res["output"])
            called_cmd = mock_run.call_args[0][0]
            self.assertEqual(called_cmd[0], "/home/pi/.local/bin/agy")
            self.assertTrue(any(arg.startswith("-p=") for arg in called_cmd))
            self.assertIn("--dangerously-skip-permissions", called_cmd)

    def test_tool_agy_agent_with_images_adds_dir_and_prompt_section(self):
        img_path = os.path.join(self.temp_dir.name, "chart.png")
        with open(img_path, "wb") as f:
            f.write(b"fake-png")
        with patch.object(self.agent, "_find_agy_bin", return_value="/home/pi/.local/bin/agy"), \
             patch("os.path.exists", return_value=True), \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="已看懂圖片", stderr="")
            res = self.agent.tool_agy_agent("這張圖代表什麼", image_paths=[img_path])
            self.assertTrue(res["success"])
            called_cmd = mock_run.call_args[0][0]
            self.assertIn("--add-dir", called_cmd)
            self.assertIn(os.path.abspath(self.temp_dir.name), called_cmd)
            self.assertIn(os.path.abspath(img_path), called_cmd[-1])

    def test_tool_agy_agent_defaults_to_hydrogen_and_falls_back_on_quota(self):
        with patch.object(self.agent, "_find_agy_bin", return_value="/home/pi/.local/bin/agy"), \
             patch("os.path.exists", return_value=True), \
             patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=1, stdout="", stderr="quota exhausted"),
                MagicMock(returncode=0, stdout="fallback carbon ok", stderr=""),
            ]
            res = self.agent.tool_agy_agent("檢查狀態")
            self.assertTrue(res["success"])
            self.assertEqual(res["model_used"], "gemini-4-carbon-medium")
            self.assertEqual(
                res["attempted_models"],
                ["gemini-4-hydrogen-medium", "gemini-4-carbon-medium"],
            )
            first_cmd = mock_run.call_args_list[0][0][0]
            self.assertIn("gemini-4-hydrogen-medium", first_cmd)

    def test_tool_agy_agent_with_session_and_prompt(self):
        session = self.agent.get_or_create_session("chat123")
        session.add_user_message("問題：先前問題")
        session.add_assistant_message("先前回覆")
        session.add_user_message("問題：檢查狀態")
        with patch.object(self.agent, "_find_agy_bin", return_value="/home/pi/.local/bin/agy"), \
             patch("os.path.exists", return_value=True), \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="agy session answer", stderr="")
            res = self.agent.tool_agy_agent(
                prompt="檢查狀態",
                session_id="chat123",
                system_prompt="System prompt text",
            )
            self.assertTrue(res["success"])
            self.assertIn("agy session answer", res["output"])
            called_cmd = mock_run.call_args[0][0]
            full_prompt = called_cmd[-1]
            self.assertIn("System prompt text", full_prompt)
            self.assertIn("先前問題", full_prompt)
            self.assertIn("檢查狀態", full_prompt)

    def test_clean_cli_output(self):
        raw = "\x1b[32mWarning: minor warning\nwarning: another warning\n實際輸出結果\x1b[0m"
        cleaned = self.agent._clean_cli_output(raw)
        self.assertEqual(cleaned, "實際輸出結果")

    def test_ask_delegates_to_agy_agent_when_available(self):
        with patch.object(self.agent, "_find_agy_bin", return_value="/home/pi/.local/bin/agy"), \
             patch.object(self.agent, "tool_agy_agent", return_value={"success": True, "output": "agy 診斷完成。"}) as mock_agy:
            ans = self.agent.ask("檢查目前架構", session_id="chat-42")
            self.assertEqual(ans, "agy 診斷完成。")
            mock_agy.assert_called_once()
            self.assertEqual(mock_agy.call_args[1]["session_id"], "chat-42")

    def test_ask_falls_back_to_builtin_react_when_agy_fails(self):
        with patch.object(self.agent, "_find_agy_bin", return_value="/home/pi/.local/bin/agy"), \
             patch.object(self.agent, "tool_agy_agent", return_value={"success": False, "error": "timeout"}), \
             patch.object(self.agent, "_call_llm", return_value='{"action": "final_answer", "answer": "ReAct 備援結論"}'):
            ans = self.agent.ask("檢查目前架構")
            self.assertEqual(ans, "ReAct 備援結論")

    def test_clear_session_clears_context(self):
        session = self.agent.get_or_create_session("chat99")
        session.add_user_message("hello")
        self.assertEqual(len(session.history), 1)
        self.agent.clear_session("chat99")
        self.assertEqual(len(session.history), 0)

    def test_tool_registry_registration_and_execution(self):
        registry = ToolRegistry()

        def add(a: int, b: int) -> int:
            return a + b

        registry.register_tool(name="add", description="加法運算", handler=add)

        self.assertIsNotNone(registry.get("add"))
        self.assertEqual(registry.execute("add", {"a": 2, "b": 3}), 5)

        # Non-existent tool
        err = registry.execute("subtract", {"a": 5, "b": 2})
        self.assertEqual(err["status"], "error")
        self.assertIn("未知工具名稱", err["error"])

    def test_session_context_compaction(self):
        session = SessionContext(session_id="test", max_turns=2, max_chars=100)
        session.add_user_message("msg 1")
        session.add_assistant_message("reply 1")
        session.add_user_message("msg 2")
        session.add_assistant_message("reply 2")
        session.add_user_message("msg 3")
        session.add_assistant_message("reply 3")

        # Must have compacted to max_turns
        self.assertLessEqual(session.turn_count, 2)


class TestTWSEValuationData(unittest.TestCase):
    def test_twse_adapter_fetches_pe_pb_yield(self):
        adapter = TWSEAdapter()

        mock_pl = [{"公司代號": "2330", "營業收入": "1000", "本期淨利": "500"}]
        mock_bs = [{"公司代號": "2330", "資產總額": "5000", "權益總額": "3000"}]
        mock_info = [{"公司代號": "2330", "公司名稱": "台積電", "產業類別": "半導體"}]
        mock_val = [{"Code": "2330", "Name": "台積電", "PEratio": "28.5", "PBratio": "6.2", "DividendYield": "1.8"}]

        def mock_get_data(dataset_key, params=None):
            if dataset_key == "financials_pl":
                return mock_pl
            elif dataset_key == "financials_bs":
                return mock_bs
            elif dataset_key == "basic_info":
                return mock_info
            elif dataset_key == "valuation":
                return mock_val
            return []

        adapter._get_data = Mock(side_effect=mock_get_data)

        data = adapter.fetch_stock_data("2330")
        self.assertIn("basic_info", data)
        info = data["basic_info"]
        self.assertEqual(info["pe"], 28.5)
        self.assertEqual(info["pb"], 6.2)
        self.assertEqual(info["yield"], 1.8)


class TestTelegramBotAskCommand(unittest.TestCase):
    def setUp(self):
        self.bot = TelegramBotHandler(token="test-token", owner_user_id="10")
        self.bot.send_message = Mock()

    def test_non_owner_cannot_use_ask(self):
        self.bot.handle_command(20, "/ask", "/ask 為什麼 PB 是空白", user_id=20)
        self.assertIn("僅限系統負責人", self.bot.send_message.call_args.args[1])

    def test_ask_without_question_shows_usage(self):
        self.bot.handle_command(10, "/ask", "/ask", user_id=10)
        self.assertIn("用法", self.bot.send_message.call_args.args[1])

    def test_ask_routes_question_to_maintenance_agent(self):
        with patch.object(self.bot.maintenance_agent, "ask", return_value="經診斷，系統正常。") as mock_ask:
            self.bot.handle_command(10, "/ask", "/ask 為什麼 PB PE 是空白的？", user_id=10)
            time.sleep(0.1)  # daemon thread
            mock_ask.assert_called_once_with("為什麼 PB PE 是空白的？", session_id="10")
            calls = [c.args[1] for c in self.bot.send_message.call_args_list]
            self.assertTrue(any("分析您的問題" in c for c in calls))
            self.assertTrue(any("經診斷，系統正常。" in c for c in calls))

    def test_owner_free_text_is_natural_language_non_owner_gets_welcome(self):
        with patch.object(self.bot.maintenance_agent, "ask", return_value="經診斷，系統正常。"):
            self.bot.handle_command(10, "Top10 資料截止至 2026-04-02 日期瑕疵？", "Top10 資料截止至 2026-04-02 日期瑕疵？", user_id=10)
            time.sleep(0.1)
            self.bot.maintenance_agent.ask.assert_called_once_with("Top10 資料截止至 2026-04-02 日期瑕疵？", session_id="10")
        self.bot.handle_command(20, "Top10 內容", "Top10 內容", user_id=20)
        self.assertIn("歡迎使用", self.bot.send_message.call_args.args[1])

    def test_authorized_natural_language_user_can_use_free_text_and_ask(self):
        bot = TelegramBotHandler(
            token="test-token",
            owner_user_id="10",
            natural_language_user_ids="6726746995",
        )
        bot.send_message = Mock()
        with patch.object(bot.maintenance_agent, "ask", return_value="已查詢。") as mock_ask:
            bot.handle_command(6726746995, "台積電最近怎麼樣？", "台積電最近怎麼樣？", user_id=6726746995)
            time.sleep(0.1)
            mock_ask.assert_called_once_with("台積電最近怎麼樣？", session_id="6726746995")

            bot.handle_command(6726746995, "/ask", "/ask 為什麼 2330 PB 是空白", user_id=6726746995)
            time.sleep(0.1)
            self.assertEqual(mock_ask.call_count, 2)

        bot.handle_command(6726746995, "/help", "/help", user_id=6726746995)
        self.assertIn("自然語言互動", bot.send_message.call_args.args[1])

        # Other owner-only commands remain restricted
        bot.handle_command(6726746995, "/status", "/status", user_id=6726746995)
        self.assertIn("僅限系統負責人", bot.send_message.call_args.args[1])


class TestValuationServiceAndIntegration(unittest.TestCase):
    def setUp(self):
        self.service = ValuationService(cache_ttl_seconds=3600)

    @patch("src.providers.valuation_service.requests.get")
    def test_valuation_service_twse_and_tpex(self, mock_get):
        # Mock TWSE response
        twse_resp = Mock(status_code=200)
        twse_resp.json.return_value = [
            {"Code": "2330", "Name": "台積電", "PEratio": "28.05", "PBratio": "9.76", "DividendYield": "0.91", "Date": "20261021"},
            {"Code": "1101", "Name": "台泥", "PEratio": "", "PBratio": "0.87", "DividendYield": "2.99", "Date": "20261021"},
        ]
        # Mock TPEx response
        tpex_resp = Mock(status_code=200)
        tpex_resp.json.return_value = [
            {"SecuritiesCompanyCode": "6488", "CompanyName": "環球晶", "PriceEarningRatio": "42.72", "PriceBookRatio": "4.35", "YieldRatio": "0.88", "Date": "1151021"}
        ]
        mock_get.side_effect = [twse_resp, tpex_resp]

        # 1. TWSE normal profitable stock
        v2330 = self.service.get_valuation("2330")
        self.assertIsNotNone(v2330)
        self.assertEqual(v2330["pe"], 28.05)
        self.assertEqual(v2330["pb"], 9.76)
        self.assertEqual(v2330["yield"], 0.91)
        self.assertFalse(v2330["is_loss"])
        self.assertEqual(v2330["source"], "twse")

        # 2. TWSE loss stock (empty PEratio, pb > 0)
        v1101 = self.service.get_valuation("1101")
        self.assertIsNotNone(v1101)
        self.assertEqual(v1101["pe"], 0.0)
        self.assertEqual(v1101["pb"], 0.87)
        self.assertEqual(v1101["yield"], 2.99)
        self.assertTrue(v1101["is_loss"])

        # 3. TPEx stock (e.g. 6488)
        v6488 = self.service.get_valuation("6488")
        self.assertIsNotNone(v6488)
        self.assertEqual(v6488["pe"], 42.72)
        self.assertEqual(v6488["pb"], 4.35)
        self.assertEqual(v6488["yield"], 0.88)
        self.assertEqual(v6488["source"], "tpex")

        # 4. Unknown stock
        v9999 = self.service.get_valuation("9999")
        self.assertIsNone(v9999)

    def test_factory_enriches_valuation_when_empty(self):
        mock_val_service = Mock()
        mock_val_service.get_valuation.return_value = {
            "pe": 28.05, "pb": 9.76, "yield": 0.91, "is_loss": False
        }
        mock_twse = Mock()
        mock_twse.fetch_stock_data.return_value = {
            "ticker": "2330",
            "source": "twse",
            "basic_info": {"name": "台積電", "pe": 0.0, "pb": 0.0, "yield": 0.0},
            "financials": {"income_statement": {"revenue": 1000}},
        }
        factory = DataProviderFactory(twse_adapter=mock_twse, valuation_service=mock_val_service)

        data = factory.fetch_all_data("2330")
        self.assertEqual(data["basic_info"]["pb"], 9.76)
        self.assertEqual(data["basic_info"]["yield"], 0.91)
        self.assertEqual(data["basic_info"]["pe"], 28.05)

    def test_report_engine_financials_fallback(self):
        state = StateManager(data_dir=tempfile.mkdtemp())
        state.save_stock_data("2330", {
            "ticker": "2330",
            "basic_info": {"name": "台積電", "pe": 0.0, "pb": 0.0, "yield": 0.0},
            "financials": {
                "income_statement": {"net_income": 1000},
                "balance_sheet": {"total_equity": 5000},
            },
        })
        with patch("src.providers.valuation_service.get_valuation_service") as mock_get_svc:
            mock_svc = Mock()
            mock_svc.get_valuation.return_value = {
                "pe": 28.05, "pb": 9.76, "yield": 0.91, "is_loss": False
            }
            mock_get_svc.return_value = mock_svc

            fin = get_financials("2330", state_manager=state)
            self.assertEqual(fin["pb"], 9.8)
            self.assertEqual(fin["pe"], 28.1)
            self.assertEqual(fin["yield"], 0.9)
            self.assertEqual(fin["roe"], 20.0)

    def test_report_engine_financials_handles_none_values(self):
        state = StateManager(data_dir=tempfile.mkdtemp())
        state.save_stock_data("2330", {
            "ticker": "2330",
            "basic_info": {"name": "台積電", "roe": None, "pe": 20.0, "pb": 2.0, "yield": 3.0},
            "financials": {
                "income_statement": {"net_income": None},
                "balance_sheet": {"total_equity": None},
            },
        })
        fin = get_financials("2330", state_manager=state)
        self.assertEqual(fin["roe"], 0.0)
        self.assertEqual(fin["pb"], 2.0)
        self.assertEqual(fin["pe"], 20.0)
        self.assertEqual(fin["yield"], 3.0)

    def test_ai_snapshot_handles_valuation_and_loss(self):
        temp_dir = tempfile.mkdtemp()
        state = StateManager(data_dir=temp_dir)
        # 1. Profitable company with valuation
        state.save_stock_data("2330", {
            "ticker": "2330",
            "price_data_as_of": "2026-10-21",
            "financial_data_updated_at": "2026-10-21",
            "basic_info": {"name": "台積電", "pe": 28.05, "pb": 9.76, "yield": 0.91},
            "financials": {
                "income_statement": {"net_income": 1000},
                "balance_sheet": {"total_equity": 5000},
            },
            "prices": [{"date": "2026-10-21", "close": 1050}],
        })
        snap1 = _stock_snapshot("2330", state)
        self.assertNotIn("股價淨值比", snap1["missing_data"])
        self.assertNotIn("本益比", snap1["missing_data"])
        self.assertNotIn("股利殖利率", snap1["missing_data"])

        # 2. Loss company with PB > 0, PE == 0
        state.save_stock_data("1101", {
            "ticker": "1101",
            "price_data_as_of": "2026-10-21",
            "financial_data_updated_at": "2026-10-21",
            "basic_info": {"name": "台泥", "pe": 0.0, "pb": 0.87, "yield": 2.99, "is_loss": True},
            "financials": {
                "income_statement": {"net_income": -100},
                "balance_sheet": {"total_equity": 5000},
            },
            "prices": [{"date": "2026-10-21", "close": 26.8}],
        })
        snap2 = _stock_snapshot("1101", state)
        self.assertNotIn("本益比", snap2["missing_data"])
        self.assertIn("虧損或無本益比狀態", snap2["basic_info"]["pe_note"])

        # 3. Company missing valuation
        state.save_stock_data("9999", {
            "ticker": "9999",
            "price_data_as_of": "2026-10-21",
            "financial_data_updated_at": "2026-10-21",
            "basic_info": {"name": "未知", "pe": 0.0, "pb": 0.0, "yield": 0.0},
            "financials": {
                "income_statement": {"net_income": 100},
                "balance_sheet": {"total_equity": 5000},
            },
            "prices": [{"date": "2026-10-21", "close": 50}],
        })
        snap3 = _stock_snapshot("9999", state)
        self.assertIn("股價淨值比", snap3["missing_data"])
        self.assertIn("本益比", snap3["missing_data"])
        self.assertIn("股利殖利率", snap3["missing_data"])


class TestConfigPiBridge(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_load_pi_agent_config_reads_auth_and_models(self):
        from src.config import load_pi_agent_config

        auth_data = {
            "google": {"type": "api_key", "key": "test-gemini-key-123"},
            "openai": {"type": "api_key", "key": "test-openai-key-456"},
        }
        models_data = {
            "providers": {
                "local": {
                    "baseUrl": "http://192.168.0.200:1234/v1",
                    "apiKey": "lm-studio-test",
                }
            }
        }
        with open(os.path.join(self.temp_dir.name, "auth.json"), "w") as f:
            json.dump(auth_data, f)
        with open(os.path.join(self.temp_dir.name, "models.json"), "w") as f:
            json.dump(models_data, f)

        # Clear existing env vars
        env_to_restore = {}
        for k in ["GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "LOCAL_AI_BASE_URL", "LOCAL_AI_API_KEY"]:
            if k in os.environ:
                env_to_restore[k] = os.environ.pop(k)

        try:
            load_pi_agent_config(pi_dir=self.temp_dir.name)
            self.assertEqual(os.environ.get("GEMINI_API_KEY"), "test-gemini-key-123")
            self.assertEqual(os.environ.get("OPENAI_API_KEY"), "test-openai-key-456")
            self.assertEqual(os.environ.get("LOCAL_AI_BASE_URL"), "http://192.168.0.200:1234/v1")
            self.assertEqual(os.environ.get("LOCAL_AI_API_KEY"), "lm-studio-test")
        finally:
            for k in ["GEMINI_API_KEY", "OPENAI_API_KEY", "LOCAL_AI_BASE_URL", "LOCAL_AI_API_KEY"]:
                os.environ.pop(k, None)
            os.environ.update(env_to_restore)

    def test_load_pi_agent_config_preserves_explicit_env(self):
        from src.config import load_pi_agent_config

        auth_data = {"google": {"key": "auth-key"}}
        with open(os.path.join(self.temp_dir.name, "auth.json"), "w") as f:
            json.dump(auth_data, f)

        with patch.dict(os.environ, {"GEMINI_API_KEY": "explicit-env-key"}):
            load_pi_agent_config(pi_dir=self.temp_dir.name)
            self.assertEqual(os.environ.get("GEMINI_API_KEY"), "explicit-env-key")


if __name__ == "__main__":
    unittest.main()

