"""Standalone migration notice and redirect service for retired Render host.

Zero database, background worker, or mail/meeting dependencies. Serves a Chinese
upgrade notice, health-check JSON, and 410 Gone JSON for retired interfaces.
"""
from __future__ import annotations

import os
from flask import Flask, Response, jsonify, make_response, request

NEW_PORTAL_URL = os.environ.get("MIGRATION_TARGET_URL", "https://chenaoyue.cn/").strip() or "https://chenaoyue.cn/"
NEW_WORKBENCH_URL = os.environ.get("MIGRATION_WORKBENCH_URL", "https://work.chenaoyue.cn/").strip() or "https://work.chenaoyue.cn/"

REDIRECT_DELAY_SECONDS = 8

app = Flask(__name__)

_NOTICE_HTML = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <meta name="robots" content="noindex,nofollow">
  <title>网站服务升级通知</title>
  <style>
    :root {{
      color-scheme: light dark;
      --page: #f3f6fa;
      --glow: #e1edf9;
      --surface: #fff;
      --text: #14243a;
      --muted: #506176;
      --line: #dbe4ee;
      --field: #f3f7fb;
      --tint: #e8f1ff;
      --tint-text: #205bb2;
      --action: #174d9e;
      --action-hover: #103d81;
      --progress: #4d7fc2;
      --focus: #286ac5;
      --shadow: 0 18px 48px rgb(24 54 94 / 10%);
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --page: #101824;
        --glow: #1b2e49;
        --surface: #182435;
        --text: #f0f5fc;
        --muted: #bac8da;
        --line: #3a4b61;
        --field: #202e42;
        --tint: #263d5c;
        --tint-text: #bbd7ff;
        --action: #2561ab;
        --action-hover: #1c4d8b;
        --progress: #8bb8ff;
        --focus: #8bb8ff;
        --shadow: 0 18px 48px rgb(0 0 0 / 24%);
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      min-height: 100dvh;
      display: grid;
      place-items: center;
      padding: clamp(12px, 4vw, 32px);
      background: radial-gradient(ellipse at 50% 12%, var(--glow), transparent 64%), var(--page);
      color: var(--text);
      font: 15px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    }}
    .notice-card {{
      width: min(100%, 464px);
      padding: clamp(18px, 6vw, 30px);
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: 22px;
      box-shadow: var(--shadow);
    }}
    .notice-header {{
      display: flex;
      align-items: center;
      gap: 12px;
      margin-bottom: 12px;
    }}
    .notice-mark {{
      flex: none;
      display: grid;
      place-items: center;
      width: 42px;
      height: 42px;
      border-radius: 12px;
      background: var(--tint);
      color: var(--tint-text);
      font: 600 23px/1 "Segoe UI Symbol", sans-serif;
    }}
    h1 {{
      margin: 0;
      font-size: clamp(20px, 5.3vw, 26px);
      line-height: 1.25;
      letter-spacing: -.025em;
    }}
    p {{ margin: 0; color: var(--muted); }}
    .intro {{ text-wrap: pretty; }}
    .intro + .intro {{ margin-top: 6px; }}
    .url-box {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      align-items: center;
      gap: 8px;
      margin: 20px 0 10px;
      padding: 4px 5px 4px 12px;
      border: 1px solid var(--line);
      border-radius: 12px;
      background: var(--field);
    }}
    #copy-feedback {{
      color: var(--tint-text);
      font-size: 13px;
    }}
    #copy-feedback:not(:empty) {{ margin: -4px 0 8px; }}
    #target-url {{
      font: 600 clamp(12px, 3.6vw, 14px)/1.45 ui-monospace, Consolas, monospace;
      overflow-wrap: anywhere;
    }}
    .btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      min-height: 44px;
      padding: 0 12px;
      border: 1px solid transparent;
      border-radius: 8px;
      font: inherit;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
    }}
    .btn:focus-visible {{
      outline: 2px solid var(--focus);
      outline-offset: 2px;
    }}
    .btn-primary {{
      width: 100%;
      min-height: 48px;
      border-radius: 12px;
      background: var(--action);
      color: #fff;
    }}
    .btn-primary:hover {{ background: var(--action-hover); }}
    .btn-copy {{
      border-color: var(--line);
      background: var(--surface);
      color: var(--text);
      font-size: 13px;
    }}
    .btn-copy:hover {{ background: var(--tint); }}
    .btn-text {{
      padding-inline: 4px;
      background: transparent;
      color: var(--tint-text);
      font-size: 13px;
      text-decoration: underline;
      text-underline-offset: 3px;
    }}
    .btn-text[hidden] {{ display: none; }}
    .status-row {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 0 8px;
      min-height: 44px;
      font-size: 13px;
    }}
    #seconds-left {{
      color: var(--text);
      font-weight: 700;
      font-variant-numeric: tabular-nums;
    }}
    .progress {{
      height: 3px;
      overflow: hidden;
      border-radius: 2px;
      background: var(--line);
    }}
    .progress span {{
      display: block;
      height: 100%;
      border-radius: inherit;
      background: var(--progress);
      transform: scaleX(1);
      transform-origin: left;
    }}
    #bookmark-tip {{
      padding-top: 12px;
      font-size: 13px;
      line-height: 1.5;
    }}
  </style>
  <noscript>
    <meta http-equiv="refresh" content="{REDIRECT_DELAY_SECONDS}; url={NEW_PORTAL_URL}">
    <style>#copy-url-btn, #pause-redirect-btn, .progress {{ display: none; }}</style>
  </noscript>
