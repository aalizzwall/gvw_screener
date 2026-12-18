import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from src.analysis.ai_analyst import (
    analyze_stock,
    call_llm_chain,
    check_providers,
    _request_completion,
)
from src.analysis.model_prober import _PROBE_CACHE
from src.state.ai_provider import (
    AIProviderPreferenceStore,
    build_strength_fallback_chain,
)
from src.state.state_manager import StateManager


class TestAIAnalyst(unittest.TestCase):

    def setUp(self):
        _PROBE_CACHE.clear()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.provider_store = AIProviderPreferenceStore(f"{self.temp_dir.name}/ai_provider.json")
        for target, value in (
            ("src.analysis.ai_analyst.GEMINI_API_KEY", ""),
            ("src.analysis.ai_analyst.OPENAI_API_KEY", ""),
            ("src.analysis.ai_analyst.LOCAL_AI_BASE_URL", ""),
            ("src.state.ai_provider.LOCAL_AI_BASE_URL", ""),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env_patcher = patch.dict(
            os.environ,
            {"LOCAL_AI_BASE_URL": "", "LM_STUDIO_BASE_URL": ""},
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        patcher = patch(
            "src.analysis.ai_analyst.AIProviderPreferenceStore",
            return_value=self.provider_store,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        from src.providers.resilience import GLOBAL_ADAPTIVE_BACKOFF

        self.global_breaker = GLOBAL_ADAPTIVE_BACKOFF
        self.global_breaker.reset()
        self.state = StateManager(
            data_dir=f"{self.temp_dir.name}/data",
            health_file=f"{self.temp_dir.name}/health.json",
            universe_file=f"{self.temp_dir.name}/universe.json",
            result_file=f"{self.temp_dir.name}/ranks.json",
            market_index_file=f"{self.temp_dir.name}/market.json",
        )
        self.state.save_stock_data("2330", {
            "ticker": "2330",
            "name": "台積電",
            "prices": [
                {"date": "2026-10-20", "close": 1800, "volume": 1234},
            ],
            "price_data_as_of": "2026-10-20",
            "price_data_updated_at": "2026-10-21T10:00:00",
            "price_data_source": "finmind",
            "financial_data_updated_at": "2026-10-20T15:00:00",
            "financial_data_source": "finmind",
            "basic_info": {"industry": "半導體", "pe": 20, "pb": 5},
            "financials": {
                "income_statement": {"revenue": 1000, "net_income": 200},
                "balance_sheet": {"total_equity": 500},
            },
        })
        self.state.save_ranks({"data": [{
            "ticker": "2330",
            "final_score": 0.91,
            "entry_signal": "回調觀察",
            "t_score": 0.8,
        }]})

    def tearDown(self):
        _PROBE_CACHE.clear()
        self.global_breaker.reset()
        self.temp_dir.cleanup()

    def test_analysis_uses_saved_taiwan_stock_data_and_returns_model_report(self):
        response = Mock()
        response.json.return_value = {
            "choices": [{"message": {"content": "看多理由：營收穩健。反方風險：估值偏高。"}}]
        }

        with patch("src.analysis.ai_analyst.requests.post", return_value=response) as post:
            report = analyze_stock("2330", self.state, api_key="test-key")

        self.assertEqual(report, "看多理由：營收穩健。反方風險：估值偏高。")
        request = post.call_args.kwargs
        self.assertEqual(request["headers"]["Authorization"], "Bearer test-key")
        payload = request["json"]
        self.assertEqual(payload["model"], "gpt-4o-mini")
        context = payload["messages"][1]["content"]
        self.assertIn("台積電", context)
        self.assertIn("2026-10-20", context)
        self.assertIn("半導體", context)
        self.assertNotIn("test-key", context)

    def test_analysis_rejects_stock_without_saved_data(self):
        with patch("src.analysis.ai_analyst.requests.post") as post:
            with self.assertRaisesRegex(ValueError, "尚無已採集資料"):
                analyze_stock("9999", self.state, api_key="test-key")

        post.assert_not_called()

    def test_analysis_context_identifies_missing_valuation_data(self):
        stock = self.state.get_stock_data("2330")
        stock["basic_info"] = {"industry": "半導體", "pe": 0, "pb": 0, "yield": 0}
        stock["financials"] = {"income_statement": {}, "balance_sheet": {}}
        self.state.save_stock_data("2330", stock)
        response = Mock()
        response.json.return_value = {
            "choices": [{"message": {"content": "資料不足，暫不評論。"}}]
        }

        with patch("src.analysis.ai_analyst.requests.post", return_value=response) as post:
            analyze_stock("2330", self.state, api_key="test-key")

        context = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("本益比", context)
        self.assertIn("股價淨值比", context)
        self.assertIn("股利殖利率", context)

    def test_analysis_reports_missing_api_key_before_calling_provider(self):
        with patch("src.analysis.ai_analyst.requests.post") as post:
            with self.assertRaisesRegex(RuntimeError, "OPENAI_API_KEY"):
                analyze_stock("2330", self.state, api_key="")

        post.assert_not_called()

    def test_analysis_surfaces_provider_failures_without_fabricated_result(self):
        response = Mock()
        response.raise_for_status.side_effect = requests.HTTPError("provider unavailable")

        with patch("src.analysis.ai_analyst.requests.post", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "OpenAI 分析請求失敗"):
                analyze_stock("2330", self.state, api_key="test-key")

    def test_analysis_logs_provider_status_and_safe_error_details(self):
        response = Mock()
        response.status_code = 401
        response.json.return_value = {
            "error": {
                "type": "authentication_error",
                "code": "invalid_api_key",
                "message": "Incorrect API key provided: test-secret",
            }
        }
        response.raise_for_status.side_effect = requests.HTTPError(
            "401 Client Error", response=response
        )

        with (
            patch("src.analysis.ai_analyst.requests.post", return_value=response),
            self.assertLogs("src.analysis.ai_analyst", level="ERROR") as logs,
            self.assertRaisesRegex(RuntimeError, "OpenAI 分析請求失敗"),
        ):
            analyze_stock("2330", self.state, api_key="test-secret")

        log_output = "\n".join(logs.output)
        self.assertIn("401", log_output)
        self.assertIn("invalid_api_key", log_output)
        self.assertIn("Incorrect API key provided:", log_output)
        self.assertNotIn("test-secret", log_output)

    @staticmethod
    def _ok_response(text):
        response = Mock()
        response.json.return_value = {"choices": [{"message": {"content": text}}]}
        return response

    @staticmethod
    def _http_error(status_code):
        response = Mock()
        response.status_code = status_code
        response.json.return_value = {"error": {"message": "slow down", "code": "rate_limit"}}
        response.raise_for_status.side_effect = requests.HTTPError(
            f"{status_code} error", response=response
        )
        return response

    def test_analysis_trips_global_rate_limit_breaker_on_429(self):
        from src.providers.resilience import AdaptiveBackoff

        responses = [self._http_error(429), self._ok_response("Gemma 分析結果")]
        breaker = AdaptiveBackoff()

        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch("src.analysis.ai_analyst.requests.post", side_effect=responses) as post,
        ):
            report = analyze_stock("2330", self.state, api_key="test-key", adaptive_backoff=breaker)

        self.assertEqual(report, "Gemma 分析結果")
        self.assertTrue(breaker.is_on_cooldown())

    def test_analysis_trips_shared_global_rate_limit_breaker_on_429(self):
        from src.providers.resilience import GLOBAL_ADAPTIVE_BACKOFF

        responses = [self._http_error(429), self._ok_response("Gemma 分析結果")]
        breaker = GLOBAL_ADAPTIVE_BACKOFF

        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch("src.analysis.ai_analyst.requests.post", side_effect=responses) as post,
        ):
            report = analyze_stock("2330", self.state, api_key="test-key")

        self.assertEqual(report, "Gemma 分析結果")
        self.assertTrue(breaker.is_on_cooldown())

    def test_analysis_consumes_jittered_exponential_backoff_on_429(self):
        from src.providers.resilience import AdaptiveBackoff

        responses = [self._http_error(429), self._ok_response("Gemma 分析結果")]
        breaker = AdaptiveBackoff()
        sleeps = []

        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch("src.analysis.ai_analyst.requests.post", side_effect=responses) as post,
            patch("src.analysis.ai_analyst.time.sleep", side_effect=sleeps.append),
        ):
            report = analyze_stock("2330", self.state, api_key="test-key", adaptive_backoff=breaker)

        self.assertEqual(report, "Gemma 分析結果")
        self.assertTrue(sleeps)
        self.assertTrue(1.0 <= sleeps[0] < 1.5, f"expected jittered exponential backoff, got {sleeps}")
        self.assertTrue(breaker.is_on_cooldown())

    def test_falls_back_to_gemma_when_openai_is_rate_limited(self):
        responses = [self._http_error(429), self._ok_response("Gemma 分析結果")]

        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch("src.analysis.ai_analyst.requests.post", side_effect=responses) as post,
        ):
            report = analyze_stock("2330", self.state, api_key="test-key")

        self.assertEqual(report, "Gemma 分析結果")
        self.assertEqual(post.call_count, 2)
        first, second = post.call_args_list
        self.assertIn("api.openai.com", first.args[0])
        self.assertIn("generativelanguage.googleapis.com", second.args[0])
        self.assertEqual(second.kwargs["headers"]["Authorization"], "Bearer gem-key")
        self.assertEqual(second.kwargs["json"]["model"], "gemma-3-27b-it")
        # Gemma rejects system instructions, so they are merged into one user message.
        messages = second.kwargs["json"]["messages"]
        self.assertEqual([m["role"] for m in messages], ["user"])
        self.assertIn("台積電", messages[0]["content"])
        self.assertIn("台灣股票研究助理", messages[0]["content"])

    def test_owner_selected_chain_order_and_models_are_used(self):
        self.provider_store.set_chain(
            ["gemma/gemma-3-12b-it", "openai/gpt-4o", "openai/gpt-4o-mini"]
        )

        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch(
                "src.analysis.ai_analyst.requests.post",
                return_value=self._ok_response("Gemma 先答"),
            ) as post,
        ):
            report = analyze_stock("2330", self.state, api_key="test-key")

        self.assertEqual(report, "Gemma 先答")
        post.assert_called_once()
        self.assertIn("generativelanguage.googleapis.com", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"]["model"], "gemma-3-12b-it")

    def test_falls_through_models_of_same_provider_before_next_provider(self):
        self.provider_store.set_chain(
            ["openai/gpt-4o", "openai/gpt-4o-mini", "gemma/gemma-3-27b-it"]
        )
        responses = [
            self._http_error(429),
            self._http_error(429),
            self._ok_response("第三個才成功"),
        ]

        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch("src.analysis.ai_analyst.requests.post", side_effect=responses) as post,
        ):
            report = analyze_stock("2330", self.state, api_key="test-key")

        self.assertEqual(report, "第三個才成功")
        self.assertEqual(
            [call.kwargs["json"]["model"] for call in post.call_args_list],
            ["gpt-4o", "gpt-4o-mini", "gemma-3-27b-it"],
        )

    def test_skips_provider_without_key_and_reports_all_failures(self):
        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch(
                "src.analysis.ai_analyst.requests.post",
                side_effect=[self._http_error(429), self._http_error(503)],
            ),
            self.assertRaisesRegex(RuntimeError, "OpenAI、Google Gemma 分析請求失敗"),
        ):
            analyze_stock("2330", self.state, api_key="test-key")

    def test_uses_only_gemma_when_openai_key_missing(self):
        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch(
                "src.analysis.ai_analyst.requests.post",
                return_value=self._ok_response("只有 Gemma"),
            ) as post,
        ):
            report = analyze_stock("2330", self.state, api_key="")

        self.assertEqual(report, "只有 Gemma")
        post.assert_called_once()

    def test_falls_back_to_local_when_cloud_providers_fail(self):
        responses = [
            self._http_error(429),  # OpenAI fails
            self._http_error(503),  # Gemma fails
            self._ok_response("地端 Qwen 3.6 9B 保底成功"),  # Local succeeds
        ]

        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch("src.analysis.ai_analyst.LOCAL_AI_BASE_URL", "http://192.168.1.50:1234/v1"),
            patch("src.analysis.ai_analyst.requests.post", side_effect=responses) as post,
        ):
            report = analyze_stock("2330", self.state, api_key="test-key")

        self.assertEqual(report, "地端 Qwen 3.6 9B 保底成功")
        self.assertEqual(post.call_count, 3)
        third_call = post.call_args_list[2]
        self.assertIn("192.168.1.50:1234/v1/chat/completions", third_call.args[0])
        self.assertEqual(third_call.kwargs["json"]["model"], "active")

    def test_local_ai_detects_active_model_from_lm_studio(self):
        self.provider_store.set_chain(["local/active"])
        models_resp = Mock(status_code=200)
        models_resp.json.return_value = {"data": [{"id": "qwen-3.6-9b-instruct"}]}

        with (
            patch("src.analysis.ai_analyst.LOCAL_AI_BASE_URL", "http://localhost:1234/v1"),
            patch("src.analysis.ai_analyst.requests.get", return_value=models_resp) as get,
            patch(
                "src.analysis.ai_analyst.requests.post",
                return_value=self._ok_response("Qwen 產出分析"),
            ) as post,
        ):
            report = analyze_stock("2330", self.state)

        self.assertEqual(report, "Qwen 產出分析")
        get.assert_called_once()
        self.assertIn("http://localhost:1234/v1/models", get.call_args.args[0])
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["json"]["model"], "qwen-3.6-9b-instruct")

    def test_check_providers_reports_each_provider_health(self):
        with (
            patch("src.analysis.ai_analyst.OPENAI_API_KEY", "oa-key"),
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", ""),
            patch("src.analysis.ai_analyst.LOCAL_AI_BASE_URL", ""),
            patch(
                "src.analysis.ai_analyst.requests.post",
                return_value=self._http_error(429),
            ),
        ):
            results = check_providers()

        self.assertEqual(
            [r["entry"] for r in results],
            ["openai/gpt-4o-mini", "gemma/gemma-3-27b-it", "local/active"],
        )
        self.assertFalse(results[0]["ok"])
        self.assertEqual(results[0]["detail"], "HTTP 429")
        self.assertFalse(results[1]["ok"])
        self.assertIn("GEMINI_API_KEY", results[1]["detail"])
        self.assertFalse(results[2]["ok"])
        self.assertIn("LOCAL_AI_BASE_URL", results[2]["detail"])

    @patch("src.analysis.model_prober.requests.get")
    def test_two_tier_fallback_intra_provider_before_inter_provider(self, mock_probe_get):
        self.provider_store.set_chain(["openai/gpt-4o", "local/active"])
        probe_resp = Mock(status_code=200)
        probe_resp.json.return_value = {
            "data": [{"id": "gpt-4o"}, {"id": "gpt-4o-mini"}]
        }
        mock_probe_get.return_value = probe_resp

        responses = [
            self._http_error(429),
            self._ok_response("gpt-4o-mini intra-provider fallback 成功"),
        ]
        with (
            patch("src.analysis.ai_analyst.LOCAL_AI_BASE_URL", "http://localhost:1234/v1"),
            patch("src.analysis.ai_analyst.requests.post", side_effect=responses) as post,
        ):
            report = analyze_stock("2330", self.state, api_key="test-key")

        self.assertEqual(report, "gpt-4o-mini intra-provider fallback 成功")
        self.assertEqual(post.call_count, 2)
        self.assertIn("api.openai.com", post.call_args_list[0].args[0])
        self.assertEqual(post.call_args_list[0].kwargs["json"]["model"], "gpt-4o")
        self.assertIn("api.openai.com", post.call_args_list[1].args[0])
        self.assertEqual(post.call_args_list[1].kwargs["json"]["model"], "gpt-4o-mini")

    @patch("src.analysis.model_prober.requests.get")
    def test_two_tier_fallback_401_skips_intra_provider_and_cascades(self, mock_probe_get):
        self.provider_store.set_chain(["openai/gpt-4o", "gemma/gemini-1.5-flash"])
        probe_resp = Mock(status_code=200)
        probe_resp.json.return_value = {
            "data": [{"id": "gpt-4o"}, {"id": "gpt-4o-mini"}, {"id": "gemini-1.5-flash"}]
        }
        mock_probe_get.return_value = probe_resp

        err_401 = requests.Response()
        err_401.status_code = 401
        err_401._content = b'{"error": {"message": "Invalid API Key"}}'

        responses = [
            err_401,
            self._ok_response("Gemma 跨 Provider 接手成功"),
        ]
        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch("src.analysis.ai_analyst.requests.post", side_effect=responses) as post,
        ):
            report = analyze_stock("2330", self.state, api_key="test-key")

        self.assertEqual(report, "Gemma 跨 Provider 接手成功")
        self.assertEqual(post.call_count, 2)
        self.assertIn("api.openai.com", post.call_args_list[0].args[0])
        self.assertIn("generativelanguage.googleapis.com", post.call_args_list[1].args[0])

    @patch("src.analysis.model_prober.requests.get")
    def test_dynamic_probe_auto_corrects_invalid_gemma_guess(self, mock_probe_get):
        self.provider_store.set_chain(["gemma/gemma-3-27b-it"])
        probe_resp = Mock(status_code=200)
        probe_resp.json.return_value = {
            "data": [{"id": "gemini-1.5-flash"}, {"id": "gemini-2.0-flash"}]
        }
        mock_probe_get.return_value = probe_resp

        with (
            patch("src.analysis.ai_analyst.GEMINI_API_KEY", "gem-key"),
            patch(
                "src.analysis.ai_analyst.requests.post",
                return_value=self._ok_response("修正模型成功"),
            ) as post,
        ):
            report = analyze_stock("2330", self.state)

        self.assertEqual(report, "修正模型成功")
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["json"]["model"], "gemini-1.5-flash")

    def test_request_completion_supports_reasoning_models_like_deepseek(self):
        resp = Mock(status_code=200)
        resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "<think>\nThinking...\n</think>\n分析：建議回調觀察",
                    }
                }
            ]
        }
        with patch("src.analysis.ai_analyst.requests.post", return_value=resp):
            text = _request_completion(
                "local", "", "deepseek-r1", [{"role": "user", "content": "ping"}], 32
            )
        self.assertEqual(text, "分析：建議回調觀察")

    def test_request_completion_rejects_unterminated_reasoning_on_full_analysis(self):
        resp = Mock(status_code=200)
        resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "): Peer count 96. Industry Avg PE = 53.39",
                    }
                }
            ]
        }
        with patch("src.analysis.ai_analyst.requests.post", return_value=resp):
            with self.assertRaisesRegex(ValueError, "思考過程耗盡 Token"):
                _request_completion(
                    "local", "", "qwen3-9b", [{"role": "user", "content": "analyze"}], 4096
                )

    def test_request_completion_strips_think_tags_from_content(self):
        resp = Mock(status_code=200)
        resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "<think>\nPeer count 96. Industry Avg PE = 53.39\n</think>\n\n1. **資料概要與期別**：2026Q3 累計",
                    }
                }
            ]
        }
        with patch("src.analysis.ai_analyst.requests.post", return_value=resp):
            text = _request_completion(
                "local", "", "qwen3-9b", [{"role": "user", "content": "analyze"}], 4096
            )
        self.assertEqual(text, "1. **資料概要與期別**：2026Q3 累計")

    @patch("src.analysis.ai_analyst.requests.post")
    def test_request_completion_falls_back_to_gemini_native_and_filters_thought_parts(
        self, mock_post
    ):
        proxy_resp = Mock(status_code=404)
        native_resp = Mock(status_code=200)
        native_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "Internal English reasoning..."},
                            {"text": "Gemini 原生 API 分析完成"},
                        ]
                    }
                }
            ]
        }
        mock_post.side_effect = [proxy_resp, native_resp]

        text = _request_completion(
            "gemma", "gm-key", "gemini-2.5-flash", [{"role": "user", "content": "ping"}], 4096
        )
        self.assertEqual(text, "Gemini 原生 API 分析完成")
        self.assertEqual(mock_post.call_count, 2)
        self.assertIn("models/gemini-2.5-flash:generateContent", mock_post.call_args_list[1].args[0])

    def test_analysis_snapshot_contains_financial_period_labeling(self):
        stock = self.state.get_stock_data("2330")
        stock["financials"]["income_statement"]["year"] = 2024
        stock["financials"]["income_statement"]["quarter"] = "Q3"
        self.state.save_stock_data("2330", stock)

        response = Mock()
        response.json.return_value = {
            "choices": [{"message": {"content": "報告已生成"}}]
        }
        with patch("src.analysis.ai_analyst.requests.post", return_value=response) as post:
            analyze_stock("2330", self.state, api_key="test-key")

        context = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("2024Q3 (累計)", context)
        self.assertIn("financial_period", context)

    def test_analysis_snapshot_computes_growth_metrics_when_history_present(self):
        stock = self.state.get_stock_data("2330")
        stock["financials"]["income_statement"] = {
            "revenue": 1200, "net_income": 300, "eps": 6.0
        }
        stock["financials"]["history"] = [
            {"revenue": 800, "net_income": 180, "eps": 3.6},   # -5 (same q prev yr)
            {"revenue": 900, "net_income": 200, "eps": 4.0},   # -4
            {"revenue": 950, "net_income": 210, "eps": 4.2},   # -3
            {"revenue": 1000, "net_income": 240, "eps": 4.8},  # -2 (prev q)
            {"revenue": 1200, "net_income": 300, "eps": 6.0},  # current
        ]
        self.state.save_stock_data("2330", stock)

        response = Mock()
        response.json.return_value = {
            "choices": [{"message": {"content": "成長分析"}}]
        }
        with patch("src.analysis.ai_analyst.requests.post", return_value=response) as post:
            analyze_stock("2330", self.state, api_key="test-key")

        context = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("growth_analysis", context)
        self.assertIn("+20.00%", context)  # QoQ: (1200-1000)/1000 = +20%
        self.assertIn("+50.00%", context)  # YoY: (1200-800)/800 = +50%

    def test_analysis_snapshot_enriches_peer_comparison_and_macro_context(self):
        # Peer stock in same industry "半導體"
        self.state.save_stock_data("2454", {
            "ticker": "2454",
            "name": "聯發科",
            "basic_info": {"industry": "半導體", "pe": 25, "pb": 6, "yield": 4.5},
            "financials": {"income_statement": {"revenue": 500}},
            "prices": [{"date": "2026-10-20", "close": 1200, "volume": 500}],
        })
        self.state.save_ranks({"data": [
            {"ticker": "2330", "final_score": 0.92},
            {"ticker": "2454", "final_score": 0.85},
        ]})
        self.state.save_market_index({
            "index_ticker": "TAIEX",
            "price": 23500,
            "change": "+150",
            "date": "2026-10-20",
        })

        response = Mock()
        response.json.return_value = {
            "choices": [{"message": {"content": "同業與總經交叉分析"}}]
        }
        with patch("src.analysis.ai_analyst.requests.post", return_value=response) as post:
            analyze_stock("2330", self.state, api_key="test-key")

        context = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("peer_comparison", context)
        self.assertIn("macro_context", context)
        self.assertIn("TAIEX", context)
        self.assertIn("23500", context)


