# -*- coding: utf-8 -*-
"""
חייגן Yealink - מזהה מספרי טלפון במחשב ומחייג דרך טלפון Yealink IP (Action URI).

אפשרויות:
  * מקש קיצור (ברירת מחדל Ctrl+Shift+D): מסמנים מספר בכל תוכנה ולוחצים - מוצע חיוג.
    בלי סימון - נפתח חלון חיוג ידני.
  * מעקב אחרי הלוח: מעתיקים טקסט עם מספר טלפון - קופצת הצעה לחייג.
  * קישורי tel: / callto: - התוכנה נרשמת כתוכנת החיוג של Windows.
"""
import sys
import os
import re
import json
import queue
import socket
import threading
import urllib.parse
import tkinter as tk
from tkinter import messagebox

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

try:
    import urllib3
    urllib3.disable_warnings()
except Exception:
    pass

try:
    import keyboard  # מקשי קיצור גלובליים
except Exception:  # pragma: no cover
    keyboard = None

try:
    import pystray
    from PIL import Image, ImageDraw
except Exception:  # pragma: no cover
    pystray = None

IS_WIN = sys.platform == "win32"
if IS_WIN:
    import ctypes
    import winreg

APP_NAME = "YealinkDialer"
APP_TITLE = "חייגן Yealink"
IPC_PORT = 47651
FONT = ("Segoe UI", 10)
FONT_BIG = ("Segoe UI", 13, "bold")

CONFIG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

DEFAULTS = {
    "phone_ip": "",
    "username": "admin",
    "password": "",
    "https": False,
    "hotkey": "ctrl+shift+d",
    "clipboard_watch": True,
    "confirm": True,          # לבקש אישור לפני חיוג ממקש הקיצור
    "prefix": "",             # קידומת קו חוץ (למשל 9) אם המרכזייה דורשת
    "seen_allow_hint": False,
}


# ----------------------------------------------------------------------------
# הגדרות
# ----------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    except Exception:
        pass
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ----------------------------------------------------------------------------
# זיהוי מספרי טלפון (ישראל)
# ----------------------------------------------------------------------------
CANDIDATE_RE = re.compile(r"(?<![\w+*])[+*]?\(?\d[\d\s\-.()‐-―]{1,24}\d(?!\w)")

VALID_PATTERNS = [
    re.compile(r"0(?:5\d|7\d)\d{7}"),                # נייד / 07X
    re.compile(r"0[23489]\d{7}"),                     # קווי
    re.compile(r"1(?:800|700|599|801|809)\d{6}"),     # 1-800 / 1-700 / 1-599
    re.compile(r"\*\d{3,5}"),                         # כוכבית (*2700)
]


def normalize(raw, lenient=False):
    """מחזיר מספר לחיוג (ספרות בלבד, עם * או # אם יש) או None."""
    s = raw.strip()
    if not s:
        return None
    star = s.startswith("*")
    plus = s.startswith("+") or s.startswith("00")
    digits = re.sub(r"\D", "", s)
    if not digits:
        return None
    if star:
        return "*" + digits
    if s.startswith("00"):
        digits = digits[2:]
    if digits.startswith("972") and len(digits) in (11, 12):
        return "0" + digits[3:]
    if plus:
        # מספר בינלאומי שאינו ישראלי
        return ("00" + digits) if lenient else None
    return digits


def is_valid(num):
    return any(p.fullmatch(num) for p in VALID_PATTERNS)


def extract_numbers(text, lenient=False):
    found = []
    for m in CANDIDATE_RE.finditer(text or ""):
        tokens = re.split(r"\s+", m.group(0).strip())
        i = 0
        while i < len(tokens):
            hit = False
            for j in range(len(tokens), i, -1):
                n = normalize("".join(tokens[i:j]))
                if n and is_valid(n):
                    found.append(n)
                    i = j
                    hit = True
                    break
            if not hit:
                i += 1
    if not found and lenient and text:
        t = text.strip()
        if len(t) <= 40:
            m = re.fullmatch(r"[+*#]?[\d\s\-.()#*]+", t)
            if m:
                n = normalize(t, lenient=True)
                if n:
                    if t.endswith("#"):
                        n += "#"
                    if 2 <= len(re.sub(r"\D", "", n)) <= 16:
                        found.append(n)
    out = []
    for n in found:
        if n not in out:
            out.append(n)
    return out


