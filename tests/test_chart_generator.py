import builtins
import unittest
from unittest.mock import patch

import matplotlib.pyplot as plt

from src.reporting.chart_generator import render_trade_chart


def _make_bars(count: int):
    bars = []
    for i in range(count):
        base = 100.0 + (i % 5)
        bars.append({
            "date": f"2026-10-{i + 1:02d}",
            "open": base,
            "high": base + 2.0,
            "low": base - 1.5,
            "close": base + 1.0,
            "volume": 1000 + i * 10,
        })
    return bars


class TestChartGenerator(unittest.TestCase):
    def test_render_trade_chart_returns_png_bytes_and_closes_figure(self):
        before_figs = set(plt.get_fignums())
        png = render_trade_chart("2330", "台積電", _make_bars(30), market="TWSE")
        self.assertIsNotNone(png)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(set(plt.get_fignums()), before_figs)

    def test_render_trade_chart_returns_none_when_insufficient_bars_or_no_plan(self):
        self.assertIsNone(render_trade_chart("2330", "台積電", _make_bars(1)))
        self.assertIsNone(render_trade_chart("2330", "台積電", [], plan=None))

    def test_render_trade_chart_returns_none_when_matplotlib_missing(self):
        bars = _make_bars(20)
        plan = {
            "box_low": 98.0,
            "box_high": 106.0,
            "entry": 103.0,
            "stop_loss": 97.0,
            "target_1": 110.0,
            "target_2": 115.0,
            "annotations": [],
        }
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "matplotlib" or name.startswith("matplotlib."):
                raise ImportError("No module named 'matplotlib'")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            self.assertIsNone(render_trade_chart("2330", "台積電", bars, plan=plan))


if __name__ == "__main__":
    unittest.main()
