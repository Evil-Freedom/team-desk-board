# -*- coding: utf-8 -*-
"""个人考勤事件核验：时间轴、幂等、隔离、不影响既有链路。

全部用 Mock，不发起任何真实飞书请求，也不伪造真实考勤数据。
"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import attendance, config, db, verify  # noqa: E402

T0 = 1795650000        # 固定的「打卡瞬间」，方便精确推时间轴
DAY = "2026-11-26"


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._db, self._cfg = db.PATH, config.PATH
        db.PATH = os.path.join(self.tmp, "board.db")
        config.PATH = os.path.join(self.tmp, "config.json")
        db.init()
        with open(config.PATH, "w", encoding="utf-8") as f:
            json.dump({"department": "运营部"}, f, ensure_ascii=False)

        # mock 两处外部副作用：单人采集 与 回调 mailer
        self._fetch = attendance.fetch_one
        self._cb = verify._callback
        self.fetched = []
        self.called = []
        self.next_rec = None
        self.next_err = ""

        def fake_fetch(open_id, day=None, run_id=""):
            self.fetched.append((open_id, day))
            return self.next_rec, self.next_err

        attendance.fetch_one = fake_fetch

        # 模拟「回调成功」：记一笔并写 notified_at（真实实现成功时也会写），
        # 否则同一轮 tick 的补发重试会把同一条事件再调一次。
        def fake_cb(row, rec, **kw):
            self.called.append(row["event_id"])
            verify._mark(row["event_id"], notified_at=int(time.time()), notify_next_at=None)
            return True

        self._orig_cb = verify._callback
        verify._callback = fake_cb

    def tearDown(self):
        db.PATH, config.PATH = self._db, self._cfg
        attendance.fetch_one = self._fetch
        verify._callback = self._cb

    # ---------------------------------------------------------------- 工具
    def _eq(self, device="dev1", open_id="ou_a", day=DAY, event="ev1", now=T0):
        return verify.enqueue(device, open_id, day, event, now=now)

    def _rows(self):
        with db.session() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM attendance_verifications ORDER BY event_id")]

    # ---------------------------------------------------------------- 用例
    def test_first_check_confirms(self):
        """1. 正常打卡，第一次核验就命中。"""
        self._eq()
        self.next_rec = {"employee_no": "E1", "check_in_record_id": "rec-1",
                         "check_in_time": T0 + 30}
        stat = verify.tick(now=T0 + verify.FIRST_DELAY_S + 1)
        self.assertEqual(1, stat["confirmed"])
        row = self._rows()[0]
        self.assertEqual("CONFIRMED", row["result"])
        self.assertEqual("rec-1", row["evidence_ref"])
        self.assertEqual(["ev1"], self.called)          # 只回调一次
        self.assertEqual(1, len(self.fetched))          # 只查一次

    def test_second_check_confirms(self):
        """2. 首次无记录，第二次命中。"""
        self._eq()
        # 第一次：查不到
        verify.tick(now=T0 + verify.FIRST_DELAY_S + 1)
        self.assertEqual("PENDING", self._rows()[0]["result"])
        self.assertEqual(1, self._rows()[0]["attempt"])
        # 第二次：命中
        self.next_rec = {"employee_no": "E1", "check_in_record_id": "rec-2",
                         "check_in_time": T0 + 120}
        stat = verify.tick(now=T0 + verify.SECOND_DELAY_S + 1)
        self.assertEqual(1, stat["confirmed"])
        self.assertEqual("CONFIRMED", self._rows()[0]["result"])
        self.assertEqual(2, len(self.fetched))

    def test_two_misses_become_unknown(self):
        """3. 两次都没记录 → UNKNOWN，且不会变成缺勤。"""
        self._eq()
        verify.tick(now=T0 + verify.FIRST_DELAY_S + 1)
        stat = verify.tick(now=T0 + verify.SECOND_DELAY_S + 1)
        self.assertEqual(1, stat["unknown"])
        self.assertEqual("UNKNOWN", self._rows()[0]["result"])
        self.assertEqual([], self.called)
        self.assertEqual(2, len(self.fetched))           # 上限两次

    def test_launch_without_checkin_is_unknown_not_success(self):
        """4. 只启动飞书没打卡：库里没有记录，绝不能判成功。"""
        self._eq()
        verify.tick(now=T0 + verify.FIRST_DELAY_S + 1)
        verify.tick(now=T0 + verify.SECOND_DELAY_S + 1)
        self.assertNotEqual("CONFIRMED", self._rows()[0]["result"])
        self.assertEqual([], self.called)

    def test_network_error_keeps_pending_then_unknown(self):
        """5. 网络异常：本次不算命中，但也不会误判成功。"""
        self._eq()
        self.next_err = "timeout"
        verify.tick(now=T0 + verify.FIRST_DELAY_S + 1)
        self.assertEqual("PENDING", self._rows()[0]["result"])
        self.next_err = ""
        stat = verify.tick(now=T0 + verify.SECOND_DELAY_S + 1)
        self.assertEqual(1, stat["unknown"])
        self.assertEqual([], self.called)

    def test_oauth_invalid_reports_error(self):
        """6. OAuth 失效：错误记进统计，不写 CONFIRMED。"""
        self._eq()
        self.next_err = "token: refresh failed"
        stat = verify.tick(now=T0 + verify.FIRST_DELAY_S + 1)
        self.assertTrue(any("refresh failed" in e for e in stat["errors"]))
        self.assertNotEqual("CONFIRMED", self._rows()[0]["result"])

    def test_duplicate_event_is_ignored(self):
        """7. 同一事件重复上报：只有第一条入队。"""
        a = self._eq(event="ev-dup")
        b = self._eq(event="ev-dup")
        self.assertTrue(a["created"])
        self.assertFalse(b["created"])
        self.assertEqual(1, len(self._rows()))

    def test_pending_survives_restart(self):
        """8. 服务重启后 PENDING 行仍在，下一轮 tick 能捡起。"""
        self._eq()
        # 模拟「进程重启」：不调用 start()，直接再 tick
        self.next_rec = {"employee_no": "E1", "check_in_record_id": "rec-9",
                         "check_in_time": T0 + 40}
        stat = verify.tick(now=T0 + verify.FIRST_DELAY_S + 5)
        self.assertEqual(1, stat["confirmed"])
        self.assertEqual("CONFIRMED", self._rows()[0]["result"])

    def test_cross_day_events_isolated(self):
        """9. 跨日事件互不影响：按各自 business_date 查。"""
        self._eq(event="ev-d1", day="2026-11-25", now=T0)
        self._eq(event="ev-d2", day="2026-11-26", now=T0)
        self.next_rec = {"employee_no": "E1", "check_in_record_id": "r", "check_in_time": T0}
        verify.tick(now=T0 + verify.FIRST_DELAY_S + 1)
        days = {d for _o, d in self.fetched}
        self.assertEqual({"2026-11-25", "2026-11-26"}, days)

    def test_multi_user_isolated(self):
        """10. 多用户数据隔离：每人只查自己的 open_id。"""
        self._eq(event="ev-a", open_id="ou_a")
        self._eq(event="ev-b", open_id="ou_b")
        self.next_rec = {"employee_no": "E1", "check_in_record_id": "r", "check_in_time": T0}
        verify.tick(now=T0 + verify.FIRST_DELAY_S + 1)
        self.assertEqual({"ou_a", "ou_b"}, {o for o, _d in self.fetched})

    def test_confirmed_never_queried_again(self):
        """11. 已 CONFIRMED 的事件不会再进队列。"""
        self._eq()
        self.next_rec = {"employee_no": "E1", "check_in_record_id": "r", "check_in_time": T0}
        verify.tick(now=T0 + verify.FIRST_DELAY_S + 1)
        before = len(self.fetched)
        verify.tick(now=T0 + verify.SECOND_DELAY_S + 1)
        verify.tick(now=T0 + verify.GIVE_UP_S + 100)
        self.assertEqual(before, len(self.fetched))     # 没有新增查询

    def test_give_up_marks_unknown_without_query(self):
        """超窗口直接定性，不再发请求。"""
        self._eq()
        stat = verify.tick(now=T0 + verify.GIVE_UP_S + 1)
        self.assertEqual(1, stat["unknown"])
        self.assertEqual(0, len(self.fetched))

    def test_summary_does_not_treat_unknown_as_absent(self):
        """UNKNOWN 只能单独计数，不能并入缺勤。"""
        self._eq()
        verify.tick(now=T0 + verify.GIVE_UP_S + 1)
        s = verify.summary(DAY)
        self.assertEqual(1, s["unknown"])
        self.assertEqual(0, s["confirmed"])
        self.assertNotIn("absent", s)

    def test_digest_unaffected(self):
        """12. 晨间日报不受核验模块影响。"""
        from app import card, digest
        with db.session() as conn:
            conn.execute("INSERT INTO members (open_id,name,department,status) "
                         "VALUES ('ou_a','张三','运营部','normal')")
            conn.execute("""INSERT INTO morning_runs
                (business_date, run_id, attendance_sync_status, digest_status, completed_at)
                VALUES (?,?,?,?,?)""", (attendance.today(), "r1", "ok", "pending", 1))
        c = card.build()
        self.assertEqual("2.0", c["schema"])
        self.assertIn("应到", json.dumps(c, ensure_ascii=False))
        r = digest.send_once()
        self.assertIn("ok", r)


    # ---------------------------------------------------- 审查修复回归
    def test_due_not_blocked_by_waiting_rows(self):
        """#1：25 条处于二次等待（attempt=1, age<180）的行不能占满 LIMIT 把新事件饿死。"""
        for i in range(25):
            self._eq(event=f"w{i:02d}", now=T0)
        with db.session() as conn:
            conn.execute("UPDATE attendance_verifications SET attempt=1 WHERE event_id LIKE ?",
                         ("w%",))
        # 用另一台设备：同设备当天 25 条已超 ENQUEUE_DAILY_CAP，新事件会被上限拦掉
        self._eq(event="fresh", now=T0 + 90, device="dev2")   # 到期 T0+165
        due = verify._due(T0 + 170)
        self.assertEqual(["fresh"], [r["event_id"] for r in due])

    def test_callback_retry_with_backoff(self):
        """#2：确认后回调失败 → 按 30/120/300 退避重试，最多 3 次。"""
        verify._callback = self._orig_cb           # 用真实实现测失败路径
        with open(config.PATH, "w", encoding="utf-8") as f:
            json.dump({"department": "运营部",
                       "quicklaunch": {"mailer_url": "http://127.0.0.1:9",
                                       "ingest_token": "tok"}}, f, ensure_ascii=False)
        day = attendance.today()
        self._eq(day=day)
        self.next_rec = {"employee_no": "E1", "check_in_record_id": "r",
                         "check_in_time": T0}
        t = T0 + verify.FIRST_DELAY_S + 1
        verify.tick(now=t)
        row = self._rows()[0]
        self.assertEqual("CONFIRMED", row["result"])
        self.assertEqual(1, row["notify_attempt"])
        self.assertIsNone(row["notified_at"])

        verify.tick(now=t + 1)                     # 退避中，不应重试
        self.assertEqual(1, self._rows()[0]["notify_attempt"])
        verify.tick(now=t + 31)                    # 第 2 次
        self.assertEqual(2, self._rows()[0]["notify_attempt"])
        verify.tick(now=t + 31 + 121)              # 第 3 次（到上限）
        self.assertEqual(3, self._rows()[0]["notify_attempt"])
        verify.tick(now=t + 31 + 121 + 5000)       # 放弃后不再增加
        self.assertEqual(3, self._rows()[0]["notify_attempt"])

    def test_enqueue_daily_cap(self):
        """#3：同设备同天入队上限 6 条；已存在的同一事件重复提交不被误标 throttled。"""
        for i in range(verify.ENQUEUE_DAILY_CAP):
            r = self._eq(event=f"cap{i}", now=T0 + i)
            self.assertTrue(r["created"])
        over = self._eq(event="cap-over", now=T0 + 100)
        self.assertFalse(over["created"])
        self.assertTrue(over.get("throttled"))
        dup = self._eq(event="cap0", now=T0 + 200)
        self.assertFalse(dup["created"])
        self.assertFalse(dup.get("throttled"))


if __name__ == "__main__":
    unittest.main()