def pretty(num):
    if num.startswith("*") or not num.isdigit():
        return num
    if len(num) == 10 and num.startswith("05") or len(num) == 10 and num.startswith("07"):
        return f"{num[:3]}-{num[3:6]}-{num[6:]}"
    if len(num) == 9 and num.startswith("0"):
        return f"{num[:2]}-{num[2:5]}-{num[5:]}"
    if len(num) == 10 and num.startswith("1"):
        return f"{num[0]}-{num[1:4]}-{num[4:7]}-{num[7:]}"
    return num


def parse_tel_uri(uri):
    u = urllib.parse.unquote(uri.strip())
    u = re.sub(r"^(tel|callto|sip):(//)?", "", u, flags=re.I)
    u = u.split(";")[0].split("?")[0].split("@")[0]
    nums = extract_numbers(u, lenient=True)
    return nums[0] if nums else None


# ----------------------------------------------------------------------------
# שליטה בטלפון Yealink
# ----------------------------------------------------------------------------
class YealinkPhone:
    def __init__(self, cfg):
        self.cfg = cfg

    def _url(self, key):
        scheme = "https" if self.cfg.get("https") else "http"
        return f"{scheme}://{self.cfg['phone_ip'].strip()}/servlet?key={key}"

    def _get(self, key, timeout=6):
        url = self._url(key)
        r = requests.get(url, timeout=timeout, verify=False)
        if r.status_code == 401 and self.cfg.get("username"):
            hdr = r.headers.get("WWW-Authenticate", "").lower()
            u, p = self.cfg["username"], self.cfg.get("password", "")
            auth = HTTPDigestAuth(u, p) if "digest" in hdr else HTTPBasicAuth(u, p)
            r = requests.get(url, auth=auth, timeout=timeout, verify=False)
        return r

    def dial(self, number):
        full = (self.cfg.get("prefix") or "") + number
        return self._get("number=" + urllib.parse.quote(full, safe="*"))

    def hangup(self):
        return self._get("CALLEND")

    def reachable(self):
        scheme = "https" if self.cfg.get("https") else "http"
        r = requests.get(f"{scheme}://{self.cfg['phone_ip'].strip()}/", timeout=4, verify=False)
        return r.status_code


def explain_error(exc_or_resp):
    if isinstance(exc_or_resp, requests.Response):
        c = exc_or_resp.status_code
        if c == 401:
            return "שם משתמש או סיסמה של הטלפון שגויים (הגדרות)."
        if c == 403:
            return ("הטלפון חוסם את המחשב. בממשק הטלפון: Features > Remote Control > "
                    "Action URI Allow IP List - הוסף את כתובת המחשב.")
        return f"הטלפון החזיר שגיאה {c}."
    if isinstance(exc_or_resp, requests.exceptions.Timeout):
        return "הטלפון לא מגיב. בדוק את כתובת ה-IP ושהטלפון מחובר לרשת."
    if isinstance(exc_or_resp, requests.exceptions.ConnectionError):
        return "אין חיבור לטלפון. בדוק את כתובת ה-IP בהגדרות."
    return f"שגיאה: {exc_or_resp}"


def local_ip_towards(ip):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((ip or "8.8.8.8", 80))
        a = s.getsockname()[0]
        s.close()
        return a
    except Exception:
        return "לא ידוע"


# ----------------------------------------------------------------------------
# Windows: לוח, רישום, הפעלה אוטומטית
# ----------------------------------------------------------------------------
def clipboard_seq():
    if IS_WIN:
        try:
            return ctypes.windll.user32.GetClipboardSequenceNumber()
        except Exception:
            return None
    return None


def launch_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    exe = sys.executable
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(w):
        exe = w
    return f'"{exe}" "{os.path.abspath(__file__)}"'


