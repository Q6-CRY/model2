from __future__ import annotations
from datetime import datetime, timedelta
import os

from celery import Celery

# 说明：
# 这个文件把 Celery 与你现有的 app_v3.py 绑定在一起，实现：
# 1) 每分钟自动扫描到期提醒并发送（根据 channel 与 NOTIFY_PROVIDER 决定用短信/邮件/控制台）
# 2) 将超出宽限期仍未发送的提醒标记为 overdue
# 3) 使用 Redis 分布式锁避免多实例重复发送
#
# 运行前请确保：
# - 已经保存并能运行 app_v3.py（提供 Flask app、ORM 模型、notifier 等）
# - 已安装并运行 Redis；设置 CELERY_BROKER_URL / CELERY_RESULT_BACKEND 指向 Redis
# - requirements.txt 已包含 celery 与 redis 依赖

# 从 app_v3 导入应用上下文与对象
from app import (
    app, db, Reminder, User, notifier,
    NOTIFY_PROVIDER, MAIL_TO, SMS_TO,
    log_audit,
)


def make_celery(flask_app):
    """将 Celery 绑定到 Flask 应用（自动注入 app_context）。"""
    broker = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
    backend = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/1")
    timezone = os.getenv("CELERY_TIMEZONE", "Asia/Kolkata")

    celery = Celery(flask_app.import_name, broker=broker, backend=backend, include=[__name__])
    celery.conf.update(
        timezone=timezone,
        enable_utc=True,
        beat_schedule={
            "dispatch-due-reminders-every-minute": {
                "task": "app_celery.dispatch_due_reminders",
                "schedule": 60.0,
            },
            "mark-overdue-every-5-min": {
                "task": "app_celery.mark_overdue_reminders",
                "schedule": 300.0,
            },
        },
    )

    class ContextTask(celery.Task):
        def __call__(self, *args, **kwargs):
            with flask_app.app_context():
                return self.run(*args, **kwargs)

    celery.Task = ContextTask
    return celery


celery_app = make_celery(app)


# ---------- Redis 锁工具 ----------

def _redis_client():
    from redis import Redis
    return Redis.from_url(os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0"))


def _acquire_lock(key: str, ttl: int = 55) -> bool:
    """使用 Redis SET NX 实现简单分布式锁。"""
    try:
        r = _redis_client()
        # NX=仅在不存在时设置；EX=过期秒数
        return bool(r.set(key, "1", nx=True, ex=ttl))
    except Exception:
        # Redis 不可用时不加锁（避免阻塞任务），但可能产生重复发送
        return True


def _release_lock(key: str):
    try:
        _redis_client().delete(key)
    except Exception:
        pass


# ---------- 定时任务 ----------

@celery_app.task(name="app_celery.dispatch_due_reminders", autoretry_for=(Exception,), retry_backoff=5, retry_kwargs={"max_retries": 3})
def dispatch_due_reminders():
    """每分钟扫描到期且未发送的提醒并发送。"""
    lock_key = "lock:dispatch_due_reminders"
    if not _acquire_lock(lock_key):
        return {"skipped": "locked"}

    try:
        now = datetime.now()
        # 只处理 pending 且到期（<= now），一次最多 500 条，避免长事务
        due = (
            Reminder.query
            .filter_by(deleted=False, status="pending")
            .filter(Reminder.at <= now)
            .order_by(Reminder.at.asc())
            .limit(500)
            .all()
        )

        sent = 0
        for r in due:
            # 再次确认状态，降低并发条件下重复发送的风险
            if r.status != "pending":
                continue

            subject = f"用药提醒：{r.drug.name if r.drug else ''}"
            body = f"请在 {r.at.strftime('%Y-%m-%d %H:%M')} 服用 {r.drug.name if r.drug else ''} {r.drug.dose or ''}{r.drug.unit or ''}"

            if r.channel == "email":
                to = (r.user.email if r.user and r.user.email else MAIL_TO)
                notifier.send(to, subject, body)
            elif r.channel == "sms":
                to = (r.user.phone if r.user and r.user.phone else SMS_TO)
                notifier.send(to, subject, body)
            else:
                # 站内/默认：打印到控制台，或在此接入站内推送
                notifier.send("-", subject, body)

            r.status = "sent"
            log_audit("send", "reminder", r.id, {"provider": os.getenv("NOTIFY_PROVIDER", "console"), "auto": True})
            sent += 1

        db.session.commit()
        return {"sent": sent}
    finally:
        _release_lock(lock_key)


@celery_app.task(name="app_celery.mark_overdue_reminders", autoretry_for=(Exception,), retry_backoff=5, retry_kwargs={"max_retries": 3})
def mark_overdue_reminders():
    """将超过宽限期仍未发送的 pending 提醒标记为 overdue。默认宽限 15 分钟。"""
    grace_minutes = int(os.getenv("OVERDUE_GRACE_MINUTES", "15"))
    now = datetime.now()
    threshold = now - timedelta(minutes=grace_minutes)

    q = (
        Reminder.query
        .filter_by(deleted=False, status="pending")
        .filter(Reminder.at < threshold)
        .order_by(Reminder.at.asc())
    )

    cnt = 0
    for r in q.all():
        r.status = "overdue"
        log_audit("update", "reminder", r.id, {"status": "overdue", "auto": True})
        cnt += 1

    db.session.commit()
    return {"overdue": cnt}


# ---------- 手动触发（可选调试） ----------
@celery_app.task(name="app_celery.debug_ping")
def debug_ping(msg: str = "pong"):
    return {"msg": msg, "time": datetime.now().isoformat()}
