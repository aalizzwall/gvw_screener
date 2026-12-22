import unittest
from unittest.mock import MagicMock, patch

import requests

from src.reporting.telegram_notifier import send_telegram_message


class TestTelegramNotifier(unittest.TestCase):
    def test_missing_credentials_returns_false(self):
        with (
            patch("src.reporting.telegram_notifier.TELEGRAM_BOT_TOKEN", ""),
            patch("src.reporting.telegram_notifier.TELEGRAM_HOME_CHANNEL", ""),
            patch("src.reporting.telegram_notifier.requests.post") as mock_post,
        ):
            self.assertFalse(send_telegram_message("hello"))
            mock_post.assert_not_called()

    def test_short_message_sends_single_request_with_reply_markup(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        markup = {"inline_keyboard": [[{"text": "OK", "callback_data": "ok"}]]}

        with patch("src.reporting.telegram_notifier.requests.post", return_value=mock_resp) as mock_post:
            result = send_telegram_message(
                "short message",
                bot_token="123456:SECRET_TOKEN",
                chat_id="999",
                reply_markup=markup,
            )

        self.assertTrue(result)
        mock_post.assert_called_once()
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["chat_id"], "999")
        self.assertEqual(payload["text"], "short message")
        self.assertEqual(payload["reply_markup"], markup)

    def test_long_message_chunks_and_attaches_reply_markup_only_to_final_chunk(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        long_text = "A" * 3800 + "B" * 3800 + "C" * 500  # 8100 chars -> 3 chunks
        markup = {"inline_keyboard": [[{"text": "Done", "callback_data": "done"}]]}

        with patch("src.reporting.telegram_notifier.requests.post", return_value=mock_resp) as mock_post:
            result = send_telegram_message(
                long_text,
                bot_token="123456:SECRET_TOKEN",
                chat_id="999",
                reply_markup=markup,
            )

        self.assertTrue(result)
        self.assertEqual(mock_post.call_count, 3)

        calls = mock_post.call_args_list
        self.assertEqual(calls[0].kwargs["json"]["text"], "A" * 3800)
        self.assertNotIn("reply_markup", calls[0].kwargs["json"])

        self.assertEqual(calls[1].kwargs["json"]["text"], "B" * 3800)
        self.assertNotIn("reply_markup", calls[1].kwargs["json"])

        self.assertEqual(calls[2].kwargs["json"]["text"], "C" * 500)
        self.assertEqual(calls[2].kwargs["json"]["reply_markup"], markup)

    def test_http_error_redacts_bot_token_in_logs(self):
        token = "123456789:ABCdef_SecretToken-XYZ"
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = requests.HTTPError(
            f"400 Client Error: Bad Request for url: https://api.telegram.org/bot{token}/sendMessage"
        )

        with (
            patch("src.reporting.telegram_notifier.requests.post", return_value=mock_resp),
            self.assertLogs("src.reporting.telegram_notifier", level="ERROR") as log_ctx,
        ):
            result = send_telegram_message("hello", bot_token=token, chat_id="999")

        self.assertFalse(result)
        joined = "\n".join(log_ctx.output)
        self.assertNotIn(token, joined)
        self.assertIn("[REDACTED]", joined)

    def test_request_exception_redacts_bot_token_in_logs(self):
        token = "custom-non-numeric-secret-token"
        err = requests.ConnectionError(
            f"HTTPSConnectionPool(host='api.telegram.org', port=443): Failed to reach https://api.telegram.org/bot{token}/sendMessage"
        )

        with (
            patch("src.reporting.telegram_notifier.requests.post", side_effect=err),
            self.assertLogs("src.reporting.telegram_notifier", level="ERROR") as log_ctx,
        ):
            result = send_telegram_message("hello", bot_token=token, chat_id="999")

        self.assertFalse(result)
        joined = "\n".join(log_ctx.output)
        self.assertNotIn(token, joined)
        self.assertIn("[REDACTED]", joined)


if __name__ == "__main__":
    unittest.main()
