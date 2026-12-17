# -*- coding: utf-8 -*-
"""个人考勤事件核验：打卡事件 → 延迟读取 → 幂等落库 → 回调通知。

为什么必须有这个模块：
    晨间统采只在 08:50 跑一轮（带 0/5/15 分钟重试）。08:53 之后才打卡的人，
    当天本地库永远不会有记录，QuickLaunch 只能报「待确认」。这不是「多轮询几次」
    能解决的——多查也不会让一条还没产生的飞书记录提前出现。唯一有效的时机是
    「打卡真的发生之后」，且只针对这一个人重查一次。

时间轴（单次打卡事件）：
    trigger + 75s   第一次查（给飞书考勤落库留出延迟）
    未命中 → trigger + 180s  第二次查（补一次，不无限重试）
    仍未命中 → trigger + 300s 判 UNKNOWN 并停止

与晨间统采的关系：
    统采负责「给日报供数」，本模块只补「统采之后才打卡」的缺口。
    两者写同一张 attendance_records，靠 (date, employee_no) 主键天然去重
    （attendance._upsert 用 ON CONFLICT DO UPDATE）。
"""
import json
import time
import urllib.error
import urllib.request
from datetime import datetime

from . import attendance, config, db

FIRST_DELAY_S = 75       # 首次核验延迟：飞书考勤落库通常要几十秒
SECOND_DELAY_S = 180     # 第二次（也是最后一次）核验
GIVE_UP_S = 300          # 超过这个时间仍未命中，判 UNKNOWN 并停手
MAX_ATTEMPT = 2          # 单个事件最多 2 次 API 调用，与验收标准一致
BATCH = 20               # 单轮最多处理 20 条，避免 tick 卡住调度线程
ENQUEUE_DAILY_CAP = 6    # 同设备同天最多入队 6 条（正常 1 条，重复提醒的兜底上限）
NOTIFY_MAX_TRY = 3       # 回调 mailer 最多试 3 次
NOTIFY_BACKOFF = (30, 120, 300)   # 第 1/2/3 次失败后的重试间隔（秒）

PENDING = "PENDING"
CONFIRMED = "CONFIRMED"
UNKNOWN = "UNKNOWN"


# ------------------------------------------------------------------ 入队
def enqueue(device_id, open_id, business_date=None, event_id=None, now=None):
    """登记一次待核验事件。event_id 是唯一约束，重复上报只会有第一条生效。"""
    now = int(now or time.time())
    day = business_date or attendance.today(datetime.fromtimestamp(now))
    eid = str(event_id or f"{device_id}-{day}-{now}")

    with db.session() as conn:
        # 幂等优先：同一 event_id 已经登记过，直接返回，不走每日上限判断
        # （否则当天入队满额后，重复上报的同一事件会被误标成 throttled）。
        if conn.execute("SELECT 1 FROM attendance_verifications WHERE event_id=?",
                        (eid,)).fetchone():
            return {"ok": True, "event_id": eid, "business_date": day, "created": False}
        # 每日上限：防止重复提醒每次都造新事件、每 30 分钟再查一次考勤 API
        n = conn.execute(
            "SELECT COUNT(*) c FROM attendance_verifications "
            "WHERE device_id=? AND business_date=?", (device_id, day)).fetchone()["c"]
        if n >= ENQUEUE_DAILY_CAP:
            db.log(False, "verify",
                   f"每日入队上限 {ENQUEUE_DAILY_CAP} 已达 {day} device={device_id[:8]}")
            return {"ok": True, "event_id": eid, "business_date": day,
                    "created": False, "throttled": True}
        cur = conn.execute(
            "INSERT OR IGNORE INTO attendance_verifications "
            "(event_id, device_id, open_id, business_date, trigger_time, attempt, "
            " result, updated_at) VALUES (?,?,?,?,?,0,?,?)",
            (eid, device_id, open_id, day, now, PENDING, now))
        created = cur.rowcount == 1
    if created:
        db.log(True, "verify", f"新增加核验 {day} device={device_id[:8]} event={eid[:24]}")
    return {"ok": True, "event_id": eid, "business_date": day, "created": created}


