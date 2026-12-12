"""Run one loopback workbench in the current Windows user's data directory."""
import argparse
import json
import msvcrt
import os
from pathlib import Path
import secrets
import sys
import time
from urllib.request import ProxyHandler, build_opener
import webbrowser


APP_ROOT = Path(__file__).resolve().parents[2]


def local_configuration(data_dir, port, launch_token):
    keys_path = data_dir / "keys.json"
    if not keys_path.exists():
        keys = {key: secrets.token_urlsafe(32) for key in ("SECRET_KEY", "ENCRYPTION_KEY")}
        temporary = keys_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(keys), encoding="utf-8")
        temporary.replace(keys_path)
    keys = json.loads(keys_path.read_text(encoding="utf-8"))
    os.environ.update({
        "SECRET_KEY": keys["SECRET_KEY"],
        "ENCRYPTION_KEY": keys["ENCRYPTION_KEY"],
        "DATABASE_URL": "sqlite:///" + (data_dir / "workbench.db").as_posix(),
        "REQUIRE_SECURE_SECRETS": "true",
        "SESSION_COOKIE_SECURE": "false",
        "TRUST_PROXY_HEADERS": "false",
        "MEETING_ASSISTANT_BASE_URL": f"http://127.0.0.1:{port}",
        "XIAOAO_LOCAL_SETUP_TOKEN": launch_token,
    })
    os.environ.pop("BOOTSTRAP_SYSTEM_ADMIN_PASSWORD", None)


def browser_target(base_url, state):
    if state.get("setup_required"):
        return base_url + "/setup#" + state["token"]
    return base_url + "/login"


def connect_existing(state_file, *, open_browser):
    # A second launcher may start while the first is still creating the database.
    opener = build_opener(ProxyHandler({}))
    for _ in range(30):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            base_url = f"http://127.0.0.1:{int(state['port'])}"
            with opener.open(base_url + "/health/windows", timeout=0.5) as response:
                health = json.load(response)
            if health.get("service") == "xiaoao-workbench":
                state["setup_required"] = health["setup_required"]
                if open_browser:
                    webbrowser.open(browser_target(base_url, state))
                return
        except (OSError, ValueError, KeyError):
            time.sleep(0.3)
    raise SystemExit("The workbench is starting or its local port is unavailable.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ["LOCALAPPDATA"]) / "XiaoAoWorkbench" / "data")
    parser.add_argument("--port", type=int, default=49707)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    data_dir = args.data_dir.resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    state_file = data_dir / "launch.json"
    with (data_dir / "instance.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            connect_existing(state_file, open_browser=not args.no_browser)
            return

        launch_token = secrets.token_urlsafe(32)
        local_configuration(data_dir, args.port, launch_token)
        sys.path[:0] = [str(APP_ROOT / "email_web")]
        from app import app
        from werkzeug.serving import make_server

        with app.test_client() as client:
            setup_pending = client.get("/health/windows").json["setup_required"]
        server = make_server("127.0.0.1", args.port, app, threaded=True)
        state = {"port": server.server_port, "setup_required": setup_pending}
        if setup_pending:
            state["token"] = launch_token
        temporary = state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        temporary.replace(state_file)
        base_url = f"http://127.0.0.1:{server.server_port}"
        try:
            if not args.no_browser:
                webbrowser.open(browser_target(base_url, state))
            print(f"XiaoAo Workbench: {base_url}", flush=True)
            server.serve_forever()
        finally:
            server.server_close()
            state_file.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
