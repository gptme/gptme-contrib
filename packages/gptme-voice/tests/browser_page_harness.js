// Runs the page's own script against stub DOM, WebSocket and WebAudio objects.
// usage: node browser_page_harness.js index.html SCENARIO   (prints one JSON line)
const fs = require('fs');
const vm = require('vm');

const html = fs.readFileSync(process.argv[2], 'utf8');
const script = html.split('<script>')[1].split('</script>')[0];
const scenario = process.argv[3];

function element() {
  const classes = new Set();
  let onClick;
  return {
    textContent: '', className: '', innerHTML: '', style: {}, dataset: {}, children: [],
    classList: { add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c) },
    addEventListener: (_, fn) => { onClick = fn; },
    click: () => onClick(),
    appendChild() {},
  };
}
const elements = {};
const sources = [];
const contexts = [];
const sockets = [];

class StubAudioContext {
  constructor() { this.currentTime = 0; this.state = 'running'; this.destination = {}; contexts.push(this); }
  createBuffer(_, length, rate) { return { duration: length / rate, getChannelData: () => ({ set() {} }) }; }
  createBufferSource() {
    const source = { ctx: this, connect() {}, start() {}, stop() { this.stopped = true; } };
    sources.push(source);
    return source;
  }
  close() { this.state = 'closed'; return Promise.resolve(); }
}
class StubWebSocket {
  static OPEN = 1;
  constructor() { this.readyState = 1; sockets.push(this); }
  send() {}
  close() { this.readyState = 3; }
}
const micTracks = [];
const page = vm.createContext({
  document: { getElementById: id => (elements[id] ??= element()), createElement: element },
  location: { search: '', port: '8080', hostname: 'localhost', protocol: 'http:' },
  navigator: { mediaDevices: { getUserMedia: async () => {
    const track = { stop() { this.stopped = true; } };
    micTracks.push(track);
    return { getTracks: () => [track] };
  } } },
  AudioContext: StubAudioContext, WebSocket: StubWebSocket, URLSearchParams,
  ArrayBuffer, Int16Array, Float32Array, Uint8Array, atob,
  setTimeout: () => 0, clearTimeout() {}, cancelAnimationFrame() {}, console,
});
vm.runInContext(script, page);

const tick = () => new Promise(resolve => setImmediate(resolve));
const cutOff = () => sources.filter(s => s.stopped || s.ctx.state === 'closed').length;

(async () => {
  elements.connectBtn.click();
  await tick();
  const socket = sockets[0];
  socket.onopen();
  // Speech arrives faster than it plays: 3 s are queued when the server closes.
  for (let i = 0; i < 3; i++) socket.onmessage({ data: new ArrayBuffer(48000) });

  if (scenario === 'played') for (const source of sources) source.onended();
  const openBefore = contexts.filter(c => c.state !== 'closed').length;

  if (scenario === 'disconnect') elements.connectBtn.click();
  else if (scenario === 'error') socket.onmessage({ data: '{"type":"error","message":"no key"}' });
  else if (scenario === 'hangup') socket.onmessage({ data: '{"type":"hangup"}' });
  else socket.onclose({ code: scenario === 'crash' ? 1011 : 1000 });

  const result = {
    queued: sources.length,
    open_before: openBefore,
    cut_off: cutOff(),
    mic_stopped: micTracks[0].stopped === true,
    status: elements.status.textContent,
    speaking: !elements.playingIndicator.classList.contains('hidden'),
  };
  if (scenario === 'redial') {
    elements.connectBtn.click();
    await tick();
    result.cut_off_by_next_call = cutOff();
  } else {
    for (const source of sources) source.onended?.();
    result.speaking_after = !elements.playingIndicator.classList.contains('hidden');
  }
  result.open_contexts = contexts.filter(c => c.state !== 'closed').length;
  console.log(JSON.stringify(result));
})();
