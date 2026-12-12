"""Independent meeting/QQ notification worker; shares existing CLI OAuth."""
import argparse
import os
import threading
import time


def run_once_for_lane(app,lane):
    """Useful for controlled recovery; never lets a meeting-only worker send."""
    from models import db
    with app.app_context():
        if lane in {'all','meeting'}:
            from meeting_auth import _restore_cli_state
            from meeting_worker import run_once
            _restore_cli_state();run_once(app)
        if lane in {'all','notifications'}:
            from qq_notifications import reconcile_outbox,send_due
            from meeting_notifications import send_due as send_mail
            reconcile_outbox();send_due();send_mail()
        if lane in {'all','secretary'}:
            from secretary_worker import run_once
            run_once(app)
        db.session.remove()


def run_notifications(app):
    from worker_health import start,ready
    from meeting_notifications import start_mailer
    from qq_notifications import start_worker
    start(['mail']+(['qq'] if app.config.get('QQ_ASSISTANT_ENABLED') else []))
    start_mailer(app);start_worker(app);ready()
    # Worker threads, rather than this keep-alive, must prove real progress.
    threading.Event().wait()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true', help='Run one recovery/claim/delivery cycle and exit')
    parser.add_argument('--lane',choices=['all','meeting','secretary','notifications'],default='all')
    args=parser.parse_args()
    # App import must not start its historical inline daemon in this process.
    os.environ['MEETING_INLINE_WORKER']='false'
    os.environ['QQ_BACKGROUND_WORKER']='true' if args.lane=='all' else 'false'
    os.environ.setdefault('MEETING_WORKER_IDLE_SECONDS','5')
    os.environ.setdefault('MEETING_WORKER_MAINTENANCE_SECONDS','60')
    from app import app
    from models import db
    with app.app_context():
        if db.engine.dialect.name != 'postgresql':
            raise SystemExit('Independent production worker requires PostgreSQL; no SQLite fallback.')
        if args.lane in {'all','meeting'} and not app.config.get('TENCENT_MEETING_ENABLED'):
            raise SystemExit('Tencent Meeting must be enabled for the independent worker.')
    if args.once:
        run_once_for_lane(app,args.lane)
    elif args.lane=='notifications':run_notifications(app)
    elif args.lane=='secretary':
        from worker_health import start
        start(['secretary','secretary_schedule'])
        from secretary_worker import main as run_secretary
        run_secretary(app,isolated=True)
    elif args.lane=='meeting':
        from meeting_worker import main as run_meeting
        run_meeting(app,isolated=True)
    else:
        from secretary_worker import main as run_secretary
        threading.Thread(target=run_secretary, args=(app,), daemon=True, name="personal-secretary-worker").start()
        from meeting_worker import main as run_worker
        run_worker(app)


if __name__=='__main__': main()
