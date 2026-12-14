// Minimal DOM adapter for running the complete rendered task-index script in Node.
// Supplies DOM operations only: chip registration, URL handling and predicates
// must all come from the production script, not a test reimplementation.
const fs = require('fs');
const {html, query} = JSON.parse(fs.readFileSync(0, 'utf8'));
class Element {
  constructor(attrs = {}) {
    this.attrs = attrs;
    this.dataset = Object.fromEntries(Object.entries(attrs)
      .filter(([k]) => k.startsWith('data-')).map(([k, v]) => [k.slice(5), v]));
    this.hidden = 'hidden' in attrs;
    this.children = [];
    this.listeners = {};
    this.value = '';
  }
  getAttribute(k) { return this.attrs[k]; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(k, fn) { this.listeners[k] = fn; }
  appendChild(c) {
    if (c.parentElement) c.parentElement.children = c.parentElement.children.filter(x => x !== c);
    this.children.push(c); c.parentElement = this;
  }
  querySelectorAll(selector) {
    if (selector === '.state-group') return [];
    return this.children.filter(c => selector === '.chip' ? c.attrs.class === 'chip' : 'state' in c.dataset);
  }
}
const attrs = tag => Object.fromEntries(Array.from(tag.matchAll(/([\w-]+)=(?:"([^"]*)"|'([^']*)')/g), m => [m[1], m[2] ?? m[3]]));
const ids = {};
for (const m of html.matchAll(/<[^>]+\bid="([^"]+)"[^>]*>/g)) ids[m[1]] = new Element(attrs(m[0]));
for (const name of ['state', 'priority', 'store']) {
  const match = html.match(new RegExp('<div[^>]+id="tf-' + name + '"[^>]*>([\\s\\S]*?)</div>'));
  if (!match) throw new Error('Missing chip row: ' + name);
  for (const m of match[1].matchAll(/<button[^>]*>/g)) ids['tf-' + name].appendChild(new Element(attrs(m[0])));
}
const rows = Array.from(html.matchAll(/<li data-state=[^>]+>/g), m => new Element(attrs(m[0])));
rows.forEach(row => ids['task-groups'].appendChild(row));
// Null optional selects exercise the production fallback sort without mocking it.
for (const id of ['tf-sort', 'tf-tag', 'tf-assignee']) delete ids[id];
const document = {
  getElementById: id => ids[id] || null,
  querySelectorAll: selector => {
    const id = selector.match(/^#([\w-]+) \.chip$/);
    return id ? ids[id[1]].querySelectorAll('.chip') : [];
  },
  createElement: () => new Element(),
  addEventListener() {},
};
const location = {search: query, pathname: '/tasks/', hash: ''};
const history = {replaceState(_state, _title, url) {
  location.search = new URL(url, 'https://example.test/tasks/').search;
}};
const script = Array.from(html.matchAll(/<script>([\s\S]*?)<\/script>/g), m => m[1])
  .find(s => s.includes('const chipGroups ='));
if (!script) throw new Error('Missing task filter script');
eval(script);
function snapshot() {
  return {
    visible: rows.filter(r => !r.hidden).map(r => r.dataset.store),
    chips: ids['tf-store'].children.map(c => c.dataset.value),
    pressed: ids['tf-store'].children.filter(c => c.getAttribute('aria-pressed') === 'true').map(c => c.dataset.value),
    search: location.search,
  };
}
const initial = snapshot();
const archived = ids['tf-store'].children.find(c => c.dataset.value === 'archived');
if (archived) archived.listeners.click({currentTarget: archived});
console.log(JSON.stringify({initial, afterClick: snapshot()}));
