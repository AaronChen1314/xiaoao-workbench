"""Exercise Windows setup in Edge against a source tree or extracted package."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from threading import Thread
import time
from urllib.parse import urljoin
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


class ModelFixture(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.calls.append((self.path, self.headers.get("Authorization"), payload["model"]))
        response = b'{"choices":[{"message":{"content":"OK"}}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


def verify_model_settings(page):
    page.get_by_role("link", name="管理模型服务", exact=False).click()
    settings = page.get_by_role("form", name="对话模型")
    with HTTPServer(("127.0.0.1", 0), ModelFixture) as fixture:
        thread = Thread(target=fixture.serve_forever)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{fixture.server_port}/v1"
            key = "test-only-browser-model"
            settings.get_by_label("接口地址").fill(base_url)
            settings.get_by_label("模型名称").fill("test-chat")
            key_field = settings.get_by_label("API Key", exact=True)
            key_field.fill(key)
            settings.get_by_role("button", name="保存对话模型").click()
            expect(key_field).to_have_value("")
            expect(key_field).to_have_attribute("placeholder", "已保存，留空保留")
            settings.get_by_role("button", name="测试已保存配置").click()
            expect(page.get_by_text("对话模型已返回测试回复。", exact=True)).to_be_visible()
            assert ModelFixture.calls[-1] == ("/v1/chat/completions", f"Bearer {key}", "test-chat")
            assert key not in page.content()
            csrf = page.locator('meta[name="csrf-token"]').get_attribute("content")
            chat = page.request.post(urljoin(page.url, "/api/assistant/chat"), headers={"X-CSRFToken": csrf},
                                     data={"message": "请用一句话介绍土星。"})
            assert chat.ok and chat.json()["reply"] == "OK", (chat.status, chat.json())
        finally:
            fixture.shutdown()
            thread.join(timeout=5)


def wait_for_state(process, path):
    deadline = time.monotonic() + 15
    while not path.is_file():
        if process.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError("Workbench did not start")
        time.sleep(0.1)
    return json.loads(path.read_text(encoding="utf-8"))


def login_admin(page, address, password):
    page.goto(address + "/login")
    page.get_by_label("账号", exact=True).fill("admin")
    page.get_by_label("密码", exact=True).fill(password)
    page.get_by_role("button", name="登录并继续").click()
    page.wait_for_url(address + "/")


def run(root, screenshots):
    bundled_python = root / "runtime" / "python.exe"
    interpreter = str(bundled_python) if bundled_python.is_file() else sys.executable
    with tempfile.TemporaryDirectory(prefix="xiaoao-browser-") as directory:
        state_file = Path(directory) / "launch.json"
        args = [interpreter, str(root / "deploy/windows/launch.py"), "--port", "0",
                "--data-dir", directory, "--no-browser"]
        process = subprocess.Popen(args, cwd=root)
        try:
            state = wait_for_state(process, state_file)
            address = f"http://127.0.0.1:{state['port']}"
            subprocess.run(args, check=True, timeout=12)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.goto(address + "/login")
                create = page.get_by_role("button", name="创建管理员")
                expect(create).to_be_disabled()
                csrf = page.locator('input[name="csrf_token"]').input_value()
                forbidden = page.request.post(address + "/setup", form={
                    "csrf_token": csrf, "setup_token": "invented", "password": "InvalidTestSetup",
                    "confirmation": "InvalidTestSetup",
                })
                assert forbidden.status == 403
                page.goto(address + "/setup#" + state["token"])
                expect(create).to_be_enabled()
                if screenshots:
                    page.screenshot(path=screenshots / "xiaoao-first-run-desktop.png")
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                if screenshots:
                    page.screenshot(path=screenshots / "xiaoao-first-run-mobile.png", full_page=True)

                password = secrets.token_urlsafe(20)
                page.get_by_label("管理员密码").fill(password)
                page.get_by_label("确认密码").fill(password + "X")
                create.click()
                expect(page.get_by_role("alert")).to_have_text("两次输入的密码不同。")
                page.get_by_label("管理员密码").fill(password)
                page.get_by_label("确认密码").fill(password)
                create.click()
                page.wait_for_url("**/login")
                login_admin(page, address, password)
                expect(page.get_by_role("heading", name="接入服务")).to_be_visible()
                verify_model_settings(page)
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                with page.expect_response("**/api/account/notification-email") as account:
                    page.goto(address + "/account")
                assert account.value.ok
                expect(page.locator("#pne-current-email")).not_to_have_text("加载中…")
                with page.expect_response("**/api/secretary/workbench*") as workbench:
                    page.goto(address + "/secretary")
                assert workbench.value.ok
                for tab in ("memos", "reminders", "logs", "upcoming"):
                    page.locator(f'[data-tab="{tab}"]').click()
                    expect(page.locator("#panel-" + tab)).to_be_visible()
                for path in ("/admin/workspace", "/admin/team/meetings", "/meeting"):
                    assert page.goto(address + path).ok, path
                members = page.goto(address + "/admin/members")
                assert members.status == 200 and page.url.endswith("/admin/members"), page.url
                csrf = page.locator('meta[name="csrf-token"]').get_attribute("content")
                added = page.request.post(address + "/admin/members/new",
                    headers={"X-CSRFToken": csrf, "Accept": "application/json"},
                    form={"username": "drawer-test", "display_name": "测试成员"})
                assert added.ok and added.json()["ok"], added.status
                page.reload()
                page.locator("[data-open-member-drawer]").first.click(timeout=5000)
                expect(page.locator("#d-display-name")).to_have_value("测试成员")
                page.locator("#d-display-name").fill("已更新成员")
                with page.expect_response(lambda r: r.url.endswith("/panel") and r.request.method == "POST", timeout=6000) as saved:
                    page.locator('#drawer-member-form button[type="submit"]').click()
                assert saved.value.ok, saved.value.status
                page.wait_for_load_state()
                expect(page.locator(".member-name").first).to_have_text("已更新成员")
                for path in ("/admin/modules/mail", "/admin/team/meetings?tab=accounts",
                             "/admin/team/meetings?tab=notifications"):
                    assert page.goto(address + path).ok, path
                assert not errors, errors
                browser.close()
            with urlopen(address + "/health/windows", timeout=2) as response:
                assert not json.load(response)["setup_required"]
        finally:
            process.terminate()
            process.wait(timeout=8)

        # A terminated process can leave the old launch marker behind.
        state_file.unlink(missing_ok=True)
        process = subprocess.Popen(args, cwd=root)
        try:
            state = wait_for_state(process, state_file)
            assert state["setup_required"] is False
            address = f"http://127.0.0.1:{state['port']}"
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page()
                login_admin(page, address, password)
                page.get_by_role("link", name="管理模型服务", exact=False).click()
                settings = page.get_by_role("form", name="对话模型")
                expect(settings.get_by_label("模型名称")).to_have_value("test-chat")
                expect(settings.get_by_label("API Key", exact=True)).to_have_attribute(
                    "placeholder", "已保存，留空保留",
                )
                browser.close()
        finally:
            process.terminate()
            process.wait(timeout=8)
    print("Windows setup, second launch, administrator login, model settings and restart passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--screenshots", type=Path)
    options = parser.parse_args()
    if options.screenshots:
        options.screenshots.mkdir(parents=True, exist_ok=True)
    run(options.root.resolve(), options.screenshots)
