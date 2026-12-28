import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from types import ModuleType
from unittest.mock import Mock, patch

import requests
from src.core.orchestrator import Orchestrator
from src.providers.factory import DataProviderFactory
from src.providers.finmind_adapter import FinMindAdapter
from src.providers.resilience import AdaptiveBackoff, compute_backoff_seconds
from src.providers.twse_adapter import TWSEAdapter
from src.providers.yahoo_adapter import TickerNotFoundError, YahooAdapter


def _rate_limit_chart():
    return {
        "chart": {
            "result": [{
                "timestamp": [1700000000],
                "indicators": {"quote": [{
                    "open": [100], "high": [105], "low": [99],
                    "close": [103], "volume": [1000],
                }]},
            }],
            "error": None,
        }
    }


class FakeState:
    def __init__(self, stock_data=None, ranks=None, universe=None, market_index=None):
        self.stock_data = dict(stock_data or {})
        self.ranks = dict(ranks or {})
        self.universe = dict(universe or {})
        self.market_index = dict(market_index or {})
        self.health = {}

    def get_universe(self):
        return dict(self.universe)

    def save_universe(self, universe):
        self.universe = dict(universe)

    def get_stock_data(self, ticker):
        return dict(self.stock_data)

    def save_stock_data(self, ticker, data):
        self.stock_data = dict(data)

    def get_health_status(self):
        return self.health

    def update_stock_health(self, ticker, status):
        self.health[ticker] = status

    def get_ranks(self):
        return self.ranks

    def get_market_index(self):
        return self.market_index

    def save_market_index(self, index_data):
        self.market_index = dict(index_data)


class FakeFactory:
    def __init__(self, stock_data, prices):
        self.stock_data = stock_data
        self.prices = prices
        self.stock_calls = 0
        self.price_calls = 0

    def fetch_universe(self):
        return {"2330": "台積電"}

    def fetch_all_data(self, ticker):
        self.stock_calls += 1
        return self.stock_data

    def fetch_price_history(self, ticker, days=365):
        self.price_calls += 1
        return self.prices

    def fetch_market_index(self, index_ticker="TWII"):
        return {}

    def fetch_vix(self):
        return {}


