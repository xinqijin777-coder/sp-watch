import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import sp_watch_ci as w


class HealthTest(unittest.TestCase):
    def test_denial_stops_requests_and_preserves_cooldown(self):
        session = Mock()
        session.get.return_value = Mock(
            status_code=403, text="Attention Required private body",
            headers={"Content-Type": "text/html", "CF-Ray": "private-id", "Retry-After": "36000"},
            url=w.BASE + w.BRANDS[0][1],
        )
        with tempfile.TemporaryDirectory() as folder:
            summary = Path(folder) / "summary.md"
            with (patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}),
                  patch.object(w, "STATE_FILE", str(Path(folder) / "state.json")),
                  patch.object(w, "new_session", return_value=session),
                  patch.object(w, "log") as logs,
                  patch.object(w, "wecom_send", return_value=True) as send):
                start = int(w.time.time())
                w.run_once()
                self.assertGreaterEqual(w.load_state()["resume_after"], start + 36000)
                w.run_once()
                session.get.assert_called_once()
                send.assert_called_once()
                text = summary.read_text(encoding="utf-8")
                self.assertIn("blocked HTTP 403", text)
                self.assertIn("冷却中，未查询库存", text)
                self.assertNotIn("private", text + str(logs.call_args_list) + str(send.call_args))

    @patch.object(w, 'wecom_send', return_value=True)
    def test_fault_and_recovery(self, send):
        s = {}
        self.assertFalse(w.notify_health(s, []))
        self.assertTrue(w.notify_health(s, ['blocked HTTP 403']))
        self.assertFalse(w.notify_health(s, ['parse']))
        self.assertTrue(w.notify_health(s, []))
        self.assertFalse(w.notify_health(s, []))
        self.assertEqual(send.call_count, 2)
        self.assertIn('403', send.call_args_list[0].args[0])
        self.assertIn('已恢复', send.call_args.args[0])

    @patch.object(w, 'wecom_send', side_effect=[False, True, False, True])
    def test_retry(self, send):
        s = {}
        for errors in (['parse'], []):
            self.assertTrue(w.notify_health(s, errors))
            self.assertFalse(w.notify_health(s, errors))
            s['health_retry']['after'] = 0
            self.assertTrue(w.notify_health(s, errors))
        self.assertEqual(s, {})

    @patch.object(w, 'new_session')
    @patch.object(w, 'wecom_send', return_value=True)
    def test_existing_pause(self, send, session):
        s = {'resume_after': int(w.time.time()) + 86400}
        with patch.object(w, 'load_state', return_value=s), patch.object(w, 'save_state') as save:
            w.run_once(dry=True)
            send.assert_not_called()
            w.run_once()
            s['health_alert']['sent'] -= 22000
            w.run_once()
            save.assert_called_once()
            send.assert_called_once()
            session.assert_not_called()
            self.assertIn('冷却截止', send.call_args.args[0])