def set_autostart(enable):
    if not IS_WIN:
        return
    key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
        if enable:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass


def get_autostart():
    if not IS_WIN:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return False


def register_tel_handler():
    if not IS_WIN:
        return
    HK = winreg.HKEY_CURRENT_USER
    cmd = f'{launch_command()} "%1"'
    prog = APP_NAME + ".tel"

    def setv(path, name, value):
        with winreg.CreateKey(HK, path) as k:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)

    setv(rf"Software\Classes\{prog}", "", "URL:Tel (Yealink Dialer)")
    setv(rf"Software\Classes\{prog}", "URL Protocol", "")
    setv(rf"Software\Classes\{prog}\shell\open\command", "", cmd)
    cap = rf"Software\{APP_NAME}\Capabilities"
    setv(cap, "ApplicationName", APP_TITLE)
    setv(cap, "ApplicationDescription", "חיוג דרך טלפון Yealink")
    setv(cap + r"\URLAssociations", "tel", prog)
    setv(cap + r"\URLAssociations", "callto", prog)
    setv(r"Software\RegisteredApplications", APP_NAME, cap)
    # אם אין כלל תוכנה שמטפלת ב-tel: - נרשמים ישירות
    for proto in ("tel", "callto"):
        base = rf"Software\Classes\{proto}"
        setv(base, "", f"URL:{proto}")
        setv(base, "URL Protocol", "")
        setv(base + r"\shell\open\command", "", cmd)
    try:
        os.startfile("ms-settings:defaultapps")
    except Exception:
        pass


# ----------------------------------------------------------------------------
# אייקון
# ----------------------------------------------------------------------------
def make_icon():
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, 62, 62), fill=(22, 120, 210, 255))
    # שפופרת פשוטה
    d.rounded_rectangle((14, 14, 26, 30), radius=4, fill="white")
    d.rounded_rectangle((38, 34, 50, 50), radius=4, fill="white")
    d.line((20, 28, 22, 38, 30, 46, 40, 44), fill="white", width=8, joint="curve")
    return img