class ProviderResilienceTests(unittest.TestCase):
    def test_yahoo_tries_otc_symbol_after_twse_symbol_returns_404(self):
        not_found = unittest.mock.Mock(status_code=404)
        chart = {
            "chart": {
                "result": [{
                    "timestamp": [datetime(2026, 10, 16, 12).timestamp()],
                    "indicators": {
                        "quote": [{
                            "open": [100], "high": [105], "low": [99],
                            "close": [103], "volume": [1000],
                        }]
                    },
                }],
                "error": None,
            }
        }
        found = unittest.mock.Mock(status_code=200, json=lambda: chart)
        found.raise_for_status.return_value = None
        adapter = YahooAdapter()

        with patch("src.providers.yahoo_adapter.requests.get", side_effect=[not_found, found]) as get:
            prices = adapter.fetch_price_history("6488", days=30)

        self.assertEqual(len(prices), 1)
        self.assertEqual(prices[0]["close"], 103)
        self.assertIn("6488.TW", get.call_args_list[0].args[0])
        self.assertIn("6488.TWO", get.call_args_list[1].args[0])

    def test_yahoo_reports_missing_only_after_both_market_symbols_return_404(self):
        not_found = unittest.mock.Mock(status_code=404)
        adapter = YahooAdapter()

        with patch(
            "src.providers.yahoo_adapter.requests.get",
            side_effect=[not_found, not_found],
        ):
            with self.assertRaises(TickerNotFoundError):
                adapter.fetch_price_history("6488", days=30)

    def test_factory_preserves_confirmed_yahoo_missing_result(self):
        twse = unittest.mock.Mock()
        finmind = unittest.mock.Mock()
        yahoo = unittest.mock.Mock()
        finmind.fetch_price_history.return_value = []
        yahoo.fetch_price_history.side_effect = TickerNotFoundError("6488")
        factory = DataProviderFactory(twse, finmind, yahoo)

        with self.assertRaises(TickerNotFoundError):
            factory.fetch_price_history("6488", days=30)

    def test_yahoo_transient_failure_does_not_report_missing_ticker(self):
        not_found = unittest.mock.Mock(status_code=404)
        adapter = YahooAdapter()

        with patch(
            "src.providers.yahoo_adapter.requests.get",
            side_effect=[not_found, requests.ConnectionError("temporary network failure")],
        ):
            self.assertEqual(adapter.fetch_price_history("6488", days=30), [])

    def test_persistent_yahoo_404_marks_ticker_dead_and_allows_forced_retry(self):
        class MissingTickerFactory(FakeFactory):
            def fetch_all_data(self, ticker):
                self.stock_calls += 1
                return None

            def fetch_price_history(self, ticker, days=365):
                self.price_calls += 1
                raise TickerNotFoundError(ticker)

        state = FakeState()
        factory = MissingTickerFactory(None, [])
        orchestrator = Orchestrator(state_manager=state, provider_factory=factory)

        for _ in range(3):
            self.assertEqual(
                orchestrator.update_stock("6488", force=True, health_status=state.health),
                "FAIL",
            )

        self.assertEqual(state.health["6488"]["status"], "dead")
        self.assertEqual(state.health["6488"]["yahoo_not_found_count"], 3)
        self.assertEqual(
            orchestrator.update_stock("6488", health_status=state.health),
            "SKIP",
        )
        self.assertEqual(factory.stock_calls, 3)
        self.assertEqual(factory.price_calls, 3)
        self.assertEqual(
            orchestrator.update_stock("6488", force=True, health_status=state.health),
            "FAIL",
        )
        self.assertEqual(state.health["6488"]["yahoo_not_found_count"], 3)
        self.assertEqual(factory.stock_calls, 4)

    def test_partial_financial_success_marks_dead_on_third_yahoo_404(self):
        stock_data = {
            "source": "twse",
            "financials": {"income_statement": {"revenue": 1}, "balance_sheet": {}},
            "basic_info": {},
        }

        class PartiallyAvailableFactory(FakeFactory):
            def __init__(self):
                super().__init__(stock_data, [])
                self.fetch_count = 0

            def fetch_all_data(self, ticker):
                self.stock_calls += 1
                self.fetch_count += 1
                return stock_data

            def fetch_price_history(self, ticker, days=365):
                self.price_calls += 1
                raise TickerNotFoundError(ticker)

        state = FakeState()
        factory = PartiallyAvailableFactory()
        orchestrator = Orchestrator(state_manager=state, provider_factory=factory)

        self.assertEqual(
            orchestrator.update_stock("6488", force=True, health_status=state.health),
            "PARTIAL",
        )
        self.assertEqual(state.health["6488"]["yahoo_not_found_count"], 1)
        self.assertEqual(
            orchestrator.update_stock("6488", force=True, health_status=state.health),
            "PARTIAL",
        )
        self.assertEqual(
            orchestrator.update_stock("6488", force=True, health_status=state.health),
            "PARTIAL",
        )
        self.assertEqual(state.health["6488"]["yahoo_not_found_count"], 3)
        self.assertEqual(state.health["6488"]["status"], "dead")

    def test_force_price_update_continues_after_missing_ticker(self):
        state = unittest.mock.Mock()
        state.get_universe.return_value = {}
        state.list_stock_tickers.return_value = ["6488", "2330"]
        state.get_stock_data.return_value = {}
        factory = unittest.mock.Mock()
        factory.fetch_price_history.side_effect = [
            TickerNotFoundError("6488"),
            [{"date": "2026-10-16", "close": 100}],
        ]
        orchestrator = Orchestrator(state_manager=state, provider_factory=factory)

        updated = orchestrator.force_update_prices()

        self.assertEqual(updated, 1)
        self.assertEqual(factory.fetch_price_history.call_count, 2)

    def test_transient_collection_failures_do_not_mark_ticker_dead(self):
        state = FakeState()
        factory = FakeFactory(None, [])
        orchestrator = Orchestrator(state_manager=state, provider_factory=factory)

        for _ in range(3):
            self.assertEqual(
                orchestrator.update_stock("6488", force=True, health_status=state.health),
                "FAIL",
            )

        self.assertEqual(state.health["6488"]["status"], "degraded")
        self.assertEqual(state.health["6488"]["yahoo_not_found_count"], 0)

    def test_empty_universe_is_initialized_and_persisted(self):
        state = FakeState()
        orchestrator = Orchestrator(state_manager=state, provider_factory=FakeFactory({}, []))

        universe = orchestrator.ensure_universe()

        self.assertEqual(universe, {"2330": "台積電"})
        self.assertEqual(state.universe, universe)

    def test_factory_merges_twse_and_tpex_company_lists(self):
        responses = [
            unittest.mock.Mock(
                json=lambda: [{"公司代號": "2330", "公司名稱": "台積電"}]
            ),
            unittest.mock.Mock(
                json=lambda: [{"公司代號": "6488", "公司名稱": "環球晶"}]
            ),
        ]
        for response in responses:
            response.raise_for_status.return_value = None
        factory = DataProviderFactory()

        with patch("src.providers.factory.requests.get", side_effect=responses) as get:
            universe = factory.fetch_universe()

        self.assertEqual(universe, {"2330": "台積電", "6488": "環球晶"})
        self.assertEqual(get.call_count, 2)

    def test_twse_selects_matching_stock_from_openapi_lists(self):
        responses = {
            "financials_pl": [
                {"公司代號": "2317", "營業收入": 1},
                {
                    "公司代號": "2330",
                    "營業收入": "1,000,000",
                    "本期淨利（淨損）": "250,000",
                    "營業毛利（毛損）淨額": "500,000",
                    "營業利益（損失）": "300,000",
                    "基本每股盈餘（元）": "12.5",
                },
            ],
            "financials_bs": [{
                "公司代號": "2330",
                "資產總計": "3,000,000",
                "負債總計": "1,000,000",
                "權益總計": "2,000,000",
            }],
            "basic_info": [{"公司代號": "2330", "公司名稱": "台積電"}],
            "shareholders": [{"公司代號": "2330", "股東名稱": "投資人"}],
        }
        adapter = TWSEAdapter()
        with patch.object(adapter, "_get_data", side_effect=lambda key, params=None: responses[key]):
            result = adapter.fetch_stock_data("2330")

        self.assertEqual(result["source"], "twse")
        self.assertEqual(result["financials"]["income_statement"]["revenue"], 1000000)
        self.assertEqual(result["financials"]["income_statement"]["net_income"], 250000)
        self.assertEqual(result["financials"]["income_statement"]["eps"], 12.5)
        self.assertEqual(result["financials"]["balance_sheet"]["total_equity"], 2000000)
        self.assertEqual(result["basic_info"]["公司名稱"], "台積電")

    def test_twse_returns_error_when_no_record_matches(self):
        adapter = TWSEAdapter()
        with patch.object(adapter, "_get_data", return_value=[{"公司代號": "2317"}]):
            result = adapter.fetch_stock_data("2330")

        self.assertIn("error", result)

    def test_factory_falls_through_empty_payloads_to_yahoo(self):
        twse = unittest.mock.Mock()
        finmind = unittest.mock.Mock()
        yahoo = unittest.mock.Mock()
        twse.fetch_stock_data.return_value = {
            "ticker": "2330",
            "financials": {"income_statement": {"revenue": 0}, "balance_sheet": {}},
            "basic_info": {"公司代號": "2330", "產業別": "24"},
        }
        finmind.fetch_stock_data.return_value = {
            "ticker": "2330",
            "financials": {"income_statement": {}, "balance_sheet": {}},
            "basic_info": {"industry": "半導體"},
        }
        yahoo.fetch_stock_data.return_value = {
            "ticker": "2330",
            "source": "yahoo_finance",
            "financials": {"income_statement": {"revenue": 10}},
            "basic_info": {},
        }
        factory = DataProviderFactory(twse, finmind, yahoo)

        result = factory.fetch_all_data("2330")

        self.assertEqual(result["source"], "yahoo_finance")
        twse.fetch_stock_data.assert_called_once_with("2330")
        finmind.fetch_stock_data.assert_called_once_with("2330")
        yahoo.fetch_stock_data.assert_called_once_with("2330")

    def test_factory_uses_yahoo_when_finmind_price_rows_are_invalid(self):
        twse = unittest.mock.Mock()
        finmind = unittest.mock.Mock()
        yahoo = unittest.mock.Mock()
        finmind.fetch_price_history.return_value = [{"date": "2026-10-16", "close": 0}]
        yahoo.fetch_price_history.return_value = [
            {"date": "2026-10-16", "close": 2420, "source": "yahoo_finance"}
        ]
        factory = DataProviderFactory(twse, finmind, yahoo)

        result = factory.fetch_price_history("2330", days=30)

        self.assertEqual(result[0]["close"], 2420)
        self.assertEqual(result[0]["source"], "yahoo_finance")

    def test_yahoo_adapter_returns_real_normalized_market_data(self):
        class FakeHistory:
            empty = False

            def iterrows(self):
                return iter([
                    (datetime(2026, 10, 16), {
                        "Open": 2400, "High": 2450, "Low": 2390, "Close": 2420, "Volume": 100
                    })
                ])

        class FakeTicker:
            info = {
                "longName": "Taiwan Semiconductor Manufacturing Company",
                "totalRevenue": 1000,
                "trailingEps": 10,
                "dividendYield": 0.02,
            }

            def history(self, **kwargs):
                return FakeHistory()

        fake_yfinance = ModuleType("yfinance")
        fake_yfinance.Ticker = lambda symbol: FakeTicker()
        chart = {
            "chart": {
                "result": [{
                    "timestamp": [datetime(2026, 10, 16, 12).timestamp()],
                    "meta": {"gmtoffset": 0},
                    "indicators": {
                        "quote": [{
                            "open": [2400], "high": [2450], "low": [2390],
                            "close": [2420], "volume": [100],
                        }]
                    },
                }],
                "error": None,
            }
        }
        response = unittest.mock.Mock(status_code=200, json=lambda: chart)
        response.raise_for_status.return_value = None
        with patch.dict(sys.modules, {"yfinance": fake_yfinance}), patch(
            "src.providers.yahoo_adapter.requests.get", return_value=response
        ):
            adapter = YahooAdapter()
            prices = adapter.fetch_price_history("2330", days=30)
            fundamentals = adapter.fetch_stock_data("2330")

        self.assertEqual(prices[-1]["date"], "2026-10-16")
        self.assertEqual(prices[-1]["close"], 2420)
        self.assertEqual(prices[-1]["source"], "yahoo_finance")
        self.assertEqual(fundamentals["financials"]["income_statement"]["revenue"], 1000)
        self.assertEqual(fundamentals["source"], "yahoo_finance")

    def test_fetch_dividend_events_uses_yfinance_and_filters_the_window(self):
        now = datetime.now()
        dividends = {
            datetime(2020, 1, 1): 1.0,                 # older than the window
            now - timedelta(days=5): 0.0,              # no payout
            now - timedelta(days=3): 1.5,
            now + timedelta(days=4): 2.0,
        }
        fake_yfinance = ModuleType("yfinance")
        fake_yfinance.Ticker = lambda symbol: type(
            "FakeTicker", (), {"dividends": dividends if symbol.endswith(".TW") else {}}
        )()
        with patch.dict(sys.modules, {"yfinance": fake_yfinance}):
            events = YahooAdapter().fetch_dividend_events("2330", days=400)
        self.assertEqual(events, [
            {"date": (now - timedelta(days=3)).date().isoformat(), "amount": 1.5},
            {"date": (now + timedelta(days=4)).date().isoformat(), "amount": 2.0},
        ])

    def test_fetch_dividend_events_returns_empty_on_failure(self):
        fake_yfinance = ModuleType("yfinance")
        fake_yfinance.Ticker = lambda symbol: (_ for _ in ()).throw(RuntimeError("boom"))
        with patch.dict(sys.modules, {"yfinance": fake_yfinance}):
            self.assertEqual(YahooAdapter().fetch_dividend_events("2330"), [])

    def test_orchestrator_refreshes_and_persists_price_data(self):
        state = FakeState({
            "ticker": "2330",
            "updated_at": "2020-01-01T00:00:00",
            "prices": [{"date": "2020-01-01", "close": 1}],
        })
        factory = FakeFactory(
            {"source": "finmind", "financials": {"income_statement": {}, "balance_sheet": {}}, "basic_info": {}},
            [{"date": "2026-10-16", "close": 2420, "source": "finmind"}],
        )
        orchestrator = Orchestrator(state_manager=state, provider_factory=factory)

        result = orchestrator.update_stock("2330", force=True)

        self.assertEqual(result, "SUCCESS")
        self.assertEqual(factory.price_calls, 1)
        self.assertEqual(state.stock_data["price_data_as_of"], "2026-10-16")
        self.assertEqual(state.stock_data["price_data_source"], "finmind")
        self.assertEqual(state.stock_data["prices"][0]["close"], 2420)

    def test_price_ttl_refreshes_without_fetching_current_fundamentals(self):
        state = FakeState({
            "ticker": "2330",
            "updated_at": datetime.now().isoformat(),
            "financial_data_updated_at": datetime.now().isoformat(),
            "price_data_updated_at": "2020-01-01T00:00:00",
        })
        factory = FakeFactory(
            None,
            [{"date": "2026-10-16", "close": 2420, "source": "finmind"}],
        )
        orchestrator = Orchestrator(state_manager=state, provider_factory=factory)

        result = orchestrator.update_stock("2330")

        self.assertEqual(result, "SUCCESS")
        self.assertEqual(factory.stock_calls, 0)
        self.assertEqual(factory.price_calls, 1)
        self.assertEqual(state.stock_data["price_data_as_of"], "2026-10-16")

    def test_failed_refresh_preserves_old_prices_and_data_timestamp(self):
        old_updated_at = "2020-01-01T00:00:00"
        old_prices = [{"date": "2020-01-01", "close": 1}]
        state = FakeState({"ticker": "2330", "updated_at": old_updated_at, "prices": old_prices})
        factory = FakeFactory(None, [])
        orchestrator = Orchestrator(state_manager=state, provider_factory=factory)

        result = orchestrator.update_stock("2330", force=True)

        self.assertEqual(result, "FAIL")
        self.assertEqual(state.stock_data["updated_at"], old_updated_at)
        self.assertEqual(state.stock_data["prices"], old_prices)
        self.assertEqual(state.stock_data["last_refresh_status"], "failed")
        self.assertEqual(state.health["2330"]["status"], "degraded")
        self.assertTrue(state.health["2330"]["retry_after"])

    def test_legacy_dead_status_is_retried_instead_of_permanently_skipped(self):
        state = FakeState()
        state.health["2330"] = {"status": "dead", "failures": 5}
        factory = FakeFactory(
            {"source": "finmind", "financials": {"income_statement": {"revenue": 1}}, "basic_info": {}},
            [{"date": "2026-10-16", "close": 2420, "source": "finmind"}],
        )
        orchestrator = Orchestrator(state_manager=state, provider_factory=factory)

        result = orchestrator.update_stock("2330", force=True)

        self.assertEqual(result, "SUCCESS")
        self.assertEqual(state.health["2330"]["status"], "healthy")
        self.assertIsNone(state.health["2330"]["retry_after"])

    def test_report_shows_actual_price_cutoff_not_report_time(self):
        from src.reporting.report_engine import generate_daily_report

        state = FakeState(ranks={
            "data": [
                {"ticker": "2330", "price_data_as_of": "2026-10-16", "entry_signal": "none"},
                {"ticker": "2317", "price_data_as_of": "2026-10-15", "entry_signal": "none"},
            ]
        })
        with patch("src.reporting.report_engine.get_strong_buy_signals", return_value=[]):
            report = generate_daily_report(state_manager=state)

        self.assertIn("資料截止至</b>: <code>2026-10-16</code>", report)
        self.assertIn("行情最舊至 <code>2026-10-15</code>", report)
        self.assertNotIn("系統最後同步時間", report)

    def test_report_shows_unknown_if_any_source_date_is_missing(self):
        from src.reporting.report_engine import generate_daily_report

        state = FakeState(ranks={
            "data": [
                {"ticker": "2330", "price_data_as_of": "2026-10-16"},
                {"ticker": "2317", "price_data_as_of": None},
            ]
        })
        with patch("src.reporting.report_engine.get_strong_buy_signals", return_value=[]):
            report = generate_daily_report(state_manager=state)

        self.assertIn("資料截止至</b>: <code>未知</code>", report)

    def test_report_includes_vix_only_when_available(self):
        from src.reporting.report_engine import generate_daily_report

        ranks = {"data": [{"ticker": "2330", "price_data_as_of": "2026-10-16", "entry_signal": "none"}]}
        with patch("src.reporting.report_engine.get_strong_buy_signals", return_value=[]):
            with_vix = generate_daily_report(state_manager=FakeState(
                ranks=ranks, market_index={"vix": {"price": 18.4, "as_of": "2026-10-16"}}))
            without_vix = generate_daily_report(state_manager=FakeState(ranks=ranks))

        self.assertIn("VIX 波動率</b>: <code>18.4</code>（<code>2026-10-16</code>）", with_vix)
        self.assertNotIn("VIX", without_vix)

    def test_yahoo_fetch_sends_browser_user_agent(self):
        # Yahoo 429s the default python-requests UA; VIX fetch died silently.
        import requests
        from src.providers.yahoo_adapter import YahooAdapter

        captured = {}

        def fake_get(url, **kwargs):
            captured.update(kwargs)
            class Resp:
                status_code = 404
                def json(self):
                    return {}
            return Resp()

        with patch.object(requests, "get", fake_get):
            try:
                YahooAdapter().fetch_price_history("2330", days=1)
            except Exception:
                pass  # fake 404 -> TickerNotFoundError; we only care about the headers
        self.assertIn("Mozilla", captured["headers"]["User-Agent"])

    def test_report_limits_each_candidate_section_to_ten_stocks(self):
        from src.reporting.report_engine import generate_daily_report

        candidates = [
            {
                "ticker": f"{1000 + index}",
                "name": f"Stock {index}",
                "final_score": 1 - index / 100,
                "entry_signal": "🟢 回調買入區",
                "is_gvw_strict": True,
            }
            for index in range(12)
        ]
        signals = [
            {"name": row["name"], "ticker": row["ticker"], "score": row["final_score"]}
            for row in candidates
        ]
        state = FakeState(ranks={"data": candidates})

        with (
            patch("src.reporting.report_engine.get_strong_buy_signals", return_value=signals),
            patch("src.reporting.report_engine.get_suggested_price", return_value="N/A"),
            patch("src.reporting.report_engine.get_financials", return_value={
                "roe": 0, "pb": 0, "pe": 0, "yield": 0,
            }),
        ):
            report = generate_daily_report(state_manager=state)

        sections = [
            report.split("強烈買入訊號", 1)[1].split("回調買入 Top 10", 1)[0],
            report.split("回調買入 Top 10", 1)[1].split("GVW 嚴格對齊名單", 1)[0],
            report.split("GVW 嚴格對齊名單", 1)[1],
        ]
        for section in sections:
            numbered_rows = re.findall(r"(?m)^\d+\. ", section)
            self.assertEqual(len(numbered_rows), 10)

    def test_run_ranking_rows_carry_price_data_as_of(self):
        from src.analysis.ranker import run_ranking

        class FakeRankState(FakeState):
            def list_stock_tickers(self):
                return list(self.stock_data.keys())

            def get_stock_data(self, ticker):
                return dict(self.stock_data.get(ticker, {}))

            def get_market_index(self):
                return {}

            def save_ranks(self, ranks):
                self.ranks = dict(ranks)

        prices = [{"date": f"2026-10-{day:02d}", "close": 100 + day} for day in range(1, 25)]
        state = FakeRankState(stock_data={
            "2330": {
                "ticker": "2330",
                "name": "台積電",
                "prices": prices,
                "updated_at": "2026-10-24T00:00:00",
            }
        })

        result = run_ranking(state_manager=state)

        self.assertTrue(result["data"])
        self.assertEqual(result["data"][0]["price_data_as_of"], "2026-10-24")

    def test_report_cutoff_falls_back_to_earliest_data_date(self):
        from src.reporting.report_engine import generate_daily_report

        state = FakeState(ranks={
            "data": [{"ticker": "2330", "entry_signal": "none"}],
            "earliest_data_date": "2026-10-10",
        })
        with patch("src.reporting.report_engine.get_strong_buy_signals", return_value=[]):
            report = generate_daily_report(state_manager=state)

        self.assertIn("資料截止至</b>: <code>2026-10-10</code>", report)


    def test_yahoo_429_backs_off_exponentially_before_next_symbol(self):
        limited = unittest.mock.Mock(status_code=429)
        found = unittest.mock.Mock(status_code=200, json=_rate_limit_chart)
        found.raise_for_status.return_value = None
        adapter = YahooAdapter()
        sleeps = []

        with patch("src.providers.yahoo_adapter.requests.get", side_effect=[limited, found]), \
             patch("src.providers.yahoo_adapter.time.sleep", side_effect=sleeps.append):
            prices = adapter.fetch_price_history("6488", days=30)

        self.assertEqual(len(prices), 1)
        self.assertTrue(
            any(1.0 <= s < 1.5 for s in sleeps),
            f"expected jittered exponential backoff before retry, got {sleeps}",
        )

    def test_yahoo_throttle_spaces_consecutive_requests(self):
        chart = {
            "chart": {
                "result": [{
                    "timestamp": [1700000000],
                    "indicators": {"quote": [{"close": [103], "volume": [1000]}]},
                }],
                "error": None,
            }
        }
        ok = unittest.mock.Mock(status_code=200, json=lambda: chart)
        ok.raise_for_status.return_value = None
        adapter = YahooAdapter()
        sleeps = []

        with patch("src.providers.yahoo_adapter.requests.get", return_value=ok), \
             patch("src.providers.yahoo_adapter.time.sleep", side_effect=sleeps.append):
            adapter.fetch_price_history("2311", days=30)
            adapter.fetch_price_history("2311", days=30)

        self.assertTrue(any(0 < s <= 0.5 for s in sleeps), "throttle must sleep between requests")


