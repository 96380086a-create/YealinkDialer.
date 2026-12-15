/* שולח לתוסף את הטקסט המסומן, כדי ש"חייג" יופיע בתפריט רק כשמסומן מספר */
(() => {
  let last = null, tm = null;
  function current() {
    const a = document.activeElement;
    if (a && (a.tagName === 'INPUT' || a.tagName === 'TEXTAREA') && typeof a.selectionStart === 'number') {
      try { return a.value.substring(a.selectionStart, a.selectionEnd); } catch (e) {}
    }
    return String(window.getSelection() || '');
  }
  function send() {
    const t = current().trim().slice(0, 64);
    if (t === last) return;
    last = t;
    try { chrome.runtime.sendMessage({ t: 'sel', text: t }); } catch (e) {}
  }
  document.addEventListener('selectionchange', () => { clearTimeout(tm); tm = setTimeout(send, 30); });
  document.addEventListener('mouseup', send, true);
  document.addEventListener('keyup', send, true);
  document.addEventListener('contextmenu', send, true);
})();