# ------------------------------------------------------------------ 调度
def _due(now):
    """取出「到期」的 PENDING 行。

    到期条件按 attempt 分流，必须写进 SQL：
        首查 attempt=0 → trigger + 75s 到期；
        两次 attempt>=1 → trigger + 180s 到期。
    以前只在 Python 里 continue 等二次间隔，等待中的行仍会被 SQL 取出来，
    每次 tick 都占 LIMIT 名额 —— 积压 20 条就会把真正到期的新事件饿死。
    """
    with db.session() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM attendance_verifications "
            "WHERE result=? AND ("
            "  (attempt = 0 AND trigger_time + ? <= ?) OR "
            "  (attempt >= 1 AND trigger_time + ? <= ?)"
            ") ORDER BY trigger_time LIMIT ?",
            (PENDING, FIRST_DELAY_S, now, SECOND_DELAY_S, now, BATCH))]


def _mark(event_id, now=None, **fields):
    if not fields:
        return
    fields["updated_at"] = int(now if now is not None else time.time())
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.session() as conn:
        conn.execute(f"UPDATE attendance_verifications SET {cols} WHERE event_id=?",
                     list(fields.values()) + [event_id])


def _due_notify(now):
    """CONFIRMED 但回调还没成功送达 mailer 的行（失败按退避重试）。"""
    with db.session() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM attendance_verifications "
            "WHERE result=? AND notified_at IS NULL "
            "  AND COALESCE(notify_attempt,0) < ? "
            "  AND COALESCE(notify_next_at,0) <= ? "
            "ORDER BY updated_at LIMIT ?",
            (CONFIRMED, NOTIFY_MAX_TRY, now, BATCH))]


def tick(now=None):
    """调度器 10 秒调一次。只处理到期且仍未确认的事件。"""
    now = int(now or time.time())
    stat = {"checked": 0, "confirmed": 0, "unknown": 0, "waiting": 0,
            "notified": 0, "notify_failed": 0, "errors": []}

    for row in _due(now):
        eid = row["event_id"]
        age = now - int(row["trigger_time"])
        attempt = int(row["attempt"] or 0)

        # 超窗口：不再查，直接定性
        if age > GIVE_UP_S:
            _mark(eid, now=now, result=UNKNOWN)
            db.log(False, "verify", f"超时未命中 {row['business_date']} event={eid[:24]}")
            stat["unknown"] += 1
            continue

        rec, err = attendance.fetch_one(row["open_id"], row["business_date"],
                                        run_id="verify-" + eid[:12])
        stat["checked"] += 1

        if rec:
            _mark(eid, now=now, result=CONFIRMED, attempt=attempt + 1,
                  first_check_at=row["first_check_at"] or now,
                  second_check_at=now if attempt else row["second_check_at"],
                  evidence_source="per_user",
                  evidence_time=rec.get("check_in_time"),
                  evidence_ref=rec.get("check_in_record_id"))
            db.log(True, "verify",
                   f"确认 {row['business_date']} event={eid[:20]} ref={rec.get('check_in_record_id')}")
            stat["confirmed"] += 1
            if _callback(row, rec, now=now):
                stat["notified"] += 1
            else:
                stat["notify_failed"] += 1
            continue

        if err:
            stat["errors"].append(f"{eid[:16]}: {err}")
            db.log(False, "verify", f"核验失败 event={eid[:20]} err={str(err)[:120]}")

        if attempt + 1 >= MAX_ATTEMPT:
            _mark(eid, now=now, result=UNKNOWN, attempt=attempt + 1,
                  second_check_at=now)
            stat["unknown"] += 1
            db.log(False, "verify", f"两次未命中转 UNKNOWN {row['business_date']} event={eid[:20]}")
        else:
            _mark(eid, now=now, attempt=attempt + 1,
                  first_check_at=row["first_check_at"] or now)

    # 已确认但回调失败的事件：按退避补发，最多 NOTIFY_MAX_TRY 次。
    # 否则一次网络抖动就让「确认通过」永远通知不到 mailer，强杀动作整天空缺。
    for row in _due_notify(now):
        if _callback(row, None, now=now):
            stat["notified"] += 1
        else:
            stat["notify_failed"] += 1

    return stat


