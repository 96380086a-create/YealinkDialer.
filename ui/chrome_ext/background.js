/* חייגן Yealink - תוסף לכרום / Edge */
importScripts('config.js');
const MENU = 'yd-dial';
const VALID = [/^0(?:5\d|7\d)\d{7}$/, /^0[23489]\d{7}$/, /^1(?:800|700|599|801|809)\d{6}$/, /^\*\d{3,5}$/];
const valid = n => VALID.some(r => r.test(n));

function norm(text) {
  let t = (text || '').trim().replace(/^[‎‏‪-‮﻿\s]+|[‎‏‪-‮﻿\s]+$/g, '');
  if (!t || t.length > 32 || !/^[+*]?[\d\s\-.,()\/‐-―]+$/.test(t)) return null;
  const star = t.startsWith('*'), plus = t.startsWith('+') || t.startsWith('00');
  let d = t.replace(/\D/g, '');
  if (!d) return null;
  let n;
  if (star) n = '*' + d;
  else {
    if (t.startsWith('00')) d = d.slice(2);
    if (d.startsWith('972') && (d.length === 11 || d.length === 12)) n = '0' + d.slice(3);
    else if (plus) return null;
    else n = d;
  }
  if (!valid(n) && CFG.suffix && n.endsWith(CFG.suffix)) {
    const b = n.slice(0, -CFG.suffix.length);
    if (valid(b)) n = b;
  }
  return valid(n) ? n : null;
}
function pretty(n) {
  if (/^05\d{8}$/.test(n) || /^07\d{8}$/.test(n)) return `${n.slice(0, 3)}-${n.slice(3, 6)}-${n.slice(6)}`;
  if (/^0[23489]\d{7}$/.test(n)) return `${n.slice(0, 2)}-${n.slice(2)}`;
  if (/^1\d{9}$/.test(n)) return `${n.slice(0, 1)}-${n.slice(1, 4)}-${n.slice(4, 7)}-${n.slice(7)}`;
  return n;
}
const base = () => `http://127.0.0.1:${CFG.port}`;

function setup() {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: MENU, title: '📞 חייג', contexts: ['selection'], visible: false }, () => void chrome.runtime.lastError);
  });
  fetch(`${base()}/ping?k=${CFG.token}`).catch(() => {});
}
chrome.runtime.onInstalled.addListener(setup);
chrome.runtime.onStartup.addListener(setup);

chrome.runtime.onMessage.addListener(m => {
  if (!m || m.t !== 'sel') return;
  const n = norm(m.text);
  chrome.contextMenus.update(MENU, { visible: !!n, title: n ? `📞 חייג ${pretty(n)}` : '📞 חייג' }, () => void chrome.runtime.lastError);
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== MENU) return;
  const n = norm(info.selectionText);
  if (!n) return;
  try {
    const r = await fetch(`${base()}/dial?n=${encodeURIComponent(n)}&k=${CFG.token}`);
    if (!r.ok) throw new Error('http ' + r.status);
  } catch (e) {
    // החייגן לא פועל? מנסים דרך קישור tel: (נפתח בחייגן אם הוא רשום לכך)
    if (tab && tab.id >= 0) chrome.tabs.update(tab.id, { url: 'tel:' + n });
  }
});
