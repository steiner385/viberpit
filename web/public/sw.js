// web/public/sw.js — ViberPit Web Push service worker (minimal).
//
// Payload kinds: `clear` (close the notifications with `tag`, show nothing),
// `permission_needed` (Approve/Deny actions), anything else (plain notification).
self.addEventListener('push', (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (_e) { data = {}; }
  if (data.kind === 'clear') {
    if (!data.tag) return; // an unfiltered getNotifications() would close everything
    event.waitUntil((async () => {
      const open = await self.registration.getNotifications({ tag: data.tag });
      for (const n of open) n.close();
    })());
    return;
  }
  const title = data.title || 'ViberPit';
  const options = {
    body: data.body || '',
    data: { url: data.url || '/' },
    icon: '/favicon.svg',
    tag: data.tag || 'viberpit',
  };
  if (data.kind === 'permission_needed') {
    options.actions = [
      { action: 'allow', title: 'Approve' },
      { action: 'deny', title: 'Deny' },
    ];
    options.requireInteraction = true;
    options.data = { url: data.url || '/', sessionId: data.sessionId, permId: data.permId };
  }
  event.waitUntil(self.registration.showNotification(title, options));
});

async function answerPermission(d, decision) {
  let ok = false;
  let status = 0;
  try {
    const r = await fetch(
      '/api/sessions/' + encodeURIComponent(d.sessionId) + '/permissions/' + encodeURIComponent(d.permId),
      {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision }),
      },
    );
    ok = r.ok;
    status = r.status;
  } catch (_e) { ok = false; }
  if (!ok) {
    // 404 (no longer pending) / 409: someone else answered first.
    const gone = status === 404 || status === 409;
    await self.registration.showNotification(gone ? 'Already answered' : "Couldn't answer — open ViberPit", {
      data: { url: d.url || '/' },
      icon: '/favicon.svg',
      tag: 'perm-failed:' + d.permId,
    });
  }
}

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const d = event.notification.data || {};
  if ((event.action === 'allow' || event.action === 'deny') && d.sessionId && d.permId) {
    event.waitUntil(answerPermission(d, event.action));
    return;
  }
  const url = d.url || '/';
  event.waitUntil((async () => {
    const all = await clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const c of all) {
      const navigated = await c.navigate(url).catch(() => null);
      return (navigated || c).focus();
    }
    return clients.openWindow(url);
  })());
});