class AdaptiveBackoffTests(unittest.TestCase):
    def test_trips_global_cooldown_when_rate_limited(self):
        controller = AdaptiveBackoff()

        until = controller.trip()

        self.assertTrue(controller.is_on_cooldown())
        self.assertIsNotNone(controller.retry_after())
        self.assertGreater(until, datetime.now())

    def test_second_rate_limit_escalates_cooldown(self):
        controller = AdaptiveBackoff(cooldown_minutes=15.0, max_cooldown_minutes=30.0)
        controller.trip()
        second_until = controller.trip()

        self.assertGreaterEqual(second_until - datetime.now(), timedelta(minutes=29.0))

    def test_reset_closes_circuit(self):
        controller = AdaptiveBackoff()
        controller.trip()
        controller.reset()

        self.assertFalse(controller.is_on_cooldown())
        self.assertIsNone(controller.retry_after())

    def test_expired_cooldown_closes_circuit(self):
        controller = AdaptiveBackoff(cooldown_minutes=0.0)
        controller.trip()

        self.assertFalse(controller.is_on_cooldown())

    def test_batch_ratio_shrinks_during_cooldown(self):
        controller = AdaptiveBackoff()
        controller.trip()

        self.assertEqual(controller.get_batch_ratio(0.1), 0.02)

    def test_batch_ratio_uses_base_ratio_when_healthy(self):
        controller = AdaptiveBackoff()

        self.assertEqual(controller.get_batch_ratio(0.1), 0.1)


