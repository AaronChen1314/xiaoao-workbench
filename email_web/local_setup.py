"""Browser setup for a fresh single-instance Windows deployment."""
import hmac
import os
from threading import Lock

from flask import abort, jsonify, redirect, render_template, request, url_for

from models import SYSTEM_ADMIN_USERNAME, User, db


def register(app, limiter):
    setup_token = os.environ.pop("XIAOAO_LOCAL_SETUP_TOKEN", "")
    if not setup_token:
        return
    app.config["XIAOAO_WINDOWS_LOCAL"] = True
    with app.app_context():
        setup_pending = not User.query.first()
    setup_lock = Lock()

    @app.get("/health/windows")
    @limiter.exempt
    def windows_readiness():
        return jsonify(service="xiaoao-workbench", setup_required=setup_pending)

    @app.before_request
    def wait_for_setup():
        if not setup_pending or request.endpoint in {
            "local_install", "windows_readiness", "health_live", "static", "favicon_ico",
        }:
            return
        if request.method == "GET" and not request.path.startswith("/api/"):
            return redirect(url_for("local_install"))
        abort(403)

    @app.route("/setup", methods=["GET", "POST"])
    @limiter.limit("10 per minute", methods=["POST"])
    def local_install():
        nonlocal setup_pending, setup_token
        if request.remote_addr != "127.0.0.1" or request.host.partition(":")[0] != "127.0.0.1":
            abort(403)
        if not setup_pending:
            return redirect(url_for("login"))
        error = None
        if request.method == "POST":
            supplied = request.form.get("setup_token", "").encode()
            password = request.form.get("password", "")
            if not hmac.compare_digest(supplied, setup_token.encode()):
                abort(403)
            if not 12 <= len(password) <= 128:
                error = "密码需要 12 至 128 个字符。"
            elif password != request.form.get("confirmation"):
                error = "两次输入的密码不同。"
            else:
                with setup_lock:
                    if not setup_pending or User.query.first():
                        return redirect(url_for("login"))
                    admin = User(username=SYSTEM_ADMIN_USERNAME, role="system_admin")
                    admin.set_password(password)
                    db.session.add(admin)
                    db.session.commit()
                    setup_pending = False
                    setup_token = ""
                return redirect(url_for("login"))
        return render_template("local_setup.html", username=SYSTEM_ADMIN_USERNAME, error=error), 400 if error else 200
