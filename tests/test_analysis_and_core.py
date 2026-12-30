import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import pandas as pd
import numpy as np
from src.core.orchestrator import Orchestrator
from src.core.scoring_strategy import calculate_quality_score
from src.analysis.intraday import check_kline_status_from_df, run_intraday_monitoring
from src.analysis.ranker import (
    calculate_momentum_score,
    calculate_trend_score,
    calculate_entry_signal,
)
from src.providers.factory import DataProviderFactory
from src.providers.yahoo_adapter import TickerNotFoundError
from src.state.state_manager import StateManager

class TestAnalysisAndCore(unittest.TestCase):

    def test_calculate_quality_score(self):
        pl = {'revenue': 1000000, 'net_income': 200000}
        bs = {'total_assets': 2000000, 'total_liabilities': 500000}
        score = calculate_quality_score(pl, bs)
        self.assertGreater(score, 0.0)
        self.assertLessEqual(score, 1.0)

    def test_momentum_and_trend(self):
        # 300 days of price data
        dates = pd.date_range(end='2026-10-14', periods=300)
        prices = np.linspace(100, 200, 300)
        df_prices = pd.DataFrame({'date': dates, 'close': prices})

        m_score = calculate_momentum_score(200.0, prices)
        self.assertGreater(m_score, 0.0)

        t_score, is_strict = calculate_trend_score(df_prices)
        self.assertGreater(t_score, 0.0)

        signal = calculate_entry_signal(df_prices)
        self.assertIn(signal, ["🟢 回調買入區", "🟡 過熱-待回調", "🔴 趨勢偏弱", "⚪ 中立/觀察", "數據不足"])

    def test_factory_initialization(self):
        factory = DataProviderFactory()
        self.assertIsNotNone(factory.twse)
        self.assertIsNotNone(factory.finmind)
        self.assertIsNotNone(factory.yahoo)

    def test_intraday_uses_local_prices_when_ticker_is_missing(self):
        state = Mock()
        state.get_ranks.return_value = {
            'data': [{'ticker': '2330', 'name': 'TSMC', 'final_score': 0.9, 't_score': 1.0}]
        }
        state.get_stock_data.return_value = {
            'prices': [
                {'date': str(day), 'close': 100, 'volume': 100 if day < 16 else 50}
                for day in range(21)
            ]
        }
        factory = Mock()
        factory.fetch_price_history.side_effect = TickerNotFoundError('2330')

        with TemporaryDirectory() as temp_dir:
            with patch('src.analysis.intraday.SIGNAL_CACHE_FILE', f'{temp_dir}/signals.json'):
                alerts = run_intraday_monitoring(state, factory)

        saved_report = state.save_ranks.call_args.args[0]
        self.assertEqual(saved_report['data'][0]['kline_status'], 'ACCUMULATING')
        self.assertEqual(len(alerts), 1)

    def test_intraday_scans_top_30_candidates(self):
        state = Mock()
        stocks = [
            {'ticker': str(1000 + i), 'name': f'Stock{i}', 'final_score': float(i)}
            for i in range(40)
        ]
        state.get_ranks.return_value = {'data': stocks}
        state.get_stock_data.return_value = {'prices': []}
        factory = Mock()
        factory.fetch_price_history.return_value = []

        with TemporaryDirectory() as temp_dir:
            with patch('src.analysis.intraday.SIGNAL_CACHE_FILE', f'{temp_dir}/signals.json'):
                run_intraday_monitoring(state, factory)

        self.assertEqual(factory.fetch_price_history.call_count, 30)

    def test_check_kline_status_from_df_missing_columns_or_non_numeric(self):
        missing_close = pd.DataFrame({'volume': [100] * 25})
        self.assertEqual(check_kline_status_from_df(missing_close), "NO_SIGNAL")

        missing_volume = pd.DataFrame({'close': [100.0] * 25})
        self.assertEqual(check_kline_status_from_df(missing_volume), "NO_SIGNAL")

        non_numeric = pd.DataFrame({
            'close': ['bad'] * 5 + [100.0] * 16,
            'volume': [100] * 21,
        })
        self.assertEqual(check_kline_status_from_df(non_numeric), "NO_SIGNAL")

    def test_intraday_skips_save_ranks_when_empty(self):
        state = Mock()
        state.get_ranks.return_value = {'data': []}
        factory = Mock()

        with TemporaryDirectory() as temp_dir:
            with patch('src.analysis.intraday.SIGNAL_CACHE_FILE', f'{temp_dir}/signals.json'):
                alerts = run_intraday_monitoring(state, factory)

        self.assertEqual(alerts, [])
        state.save_ranks.assert_not_called()

    def test_state_manager_save_json_atomic_preserves_original_on_error(self):
        with TemporaryDirectory() as temp_dir:
            state = StateManager(data_dir=temp_dir)
            original = {"ticker": "2330", "price": 1000}
            state.save_stock_data("2330", original)

            def fail_mid_write(_data, fp, **_kwargs):
                fp.write('{"partial":')
                raise OSError("simulated write failure")

            with patch("src.state.state_manager.json.dump", side_effect=fail_mid_write):
                state.save_stock_data("2330", {"ticker": "2330", "price": 9999})

            self.assertEqual(state.get_stock_data("2330"), original)
            self.assertFalse(os.path.exists(os.path.join(temp_dir, "2330.json.tmp")))

            updated = {"ticker": "2330", "price": 1050}
            state.save_stock_data("2330", updated)
            self.assertEqual(state.get_stock_data("2330"), updated)

if __name__ == "__main__":
    unittest.main()