class ExponentialBackoffTests(unittest.TestCase):
    def test_backoff_grows_exponentially_with_jitter(self):
        first = compute_backoff_seconds(0)
        second = compute_backoff_seconds(1)
        third = compute_backoff_seconds(3)

        self.assertGreaterEqual(first, 1.0)
        self.assertLess(first, 1.5)
        self.assertGreaterEqual(second, 2.0)
        self.assertLess(second, 3.0)
        self.assertGreaterEqual(third, 8.0)
        self.assertLess(third, 12.0)

    def test_backoff_caps_at_maximum(self):
        backoff = compute_backoff_seconds(10)

        self.assertGreaterEqual(backoff, 30.0)
        self.assertLess(backoff, 45.0)


class AdaptiveCollectionCycleTests(unittest.TestCase):
    def _make_orchestrator(self, state, factory):
        return Orchestrator(
            state_manager=state,
            provider_factory=factory,
            adaptive_backoff=AdaptiveBackoff(),
        )

    def test_collection_cycle_skips_all_stocks_during_global_cooldown(self):
        state = FakeState()
        factory = FakeFactory(None, [])
        orchestrator = self._make_orchestrator(state, factory)
        orchestrator.adaptive_backoff.trip()

        stats = orchestrator.run_collection_cycle()

        self.assertEqual(stats, {"fetches": 0, "failures": 0, "skips": 0})
        self.assertEqual(factory.stock_calls, 0)
        self.assertEqual(factory.price_calls, 0)

    def test_collection_cycle_uses_adaptive_batch_ratio_when_healthy(self):
        universe = {f"{1000 + i}": f"Stock {i}" for i in range(100)}
        state = FakeState(universe=universe)
        factory = FakeFactory(None, [])
        orchestrator = self._make_orchestrator(state, factory)

        orchestrator.run_collection_cycle(batch_ratio=0.1)

        self.assertEqual(factory.stock_calls, 10)

    def test_collection_cycle_shrinks_batch_during_degraded_health(self):
        universe = {f"{1000 + i}": f"Stock {i}" for i in range(100)}
        state = FakeState(universe=universe)
        state.health = {t: {"status": "degraded", "failures": 1} for t in universe}
        factory = FakeFactory(None, [])
        orchestrator = self._make_orchestrator(state, factory)

        orchestrator.run_collection_cycle(batch_ratio=0.5)

        self.assertEqual(factory.stock_calls, 2)

    def test_collection_cycle_ignores_dead_tickers_when_throttling(self):
        universe = {f"{1000 + i}": f"Stock {i}" for i in range(100)}
        state = FakeState(universe=universe)
        state.health = {"1000": {"status": "dead", "failures": 3, "yahoo_not_found_count": 3}}
        factory = FakeFactory(None, [])
        orchestrator = self._make_orchestrator(state, factory)

        orchestrator.run_collection_cycle(batch_ratio=0.5)

        self.assertEqual(factory.stock_calls, 50)

    def test_collection_cycle_does_not_shrink_batch_below_degraded_threshold(self):
        universe = {f"{1000 + i}": f"Stock {i}" for i in range(100)}
        state = FakeState(universe=universe)
        state.health = {f"{1000 + i}": {"status": "degraded", "failures": 1} for i in range(19)}
        factory = FakeFactory(None, [])
        orchestrator = self._make_orchestrator(state, factory)

        orchestrator.run_collection_cycle(batch_ratio=0.5)

        self.assertEqual(factory.stock_calls, 50)

    def test_collection_cycle_shrinks_batch_at_degraded_threshold(self):
        universe = {f"{1000 + i}": f"Stock {i}" for i in range(100)}
        state = FakeState(universe=universe)
        state.health = {f"{1000 + i}": {"status": "degraded", "failures": 1} for i in range(20)}
        factory = FakeFactory(None, [])
        orchestrator = self._make_orchestrator(state, factory)

        orchestrator.run_collection_cycle(batch_ratio=0.5)

        self.assertEqual(factory.stock_calls, 2)

    def test_collection_cycle_force_retries_tickers_in_retry_after_cooldown(self):
        state = FakeState(universe={"2330": "台積電"})
        state.health = {
            "2330": {
                "status": "degraded",
                "failures": 1,
                "retry_after": (datetime.now() + timedelta(hours=1)).isoformat(),
            }
        }
        factory = FakeFactory(None, [])
        orchestrator = self._make_orchestrator(state, factory)

        orchestrator.run_collection_cycle(batch_ratio=1.0)
        self.assertEqual(factory.stock_calls, 0)

        orchestrator.run_collection_cycle(batch_ratio=1.0, force=True)
        self.assertEqual(factory.stock_calls, 1)

    def test_update_stock_preserves_and_merges_financial_history(self):
        state = FakeState(
            universe={"2330": "台積電"},
            stock_data={
                "ticker": "2330",
                "financials": {
                    "income_statement": {"revenue": 90},
                    "history": [{"period": "2025Q1", "date": "2025-03-31", "revenue": 90, "net_income": 20, "eps": 2.0}],
                },
                "financial_data_updated_at": "2025-04-01T00:00:00",
                "price_data_updated_at": "2026-12-10T00:00:00",
            },
        )
        factory = FakeFactory(
            {
                "ticker": "2330",
                "source": "twse",
                "financials": {
                    "income_statement": {
                        "period": "2026Q1",
                        "period_type": "單季",
                        "date": "2026-03-31",
                        "revenue": 120,
                        "net_income": 30,
                        "eps": 3.0,
                    },
                    "balance_sheet": {},
                },
                "basic_info": {},
            },
            [],
        )
        orchestrator = self._make_orchestrator(state, factory)
        orchestrator.update_stock("2330", force=True)
        history = state.get_stock_data("2330")["financials"]["history"]
        self.assertEqual([h["period"] for h in history], ["2025Q1", "2026Q1"])

    def test_yahoo_fetch_stock_data_extracts_quarterly_history(self):
        import pandas as pd

        cols = [pd.Timestamp("2025-03-31"), pd.Timestamp("2025-06-30")]
        stmt = pd.DataFrame(
            {
                cols[0]: [1000.0, 200.0, 2.5],
                cols[1]: [1200.0, 250.0, 3.0],
            },
            index=["Total Revenue", "Net Income", "Basic EPS"],
        )
        fake_ticker = unittest.mock.Mock()
        fake_ticker.info = {"longName": "TSMC", "totalRevenue": 1200.0, "trailingEps": 3.0}
        fake_ticker.quarterly_income_stmt = stmt

        with patch("yfinance.Ticker", return_value=fake_ticker):
            data = YahooAdapter().fetch_stock_data("2330")

        self.assertEqual(len(data["financials"]["history"]), 2)
        self.assertEqual(data["financials"]["history"][0]["period"], "2025Q1")
        self.assertEqual(data["financials"]["history"][1]["revenue"], 1200.0)


