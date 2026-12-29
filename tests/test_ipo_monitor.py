import os
import tempfile
import unittest
from unittest.mock import patch

from src.analysis import ipo_monitor

CASES = {"allType": [
    {"data": ["7889", "騰勢", "初上櫃"]},
    {"data": ["45403", "全球傳動三", "有擔保可轉換公司債"]},
    {"data": ["2414", "精技", "上市增資"]},
]}
DETAIL = {"allType": [{
    "allData": [{
        "type": "申購",
        "fields": ["申購期間（起迄）", "抽籤日期", "實際承銷張數", "承銷價（元）", "申購張數"],
        "data": ["2026-11-19-2026-11-23", "2026-11-25", "451", "50.88", "451"],
    }],
    "typeExplanation3": "初上櫃",
}]}


def fake_post(endpoint, body):
    if endpoint == "IpoQueryCase":
        return CASES
    if endpoint == "IpoQueryFast":
        return DETAIL if body.get("stockNo") == "7889" else {}
    raise AssertionError(endpoint)


class IpoAlertTests(unittest.TestCase):
    def test_only_new_ipo_broadcast_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ipo_alerted.json")
            with patch.object(ipo_monitor, "_post", fake_post):
                first = ipo_monitor.fetch_ipo_alerts(store_path=path)
                second = ipo_monitor.fetch_ipo_alerts(store_path=path)
            self.assertEqual(len(first), 1)
            msg = first[0]["message"]
            self.assertIn("7889", msg)
            self.assertIn("截止 2026-11-23", msg)
            self.assertIn("50.88", msg)
            self.assertEqual(second, [])

    def test_null_kind_row_does_not_abort_subsequent_cases(self):
        cases_with_null = {"allType": [
            {"data": ["9999", "測試", None]},
            {"data": ["7889", "騰勢", "初上櫃"]},
        ]}

        def fake_post_with_null(endpoint, body):
            if endpoint == "IpoQueryCase":
                return cases_with_null
            return fake_post(endpoint, body)

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ipo_alerted.json")
            with patch.object(ipo_monitor, "_post", fake_post_with_null):
                alerts = ipo_monitor.fetch_ipo_alerts(store_path=path)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["ticker"], "7889")

    def test_atomic_persistence_creates_parent_and_preserves_existing_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nested", "ipo_alerted.json")
            with patch.object(ipo_monitor, "_post", fake_post), \
                 patch.object(ipo_monitor.os, "replace", wraps=os.replace) as mock_replace:
                alerts = ipo_monitor.fetch_ipo_alerts(store_path=path)
            self.assertEqual(len(alerts), 1)
            self.assertTrue(os.path.exists(path))
            self.assertFalse(os.path.exists(f"{path}.tmp"))
            mock_replace.assert_called_once_with(f"{path}.tmp", path)

            # Simulate failure during os.replace; existing file must remain intact.
            with open(path, "w", encoding="utf-8") as f:
                f.write('["ipo_1234"]')
            with patch.object(ipo_monitor, "_post", fake_post), \
                 patch.object(ipo_monitor.os, "replace", side_effect=OSError("disk full")):
                ipo_monitor.fetch_ipo_alerts(store_path=path)
            with open(path, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), '["ipo_1234"]')


if __name__ == "__main__":
    unittest.main()