# ------------------------------------------------------------------ 回调
def _mailer_conf():
    ql = (config.load().get("quicklaunch") or {})
    return (ql.get("mailer_url") or "").rstrip("/"), ql.get("ingest_token") or ""


def _callback(row, rec, now=None):
    """通知 ql-mailer「这个人已经确认打卡了」，让它走既有的 checkin_success 分支。

    为什么发 checkin_unknown 而不是 checkin_success：
        mailer 只对 checkin_unknown 做「重查证据 → 命中则建 FORCE_STOP 动作」。
        直接发 checkin_success 只会被当成一条普通通知入队，飞书不会被清理。
        现在看板库里已经有记录了，mailer 一查就命中，会立刻转成 checkin_success
        并创建强杀动作——这正是我们要复用、而不是重写的那条路径。

    返回 True = 已送达（或无需送达）；False = 本次失败，交给调用方退避重试。
    """
    now = int(now if now is not None else time.time())
    eid = row["event_id"]

    # 只对「当天」的确认回调 mailer。
    # mailer 的 self_evidence 用 now-600 秒时间窗：对历史日期必然查不到，
    # 它会把事件当成「无证据」重新 enqueue 回来 → 10 秒一圈无限循环。
    if row["business_date"] != attendance.today():
        _mark(eid, now=now, notified_at=now)
        db.log(True, "verify", f"历史日期 {row['business_date']} 已确认，不回调 mailer")
        return True

    def _failed(reason):
        att = int(row.get("notify_attempt") or 0) + 1
        if att >= NOTIFY_MAX_TRY:
            db.log(False, "verify",
                   f"回调 mailer 重试 {att} 次仍失败，放弃 event={eid[:20]}：{reason}")
            _mark(eid, now=now, notify_attempt=att, notify_next_at=now)
            return False
        back = NOTIFY_BACKOFF[min(att - 1, len(NOTIFY_BACKOFF) - 1)]
        _mark(eid, now=now, notify_attempt=att, notify_next_at=now + back)
        db.log(False, "verify", f"回调 mailer 失败（第 {att} 次）event={eid[:20]}：{reason}")
        return False

    url, token = _mailer_conf()
    if not url or not token:
        return _failed("未配置 quicklaunch.mailer_url/ingest_token")

    body = {
        "type": "checkin_unknown",
        "device_id": row["device_id"],
        "event_id": f"verify-{eid}",
        "data": {
            "attendance_date": row["business_date"],
            "task_id": eid,
            "device_name": "QuickLaunch 设备",
            "target_app": "飞书",
            "trigger": "board_verify",
        },
    }
    req = urllib.request.Request(
        url + "/v1/events",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            ok = 200 <= r.status < 300
    except urllib.error.HTTPError as e:
        return _failed(f"HTTP {e.code}")
    except Exception as e:
        return _failed(str(e)[:120])

    if not ok:
        return _failed("非 2xx")
    _mark(eid, now=now, notified_at=now, notify_next_at=None)
    db.log(True, "verify", f"回调 mailer 成功 event={eid[:20]}")
    return True


# ------------------------------------------------------------------ 观测
def summary(day=None):
    """给日报/诊断用：当天未确认人数（UNKNOWN 不得算成缺勤）。"""
    day = day or attendance.today()
    with db.session() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT result, COUNT(*) c FROM attendance_verifications "
            "WHERE business_date=? GROUP BY result", (day,))]
    out = {r["result"]: r["c"] for r in rows}
    return {"date": day, "pending": out.get(PENDING, 0),
            "confirmed": out.get(CONFIRMED, 0), "unknown": out.get(UNKNOWN, 0)}
