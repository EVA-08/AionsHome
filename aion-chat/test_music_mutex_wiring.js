const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = __dirname;
const read = (rel) => fs.readFileSync(path.join(root, rel), 'utf8');

const chatHtml = read('static/chat.html');
const chatroomHtml = read('static/chatroom.html');
const stationHtml = read('static/music-station.html');
const chatJs = read('static/chat.js');
const chatroomJs = read('static/chatroom.js');
const stationJs = read('static/music-station.js');

function assertBefore(html, first, second, label) {
  const a = html.indexOf(first);
  const b = html.indexOf(second);
  assert.ok(a >= 0, `${label}: missing ${first}`);
  assert.ok(b >= 0, `${label}: missing ${second}`);
  assert.ok(a < b, `${label}: ${first} must load before ${second}`);
}

assertBefore(chatHtml, '/static/music-mutex.js', '/static/chat.js', 'chat.html');
assertBefore(chatroomHtml, '/static/music-mutex.js', '/static/chatroom.js', 'chatroom.html');
assertBefore(stationHtml, '/static/music-mutex.js', '/static/music-station.js', 'music-station.html');

// chat.js: mutex attach, takeover handling and autoplay suppression.
assert.match(chatJs, /AionMusicMutex\?\.attachAudio\(audio,\s*'chat'[\s\S]{0,240}ws\.send\(JSON\.stringify\(payload\)\)/);
assert.match(chatJs, /type\s*===\s*["']desktop_music_takeover["'][\s\S]{0,160}handleDesktopTakeover\(data\)/);
assert.match(chatJs, /msg\.type\s*===\s*["']desktop_music_takeover["']|type\s*===\s*["']desktop_music_takeover["']/);
assert.ok((chatJs.match(/shouldSuppressAutoplay\(\)/g) || []).length >= 4, 'chat.js autoplay guards');
assert.ok((chatJs.match(/desktop_handled/g) || []).length >= 4, 'chat.js desktop_handled guards');
assert.match(chatJs, /data\.type === ["']music["'][\s\S]{0,360}desktop_handled/);

// chatroom.js: attach with crWs send callback, SSE + WS takeover and guards.
assert.match(chatroomJs, /AionMusicMutex\?\.attachAudio\(audio,\s*'chatroom'[\s\S]{0,260}crWs\.send\(JSON\.stringify\(payload\)\)/);
assert.match(chatroomJs, /case 'desktop_music_takeover':[\s\S]{0,120}handleDesktopTakeover\(data\)/);
assert.match(chatroomJs, /data\.type === 'desktop_music_takeover'[\s\S]{0,120}handleDesktopTakeover\(data\.data\)/);
assert.ok((chatroomJs.match(/shouldSuppressAutoplay\(\)/g) || []).length >= 2, 'chatroom.js autoplay guards');
assert.ok((chatroomJs.match(/desktop_handled/g) || []).length >= 2, 'chatroom.js desktop_handled guards');

// music-station.js: attach its audio element and listen on a standalone WS.
assert.match(stationJs, /AionMusicMutex\?\.attachAudio\(audio,\s*'music_station'\)/);
assert.match(stationJs, /AionMusicMutex\?\.connectStandaloneWs\(\)/);
assert.ok(stationJs.indexOf("attachAudio(audio, 'music_station')") > stationJs.indexOf('bindEvents();'));

console.log('test_music_mutex_wiring.js: all assertions passed');
