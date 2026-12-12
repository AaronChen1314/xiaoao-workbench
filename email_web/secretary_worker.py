"""Durable daily briefing, memo and weather delivery worker."""
from __future__ import annotations

import os
import threading
import time


def run_once(app):
    from secretary import run_once as secretary_once
    with app.app_context():
        return secretary_once()


def poll_interval():
    # New web/QQ memos are visible across processes without an in-memory wakeup.
    # Five seconds bounds idle latency; explicit old settings remain supported.
    try:return max(3,min(60,int(os.environ.get('SECRETARY_WORKER_INTERVAL_SECONDS','5'))))
    except (ValueError,OverflowError):return 5


def main(app, *, isolated=False):
    interval = poll_interval()
    from worker_health import progress
    if isolated:
        def schedule():
            from secretary import schedule_daily
            from secretary_tasks import complete_due_memos
            from models import db
            while True:
                progress('secretary_schedule')
                try:
                    with app.app_context():
                        try:
                            complete_due_memos()
                        except Exception:
                            db.session.rollback()
                            app.logger.warning('secretary_auto_completion_failed')
                        try:
                            schedule_daily(progress_lane='secretary_schedule')
                        finally:
                            db.session.remove()
                except Exception:app.logger.warning('secretary_schedule_cycle_failed')
                progress('secretary_schedule',interval);time.sleep(interval)
        threading.Thread(target=schedule,daemon=True,name='secretary-scheduler').start()
        from worker_health import ready
        ready()
    while True:
        progress('secretary')
        try:
            if isolated:
                from secretary import send_due
                from models import db
                with app.app_context():
                    try:send_due()
                    finally:db.session.remove()
            else:run_once(app)
        except Exception:
            app.logger.warning("secretary_worker_cycle_failed")
        progress('secretary', interval)
        time.sleep(interval)
