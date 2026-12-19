'use strict';

const cacheName = 'jshi-phone-shell-v4';
const shell = ['/', '/phone.webmanifest', '/phone.css', '/phone_face.css', '/phone_robot.js', '/phone_face.js', '/phone.js',
  '/recent_video.js', '/phone_camera.js', '/device_preview.js', '/phone_playback.js'];

self.addEventListener('install', event => {
  event.waitUntil(caches.open(cacheName).then(cache => cache.addAll(shell)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(keys
    .filter(key => key.startsWith('jshi-phone-shell-') && key !== cacheName)
    .map(key => caches.delete(key)))).then(() => self.clients.claim()));
});
self.addEventListener('fetch', event => {
  const {request} = event;
  const url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== self.location.origin || !shell.includes(url.pathname)) return;
  event.respondWith(fetch(request).catch(async error => {
    const cache = await caches.open(cacheName);
    const cached = await cache.match(url.pathname);
    if (cached) return cached;
    throw error;
  }));
});
