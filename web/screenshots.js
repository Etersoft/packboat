// Screenshot placeholders survive the board's normal incremental rendering.
function screenshotSlot(kind, value, task) {
  const span = document.createElement('div');
  span.dataset.screenshotKind = kind;
  if (task) span.dataset.screenshotTask = String(task);
  span.dataset.screenshotValue = String(value || '');
  return span.outerHTML;
}
(() => {
  const cache = new Map();
  async function fill() {
    for (const node of document.querySelectorAll('[data-screenshot-kind]:not([data-loaded])')) {
      node.dataset.loaded = '1';
      if (!node.dataset.screenshotValue) continue;
      const query = new URLSearchParams({[node.dataset.screenshotKind]: node.dataset.screenshotValue});
      if (node.dataset.screenshotTask) query.set('task', node.dataset.screenshotTask);
      const key = query.toString();
      try {
        if (!cache.has(key)) cache.set(key, fetch('/api/screenshots?' + key).then(r => {
          if (!r.ok) throw new Error(r.status);
          return r.json();
        }));
        node.innerHTML = (await cache.get(key)).html;
      } catch (e) {
        cache.delete(key);
        node.textContent = 'Не удалось загрузить скриншоты';
      }
    }
  }
  addEventListener('DOMContentLoaded', () => {
    new MutationObserver(fill).observe(document.body, {childList: true, subtree: true});
    fill();
    setInterval(() => { cache.clear(); document.querySelectorAll('[data-screenshot-kind]').forEach(n => delete n.dataset.loaded); fill(); }, 60000);
  });
})();