class AdaptiveBackoffWiringTests(unittest.TestCase):
    def test_yahoo_429_uses_jittered_exponential_backoff_then_recovers(self):
        limited = unittest.mock.Mock(status_code=429)
        found = unittest.mock.Mock(status_code=200, json=_rate_limit_chart)
        found.raise_for_status.return_value = None
        adapter = YahooAdapter(adaptive_backoff=AdaptiveBackoff())
        sleeps = []

        with patch("src.providers.yahoo_adapter.requests.get", side_effect=[limited, found]), \
             patch("src.providers.yahoo_adapter.time.sleep", side_effect=sleeps.append):
            prices = adapter.fetch_price_history("6488", days=30)

        self.assertEqual(len(prices), 1)
        self.assertTrue(any(1.0 <= s < 1.5 for s in sleeps), f"expected jittered backoff, got {sleeps}")
        self.assertFalse(adapter.adaptive_backoff.is_on_cooldown())
        self.assertIsNone(adapter.adaptive_backoff.retry_after())

    def test_yahoo_success_resets_rate_limit_circuit(self):
        chart = {
            "chart": {
                "result": [{
                    "timestamp": [1700000000],
                    "indicators": {"quote": [{
                        "open": [100], "high": [105], "low": [99],
                        "close": [103], "volume": [1000],
                    }]},
                }],
                "error": None,
            }
        }
        ok = unittest.mock.Mock(status_code=200, json=lambda: chart)
        ok.raise_for_status.return_value = None
        adapter = YahooAdapter(adaptive_backoff=AdaptiveBackoff())
        adapter.adaptive_backoff.trip()

        with patch("src.providers.yahoo_adapter.requests.get", return_value=ok), \
             patch("src.providers.yahoo_adapter.time.sleep", side_effect=lambda seconds: None):
            prices = adapter.fetch_price_history("2311", days=30)

        self.assertEqual(len(prices), 1)
        self.assertFalse(adapter.adaptive_backoff.is_on_cooldown())
        self.assertIsNone(adapter.adaptive_backoff.retry_after())

    def test_finmind_trips_rate_limit_circuit_on_429(self):
        adapter = FinMindAdapter(adaptive_backoff=AdaptiveBackoff())
        limited = unittest.mock.Mock(status_code=429)
        sleeps = []

        with patch("src.providers.finmind_adapter.requests.get", return_value=limited), \
             patch("src.providers.finmind_adapter.time.sleep", side_effect=sleeps.append):
            adapter.fetch_stock_data("2330")

        self.assertTrue(adapter.adaptive_backoff.is_on_cooldown())
        self.assertTrue(sleeps)
        self.assertTrue(any(1.0 <= s < 1.5 for s in sleeps), f"expected jittered backoff, got {sleeps}")

    def test_twse_trips_rate_limit_circuit_on_429(self):
        adapter = TWSEAdapter(adaptive_backoff=AdaptiveBackoff())
        limited = unittest.mock.Mock(status_code=429)

        with patch("src.providers.twse_adapter.requests.get", return_value=limited):
            result = adapter.fetch_market_index("TAIEX")

        self.assertEqual(result, {})
        self.assertTrue(adapter.adaptive_backoff.is_on_cooldown())