# ----------------------------------------------------------------------------
# האפליקציה
# ----------------------------------------------------------------------------
class App:
    def __init__(self, server_sock, initial_number=None):
        self.cfg = load_config()
        self.q = queue.Queue()
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_TITLE)
        self.popup = None
        self.popup_timer = None
        self.settings_win = None
        self.dialbox = None
        self.hotkey_handle = None
        self.last_seq = clipboard_seq()
        self.last_clip_text = self.get_clip()
        self.tray = None

        threading.Thread(target=self.serve_ipc, args=(server_sock,), daemon=True).start()
        self.setup_tray()
        self.register_hotkey()

        self.root.after(100, self.process_queue)
        self.root.after(800, self.poll_clipboard)
        if not self.cfg.get("phone_ip"):
            self.root.after(300, self.open_settings)
        if initial_number:
            self.q.put(("dial_now", initial_number))

    # ---------- תשתית ----------
    def serve_ipc(self, srv):
        while True:
            try:
                conn, _ = srv.accept()
                data = conn.recv(2048).decode("utf-8", "ignore")
                conn.close()
                if data.startswith("DIAL "):
                    self.q.put(("dial_now", data[5:]))
                elif data.startswith("SHOW"):
                    self.q.put(("dialbox",))
            except Exception:
                pass

    def process_queue(self):
        try:
            while True:
                ev = self.q.get_nowait()
                kind = ev[0]
                if kind == "hotkey":
                    self.on_hotkey()
                elif kind == "dial_now":
                    self.dial(ev[1])
                elif kind == "dialbox":
                    self.open_dialbox()
                elif kind == "settings":
                    self.open_settings()
                elif kind == "toggle_clip":
                    self.cfg["clipboard_watch"] = not self.cfg["clipboard_watch"]
                    save_config(self.cfg)
                    self.toast("מעקב אחרי הלוח " + ("הופעל" if self.cfg["clipboard_watch"] else "כובה"), 3)
                elif kind == "result":
                    self.show_result(*ev[1:])
                elif kind == "quit":
                    self.quit()
                    return
        except queue.Empty:
            pass
        self.root.after(100, self.process_queue)

    def get_clip(self):
        try:
            return self.root.clipboard_get()
        except Exception:
            return None

    def set_clip(self, text):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update()
        except Exception:
            pass

    # ---------- מגש מערכת ----------
    def setup_tray(self):
        if pystray is None:
            return
        M = pystray.MenuItem
        menu = pystray.Menu(
            M("חיוג ידני...", lambda: self.q.put(("dialbox",)), default=True),
            M("מעקב אחרי הלוח", lambda: self.q.put(("toggle_clip",)),
              checked=lambda item: self.cfg.get("clipboard_watch")),
            M("הגדרות...", lambda: self.q.put(("settings",))),
            pystray.Menu.SEPARATOR,
            M("יציאה", lambda: self.q.put(("quit",))),
        )
        self.tray = pystray.Icon(APP_NAME, make_icon(), APP_TITLE, menu)
        try:
            self.tray.run_detached()
        except Exception:
            threading.Thread(target=self.tray.run, daemon=True).start()

    def quit(self):
        try:
            if keyboard:
                keyboard.unhook_all()
        except Exception:
            pass
        try:
            if self.tray:
                self.tray.stop()
        except Exception:
            pass
        self.root.destroy()

    # ---------- מקש קיצור ----------
    def register_hotkey(self):
        if keyboard is None:
            return
        try:
            if self.hotkey_handle is not None:
                keyboard.remove_hotkey(self.hotkey_handle)
        except Exception:
            pass
        self.hotkey_handle = None
        hk = (self.cfg.get("hotkey") or "").strip()
        if not hk:
            return
        try:
            self.hotkey_handle = keyboard.add_hotkey(hk, lambda: self.q.put(("hotkey",)))
        except Exception as e:
            self.toast(f"מקש הקיצור '{hk}' לא תקין: {e}", 6)

    def on_hotkey(self, tries=0):
        held = False
        for k in ("shift", "ctrl", "alt", "windows"):
            try:
                held = held or keyboard.is_pressed(k)
            except Exception:
                pass
        if held and tries < 40:
            self.root.after(50, lambda: self.on_hotkey(tries + 1))
            return
        old = self.get_clip()
        before = clipboard_seq()
        before_text = old
        try:
            keyboard.send("ctrl+c")
        except Exception:
            pass
        self.root.after(250, lambda: self.after_copy(old, before, before_text))

    def after_copy(self, old, before_seq, before_text):
        text = self.get_clip()
        if IS_WIN:
            changed = clipboard_seq() != before_seq
        else:
            changed = text != before_text
        if not changed:
            text = ""
        elif old is not None:
            self.set_clip(old)
        self.last_seq = clipboard_seq()
        self.last_clip_text = self.get_clip()
        nums = extract_numbers(text, lenient=True) if text else []
        if not nums:
            self.open_dialbox()
        elif len(nums) == 1 and not self.cfg.get("confirm"):
            self.dial(nums[0])
        else:
            self.offer(nums[:5], "לחייג?", auto_close=None, focus=True)

    # ---------- מעקב לוח ----------
    def poll_clipboard(self):
        try:
            if self.cfg.get("clipboard_watch"):
                changed = False
                if IS_WIN:
                    seq = clipboard_seq()
                    if seq != self.last_seq:
                        self.last_seq = seq
                        changed = True
                        text = self.get_clip()
                else:
                    text = self.get_clip()
                    if text != self.last_clip_text:
                        changed = True
                if changed:
                    self.last_clip_text = text
                    if text and len(text) <= 3000:
                        nums = extract_numbers(text)
                        if nums:
                            self.offer(nums[:4], "זוהה מספר טלפון שהועתק", auto_close=12)
        except Exception:
            pass
        self.root.after(700, self.poll_clipboard)

    # ---------- חלונות קופצים ----------
    def close_popup(self):
        if self.popup_timer:
            try:
                self.root.after_cancel(self.popup_timer)
            except Exception:
                pass
            self.popup_timer = None
        if self.popup is not None:
            try:
                self.popup.destroy()
            except Exception:
                pass
            self.popup = None

    def _make_popup(self, title):
        self.close_popup()
        w = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        outer = tk.Frame(w, bg="#1678d2", padx=2, pady=2)
        outer.pack(fill="both", expand=True)
        body = tk.Frame(outer, bg="white", padx=12, pady=8)
        body.pack(fill="both", expand=True)
        head = tk.Frame(body, bg="white")
        head.pack(fill="x")
        tk.Button(head, text="✕", relief="flat", bg="white", bd=0, font=FONT,
                  command=self.close_popup, cursor="hand2").pack(side="left")
        tk.Label(head, text=title, bg="white", fg="#555", font=FONT).pack(side="right")
        w.bind("<Escape>", lambda e: self.close_popup())
        self.popup = w
        return w, body

    def _place_popup(self, w, auto_close, focus):
        w.update_idletasks()
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        ww, wh = w.winfo_reqwidth(), w.winfo_reqheight()
        w.geometry(f"+{sw - ww - 20}+{sh - wh - 70}")
        if auto_close:
            self.popup_timer = self.root.after(auto_close * 1000, self.close_popup)

            def stay(_e):
                if self.popup_timer:
                    self.root.after_cancel(self.popup_timer)
                    self.popup_timer = None
            w.bind("<Enter>", stay)
        if focus:
            w.focus_force()

    def offer(self, numbers, title, auto_close=12, focus=False):
        w, body = self._make_popup(title)
        for n in numbers:
            row = tk.Frame(body, bg="white")
            row.pack(fill="x", pady=3)
            tk.Label(row, text=pretty(n), bg="white", font=FONT_BIG).pack(side="right", padx=(10, 0))
            tk.Button(row, text="📞 חייג", font=FONT, bg="#1fa045", fg="white",
                      activebackground="#178a3a", relief="flat", padx=10, cursor="hand2",
                      command=lambda n=n: self.dial(n)).pack(side="left")
        w.bind("<Return>", lambda e: self.dial(numbers[0]))
        self._place_popup(w, auto_close, focus)

    def toast(self, msg, seconds=5, hangup=False, color="#222"):
        w, body = self._make_popup(APP_TITLE)
        tk.Label(body, text=msg, bg="white", fg=color, font=FONT, justify="right",
                 wraplength=330).pack(anchor="e", pady=(4, 2))
        if hangup:
            tk.Button(body, text="נתק שיחה", font=FONT, bg="#d23b2f", fg="white", relief="flat",
                      padx=10, cursor="hand2", command=self.hangup).pack(anchor="w", pady=(6, 0))
        self._place_popup(w, seconds, False)

    # ---------- חיוג ----------
    def dial(self, number):
        self.close_popup()
        if not self.cfg.get("phone_ip"):
            self.open_settings()
            return
        number = number.strip()
        self.toast(f"מחייג אל {pretty(number)} ...", 10)

        def work():
            try:
                r = YealinkPhone(self.cfg).dial(number)
                if r.status_code == 200:
                    self.q.put(("result", True, number, ""))
                else:
                    self.q.put(("result", False, number, explain_error(r)))
            except Exception as e:
                self.q.put(("result", False, number, explain_error(e)))
        threading.Thread(target=work, daemon=True).start()

    def show_result(self, ok, number, err):
        if ok:
            msg = f"✔ החיוג נשלח לטלפון: {pretty(number)}"
            secs = 8
            if not self.cfg.get("seen_allow_hint"):
                msg += ("\n\nבפעם הראשונה הטלפון עשוי להציג 'Allow remote control?' - "
                        "לחץ OK בטלפון (פעם אחת בלבד) ונסה שוב.")
                secs = 20
                self.cfg["seen_allow_hint"] = True
                save_config(self.cfg)
            self.toast(msg, secs, hangup=True)
        else:
            self.toast(f"✖ החיוג נכשל: {pretty(number)}\n{err}", 15, color="#b00020")

    def hangup(self):
        self.close_popup()

        def work():
            try:
                YealinkPhone(self.cfg).hangup()
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    # ---------- חיוג ידני ----------
    def open_dialbox(self):
        if self.dialbox is not None and self.dialbox.winfo_exists():
            self.dialbox.deiconify()
            self.dialbox.lift()
            self.dialbox.focus_force()
            return
        w = tk.Toplevel(self.root)
        self.dialbox = w
        w.title("חיוג - " + APP_TITLE)
        w.attributes("-topmost", True)
        w.resizable(False, False)
        f = tk.Frame(w, padx=14, pady=12)
        f.pack()
        tk.Label(f, text="מספר לחיוג:", font=FONT).pack(anchor="e")
        var = tk.StringVar()
        clip = self.get_clip() or ""
        pre = extract_numbers(clip, lenient=True)
        if pre:
            var.set(pre[0])
        e = tk.Entry(f, textvariable=var, font=FONT_BIG, width=18, justify="center")
        e.pack(pady=6)
        e.select_range(0, "end")
        e.focus_force()

        def go(_e=None):
            nums = extract_numbers(var.get(), lenient=True)
            if not nums:
                messagebox.showwarning(APP_TITLE, "לא זוהה מספר תקין.", parent=w)
                return
            w.destroy()
            self.dialbox = None
            self.dial(nums[0])
        tk.Button(f, text="📞 חייג", font=FONT, bg="#1fa045", fg="white", relief="flat",
                  padx=16, command=go).pack(fill="x")
        w.bind("<Return>", go)
        w.bind("<Escape>", lambda e: w.destroy())
        w.update_idletasks()
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        w.geometry(f"+{(sw - w.winfo_reqwidth()) // 2}+{(sh - w.winfo_reqheight()) // 3}")

    # ---------- הגדרות ----------
    def open_settings(self):
        if self.settings_win is not None and self.settings_win.winfo_exists():
            self.settings_win.deiconify()
            self.settings_win.lift()
            return
        w = tk.Toplevel(self.root)
        self.settings_win = w
        w.title("הגדרות - " + APP_TITLE)
        w.resizable(False, False)
        f = tk.Frame(w, padx=16, pady=12)
        f.pack()

        v = {
            "phone_ip": tk.StringVar(value=self.cfg["phone_ip"]),
            "username": tk.StringVar(value=self.cfg["username"]),
            "password": tk.StringVar(value=self.cfg["password"]),
            "hotkey": tk.StringVar(value=self.cfg["hotkey"]),
            "prefix": tk.StringVar(value=self.cfg["prefix"]),
            "https": tk.BooleanVar(value=self.cfg["https"]),
            "clipboard_watch": tk.BooleanVar(value=self.cfg["clipboard_watch"]),
            "confirm": tk.BooleanVar(value=self.cfg["confirm"]),
        }
        autostart = tk.BooleanVar(value=get_autostart())

        rows = [
            ("כתובת IP של הטלפון:", "phone_ip", False),
            ("שם משתמש (ממשק הטלפון):", "username", False),
            ("סיסמה:", "password", True),
            ("מקש קיצור:", "hotkey", False),
            ("קידומת קו חוץ (אם צריך):", "prefix", False),
        ]
        for i, (label, key, secret) in enumerate(rows):
            tk.Label(f, text=label, font=FONT).grid(row=i, column=1, sticky="e", pady=3)
            tk.Entry(f, textvariable=v[key], font=FONT, width=24,
                     show="•" if secret else "").grid(row=i, column=0, sticky="w", pady=3)
        r = len(rows)
        checks = [
            ("מעקב אחרי הלוח (הצעת חיוג כשמעתיקים מספר)", v["clipboard_watch"]),
            ("אישור לפני חיוג ממקש הקיצור", v["confirm"]),
            ("הטלפון עובד ב-HTTPS", v["https"]),
            ("הפעלה אוטומטית עם Windows", autostart),
        ]
        for j, (label, var) in enumerate(checks):
            tk.Checkbutton(f, text=label, variable=var, font=FONT, anchor="e").grid(
                row=r + j, column=0, columnspan=2, sticky="e")
        r += len(checks)

        info = tk.Label(f, font=FONT, fg="#1678d2", justify="right", wraplength=380)
        info.grid(row=r, column=0, columnspan=2, sticky="e", pady=(10, 4))

        def refresh_info(*_):
            ip = local_ip_towards(v["phone_ip"].get().strip())
            info.config(text=f"כתובת המחשב הזה: {ip}\nיש להוסיף אותה בממשק הטלפון:\n"
                             "Features > Remote Control > Action URI Allow IP List")
        refresh_info()
        v["phone_ip"].trace_add("write", refresh_info)

        status = tk.Label(f, font=FONT, fg="#333", justify="right", wraplength=380)
        status.grid(row=r + 1, column=0, columnspan=2, sticky="e")

        def collect():
            for k, var in v.items():
                val = var.get()
                self.cfg[k] = val.strip() if isinstance(val, str) and k != "password" else val
            return self.cfg

        def test():
            cfg = dict(collect())
            if not cfg["phone_ip"]:
                status.config(text="יש להזין כתובת IP.", fg="#b00020")
                return
            status.config(text="בודק...", fg="#333")

            def work():
                try:
                    code = YealinkPhone(cfg).reachable()
                    msg, col = (f"✔ הטלפון נמצא ברשת (קוד {code}).", "#1a7f37")
                except Exception as e:
                    msg, col = ("✖ " + explain_error(e), "#b00020")
                self.root.after(0, lambda: status.config(text=msg, fg=col))
            threading.Thread(target=work, daemon=True).start()

        def save():
            collect()
            save_config(self.cfg)
            self.register_hotkey()
            try:
                set_autostart(autostart.get())
            except Exception as e:
                messagebox.showwarning(APP_TITLE, f"לא ניתן לשנות הפעלה אוטומטית: {e}", parent=w)
            w.destroy()
            self.settings_win = None
            self.toast("ההגדרות נשמרו.", 3)

        def reg_tel():
            try:
                register_tel_handler()
                messagebox.showinfo(APP_TITLE,
                    "נרשם בהצלחה.\nבחלון 'אפליקציות ברירת מחדל' שנפתח, חפש TEL "
                    "ובחר '" + APP_TITLE + "'.", parent=w)
            except Exception as e:
                messagebox.showerror(APP_TITLE, f"שגיאה ברישום: {e}", parent=w)

        btns = tk.Frame(f)
        btns.grid(row=r + 2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        tk.Button(btns, text="שמור", font=FONT, bg="#1678d2", fg="white", relief="flat",
                  padx=14, command=save).pack(side="right", padx=3)
        tk.Button(btns, text="בדיקת חיבור", font=FONT, command=test).pack(side="right", padx=3)
        tk.Button(btns, text="חיוג ניסיון...", font=FONT,
                  command=lambda: (collect(), self.open_dialbox())).pack(side="right", padx=3)
        if IS_WIN:
            tk.Button(btns, text="קישורי tel: בדפדפן", font=FONT,
                      command=reg_tel).pack(side="left", padx=3)
        w.protocol("WM_DELETE_WINDOW", lambda: (w.destroy(), setattr(self, "settings_win", None)))

    def run(self):
        self.root.mainloop()


# ----------------------------------------------------------------------------
def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    number = parse_tel_uri(arg) if arg and not arg.startswith("--") else None

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", IPC_PORT))
        srv.listen(5)
    except OSError:
        # התוכנה כבר רצה - מעבירים לה את הבקשה
        try:
            c = socket.create_connection(("127.0.0.1", IPC_PORT), timeout=3)
            c.sendall((f"DIAL {number}" if number else "SHOW").encode("utf-8"))
            c.close()
        except Exception:
            pass
        return

    if IS_WIN:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    App(srv, initial_number=number).run()


if __name__ == "__main__":
    main()
