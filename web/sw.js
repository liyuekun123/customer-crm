/* Luoke CRM Web Push service worker. No offline business-data cache. */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (_) {
    payload = { title: "Luoke CRM", body: event.data ? event.data.text() : "有新的待处理事项" };
  }

  const title = payload.title || "Luoke CRM";
  const category = payload.category || "needs_human";
  const options = {
    body: payload.body || "有新的待处理事项",
    tag: payload.tag || undefined,
    renotify: category === "p1",
    icon: "/icon-192.png",
    badge: "/icon-192.png",
    data: {
      url: payload.url || "/?view=today#today",
      category,
      tag: payload.tag || null
    }
  };

  const badgeCount = Math.max(0, Number(payload.badge_count || 0));
  const badgePromise = (() => {
    if (!self.navigator) return Promise.resolve();
    if (badgeCount > 0 && typeof self.navigator.setAppBadge === "function") {
      return self.navigator.setAppBadge(badgeCount).catch(() => {});
    }
    if (badgeCount === 0 && typeof self.navigator.clearAppBadge === "function") {
      return self.navigator.clearAppBadge().catch(() => {});
    }
    return Promise.resolve();
  })();

  event.waitUntil(Promise.all([
    self.registration.showNotification(title, options),
    badgePromise
  ]));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const relative = event.notification.data?.url || "/?view=today#today";
  const target = new URL(relative, self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(async (clients) => {
      for (const client of clients) {
        if ("navigate" in client) {
          try { await client.navigate(target); } catch (_) {}
        }
        if ("focus" in client) return client.focus();
      }
      if (self.clients.openWindow) return self.clients.openWindow(target);
      return undefined;
    })
  );
});