class FinMindExpiredTokenTests(unittest.TestCase):
    def test_402_short_circuits_all_later_calls(self):
        adapter = FinMindAdapter(token="expired-token")
        denied = Mock(status_code=402)

        with patch("src.providers.finmind_adapter.requests.get", return_value=denied) as mock_get:
            self.assertEqual(adapter.fetch_price_history("5478", days=30), [])
            self.assertEqual(adapter.fetch_price_history("2330", days=30), [])

        self.assertEqual(mock_get.call_count, 1)


class SingleInstanceLockTests(unittest.TestCase):
    def test_second_process_cannot_take_the_lock(self):
        import gvw_bot.main as bot_main

        with tempfile.TemporaryDirectory() as tmp_dir, patch.object(bot_main, "LOCK_DIR", tmp_dir):
            self.assertTrue(bot_main.acquire_instance_lock())
            other = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import fcntl, sys; "
                        "fh = open(sys.argv[1], 'w'); "
                        "sys.exit(0 if fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB) is None else 1)"
                    ),
                    os.path.join(tmp_dir, "bot.lock"),
                ],
            )
            self.assertEqual(other.returncode, 1)


class USStockFactoryRoutingTests(unittest.TestCase):
    def test_us_ticker_routes_directly_to_yahoo_skipping_twse_and_finmind(self):
        twse = Mock()
        finmind = Mock()
        yahoo = Mock()
        yahoo.fetch_stock_data.return_value = {
            "ticker": "AAPL",
            "source": "yahoo_finance",
            "basic_info": {"name": "Apple Inc.", "pe": 30.0, "pb": 40.0, "yield": 0.5, "roe": 140.0},
            "financials": {"income_statement": {"revenue": 100}},
        }
        yahoo.fetch_price_history.return_value = [
            {"date": "2026-12-01", "close": 230.5},
        ]
        valuation = Mock()

        factory = DataProviderFactory(
            twse_adapter=twse,
            finmind_adapter=finmind,
            yahoo_adapter=yahoo,
            valuation_service=valuation,
        )

        data = factory.fetch_all_data("AAPL")
        prices = factory.fetch_price_history("NVDA", days=30)

        self.assertIsNotNone(data)
        self.assertEqual(data["ticker"], "AAPL")
        twse.fetch_stock_data.assert_not_called()
        finmind.fetch_stock_data.assert_not_called()
        valuation.get_valuation.assert_not_called()
        yahoo.fetch_stock_data.assert_called_once_with("AAPL")

        self.assertEqual(len(prices), 1)
        finmind.fetch_price_history.assert_not_called()
        yahoo.fetch_price_history.assert_called_once_with("NVDA", days=30)


if __name__ == "__main__":
    unittest.main()
