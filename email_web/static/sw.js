/* Service Worker for XiaoAo Assistant Web Push notifications (PWA). */
"use strict";

self.addEventListener("install", function () {
  self.skipWaiting();
});

self.addEventListener("activate", function (event) {
  event.waitUntil(self.clients.claim());
});

function sanitizeUrl(rawUrl) {
  if (typeof rawUrl !== "string") return "/assistant";
  var trimmed = rawUrl.trim();
  if (!trimmed || !trimmed.startsWith("/") || trimmed.startsWith("//")) {
    return "/assistant";
  }
  return trimmed;
}

self.addEventListener("push", function (event) {
  var title = "小奥同学提醒";
  var body = "你有一条新的日程或会议提醒。";
  var url = "/assistant";
  var tag = "xiaoao-notification";

  if (event.data) {
    try {
      var parsed = event.data.json();
      if (parsed && typeof parsed === "object") {
        if (typeof parsed.title === "string" && parsed.title.trim()) {
          title = parsed.title.trim().slice(0, 160);
        }
        if (typeof parsed.body === "string" && parsed.body.trim()) {
          body = parsed.body.trim().slice(0, 500);
        }
        url = sanitizeUrl(parsed.url);
        if (typeof parsed.tag === "string" && parsed.tag.trim()) {
          tag = parsed.tag.trim().slice(0, 64);
        }
      }
    } catch (_err) {
      try {
        var text = event.data.text();
        if (text && text.trim()) {
          body = text.trim().slice(0, 500);
        }
      } catch (_err2) {
        /* ignore unreadable payload */
      }
    }
  }

  event.waitUntil(
    self.registration.showNotification(title, {
      body: body,
      tag: tag,
      renotify: true,
      data: { url: url },
    })
  );
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var targetPath = sanitizeUrl(
    event.notification && event.notification.data && event.notification.data.url
  );
  var targetUrl = new URL(targetPath, self.location.origin).href;

  event.waitUntil(
    self.clients
      .matchAll({ type: "window", includeUncontrolled: true })
      .then(function (clientList) {
        for (var i = 0; i < clientList.length; i++) {
          var client = clientList[i];
          if (!client.url || !client.url.startsWith(self.location.origin)) {
            continue;
          }
          if (client.url === targetUrl && "focus" in client) {
            return client.focus();
          }
        }
        for (var j = 0; j < clientList.length; j++) {
          var existing = clientList[j];
          if (existing.url && existing.url.startsWith(self.location.origin) && "focus" in existing) {
            return existing.focus().then(function (focused) {
              if (focused && typeof focused.navigate === "function" && focused.url !== targetUrl) {
                return focused.navigate(targetUrl).catch(function () {
                  return focused;
                });
              }
              return focused;
            });
          }
        }
        if (self.clients.openWindow) {
          return self.clients.openWindow(targetUrl);
        }
        return undefined;
      })
  );
});