</head>
<body>
  <main class="notice-card" role="dialog" aria-modal="true" aria-labelledby="notice-title">
    <header class="notice-header">
      <span class="notice-mark" aria-hidden="true">↗</span>
      <h1 id="notice-title">网站服务升级通知</h1>
    </header>
    <p class="intro">网站月服务达 1800+ 人次，原服务器已无力承受。</p>
    <p class="intro">为了给您带来更好的体验，我们已将网站（含邮件获取、会议预约和 AI 公式识别等功能）迁至腾讯云服务器。</p>
    <div class="url-box">
      <strong id="target-url">{NEW_PORTAL_URL}</strong>
      <button type="button" class="btn btn-copy" id="copy-url-btn" aria-label="复制新版网址">复制</button>
    </div>
    <p id="copy-feedback" role="status"></p>
    <a class="btn btn-primary" id="enter-new-btn" href="{NEW_PORTAL_URL}">
      确认并进入新版 <span aria-hidden="true">→</span>
    </a>
    <div class="status-row">
      <p id="countdown-text" aria-live="polite"><span id="seconds-left">{REDIRECT_DELAY_SECONDS}</span> 秒后自动跳转</p>
      <button type="button" class="btn btn-text" id="pause-redirect-btn">暂停跳转</button>
    </div>
    <div class="progress" aria-hidden="true"><span></span></div>
    <p id="bookmark-tip">按Ctrl+D 收藏最新网站</p>
  </main>
  <script>
    (() => {{
      const TARGET = {NEW_PORTAL_URL!r};
      const secEl = document.getElementById('seconds-left');
      const duration = Number(secEl.textContent);
      const durationMs = duration * 1000;
      const deadline = Date.now() + durationMs;
      const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      let stopped = false;
      const progress = document.querySelector('.progress span');
      const countEl = document.getElementById('countdown-text');
      const pauseBtn = document.getElementById('pause-redirect-btn');
      const copyBtn = document.getElementById('copy-url-btn');
      const copyFeedback = document.getElementById('copy-feedback');
      const enterBtn = document.getElementById('enter-new-btn');

      function stopCountdown() {{
        stopped = true;
        clearInterval(timer);
      }}

      function pauseCountdown() {{
        stopCountdown();
        countEl.textContent = '已暂停自动跳转';
        pauseBtn.hidden = true;
        drawProgress(0);
      }}

      function drawProgress(ratio) {{
        progress.style.transform = 'scaleX(' + ratio + ')';
      }}

      function updateCountdown() {{
        if (stopped || document.hidden) return;
        const remainingMs = Math.max(0, deadline - Date.now());
        const seconds = Math.ceil(remainingMs / 1000);
        const label = String(seconds);
        if (secEl.textContent !== label) secEl.textContent = label;
        drawProgress(reducedMotion ? seconds / duration : remainingMs / durationMs);
        if (remainingMs === 0) {{
          stopCountdown();
          window.location.replace(TARGET);
        }}
      }}

      const timer = setInterval(updateCountdown, reducedMotion ? 1000 : 1000 / 60);
      document.addEventListener('visibilitychange', updateCountdown);
      window.addEventListener('pageshow', updateCountdown);
      window.addEventListener('focus', updateCountdown);
      enterBtn.addEventListener('click', pauseCountdown);
      pauseBtn.addEventListener('click', pauseCountdown);

      copyBtn.addEventListener('click', async () => {{
        try {{
          if (navigator.clipboard && navigator.clipboard.writeText) {{
            await navigator.clipboard.writeText(TARGET);
          }} else {{
            const area = document.createElement('textarea');
            area.value = TARGET;
            area.style.position = 'fixed';
            area.style.opacity = '0';
            document.body.appendChild(area);
            area.select();
            try {{
              if (!document.execCommand('copy')) throw new Error('Clipboard copy failed');
            }} finally {{
              area.remove();
            }}
          }}
          copyFeedback.textContent = '已复制网址';
        }} catch (_) {{
          copyFeedback.textContent = '请手动复制上方网址';
        }}
      }});
    }})();
  </script>
</body>
</html>
"""


def _wants_json_machine_response(path: str) -> bool:
    norm = "/" + (path or "").lstrip("/")
    if request.method not in {"GET", "HEAD"}:
        return True
    if (
        norm.startswith("/api/")
        or norm == "/api"
        or norm.startswith("/webhooks/")
        or norm.startswith("/qqbot/")
        or norm.startswith("/codex-invite/")
        or norm.startswith("/apps/file-receiver/api/")
    ):
        return True
    accept = request.headers.get("Accept", "")
    if "application/json" in accept and "text/html" not in accept:
        return True
    return False


@app.route("/health/live", methods=["GET", "HEAD"])
@app.route("/health/ready", methods=["GET", "HEAD"])
@app.route("/health/version", methods=["GET", "HEAD"])
def health():
    resp = jsonify(
        status="ok",
        mode="migration_redirect",
        service_retired=True,
        new_portal_url=NEW_PORTAL_URL,
        new_workbench_url=NEW_WORKBENCH_URL,
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/", defaults={"path": ""}, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
@app.route("/<path:path>", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
def catch_all(path: str):
    if _wants_json_machine_response(path):
        resp = make_response(
            jsonify(
                ok=False,
                error="service_migrated",
                message="该服务已全面迁移至腾讯云官方网址，旧版接口已停用。",
                new_portal_url=NEW_PORTAL_URL,
                new_workbench_url=NEW_WORKBENCH_URL,
            ),
            410,
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    resp = Response(_NOTICE_HTML if request.method == "GET" else "", status=200, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp
