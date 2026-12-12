import unittest
from unittest.mock import Mock
from src.analysis.signals import check_kline_three_steps, get_strong_buy_signals


def _make_passing_prices(vol_key: str = "volume"):
    """Build 21 bars that pass all three K-line conditions."""
    prices = []
    for day in range(21):
        if day < 16:
            close, vol = 100.0, 1000
        elif day < 20:
            close, vol = 100.0, 100
        else:
            close, vol = 102.0, 1600
        prices.append({"date": f"2026-01-{day + 1:02d}", "close": close, vol_key: vol})
    return prices


class TestSignals(unittest.TestCase):

    def test_check_kline_three_steps_all_passed(self):
        state = Mock()
        state.get_stock_data.return_value = {"prices": _make_passing_prices()}

        result = check_kline_three_steps("2330", state_manager=state)

        self.assertEqual(
            result,
            {
                "vol_dry_up": True,
                "bottoming_out": True,
                "breakout": True,
                "all_passed": True,
            },
        )

    def test_check_kline_vol_dry_up_fails(self):
        prices = _make_passing_prices()
        for day in range(16, 20):
            prices[day]["volume"] = 900

        state = Mock()
        state.get_stock_data.return_value = {"prices": prices}

        result = check_kline_three_steps("2330", state_manager=state)

        self.assertEqual(
            result,
            {
                "vol_dry_up": False,
                "bottoming_out": True,
                "breakout": True,
                "all_passed": False,
            },
        )

    def test_check_kline_bottoming_out_fails(self):
        prices = _make_passing_prices()
        prices[18]["close"] = 95.0

        state = Mock()
        state.get_stock_data.return_value = {"prices": prices}

        result = check_kline_three_steps("2330", state_manager=state)

        self.assertEqual(
            result,
            {
                "vol_dry_up": True,
                "bottoming_out": False,
                "breakout": True,
                "all_passed": False,
            },
        )

    def test_check_kline_breakout_fails_on_price(self):
        prices = _make_passing_prices()
        prices[20]["close"] = 100.0

        state = Mock()
        state.get_stock_data.return_value = {"prices": prices}

        result = check_kline_three_steps("2330", state_manager=state)

        self.assertEqual(
            result,
            {
                "vol_dry_up": True,
                "bottoming_out": True,
                "breakout": False,
                "all_passed": False,
            },
        )

    def test_check_kline_breakout_fails_on_volume(self):
        prices = _make_passing_prices()
        prices[20]["volume"] = 1200

        state = Mock()
        state.get_stock_data.return_value = {"prices": prices}

        result = check_kline_three_steps("2330", state_manager=state)

        self.assertEqual(
            result,
            {
                "vol_dry_up": True,
                "bottoming_out": True,
                "breakout": False,
                "all_passed": False,
            },
        )

    def test_check_kline_volume_column_variants(self):
        for vol_key in ("Trading_Volume", "vol"):
            with self.subTest(vol_key=vol_key):
                state = Mock()
                state.get_stock_data.return_value = {"prices": _make_passing_prices(vol_key=vol_key)}

                result = check_kline_three_steps("2330", state_manager=state)

                self.assertIsNotNone(result)
                self.assertTrue(result["all_passed"])

    def test_check_kline_returns_none_for_fewer_than_21_bars(self):
        state = Mock()
        state.get_stock_data.return_value = {"prices": _make_passing_prices()[:20]}

        self.assertIsNone(check_kline_three_steps("2330", state_manager=state))

    def test_check_kline_returns_none_for_missing_or_malformed_data(self):
        cases = [
            None,
            {},
            {"prices": []},
            {"prices": [{"close": 100.0} for _ in range(21)]},
            {"prices": [{"volume": 1000} for _ in range(21)]},
            {
                "prices": [
                    {"close": "N/A" if i == 0 else 100.0, "volume": 1000}
                    for i in range(21)
                ]
            },
        ]
        for stock_data in cases:
            with self.subTest(stock_data=stock_data):
                state = Mock()
                state.get_stock_data.return_value = stock_data
                self.assertIsNone(check_kline_three_steps("2330", state_manager=state))

    def test_get_strong_buy_signals_filters_and_sorts_descending(self):
        passing_prices = _make_passing_prices()
        failing_prices = _make_passing_prices()
        failing_prices[20]["close"] = 100.0

        stock_map = {
            "2330": {"prices": passing_prices},
            "2317": {"prices": passing_prices},
            "2454": {"prices": failing_prices},
            "3008": {"prices": passing_prices},
            "2881": {"prices": passing_prices},
        }
        state = Mock()
        state.get_ranks.return_value = {
            "data": [
                {"ticker": "2317", "name": "Hon Hai", "final_score": 0.95, "entry_signal": "🟢 回調買入區"},
                {"ticker": "2454", "name": "MediaTek", "final_score": 0.99, "entry_signal": "🟢 回調買入區"},
                {"ticker": "3008", "name": "Largan", "final_score": 0.94, "entry_signal": "🟢 回調買入區"},
                {"ticker": "2881", "name": "Fubon", "final_score": 0.98, "entry_signal": "🟡 過熱-待回調"},
                {"ticker": "2330", "final_score": 0.97, "entry_signal": "🟢 回調買入區"},
            ]
        }
        state.get_stock_data.side_effect = lambda ticker: stock_map.get(ticker)

        signals = get_strong_buy_signals(state_manager=state)

        self.assertEqual(
            signals,
            [
                {"name": "2330", "ticker": "2330", "score": 0.97},
                {"name": "Hon Hai", "ticker": "2317", "score": 0.95},
            ],
        )


if __name__ == "__main__":
    unittest.main()