class TestAIProviderPreferenceStore(unittest.TestCase):

    def test_defaults_then_persists_owner_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AIProviderPreferenceStore(f"{tmp}/ai_provider.json")
            self.assertEqual(
                store.get_chain(),
                ["openai/gpt-4o-mini", "gemma/gemma-3-27b-it", "local/active"],
            )

            store.set_chain(["gemma/gemma-3-27b-it", "openai/gpt-4o", "gemma/gemma-3-27b-it"])
            reloaded = AIProviderPreferenceStore(store.path)
            self.assertEqual(reloaded.get_chain(), ["gemma/gemma-3-27b-it", "openai/gpt-4o"])

    def test_local_base_url_persistence(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch("src.state.ai_provider.LOCAL_AI_BASE_URL", ""), \
             patch.dict(os.environ, {"LOCAL_AI_BASE_URL": "", "LM_STUDIO_BASE_URL": ""}):
            store = AIProviderPreferenceStore(f"{tmp}/ai_provider.json")
            self.assertEqual(store.get_local_base_url(), "")

            updated = store.set_local_base_url("http://192.168.1.88:1234/v1")
            self.assertEqual(updated, "http://192.168.1.88:1234/v1")

            reloaded = AIProviderPreferenceStore(store.path)
            self.assertEqual(reloaded.get_local_base_url(), "http://192.168.1.88:1234/v1")

            with self.assertRaises(ValueError):
                store.set_local_base_url("invalid-url")

    def test_add_remove_and_whitelist_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AIProviderPreferenceStore(f"{tmp}/ai_provider.json")
            store.set_chain(["openai/gpt-4o"])

            self.assertEqual(
                store.add("gemma/gemma-3-12b-it", position=1),
                ["gemma/gemma-3-12b-it", "openai/gpt-4o"],
            )
            self.assertEqual(store.remove("1"), ["openai/gpt-4o"])
            with self.assertRaises(ValueError):
                store.remove("openai/gpt-4o")  # last entry cannot be removed
            for bad in ("openai/gpt-9", "foo/bar", "gemma", ""):
                with self.assertRaises(ValueError):
                    store.add(bad)

    def test_reads_legacy_primary_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/ai_provider.json"
            with open(path, "w", encoding="utf-8") as f:
                f.write('{"primary": "gemma"}')
            self.assertEqual(
                AIProviderPreferenceStore(path).get_chain(),
                ["gemma/gemma-3-27b-it", "openai/gpt-4o-mini", "local/active"],
            )

    def test_build_strength_fallback_chain_guarantees_local_active(self):
        # 1. Auto policy
        auto_chain = build_strength_fallback_chain("auto")
        self.assertEqual(auto_chain[-1], "local/active")
        self.assertIn("gemma/gemini-3.5-flash-lite", auto_chain)
        self.assertIn("openai/gpt-4o-mini", auto_chain)

        # 2. Gemini policy
        gemini_chain = build_strength_fallback_chain("gemini")
        self.assertEqual(gemini_chain[-1], "local/active")
        self.assertTrue(gemini_chain[0].startswith("gemma/"))

        # 3. OpenAI policy
        openai_chain = build_strength_fallback_chain("openai")
        self.assertEqual(openai_chain[-1], "local/active")
        self.assertTrue(openai_chain[0].startswith("openai/"))

        # 4. Local policy
        local_chain = build_strength_fallback_chain("local")
        self.assertEqual(local_chain[0], "local/active")
        self.assertIn("local/active", local_chain)

    def test_store_policy_management(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AIProviderPreferenceStore(f"{tmp}/ai_provider.json")
            self.assertEqual(store.get_policy(), "auto")

            # Switch policy to gemini
            chain = store.set_policy("gemini")
            self.assertEqual(store.get_policy(), "gemini")
            self.assertEqual(store.get_chain(), chain)
            self.assertEqual(chain[-1], "local/active")

            # Switching to invalid policy raises ValueError
            with self.assertRaises(ValueError):
                store.set_policy("non_existent_policy")

            # Explicit set_chain marks policy as custom
            store.set_chain(["openai/gpt-4o"])
            self.assertEqual(store.get_policy(), "custom")
            self.assertEqual(store.get_chain(), ["openai/gpt-4o"])

    def test_call_llm_chain_cascades_to_next_provider_on_401(self):
        store = Mock()
        store.get_chain.return_value = ["openai/gpt-4o", "gemma/gemini-2.5-flash"]
        store.get_local_base_url.return_value = ""

        auth_err = requests.HTTPError("401 Unauthorized")
        auth_err.response = Mock(status_code=401)
        skip_models = set()

        with patch("src.analysis.ai_analyst._provider_key", side_effect=["sk-bad", "gm-good"]), \
             patch(
                 "src.analysis.ai_analyst.get_intra_provider_pool",
                 side_effect=[["gpt-4o", "gpt-4o-mini"], ["gemini-2.5-flash"]],
             ), \
             patch(
                 "src.analysis.ai_analyst._request_completion",
                 side_effect=[auth_err, "ok-from-provider-2"],
             ) as mock_req:
            result = call_llm_chain(
                store,
                [{"role": "user", "content": "ping"}],
                max_tokens=128,
                skip_models=skip_models,
            )

        self.assertEqual(result, "ok-from-provider-2")
        self.assertEqual(mock_req.call_count, 2)
        self.assertEqual(mock_req.call_args_list[0].args[0], "openai")
        self.assertEqual(mock_req.call_args_list[1].args[0], "gemma")
        self.assertIn("openai/gpt-4o", skip_models)
        self.assertIn("openai/gpt-4o-mini", skip_models)

    def test_call_llm_chain_uses_store_local_base_url(self):
        store = Mock()
        store.get_chain.return_value = ["local/active"]
        store.get_local_base_url.return_value = "http://192.168.1.88:1234/v1"

        mock_resp = Mock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"choices": [{"message": {"content": "ok-local"}}]}

        with patch("src.analysis.ai_analyst.LOCAL_AI_BASE_URL", ""), \
             patch("src.analysis.ai_analyst.LOCAL_AI_API_KEY", "lm-studio"), \
             patch("src.analysis.ai_analyst.get_intra_provider_pool", return_value=["active"]), \
             patch("src.analysis.ai_analyst._resolve_model", return_value="qwen-local"), \
             patch("src.analysis.ai_analyst.requests.post", return_value=mock_resp) as mock_post:
            result = call_llm_chain(
                store,
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
                max_tokens=128,
            )

        self.assertEqual(result, "ok-local")
        mock_post.assert_called_once()
        self.assertEqual(
            mock_post.call_args.args[0],
            "http://192.168.1.88:1234/v1/chat/completions",
        )
        self.assertEqual(
            mock_post.call_args.kwargs["json"]["messages"],
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        )

    def test_call_llm_chain_folds_system_role_for_gemma(self):
        store = Mock()
        store.get_chain.return_value = ["gemma/gemma-3-27b-it"]
        store.get_local_base_url.return_value = ""

        mock_resp = Mock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"choices": [{"message": {"content": "ok-gemma"}}]}

        original_messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ]

        with patch("src.analysis.ai_analyst._provider_key", return_value="gm-key"), \
             patch("src.analysis.ai_analyst.get_intra_provider_pool", return_value=["gemma-3-27b-it"]), \
             patch("src.analysis.ai_analyst.requests.post", return_value=mock_resp) as mock_post:
            result = call_llm_chain(store, original_messages, max_tokens=128)

        self.assertEqual(result, "ok-gemma")
        mock_post.assert_called_once()
        sent_messages = mock_post.call_args.kwargs["json"]["messages"]
        self.assertEqual(sent_messages, [{"role": "user", "content": "sys\n\nhi"}])
        self.assertEqual(original_messages[0]["role"], "system")

    def test_get_macro_context_extracts_taiex_from_twse_stats(self):
        from src.analysis.ai_analyst import _get_macro_context

        with tempfile.TemporaryDirectory() as tmp:
            state = StateManager(
                data_dir=f"{tmp}/data",
                market_index_file=f"{tmp}/market_index.json",
            )
            state.save_market_index({
                "updated_at": "2026-12-10T14:00:00",
                "stats": [
                    {"指數": "其他指數", "收盤指數": "100.00"},
                    {
                        "指數": "發行量加權股價指數",
                        "收盤指數": "23,125.08",
                        "漲跌": "-",
                        "漲跌點數": "148.27",
                        "漲跌百分比": "-0.64",
                        "日期": "1151210",
                    },
                ],
                "vix": 14.5,
            })
            macro = _get_macro_context(state)
            self.assertEqual(macro["index_close"], 23125.08)
            self.assertEqual(macro["change"], "-148.27 (-0.64%)")
            self.assertEqual(macro["as_of"], "1151210")

    def test_gemini_native_uses_header_and_does_not_leak_key_in_logs(self):
        store = Mock()
        store.get_chain.return_value = ["gemma/gemini-2.5-flash"]
        store.get_local_base_url.return_value = ""
        secret_key = "secret-gemini-api-key-123"

        def fake_post(url, **kwargs):
            if "openai" in url:
                return Mock(status_code=404)
            resp = requests.Response()
            resp.status_code = 429
            resp.reason = "Too Many Requests"
            resp.url = url
            return resp

        with patch("src.analysis.ai_analyst._provider_key", return_value=secret_key), \
             patch("src.analysis.ai_analyst.get_intra_provider_pool", return_value=["gemini-2.5-flash"]), \
             patch("src.analysis.ai_analyst.requests.post", side_effect=fake_post) as mock_post:
            with self.assertLogs("src.analysis.ai_analyst", level="WARNING") as cm:
                with self.assertRaises(RuntimeError):
                    call_llm_chain(store, [{"role": "user", "content": "ping"}], max_tokens=128)

        self.assertEqual(mock_post.call_count, 2)
        native_call = mock_post.call_args_list[1]
        self.assertNotIn(secret_key, native_call.args[0])
        self.assertEqual(native_call.kwargs["headers"]["x-goog-api-key"], secret_key)
        self.assertNotIn(secret_key, "\n".join(cm.output))

    def test_call_llm_chain_redacts_key_query_param_from_exception_logs(self):
        store = Mock()
        store.get_chain.return_value = ["gemma/gemini-2.5-flash"]
        store.get_local_base_url.return_value = ""

        err = requests.HTTPError(
            "500 Server Error for url: https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key=leaked-query-secret&alt=json"
        )
        with patch("src.analysis.ai_analyst._provider_key", return_value="gm-key"), \
             patch("src.analysis.ai_analyst.get_intra_provider_pool", return_value=["gemini-2.5-flash"]), \
             patch("src.analysis.ai_analyst._request_completion", side_effect=err):
            with self.assertLogs("src.analysis.ai_analyst", level="WARNING") as cm:
                with self.assertRaises(RuntimeError):
                    call_llm_chain(store, [{"role": "user", "content": "ping"}], max_tokens=128)

        logs = "\n".join(cm.output)
        self.assertNotIn("leaked-query-secret", logs)
        self.assertIn("[REDACTED]", logs)


if __name__ == "__main__":
    unittest.main()
