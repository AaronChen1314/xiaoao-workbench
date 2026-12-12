"""Exercise Windows setup in Edge against a source tree or extracted package."""
import argparse
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


def wait_for_state(process, path):
    deadline = time.monotonic() + 15
    while not path.is_file():
        if process.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError("Workbench did not start")
        time.sleep(0.1)
    return json.loads(path.read_text(encoding="utf-8"))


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
                page.get_by_label("账号", exact=True).fill("admin")
                page.get_by_label("密码", exact=True).fill(password)
                page.get_by_role("button", name="登录并继续").click()
                page.wait_for_url(address + "/")
                expect(page.get_by_role("heading", name="接入服务")).to_be_visible()
                members = page.goto(address + "/admin/members")
                assert members.status == 200 and page.url.endswith("/admin/members"), page.url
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
            assert wait_for_state(process, state_file)["setup_required"] is False
        finally:
            process.terminate()
            process.wait(timeout=8)
    print("Windows setup, second launch, administrator login and restart passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--screenshots", type=Path)
    options = parser.parse_args()
    if options.screenshots:
        options.screenshots.mkdir(parents=True, exist_ok=True)
    run(options.root.resolve(), options.screenshots)
