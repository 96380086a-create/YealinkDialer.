# -*- coding: utf-8 -*-
"""
חייגן Yealink - חיוג מהמחשב דרך טלפון Yealink IP, התראות על שיחות נכנסות,
אנשי קשר, היסטוריה ומועדפים.
"""
import sys
import os
import re
import csv
import json
import time
import uuid
import queue
import socket
import threading
import subprocess
import shutil
import urllib.parse

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

try:
    import urllib3
    urllib3.disable_warnings()
except Exception:
    pass

try:
    import keyboard
except Exception:  # pragma: no cover
    keyboard = None

try:
    import pystray
    from PIL import Image, ImageDraw
except Exception:  # pragma: no cover
    pystray = None

_WEBVIEW_ERR = ""
try:
    import webview
except Exception as _e:  # pragma: no cover
    webview = None
    _WEBVIEW_ERR = repr(_e)

APP_VERSION = "2.14.1"
APP_NAME = "YealinkDialer"
APP_TITLE = "חייגן Yealink"
REPO = "96380086a-create/YealinkDialer."
IPC_PORT = 47651
IS_WIN = sys.platform == "win32"
if IS_WIN:
    import ctypes
    import winreg

BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
UI_DIR = os.path.join(BASE_DIR, "ui")
DATA_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
CONTACTS_PATH = os.path.join(DATA_DIR, "contacts.json")
HISTORY_PATH = os.path.join(DATA_DIR, "history.json")

import logging
try:
    os.makedirs(DATA_DIR, exist_ok=True)
    logging.basicConfig(filename=os.path.join(DATA_DIR, "app.log"), level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", encoding="utf-8")
except Exception:
    pass
log = logging.getLogger("dialer")

DEFAULTS = {
    "phone_ip": "",
    "username": "admin",
    "password": "",
    "https": False,
    "hotkey": "ctrl+shift+d",
    "clipboard_watch": True,
    "confirm": True,
    "prefix": "",
    "theme": "auto",           # auto / light / dark
    "incoming_popup": True,
    "event_port": 47652,
    "auto_update": True,
    "seen_allow_hint": False,
    "ring_enable": True,
    "incall_popup": True,
    "strip_suffix_enable": True,   # הסרת סיומת קבועה (201) מכל מספר, בכל מקום
    "strip_suffix": "201",
    # קבוצות אנשי קשר: שם, צבע, והאם להציג את שם הקבוצה בחלון שיחה נכנסת
    "groups": [{"name": "כללי", "color": "#64748b", "show_incoming": False}],
    "phone_mac": "",           # מזהה החומרה של הטלפון - לזיהוי גם אחרי שהכתובת משתנה
    "phone_model": "",
    "events_pc_ip": "",        # כתובת המחשב שהוגדרה בטלפון לדיווחים
    "auto_find_phone": True,
    "rclick_bubble": True,        # כפתור "חייג" ליד התפריט בקליק ימני על מספר מסומן
    "ext_token": "",              # סוד משותף עם התוסף לכרום
    "ext_seen": 0,      # חלון קטן בזמן שיחה: משך + מקלדת שלוחות
    "ring_file": "",           # קובץ WAV מותאם (ריק = צלצול מובנה)
    "ring_volume": 70,
    "ring_style": "default",
    "accent": "blue",          # blue / green / purple / orange / teal / pink
    "answer_style": "buttons", # buttons / slide
    "duck_mode": "mute",       # off / lower / mute - מוזיקה ושאר צלילים במחשב
    "duck_when": "ring",       # ring / answer
    # שמות המקשים שנשלחים לטלפון (ניתן לשנות אם הקושחה שונה)
    "keys": {"hangup": "CALLEND", "answer": "OK", "reject": "X",
             "mute": "MUTE", "hold": "F_HOLD", "star": "STAR", "pound": "POUND",
             "swap": "ASW:{held_id}"},
}

EVENT_DEFS = [
    # (שם פנימי, פרמטר בטלפון, שם בממשק הטלפון)
    ("incoming", "action_url.incoming_call", "Incoming Call"),
    ("outgoing", "action_url.outgoing_call", "Outgoing Call"),
    ("established", "action_url.call_established", "Established"),
    ("terminated", "action_url.call_terminated", "Terminated"),
    ("hold", "action_url.hold", "Hold"),
    ("unhold", "action_url.unhold", "UnHold"),
    ("idle", "action_url.busy_to_idle", "Busy To Idle"),
    ("busy", "action_url.idle_to_busy", "Idle To Busy"),
    ("onhook", "action_url.on_hook", "On Hook"),
    ("reject", "action_url.reject_incoming_call", "Reject Incoming Call"),
    ("forward", "action_url.forward_incoming_call", "Forward Incoming Call"),
    ("remotecancel", "action_url.call_remote_canceled", "Call Remote Canceled"),
    ("remotebusy", "action_url.remote_busy", "Remote Busy"),
    ("cancelout", "action_url.cancel_callout", "Cancel Call Out"),
    ("transfer", "action_url.transfer_finished", "Transfer Finished"),
]
EVENTS = [e[0] for e in EVENT_DEFS]
EVENT_PARAMS = {e[0]: e[1] for e in EVENT_DEFS}
EVENT_LABELS = {e[0]: e[2] for e in EVENT_DEFS}
RING_TIMEOUT = 120      # שיחה נכנסת שמצלצלת יותר מזה - נחשבת שהסתיימה
DIAL_TIMEOUT = 120      # שיחה יוצאת שלא התחברה


# ============================================================================
# אחסון
# ============================================================================
def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


_WRITE_LOCK = threading.Lock()


def _write_json(path, data):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _WRITE_LOCK:     # שני תהליכונים ששומרים יחד לא ידרסו זה את זה
        tmp = f"{path}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        for i in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.1)


def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    saved = _read_json(CONFIG_PATH, {})
    if saved and not saved.get("_mig_suffix_263"):
        # מגרסה 2.6.3: הסרת 201 פעילה כברירת מחדל גם למי שהתקין קודם
        saved["strip_suffix_enable"] = True
        saved["_mig_suffix_263"] = True
    keys = dict(cfg["keys"])
    keys.update(saved.get("keys") or {})
    cfg.update(saved)
    cfg["keys"] = keys
    cfg["_mig_suffix_263"] = True
    _ACTIVE_CFG.clear()
    _ACTIVE_CFG.update(cfg)
    return cfg


def save_config(cfg):
    _ACTIVE_CFG.clear()
    _ACTIVE_CFG.update(cfg)
    _write_json(CONFIG_PATH, cfg)


# ============================================================================
# מספרי טלפון
# ============================================================================
CANDIDATE_RE = re.compile(r"(?<![\w+*])[+*]?\(?\d[\d\s\-.()‐-―]{1,24}\d(?!\w)")
VALID_PATTERNS = [
    re.compile(r"0(?:5\d|7\d)\d{7}"),
    re.compile(r"0[23489]\d{7}"),
    re.compile(r"1(?:800|700|599|801|809)\d{6}"),
    re.compile(r"\*\d{3,5}"),
]


def normalize(raw, lenient=False):
    s = (raw or "").strip()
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
        return ("00" + digits) if lenient else None
    return digits


EXT_RE = re.compile(r"^(.*?)\s*([,;]|\s+(?:שלוחה|ext\.?|x)\s*)(.*)$", re.I)


def split_ext(raw):
    """'03-5653030,2,1' -> ('03-5653030', ',2,1'). פסיק = המתנה של 2 שניות."""
    s = (raw or "").strip()
    m = EXT_RE.match(s)
    if not m or not re.search(r"\d", m.group(1)):
        return s, ""
    tail = re.sub(r"[^\d*#,]", "", m.group(2).replace(";", ",") + m.group(3))
    if not tail.startswith(","):
        tail = "," + tail
    if not re.search(r"[\d*#]", tail):
        return m.group(1).strip(), ""
    return m.group(1).strip(), tail


def is_valid(num):
    return any(p.fullmatch(num) for p in VALID_PATTERNS)


def extract_numbers(text, lenient=False):
    found = []
    if _ACTIVE_CFG.get("strip_suffix_enable"):
        # מספר עם סיומת (למשל 0501234567201) אינו "תקין" - מסירים קודם את הסיומת
        def _fix(m):
            raw = m.group(0)
            n = normalize(raw)
            if n and not is_valid(n):
                st = strip_suffix(n)
                if st != n:
                    return " " + st + " "
            return raw
        text = CANDIDATE_RE.sub(_fix, text or "")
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
        if len(t) <= 40 and re.fullmatch(r"[+*#]?[\d\s\-.()#*]+", t):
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
    num = num or ""
    if "," in num:
        b, e = num.split(",", 1)
        return pretty(b) + " ," + e
    if num.startswith("*") or not num.isdigit():
        return num
    if len(num) == 10 and num[:2] in ("05", "07"):
        return f"{num[:3]}-{num[3:6]}-{num[6:]}"
    if len(num) == 9 and num.startswith("0"):
        return f"{num[:2]}-{num[2:5]}-{num[5:]}"
    if len(num) == 10 and num.startswith("1"):
        return f"{num[0]}-{num[1:4]}-{num[4:7]}-{num[7:]}"
    return num


_ACTIVE_CFG = {}


def strip_suffix(num, cfg=None):
    """מסיר סיומת קבועה מסוף המספר - רק אם בלי הסיומת נשאר מספר תקין, והמספר המלא אינו תקין."""
    cfg = cfg if cfg is not None else _ACTIVE_CFG
    if not cfg.get("strip_suffix_enable") or not num or num.startswith("*"):
        return num
    if "," in num:   # מספר עם שלוחה מוכנה: מטפלים רק בחלק של המספר
        b, e = num.split(",", 1)
        return strip_suffix(b, cfg) + "," + e
    d = re.sub(r"\D", "", num)
    for suf in re.split(r"[,\s]+", str(cfg.get("strip_suffix") or "")):
        suf = re.sub(r"\D", "", suf)
        if suf and d.endswith(suf) and len(d) > len(suf):
            base = d[:-len(suf)]
            if is_valid(base) and not is_valid(d):
                return base
    return num


def parse_tel_uri(uri):
    u = urllib.parse.unquote(uri.strip())
    u = re.sub(r"^(tel|callto|sip):(//)?", "", u, flags=re.I)
    u = u.split(";")[0].split("?")[0].split("@")[0]
    nums = extract_numbers(u, lenient=True)
    return nums[0] if nums else None


def number_from_sip(remote):
    """'sip:0501234567@10.0.0.1:5060' -> '0501234567'"""
    r = urllib.parse.unquote(remote or "").strip().strip("<>\"' ")
    r = re.sub(r"^(sips?|tel):", "", r, flags=re.I)
    user = r.split("@")[0]
    n = normalize(user, lenient=True)
    return n or user


def digits_key(num):
    d = re.sub(r"\D", "", (num or "").split(",")[0])
    if d.startswith("972"):
        d = "0" + d[3:]
    return d


# ============================================================================
# אנשי קשר והיסטוריה
# ============================================================================
class Store:
    def __init__(self):
        self.lock = threading.RLock()
        self.contacts = _read_json(CONTACTS_PATH, [])
        for c in self.contacts:
            c.setdefault("group", "כללי")
        self.history = _read_json(HISTORY_PATH, [])

    # ---- contacts
    def save_contacts(self):
        with self.lock:
            _write_json(CONTACTS_PATH, self.contacts)

    def upsert_contact(self, c):
        with self.lock:
            phones = []
            for p in c.get("phones") or []:
                base, ext = split_ext(str(p))
                n = normalize(base, lenient=True)
                if n:
                    n = strip_suffix(n) + ext
                if n and n not in phones:
                    phones.append(n)
            item = {"id": c.get("id") or uuid.uuid4().hex[:10],
                    "name": (c.get("name") or "").strip() or (pretty(phones[0]) if phones else "ללא שם"),
                    "phones": phones, "fav": bool(c.get("fav")),
                    "note": (c.get("note") or "").strip(),
                    "group": (c.get("group") or "").strip() or DEFAULT_GROUP}
            for i, old in enumerate(self.contacts):
                if old["id"] == item["id"]:
                    self.contacts[i] = item
                    break
            else:
                self.contacts.append(item)
            self.contacts.sort(key=lambda x: x["name"])
            self.save_contacts()
            return item

    def delete_contact(self, cid):
        with self.lock:
            self.contacts = [c for c in self.contacts if c["id"] != cid]
            self.save_contacts()

    def find_by_number(self, num):
        k = digits_key(num)
        if not k:
            return None
        with self.lock:
            for c in self.contacts:
                for p in c["phones"]:
                    if digits_key(p) == k:
                        return c
        return None

    def name_for(self, num):
        c = self.find_by_number(num)
        return c["name"] if c else ""

    def search(self, q, limit=50):
        q = (q or "").strip().lower()
        qd = re.sub(r"\D", "", q)
        out = []
        with self.lock:
            for c in self.contacts:
                if not q or q in c["name"].lower() or (qd and any(qd in digits_key(p) for p in c["phones"])):
                    out.append(c)
                    if len(out) >= limit:
                        break
        return out

    def favorites(self):
        with self.lock:
            return [c for c in self.contacts if c.get("fav") and c["phones"]]

    @staticmethod
    def rows_have_group(rows):
        for r in rows[:1]:
            return any(str(k).strip().lower() in GROUP_HEADERS for k in r.keys() if k)
        return False

    def import_rows(self, rows, default_group=None):
        """rows: list of dict (header->value). מחזיר כמה נוספו."""
        added = 0
        self.last_import_groups = set()
        for r in rows:
            low = {str(k).strip().lower(): ("" if v is None else str(v)).strip() for k, v in r.items() if k}
            name = ""
            for k in ("name", "שם", "שם מלא", "full name", "display name", "שם איש קשר"):
                if low.get(k):
                    name = low[k]
                    break
            if not name:
                first = low.get("first name") or low.get("given name") or low.get("שם פרטי") or ""
                last = low.get("last name") or low.get("family name") or low.get("שם משפחה") or ""
                name = (first + " " + last).strip()
            phones = []
            for k, v in low.items():
                if any(w in k for w in ("phone", "טלפון", "נייד", "mobile", "tel", "פלאפון")) and v:
                    for part in re.split(r"[:;,/|]| ::: ", v):
                        n = normalize(part, lenient=True)
                        if n and len(re.sub(r"\D", "", n)) >= 3 and n not in phones:
                            phones.append(n)
            if not phones:
                for k, v in low.items():
                    if k in GROUP_HEADERS or k in ("הערה", "note", "notes"):
                        continue
                    nums = extract_numbers(v)
                    for n in nums:
                        if n not in phones:
                            phones.append(n)
            if not phones:
                continue
            if not name:
                for v in low.values():
                    if v and not re.search(r"\d{3}", v):
                        name = v
                        break
            group = ""
            for k in GROUP_HEADERS:
                if low.get(k):
                    group = low[k].strip()
                    break
            group = group or default_group or ""
            fav = (low.get("מועדף") or low.get("favorite") or "").strip().lower() in ("כן", "yes", "1", "true", "v", "x", "✓")
            note = low.get("הערה") or low.get("note") or low.get("notes") or ""
            if group:
                self.last_import_groups.add(group)
            existing = None
            for p in phones:
                existing = self.find_by_number(p)
                if existing:
                    break
            if existing:
                merged = existing["phones"] + [p for p in phones if p not in existing["phones"]]
                upd = dict(existing, phones=merged)
                if group:
                    upd["group"] = group
                if fav:
                    upd["fav"] = True
                if note and not existing.get("note"):
                    upd["note"] = note
                self.upsert_contact(upd)
            else:
                self.upsert_contact({"name": name, "phones": phones, "group": group, "fav": fav, "note": note})
                added += 1
        return added

    # ---- history
    def save_history(self):
        with self.lock:
            self.history = self.history[-1000:]
            _write_json(HISTORY_PATH, self.history)

    def add_history(self, direction, number, duration=None, source="app"):
        number = strip_suffix(number)
        with self.lock:
            now = time.time()
            # מניעת כפילות: חיוג מהתוכנה + אירוע "יוצאת" מהטלפון
            if direction == "out":
                for h in reversed(self.history[-5:]):
                    if h["dir"] == "out" and digits_key(h["number"]).endswith(digits_key(number)[-9:]) \
                            and now - h["ts"] < 20:
                        return h
            item = {"id": uuid.uuid4().hex[:10], "ts": now, "dir": direction,
                    "number": number, "duration": duration, "seen": direction != "missed"}
            self.history.append(item)
            self.save_history()
            return item

    def update_last_out(self, number, duration):
        with self.lock:
            k = digits_key(number)[-9:]
            for h in reversed(self.history[-10:]):
                if h["dir"] == "out" and digits_key(h["number"]).endswith(k):
                    h["duration"] = duration
                    self.save_history()
                    return

    def unseen_missed(self):
        with self.lock:
            return sum(1 for h in self.history if h["dir"] == "missed" and not h.get("seen"))

    def mark_seen(self):
        with self.lock:
            for h in self.history:
                h["seen"] = True
            self.save_history()


DEFAULT_GROUP = "כללי"
GROUP_COLORS = ["#2563eb", "#16a34a", "#9333ea", "#ea580c", "#0891b2", "#db2777", "#ca8a04", "#4f46e5", "#0d9488", "#dc2626"]
GROUP_HEADERS = ("קבוצה", "group", "category", "קטגוריה", "מחזור")


def ensure_groups(cfg, names):
    """מוסיף לקבוצות בהגדרות כל שם קבוצה שעוד לא קיים. מחזיר True אם נוסף משהו."""
    groups = cfg.setdefault("groups", [])
    have = {g["name"] for g in groups}
    if DEFAULT_GROUP not in have:
        groups.insert(0, {"name": DEFAULT_GROUP, "color": "#64748b", "show_incoming": False})
        have.add(DEFAULT_GROUP)
    added = False
    for n in names:
        n = (n or "").strip()
        if n and n not in have:
            groups.append({"name": n, "color": GROUP_COLORS[(len(groups) - 1) % len(GROUP_COLORS)], "show_incoming": False})
            have.add(n)
            added = True
    return added


TEMPLATE_COLS = ["שם", "טלפון", "טלפון 2", "טלפון 3", "קבוצה", "מועדף", "הערה"]


def write_contacts_xlsx(path, contacts, group_names, example=False):
    """קובץ Excel בתבנית החייגן: גיליון אנשי קשר (עם רשימה נפתחת לקבוצה), גיליון קבוצות, גיליון הוראות."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.worksheet.datavalidation import DataValidation
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "אנשי קשר"
    ws.sheet_view.rightToLeft = True
    head_font = Font(name="Arial", bold=True, color="FFFFFF", size=11)
    head_fill = PatternFill("solid", fgColor="1E40AF")
    body_font = Font(name="Arial", size=11)
    thin = Side(style="thin", color="D5DBE6")
    ws.append(TEMPLATE_COLS)
    for c in ws[1]:
        c.font, c.fill = head_font, head_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 22
    rows = []
    for c in contacts:
        ph = (list(c.get("phones") or []) + ["", "", ""])[:3]
        rows.append([c.get("name", "")] + ph + [c.get("group") or DEFAULT_GROUP, "כן" if c.get("fav") else "", c.get("note", "")])
    if example:
        rows = [["ישראל ישראלי", "050-1234567", "03-6123456", "", "מחזור 9", "כן", "דוגמה: אפשר למחוק את השורה"],
                ["משה כהן", "052-7654321", "", "", "כללי", "", ""]]
    for r in rows:
        ws.append(r)
    widths = [24, 16, 16, 16, 16, 9, 34]
    for i, w in enumerate(widths):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i + 1)].width = w
    last = max(len(rows) + 1, 1000)
    for row in ws.iter_rows(min_row=2, max_row=len(rows) + 1):
        for c in row:
            c.font = body_font
            c.border = Border(bottom=thin)
    for col in "BCD":   # מספרים כטקסט, שאפס בהתחלה לא ייעלם
        for r in range(2, last + 1):
            ws[f"{col}{r}"].number_format = "@"
    ws.freeze_panes = "A2"
    # גיליון קבוצות + רשימה נפתחת
    gs = wb.create_sheet("קבוצות")
    gs.sheet_view.rightToLeft = True
    gs.append(["קבוצות (אפשר להוסיף שורות)"])
    gs["A1"].font, gs["A1"].fill = head_font, head_fill
    gs.column_dimensions["A"].width = 30
    names = list(dict.fromkeys([DEFAULT_GROUP] + list(group_names) + (["מחזור 9", "מחזור 10"] if example else [])))
    for n in names:
        gs.append([n])
    for r in gs.iter_rows(min_row=2):
        r[0].font = body_font
    dv = DataValidation(type="list", formula1="='קבוצות'!$A$2:$A$200", allow_blank=True, showErrorMessage=False)
    dv.add(f"E2:E{last}")
    ws.add_data_validation(dv)
    dv2 = DataValidation(type="list", formula1='"כן"', allow_blank=True, showErrorMessage=False)
    dv2.add(f"F2:F{last}")
    ws.add_data_validation(dv2)
    # הוראות
    hs = wb.create_sheet("הוראות")
    hs.sheet_view.rightToLeft = True
    hs.column_dimensions["A"].width = 95
    lines = [
        ("איך ממלאים את הקובץ", True),
        ("1. כל שורה בגיליון \"אנשי קשר\" היא איש קשר אחד. חובה: שם וטלפון.", False),
        ("2. טלפון 2 וטלפון 3: לא חובה. אפשר לכתוב עם מקפים או בלי (050-1234567 או 0501234567).", False),
        ("3. קבוצה: בוחרים מהרשימה הנפתחת. שורה בלי קבוצה תשויך לקבוצה \"כללי\".", False),
        ("4. כדי להוסיף קבוצה חדשה, מוסיפים שורה בגיליון \"קבוצות\". היא תופיע ברשימה הנפתחת.", False),
        ("5. מועדף: כותבים \"כן\" כדי שאיש הקשר יופיע במועדפים.", False),
        ("6. שלוחה מוכנה: אפשר לכתוב אחרי המספר פסיק ושלוחה, למשל 03-5653030,2", False),
        ("7. בחייגן: אנשי קשר > ייבוא, ובוחרים את הקובץ. מספר שכבר קיים יתעדכן ולא ישוכפל.", False),
        ("שורות הדוגמה בגיליון \"אנשי קשר\" אפשר למחוק או לדרוס.", False),
    ]
    for t, b in lines:
        hs.append([t])
        hs.cell(hs.max_row, 1).font = Font(name="Arial", size=13 if b else 11, bold=b)
    wb.active = 0
    wb.save(path)


def read_contacts_file(path):
    rows = []
    if path.lower().endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb["אנשי קשר"] if "אנשי קשר" in wb.sheetnames else wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        header = [str(h or "").strip() for h in next(it, [])]
        has_header = any(re.search(r"[A-Za-zא-ת]", h) and not re.search(r"\d{5}", h) for h in header)
        if not has_header:
            rows.append({f"col{i}": v for i, v in enumerate(header)})
            header = [f"col{i}" for i in range(len(header))]
        for row in it:
            if not any(v not in (None, "") and str(v).strip() for v in row):
                continue   # שורה ריקה
            rows.append({header[i] if i < len(header) else f"col{i}": v for i, v in enumerate(row)})
        return rows
    if path.lower().endswith(".vcf"):
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            data = f.read()
        for card in data.split("BEGIN:VCARD")[1:]:
            name = ""
            phones = []
            for line in card.splitlines():
                if line.upper().startswith("FN"):
                    name = line.split(":", 1)[-1].strip()
                elif line.upper().startswith("TEL"):
                    phones.append(line.split(":", 1)[-1].strip())
            rows.append({"name": name, "phone": ";".join(phones)})
        return rows
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp1255", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:2000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except Exception:
        dialect = csv.excel
    reader = csv.reader(text.splitlines(), dialect)
    lines = list(reader)
    if not lines:
        return rows
    header = [h.strip() for h in lines[0]]
    has_header = any(re.search(r"[A-Za-zא-ת]", h) and not re.search(r"\d{5}", h) for h in header) \
        and not any(extract_numbers(h) for h in header)
    if not has_header:
        header = [f"col{i}" for i in range(len(lines[0]))]
        body = lines
    else:
        body = lines[1:]
    for ln in body:
        rows.append({header[i] if i < len(header) else f"col{i}": v for i, v in enumerate(ln)})
    return rows


# ============================================================================
# Yealink
# ============================================================================
class YealinkPhone:
    def __init__(self, cfg):
        self.cfg = cfg

    def base(self):
        scheme = "https" if self.cfg.get("https") else "http"
        return f"{scheme}://{self.cfg['phone_ip'].strip()}"

    def _get_url(self, url, timeout=6):
        r = requests.get(url, timeout=timeout, verify=False)
        if r.status_code == 401 and self.cfg.get("username"):
            hdr = r.headers.get("WWW-Authenticate", "").lower()
            u, p = self.cfg["username"], self.cfg.get("password", "")
            auth = HTTPDigestAuth(u, p) if "digest" in hdr else HTTPBasicAuth(u, p)
            r = requests.get(url, auth=auth, timeout=timeout, verify=False)
        return r

    def key(self, key):
        return self._get_url(f"{self.base()}/servlet?key={key}")

    def dial(self, number):
        full = (self.cfg.get("prefix") or "") + number
        return self.key("number=" + urllib.parse.quote(full, safe="*"))

    def action(self, name):
        return self.key(self.cfg["keys"].get(name) or DEFAULTS["keys"][name])

    def dtmf(self, ch):
        k = self.cfg["keys"]
        if ch == "*":
            name = k.get("star") or "STAR"
        elif ch == "#":
            name = k.get("pound") or "POUND"
        elif ch.isdigit():
            name = ch
        else:
            return None
        return self.key(name)

    def set_config(self, params):
        """phonecfg=set[&a=b&c=d] - עד 10 פרמטרים."""
        inner = "".join(f"&{k}={v}" for k, v in params.items())
        return self.key(f"phonecfg=set[{inner}]")

    def reachable(self):
        return requests.get(self.base() + "/", timeout=4, verify=False).status_code


YEALINK_MAC_PREFIXES = ("00:15:65", "80:5e:c0", "80:5e:0c", "24:9a:d8", "44:db:d2", "00:0d:4b", "24:9e:ab", "c4:fc:22")


def looks_like_yealink(resp):
    """האם תשובת HTTP הגיעה מטלפון Yealink. מחזיר את שם הדגם אם אפשר."""
    try:
        text = (resp.headers.get("Server", "") + " " + resp.text[:20000])
    except Exception:
        return None
    low = text.lower()
    if "yealink" not in low and "sip-t" not in low and "classic ip phone" not in low:
        return None
    m = re.search(r"(SIP-T\d+[A-Z]*|T\d{2}[A-Z]?\b|W\d{2}P)", text)
    return m.group(1) if m else "Yealink"


def probe_phone(host, timeout=1.5):
    """בודק כתובת אחת (http ואז https). מחזיר dict או None."""
    for scheme in ("http", "https"):
        try:
            r = requests.get(f"{scheme}://{host}/", timeout=timeout, verify=False, allow_redirects=True)
        except Exception:
            continue
        model = looks_like_yealink(r)
        if model:
            return {"ip": host, "https": scheme == "https", "model": model}
    return None


def mac_for_ip(ip):
    """כתובת MAC מטבלת ARP של Windows (אחרי שהייתה תקשורת עם הכתובת)."""
    if not IS_WIN or not ip:
        return ""
    try:
        out = subprocess.run(["arp", "-a", ip.split(":")[0]], capture_output=True, text=True,
                             timeout=5, creationflags=0x08000000).stdout
        m = re.search(r"([0-9a-fA-F]{2}[-:]){5}[0-9a-fA-F]{2}", out)
        return m.group(0).replace("-", ":").lower() if m else ""
    except Exception:
        return ""


def _port_open(host, port, timeout=0.35):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def scan_for_phones(hosts=None, workers=64):
    """סורק את הרשת המקומית (/24 של המחשב) ומחזיר רשימת טלפוני Yealink שנמצאו."""
    from concurrent.futures import ThreadPoolExecutor
    if hosts is None:
        me = local_ip_towards("8.8.8.8")
        if not re.match(r"^\d+\.\d+\.\d+\.\d+$", me) or me.startswith("127."):
            return []
        base = me.rsplit(".", 1)[0]
        hosts = [f"{base}.{i}" for i in range(1, 255) if f"{base}.{i}" != me]

    def check(h):
        hp = h.split(":")
        if len(hp) == 1 and not (_port_open(h, 80) or _port_open(h, 443)):
            return None
        return probe_phone(h)

    found = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(check, hosts):
            if res:
                found.append(res)
    for f in found:
        f["mac"] = mac_for_ip(f["ip"])
    return found


def explain_error(x):
    if isinstance(x, requests.Response):
        c = x.status_code
        if c == 401:
            return "שם משתמש או סיסמה של הטלפון שגויים."
        if c == 403:
            return "הטלפון חוסם את המחשב: יש להוסיף את כתובת המחשב (או any) ב-Action URI Allow IP List."
        return f"הטלפון החזיר שגיאה {c}."
    if isinstance(x, requests.exceptions.Timeout):
        return "הטלפון לא מגיב. בדוק את כתובת ה-IP."
    if isinstance(x, requests.exceptions.SSLError):
        return "בעיית HTTPS. נסה לסמן/לבטל את 'הטלפון עובד ב-HTTPS'."
    if isinstance(x, requests.exceptions.ConnectionError):
        msg = str(x)
        if "refused" in msg.lower() or "10061" in msg:
            return "הטלפון דחה את החיבור. נסה לסמן 'הטלפון עובד ב-HTTPS'."
        return "אין חיבור לטלפון. בדוק את כתובת ה-IP."
    return f"שגיאה: {x}"


def local_ip_towards(ip):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(((ip or "8.8.8.8").split(":")[0], 80))
        a = s.getsockname()[0]
        s.close()
        return a
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


_NET_CACHE = {"ts": 0, "data": None}


def net_interfaces(max_age=60):
    """כתובות IPv4 של המחשב עם סוג החיבור (כבל / Wi-Fi) וסוג הרשת (ציבורית/פרטית/דומיין).
    [{ip, kind: wired|wifi|other, name, category: Public|Private|DomainAuthenticated|''}]"""
    now = time.time()
    if _NET_CACHE["data"] is not None and now - _NET_CACHE["ts"] < max_age:
        return _NET_CACHE["data"]
    out = []
    if IS_WIN:
        ps = ("$ErrorActionPreference='SilentlyContinue';"
              "$cat=@{}; Get-NetConnectionProfile | % { $cat[[int]$_.InterfaceIndex]=[string]$_.NetworkCategory };"
              "Get-NetIPAddress -AddressFamily IPv4 | ? { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | % {"
              " $a=Get-NetAdapter -InterfaceIndex $_.InterfaceIndex;"
              " if ($a -and $a.Status -eq 'Up') { '{0}|{1}|{2}|{3}' -f $_.IPAddress,$a.PhysicalMediaType,$cat[[int]$_.InterfaceIndex],$a.Name } }")
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                               capture_output=True, text=True, timeout=20, creationflags=0x08000000,
                               encoding="utf-8", errors="replace")
            for line in r.stdout.splitlines():
                parts = line.strip().split("|")
                if len(parts) < 4 or not re.match(r"^\d+\.\d+\.\d+\.\d+$", parts[0]):
                    continue
                media = parts[1].lower()
                name = parts[3]
                kind = "wifi" if ("802.11" in media or "wireless" in media or "wi-fi" in name.lower()) else \
                    ("wired" if "802.3" in media else "other")
                out.append({"ip": parts[0], "kind": kind, "category": parts[2], "name": name})
        except Exception as e:
            log.info("net_interfaces failed: %s", e)
    if not out:
        try:
            ips = {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
        except Exception:
            ips = set()
        ips.add(local_ip_towards("8.8.8.8"))
        out = [{"ip": i, "kind": "other", "category": "", "name": ""} for i in sorted(ips)
               if not i.startswith("127.") and not i.startswith("169.254.")]
    _NET_CACHE.update(ts=now, data=out)
    return out


def same_subnet(a, b):
    try:
        return a.split(":")[0].rsplit(".", 1)[0] == b.split(":")[0].rsplit(".", 1)[0]
    except Exception:
        return False


def choose_pc_ip(phone_ip, current="", ifaces=None):
    """כתובת המחשב שאליה הטלפון ידווח. יציבה: לא מחליפים בלי סיבה.
    1) אם הכתובת הנוכחית עדיין של המחשב ובאותה רשת עם הטלפון, ולא קיים חיבור בכבל טוב יותר - נשארים.
    2) מעדיפים חיבור בכבל באותה רשת עם הטלפון.
    3) אחרת - הכתובת שדרכה Windows מגיע לטלפון."""
    ifaces = net_interfaces() if ifaces is None else ifaces
    phone = (phone_ip or "").split(":")[0]
    near = [i for i in ifaces if not phone or same_subnet(i["ip"], phone)]
    cur = next((i for i in near if i["ip"] == current), None)
    wired = [i for i in near if i["kind"] == "wired"]
    if cur and (cur["kind"] == "wired" or not wired):
        return current
    if wired:
        return wired[0]["ip"]
    if cur:
        return current
    if near:
        route = local_ip_towards(phone or "8.8.8.8")
        return route if any(i["ip"] == route for i in near) else near[0]["ip"]
    return local_ip_towards(phone or "8.8.8.8")


FW_RULE = "YealinkDialer events"


def firewall_rule_ok(port):
    if not IS_WIN:
        return True
    try:
        r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", f"name={FW_RULE}", "verbose"],
                           capture_output=True, text=True, timeout=10, creationflags=0x08000000,
                           errors="replace")
        return r.returncode == 0 and str(port) in r.stdout
    except Exception:
        return False


def fix_firewall(port):
    """פותח את פורט הדיווחים בחומת האש לכל סוגי הרשתות (מבקש אישור מנהל פעם אחת)."""
    if not IS_WIN:
        return {"ok": True}
    args = (f'/c netsh advfirewall firewall delete rule name="{FW_RULE}" >nul 2>&1 & '
            f'netsh advfirewall firewall add rule name="{FW_RULE}" dir=in action=allow protocol=TCP '
            f'localport={int(port)} profile=any')
    try:
        class SEI(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("fMask", ctypes.c_ulong), ("hwnd", ctypes.c_void_p),
                        ("lpVerb", ctypes.c_wchar_p), ("lpFile", ctypes.c_wchar_p), ("lpParameters", ctypes.c_wchar_p),
                        ("lpDirectory", ctypes.c_wchar_p), ("nShow", ctypes.c_int), ("hInstApp", ctypes.c_void_p),
                        ("lpIDList", ctypes.c_void_p), ("lpClass", ctypes.c_wchar_p), ("hkeyClass", ctypes.c_void_p),
                        ("dwHotKey", ctypes.c_ulong), ("hIcon", ctypes.c_void_p), ("hProcess", ctypes.c_void_p)]
        sei = SEI()
        sei.cbSize = ctypes.sizeof(SEI)
        sei.fMask = 0x40   # SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb, sei.lpFile, sei.lpParameters, sei.nShow = "runas", "cmd.exe", args, 0
        if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
            return {"ok": False, "error": "לא אושרה הרשאת מנהל."}
        ctypes.windll.kernel32.WaitForSingleObject(ctypes.c_void_p(sei.hProcess), 20000)
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(sei.hProcess))
    except Exception as e:
        return {"ok": False, "error": str(e)}
    ok = firewall_rule_ok(port)
    log.info("firewall fix: %s", ok)
    return {"ok": ok, "error": "" if ok else "הכלל לא נוסף. ייתכן שחומת אש של תוכנה אחרת (אנטי-וירוס) מנהלת את המחשב."}


# ============================================================================
# Windows
# ============================================================================
if IS_WIN:
    _u32 = ctypes.windll.user32
    _k32 = ctypes.windll.kernel32
    _u32.GetClipboardData.restype = ctypes.c_void_p
    _u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    _u32.SetClipboardData.restype = ctypes.c_void_p
    _u32.OpenClipboard.argtypes = [ctypes.c_void_p]
    _k32.GlobalLock.argtypes = [ctypes.c_void_p]
    _k32.GlobalLock.restype = ctypes.c_void_p
    _k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    _k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    _k32.GlobalAlloc.restype = ctypes.c_void_p

_fake_clip = {"text": None, "seq": 0}


def _open_clip():
    for _ in range(10):
        if _u32.OpenClipboard(None):
            return True
        time.sleep(0.03)
    return False


def clip_get():
    if not IS_WIN:
        return _fake_clip["text"]
    if not _open_clip():
        return None
    try:
        h = _u32.GetClipboardData(13)
        if not h:
            return None
        p = _k32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p)
        finally:
            _k32.GlobalUnlock(h)
    finally:
        _u32.CloseClipboard()


def clip_set(text):
    if not IS_WIN:
        _fake_clip["text"] = text
        _fake_clip["seq"] += 1
        return
    buf = ctypes.create_unicode_buffer(text)
    size = ctypes.sizeof(buf)
    h = _k32.GlobalAlloc(0x0002, size)
    p = _k32.GlobalLock(h)
    ctypes.memmove(p, buf, size)
    _k32.GlobalUnlock(h)
    if not _open_clip():
        return
    try:
        _u32.EmptyClipboard()
        _u32.SetClipboardData(13, h)
    finally:
        _u32.CloseClipboard()


class _RECT(ctypes.Structure if IS_WIN else object):
    if IS_WIN:
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def selection_number(text):
    """טקסט מסומן -> מספר טלפון, רק אם הסימון הוא מספר בלבד.
    מתעלם מרווחים, מקפים, נקודות, פסיקים, סוגריים, לוכסנים ו-+972."""
    t = (text or "").strip().strip("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\ufeff").strip()
    if not t or len(t) > 32 or not re.fullmatch(r"[+*]?[\d\s\-.,()/\u2010-\u2015]+", t):
        return None
    n = normalize(re.sub(r"[^\d+*]", "", t))
    if n and not is_valid(n) and _ACTIVE_CFG.get("strip_suffix_enable", True):
        n = strip_suffix(n)
    return n if n and is_valid(n) else None


class _UIAWorker(threading.Thread):
    """כל הקריאות ל-UI Automation רצות בתהליכון אחד (MTA), כפי ש-Microsoft ממליצה."""

    def __init__(self):
        super().__init__(daemon=True)
        self.q = queue.Queue()
        self.start()

    def run(self):
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitializeEx(0)          # COINIT_MULTITHREADED
        except Exception:
            pass
        self.UIA = self.uia = None
        try:
            try:
                from comtypes.gen import UIAutomationClient as UIA
            except ImportError:
                comtypes.client.GetModule("UIAutomationCore.dll")
                from comtypes.gen import UIAutomationClient as UIA
            self.UIA = UIA
            self.uia = comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)
        except Exception as e:
            log.info("UI Automation init failed: %s", e)
        while True:
            pt, box = self.q.get()
            try:
                box["text"] = self._read(pt, box["dbg"]) if self.uia else ""
            except Exception as e:
                box["dbg"].append(f"err {e}")
                box["text"] = ""
            box["ev"].set()

    def _read(self, pt, dbg):
        UIA, uia = self.UIA, self.uia
        cands = []
        try:
            cands.append(("focus", uia.GetFocusedElement()))
        except Exception as e:
            dbg.append(f"focus: {e}")
        if pt:
            try:
                el = uia.ElementFromPoint(UIA.tagPOINT(int(pt[0]), int(pt[1])))
                walker = uia.ControlViewWalker
                for i in range(6):
                    if not el:
                        break
                    cands.append((f"pt{i}", el))
                    el = walker.GetParentElement(el)
            except Exception as e:
                dbg.append(f"point: {e}")
        for tag, el in cands:
            try:
                unk = el.GetCurrentPattern(10014)            # TextPattern
                if not unk:
                    dbg.append(f"{tag}: no TextPattern ({el.CurrentControlType})")
                    continue
                tp = unk.QueryInterface(UIA.IUIAutomationTextPattern)
                sel = tp.GetSelection()
                ln = sel.Length if sel else 0
                if ln > 0:
                    txt = sel.GetElement(0).GetText(80) or ""
                    if txt.strip():
                        return txt
                dbg.append(f"{tag}: empty selection ({ln})")
            except Exception as e:
                dbg.append(f"{tag}: {e}")
        try:   # תא באקסל: אין "סימון טקסט", לוקחים את ערך התא
            el = cands[0][1] if cands else None
            if el is not None and el.CurrentControlType == 50029:   # DataItem
                unk = el.GetCurrentPattern(10002)                    # ValuePattern
                if unk:
                    v = unk.QueryInterface(UIA.IUIAutomationValuePattern).CurrentValue
                    if v:
                        return v
        except Exception as e:
            dbg.append(f"cell: {e}")
        return ""

    def read(self, pt, timeout=2.5, dbg=None):
        box = {"ev": threading.Event(), "text": "", "dbg": dbg if dbg is not None else []}
        self.q.put((pt, box))
        box["ev"].wait(timeout)
        return box["text"]


_UIA_WORKER = None


def win32_selected_text(dbg=None):
    """גיבוי לתיבות טקסט רגילות של Windows (Edit / RichEdit): קוראים את הסימון ישירות."""
    if not IS_WIN:
        return ""
    import ctypes.wintypes as wt

    class GTI(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hwndActive", wt.HWND), ("hwndFocus", wt.HWND),
                    ("hwndCapture", wt.HWND), ("hwndMenuOwner", wt.HWND), ("hwndMoveSize", wt.HWND),
                    ("hwndCaret", wt.HWND), ("rcCaret", wt.RECT)]
    u = ctypes.windll.user32
    u.GetForegroundWindow.restype = ctypes.c_void_p
    fg = u.GetForegroundWindow()
    tid = u.GetWindowThreadProcessId(ctypes.c_void_p(fg), None)
    gti = GTI()
    gti.cbSize = ctypes.sizeof(GTI)
    if not u.GetGUIThreadInfo(tid, ctypes.byref(gti)) or not gti.hwndFocus:
        if dbg is not None:
            dbg.append("win32: no focus window")
        return ""
    h = gti.hwndFocus
    cls = ctypes.create_unicode_buffer(64)
    u.GetClassNameW(h, cls, 64)
    c = cls.value.lower()
    if not (c == "edit" or c.startswith("richedit") or c.startswith("tmemo") or c.startswith("tedit")):
        if dbg is not None:
            dbg.append(f"win32: class {cls.value}")
        return ""
    u.SendMessageW.restype = ctypes.c_ssize_t
    u.SendMessageW.argtypes = [wt.HWND, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    r = u.SendMessageW(h, 0xB0, 0, 0) & 0xFFFFFFFF      # EM_GETSEL
    a, b = r & 0xFFFF, (r >> 16) & 0xFFFF
    if b <= a or b - a > 64:
        if dbg is not None:
            dbg.append(f"win32: sel {a}-{b}")
        return ""
    n = u.SendMessageW(h, 0x000E, 0, 0)                   # WM_GETTEXTLENGTH
    if n <= 0 or n > 2_000_000:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    u.SendMessageW(h, 0x000D, n + 1, ctypes.cast(buf, ctypes.c_void_p).value)   # WM_GETTEXT
    text = buf.value
    if c.startswith("richedit"):
        text = text.replace("\r\n", "\r")
    return text[a:b]


def uia_selected_text(pt=None, dbg=None):
    """הטקסט שמסומן כרגע בתוכנה שבחזית (או מתחת לעכבר). מחזיר '' אם אין."""
    global _UIA_WORKER
    if not IS_WIN:
        return ""
    if _UIA_WORKER is None:
        _UIA_WORKER = _UIAWorker()
    txt = _UIA_WORKER.read(pt, dbg=dbg)
    if not (txt or "").strip():
        try:
            txt = win32_selected_text(dbg)
        except Exception as e:
            if dbg is not None:
                dbg.append(f"win32: {e}")
    return txt or ""


def foreground_process():
    """שם קובץ ההפעלה של החלון שבחזית (chrome.exe וכו')."""
    if not IS_WIN:
        return ""
    try:
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        u.GetForegroundWindow.restype = ctypes.c_void_p
        hwnd = u.GetForegroundWindow()
        pid = ctypes.c_ulong()
        u.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        if pid.value == os.getpid():
            return "self"
        h = k.OpenProcess(0x1000, False, pid.value)
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = ctypes.c_ulong(520)
            k.QueryFullProcessImageNameW(ctypes.c_void_p(h), 0, buf, ctypes.byref(size))
            return os.path.basename(buf.value).lower()
        finally:
            k.CloseHandle(ctypes.c_void_p(h))
    except Exception:
        return ""


def monitor_work_area(x, y):
    """אזור העבודה של המסך שבו נמצאת הנקודה (תמיכה בכמה מסכים)."""
    if not IS_WIN:
        return work_area_phys()
    try:
        class MI(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", _RECT), ("rcWork", _RECT), ("dwFlags", ctypes.c_ulong)]

        class PT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
        u = ctypes.windll.user32
        u.MonitorFromPoint.restype = ctypes.c_void_p
        u.MonitorFromPoint.argtypes = [PT, ctypes.c_ulong]
        hm = u.MonitorFromPoint(PT(int(x), int(y)), 2)
        mi = MI()
        mi.cbSize = ctypes.sizeof(MI)
        if u.GetMonitorInfoW(ctypes.c_void_p(hm), ctypes.byref(mi)):
            r = mi.rcWork
            return r.left, r.top, r.right, r.bottom
    except Exception:
        pass
    return work_area_phys()


class RightClickWatcher(threading.Thread):
    """מאזין לקליק ימני בכל המחשב (low-level mouse hook). לא חוסם ולא משנה שום קליק."""

    def __init__(self, on_right, on_left):
        super().__init__(daemon=True)
        self.on_right, self.on_left = on_right, on_left
        self.hook = None
        self.tid = 0

    def run(self):
        import ctypes.wintypes as wt
        u, k = ctypes.windll.user32, ctypes.windll.kernel32

        class MSLL(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long), ("mouseData", wt.DWORD),
                        ("flags", wt.DWORD), ("time", wt.DWORD), ("extra", ctypes.c_void_p)]
        LRESULT = ctypes.c_ssize_t
        PROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
        u.CallNextHookEx.restype = LRESULT
        u.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
        u.SetWindowsHookExW.restype = ctypes.c_void_p
        u.SetWindowsHookExW.argtypes = [ctypes.c_int, PROC, ctypes.c_void_p, wt.DWORD]
        k.GetModuleHandleW.restype = ctypes.c_void_p

        def proc(code, wparam, lparam):
            try:
                if code == 0 and wparam in (0x0205, 0x0201):     # WM_RBUTTONUP / WM_LBUTTONDOWN
                    m = ctypes.cast(lparam, ctypes.POINTER(MSLL)).contents
                    fn = self.on_right if wparam == 0x0205 else self.on_left
                    threading.Thread(target=fn, args=(m.x, m.y), daemon=True).start()
            except Exception:
                pass
            return u.CallNextHookEx(None, code, wparam, lparam)
        self._proc = PROC(proc)
        self.tid = k.GetCurrentThreadId()

        def install():
            if self.hook:
                u.UnhookWindowsHookEx(ctypes.c_void_p(self.hook))
            self.hook = u.SetWindowsHookExW(14, self._proc, k.GetModuleHandleW(None), 0)
        install()
        log.info("right-click watcher started (hook=%s)", bool(self.hook))
        u.SetTimer(None, 0, 20 * 60 * 1000, None)     # מתקינים מחדש כל 20 דקות (Windows מסיר hooks איטיים)
        msg = wt.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0113:                  # WM_TIMER
                install()
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))


def work_area_phys():
    """אזור העבודה (בלי שורת המשימות) בפיקסלים פיזיים."""
    if not IS_WIN:
        return 0, 0, 1920, 1040
    r = _RECT()
    ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0)
    return r.left, r.top, r.right, r.bottom


def system_scale():
    if not IS_WIN:
        return 1.0
    try:
        return ctypes.windll.user32.GetDpiForSystem() / 96.0
    except Exception:
        return 1.0


def _find_hwnd(title, tries=20):
    if not IS_WIN or not title:
        return None
    u = ctypes.windll.user32
    u.FindWindowW.restype = ctypes.c_void_p
    u.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    for _ in range(tries):
        h = u.FindWindowW(None, title)
        if h:
            return h
        time.sleep(0.05)
    return None


def native_rect(title):
    hwnd = _find_hwnd(title, 1)
    if not hwnd:
        return None
    r = _RECT()
    ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def clamp_to_work_area(x, y, w, h):
    """מוודא שהחלון נשאר בתוך המסך (גם במחשב עם כמה מסכים)."""
    if IS_WIN:
        try:
            u = ctypes.windll.user32
            vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
            vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
            if vw > 0 and vh > 0:
                return (max(vx, min(x, vx + vw - w)), max(vy, min(y, vy + vh - h)))
        except Exception:
            pass
    left, top, right, bottom = work_area_phys()
    return max(left, min(x, right - w)), max(top, min(y, bottom - h))


def native_hide_from_taskbar(title):
    hwnd = _find_hwnd(title)
    if not hwnd:
        return
    u = ctypes.windll.user32
    get = getattr(u, "GetWindowLongPtrW", u.GetWindowLongW)
    setl = getattr(u, "SetWindowLongPtrW", u.SetWindowLongW)
    get.restype = ctypes.c_ssize_t
    get.argtypes = [ctypes.c_void_p, ctypes.c_int]
    setl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    style = get(hwnd, -20)
    new = (style | 0x80 | 0x8 | 0x08000000) & ~0x40000   # TOOLWINDOW | TOPMOST | NOACTIVATE
    if new != style:
        u.ShowWindow(ctypes.c_void_p(hwnd), 0)
        setl(hwnd, -20, new)
        u.ShowWindow(ctypes.c_void_p(hwnd), 4)


def native_move(title, x, y):
    hwnd = _find_hwnd(title, 1)
    if not hwnd:
        return False
    ctypes.windll.user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(-1), int(x), int(y), 0, 0,
                                      0x0001 | 0x0010 | 0x0040)
    return True


def native_place(title, bottom_offset_phys=0, margin=14, pos=None):
    """ממקם חלון לפי כותרת בפינה הימנית-תחתונה, ומוריד אותו משורת המשימות.
    מחזיר את גובה החלון בפיקסלים פיזיים."""
    if not IS_WIN:
        return 0
    u = ctypes.windll.user32
    u.FindWindowW.restype = ctypes.c_void_p
    u.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    hwnd = None
    for _ in range(20):
        hwnd = u.FindWindowW(None, title)
        if hwnd:
            break
        time.sleep(0.05)
    if not hwnd:
        return 0
    try:
        GWL_EXSTYLE = -20
        get = getattr(u, "GetWindowLongPtrW", u.GetWindowLongW)
        setl = getattr(u, "SetWindowLongPtrW", u.SetWindowLongW)
        get.restype = ctypes.c_ssize_t
        get.argtypes = [ctypes.c_void_p, ctypes.c_int]
        setl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        style = get(hwnd, GWL_EXSTYLE)
        new = (style | 0x80 | 0x8) & ~0x40000   # TOOLWINDOW | TOPMOST, בלי APPWINDOW
        if new != style:
            u.ShowWindow(ctypes.c_void_p(hwnd), 0)
            setl(hwnd, GWL_EXSTYLE, new)
            u.ShowWindow(ctypes.c_void_p(hwnd), 4)  # SW_SHOWNOACTIVATE
    except Exception:
        pass
    r = _RECT()
    u.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    left, top, right, bottom = work_area_phys()
    m = int(margin * system_scale())
    x = max(left, right - w - m)
    y = max(top, bottom - h - m - bottom_offset_phys)
    if pos:
        x, y = clamp_to_work_area(pos[0], pos[1], w, h)
    u.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(-1), x, y, 0, 0, 0x0001 | 0x0010 | 0x0040)
    return h


def clipboard_seq():
    if IS_WIN:
        try:
            return _u32.GetClipboardSequenceNumber()
        except Exception:
            return None
    return _fake_clip["seq"]


def clean_env():
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("_PYI_", "_MEI", "PYINSTALLER_"))
           and k.upper() not in ("TCL_LIBRARY", "TK_LIBRARY")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def launch_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    exe = sys.executable
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(w):
        exe = w
    return f'"{exe}" "{os.path.abspath(__file__)}"'


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def set_autostart(enable):
    if not IS_WIN:
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enable:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, launch_command() + " --tray")
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass


def get_autostart():
    if not IS_WIN:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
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
    for proto in ("tel", "callto"):
        base = rf"Software\Classes\{proto}"
        setv(base, "", f"URL:{proto}")
        setv(base, "URL Protocol", "")
        setv(base + r"\shell\open\command", "", cmd)
    try:
        os.startfile("ms-settings:defaultapps")
    except Exception:
        pass


def make_icon(size=64, badge=False):
    s = size / 64.0
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2 * s, 2 * s, 62 * s, 62 * s), radius=16 * s, fill=(37, 99, 235, 255))
    # שפופרת
    d.rounded_rectangle((15 * s, 13 * s, 27 * s, 29 * s), radius=5 * s, fill="white")
    d.rounded_rectangle((36 * s, 36 * s, 52 * s, 48 * s), radius=5 * s, fill="white")
    d.line([(21 * s, 27 * s), (23 * s, 36 * s), (29 * s, 42 * s), (38 * s, 44 * s)],
           fill="white", width=int(9 * s), joint="curve")
    if badge:
        d.ellipse((40 * s, 2 * s, 62 * s, 24 * s), fill=(220, 38, 38, 255))
    return img


# ============================================================================
# צלצול במחשב
# ============================================================================
def _write_default_ring(path):
    """צלצול מובנה נעים: שלושה צלילים עולים, פעמיים, ואז הפסקה."""
    import math, wave, struct
    sr = 22050
    frames = []
    notes = [659.25, 783.99, 987.77]
    for _rep in range(2):
        for f in notes:
            n = int(sr * 0.14)
            for i in range(n):
                t = i / sr
                env = math.exp(-t * 9) * min(1.0, i / 120)
                v = env * (0.7 * math.sin(2 * math.pi * f * t) + 0.3 * math.sin(4 * math.pi * f * t))
                frames.append(v)
        frames.extend([0.0] * int(sr * 0.18))
    frames.extend([0.0] * int(sr * 1.4))
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, x)) * 30000)) for x in frames))


RING_STYLES = [
    ("default", "מובנה (מרימבה עולה)"),
    ("classic", "קלאסי"),
    ("oldbell", "פעמון ישן"),
    ("retro", "רטרו נייד"),
    ("digital", "דיגיטלי"),
    ("chime", "פעמוני דלת"),
    ("soft", "עדין"),
    ("pulse", "פולס מודרני"),
]
RING_VER = 1


def synth_ring(style, path):
    """מייצר קובץ צלצול WAV (מנגינות מקוריות, בלי קבצים חיצוניים)."""
    import math, wave, struct, random
    sr = 22050
    out = []

    def silence(sec):
        out.extend([0.0] * int(sr * sec))

    def tone(freqs, sec, decay=0.0, attack=0.004, wave_="sine", amp=0.8, am=0.0):
        n = int(sr * sec)
        for i in range(n):
            t = i / sr
            env = min(1.0, t / attack) if attack else 1.0
            if decay:
                env *= math.exp(-t * decay)
            env *= min(1.0, (n - i) / (sr * 0.006))  # בלי קליק בסוף
            v = 0.0
            for f, a in freqs:
                ph = 2 * math.pi * f * t
                if wave_ == "square":
                    v += a * (1.0 if math.sin(ph) >= 0 else -1.0) * 0.55
                elif wave_ == "tri":
                    v += a * (2 / math.pi) * math.asin(math.sin(ph))
                else:
                    v += a * math.sin(ph)
            if am:
                v *= 0.5 + 0.5 * math.sin(2 * math.pi * am * t)
            out.append(v * env * amp)

    def note(f, sec, **kw):
        tone([(f, 0.75), (f * 2, 0.18), (f * 3, 0.07)], sec, **kw)

    if style == "classic":
        # צלצול טלפון שולחני: שני תדרים, רעידה מהירה
        for _ in range(2):
            tone([(440, 0.5), (480, 0.5)], 0.95, am=20, amp=0.85)
            silence(0.25)
        silence(1.6)
    elif style == "oldbell":
        # פעמון מכני: הקשות מהירות על פעמון מתכת
        partials = [(1180, 0.6), (2950, 0.25), (5300, 0.12), (1720, 0.18)]
        for _ in range(2):
            for _ in range(26):
                tone(partials, 0.04, decay=22, attack=0.001, amp=0.75)
            silence(0.35)
        silence(1.4)
    elif style == "retro":
        # רטרו נייד: מנגינה מקורית בגל ריבועי, כמו טלפונים של פעם
        seq = [(784, .12), (988, .12), (1175, .24), (988, .12), (1319, .24), (1175, .12), (988, .12), (784, .3),
               (880, .12), (1047, .12), (1319, .24), (1175, .36)]
        for _ in range(2):
            for f, d in seq:
                tone([(f, 1.0)], d * 0.9, wave_="square", amp=0.42)
                silence(d * 0.1)
            silence(0.5)
        silence(1.0)
    elif style == "digital":
        for _ in range(2):
            for _ in range(4):
                tone([(1400, 0.8), (2800, 0.15)], 0.07, wave_="square", amp=0.45)
                silence(0.05)
            silence(0.35)
        silence(1.4)
    elif style == "chime":
        # פעמוני דלת: שלושה צלילים יורדים עם הד ארוך
        def bell(f, sec):
            tone([(f, 0.6), (f * 2.0, 0.2), (f * 2.76, 0.12), (f * 5.4, 0.05)], sec, decay=2.6, attack=0.002, amp=0.8)
        bell(1046.5, 0.55); bell(830.6, 0.55); bell(659.3, 1.4)
        silence(0.9)
    elif style == "soft":
        # עדין: צליל רך שעולה ויורד
        for f1, f2 in ((523.3, 659.3), (587.3, 784)):
            n = int(sr * 1.1)
            for i in range(n):
                t = i / sr
                env = math.sin(math.pi * t / 1.1) ** 2
                v = 0.6 * math.sin(2 * math.pi * f1 * t) + 0.4 * math.sin(2 * math.pi * f2 * t)
                out.append(v * env * 0.7)
            silence(0.15)
        silence(1.5)
    elif style == "pulse":
        # פולס מודרני: צלילים קצרים ורכים בקצב
        seq = [659.3, 880, 659.3, 987.8, 880, 659.3]
        for _ in range(2):
            for f in seq:
                tone([(f, 0.7), (f * 2, 0.12)], 0.11, decay=14, wave_="tri", amp=0.85)
                silence(0.04)
            silence(0.45)
        silence(1.2)
    else:  # default - כמו בגרסאות הקודמות
        for _rep in range(2):
            for f in (659.25, 783.99, 987.77):
                n = int(sr * 0.14)
                for i in range(n):
                    t = i / sr
                    env = math.exp(-t * 9) * min(1.0, i / 120)
                    out.append(env * (0.7 * math.sin(2 * math.pi * f * t) + 0.3 * math.sin(4 * math.pi * f * t)))
            silence(0.18)
        silence(1.4)
    peak = max(1e-6, max(abs(x) for x in out))
    k = 0.92 / peak
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, x * k)) * 32000)) for x in out))


def _scaled_wav(src, dst, volume):
    """מעתיק קובץ WAV ומנמיך לעוצמה המבוקשת (0-100). רק 16 ביט; אחרת מעתיק כמו שהוא."""
    import wave, array, shutil
    try:
        with wave.open(src, "rb") as r:
            params = r.getparams()
            data = r.readframes(r.getnframes())
        if params.sampwidth != 2:
            shutil.copyfile(src, dst)
            return
        a = array.array("h", data)
        if sys.byteorder == "big":
            a.byteswap()
        k = max(0.0, min(1.0, volume / 100.0)) ** 1.6
        for i in range(len(a)):
            a[i] = int(a[i] * k)
        if sys.byteorder == "big":
            a.byteswap()
        with wave.open(dst, "wb") as w:
            w.setparams(params)
            w.writeframes(a.tobytes())
    except Exception:
        shutil.copyfile(src, dst)


class Ringer:
    def __init__(self, app):
        self.app = app
        self.playing = False
        self.lock = threading.Lock()
        self._stop_timer = None
        self.path = os.path.join(DATA_DIR, "ring_play.wav")
        self._sig = None

    def _prepare(self):
        cfg = self.app.cfg
        src = cfg.get("ring_file") or ""
        if not (src and os.path.exists(src) and src.lower().endswith(".wav")):
            style = cfg.get("ring_style") or "default"
            if style not in dict(RING_STYLES):
                style = "default"
            src = os.path.join(DATA_DIR, f"ring_{style}_v{RING_VER}.wav")
            if not os.path.exists(src):
                os.makedirs(DATA_DIR, exist_ok=True)
                synth_ring(style, src)
        sig = (src, os.path.getmtime(src), cfg.get("ring_volume", 70))
        if sig != self._sig or not os.path.exists(self.path):
            _scaled_wav(src, self.path, cfg.get("ring_volume", 70))
            self._sig = sig

    def start(self, max_seconds=60):
        if not IS_WIN:
            self.playing = True
            return
        with self.lock:
            try:
                import winsound
                self.playing = True
                self._prepare()
                winsound.PlaySound(self.path, winsound.SND_FILENAME | winsound.SND_ASYNC |
                                   winsound.SND_LOOP | winsound.SND_NODEFAULT)
                self.playing = True
            except Exception as e:
                log.info("ring failed: %s", e)
            if self._stop_timer:
                self._stop_timer.cancel()
            self._stop_timer = threading.Timer(max_seconds, self.stop)
            self._stop_timer.daemon = True
            self._stop_timer.start()

    def stop(self):
        with self.lock:
            if self._stop_timer:
                self._stop_timer.cancel()
                self._stop_timer = None
            if not self.playing:
                return
            self.playing = False
            if IS_WIN:
                try:
                    import winsound
                    winsound.PlaySound(None, 0)
                except Exception:
                    pass

    def beep(self):
        """צליל קצר לשיחה ממתינה."""
        if not IS_WIN:
            return
        def run():
            try:
                import winsound
                winsound.Beep(880, 120)
                time.sleep(0.08)
                winsound.Beep(880, 120)
            except Exception:
                pass
        threading.Thread(target=run, daemon=True).start()


class AudioDucker:
    """משתיק/מנמיך צלילים של תוכנות אחרות (מוזיקה, יוטיוב וכו') ומחזיר אחר כך."""

    def __init__(self):
        self.q = queue.Queue()
        self.saved = []      # [(pid, name, volume, mute)]
        self.active = False
        threading.Thread(target=self._worker, daemon=True).start()

    def duck(self, mode):
        if mode in ("lower", "mute"):
            self.q.put(("duck", mode))

    def restore(self):
        self.q.put(("restore", None))

    def _worker(self):
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception:
            pass
        while True:
            op, arg = self.q.get()
            try:
                if op == "duck":
                    self._duck(arg)
                else:
                    self._restore()
            except Exception as e:
                log.info("ducker %s failed: %s", op, e)

    @staticmethod
    def _sessions():
        from pycaw.pycaw import AudioUtilities
        return AudioUtilities.GetAllSessions()

    @staticmethod
    def _peak(sess):
        try:
            try:
                from pycaw.pycaw import IAudioMeterInformation
            except ImportError:
                from pycaw.api.endpointvolume import IAudioMeterInformation
            m = sess._ctl.QueryInterface(IAudioMeterInformation)
            return max(m.GetPeakValue() for _ in range(1)) if m else 0.0
        except Exception:
            return 0.0

    def _duck(self, mode):
        if self.active:
            return
        me = os.getpid()
        peaks = {}
        for _ in range(4):
            for s in self._sessions():
                if s.Process is None or s.Process.pid == me:
                    continue
                pk = self._peak(s)
                peaks[s.Process.pid] = max(peaks.get(s.Process.pid, 0.0), pk)
            time.sleep(0.06)
        self.saved = []
        for s in self._sessions():
            if s.Process is None or s.Process.pid == me:
                continue
            if peaks.get(s.Process.pid, 0.0) < 0.0008:
                continue
            v = s.SimpleAudioVolume
            self.saved.append((s.Process.pid, s.Process.name(), v.GetMasterVolume(), v.GetMute()))
            if mode == "mute":
                v.SetMute(1, None)
            else:
                v.SetMasterVolume(max(0.0, v.GetMasterVolume() * 0.2), None)
        self.active = True
        log.info("ducked %s", [x[1] for x in self.saved])

    def _restore(self):
        if not self.active:
            return
        byid = {pid: (vol, mute) for pid, _n, vol, mute in self.saved}
        for s in self._sessions():
            if s.Process is None or s.Process.pid not in byid:
                continue
            vol, mute = byid[s.Process.pid]
            v = s.SimpleAudioVolume
            v.SetMasterVolume(vol, None)
            v.SetMute(mute, None)
        self.saved = []
        self.active = False


# ============================================================================
# שרת אירועים מהטלפון (Action URL)
# ============================================================================
class EventServer(threading.Thread):
    """שרת HTTP זעיר וסלחני (שמות עם רווחים בנתיב לא מפילים אותו)."""

    def __init__(self, port, handler):
        super().__init__(daemon=True)
        self.port = port
        self.handler = handler
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", port))
        self.sock.listen(20)

        self.stopped = False
        self.last_accept = time.time()

    def stop(self):
        self.stopped = True
        try:
            self.sock.close()
        except Exception:
            pass

    def run(self):
        while not self.stopped:
            try:
                conn, addr = self.sock.accept()
                self.last_accept = time.time()
                threading.Thread(target=self._serve, args=(conn, addr), daemon=True).start()
            except Exception:
                if self.stopped:
                    break
                time.sleep(0.2)

    def _serve(self, conn, addr):
        try:
            conn.settimeout(3)
            data = b""
            while b"\r\n" not in data and len(data) < 8192:
                chunk = conn.recv(2048)
                if not chunk:
                    break
                data += chunk
            line = data.split(b"\r\n", 1)[0].decode("utf-8", "replace")
            m = re.match(r"^[A-Z]+\s+(.*?)(?:\s+HTTP/\d\.\d)?$", line)
            path = m.group(1) if m else ""
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n"
                         b"Connection: close\r\n\r\nok")
        except Exception:
            path = ""
        finally:
            try:
                conn.close()
            except Exception:
                pass
        if path and not path.startswith("/health"):
            try:
                self.handler(path, addr[0])
            except Exception:
                pass


def parse_event_path(path):
    """/yl/<event>/<call_id>/<remote>/<display...>"""
    parts = path.split("?", 1)[0].lstrip("/").split("/", 4)
    if len(parts) < 2 or parts[0] != "yl":
        return None
    ev = parts[1]
    call_id = urllib.parse.unquote(parts[2]) if len(parts) > 2 else ""
    remote = urllib.parse.unquote(parts[3]) if len(parts) > 3 else ""
    display = urllib.parse.unquote(parts[4]) if len(parts) > 4 else ""
    for v in ("$call_id", "$remote", "$display_remote"):
        call_id = "" if call_id == v else call_id
        remote = "" if remote == v else remote
        display = "" if display == v else display
    number = number_from_sip(remote) if remote else (number_from_sip(call_id) if call_id else "")
    return {"event": ev, "call_id": call_id, "remote": remote,
            "display": display.strip(), "number": number}


# ============================================================================
# API ל-JavaScript
# ============================================================================
class Api:
    def __init__(self, app):
        self._app = app

    # ---- מצב
    def get_state(self):
        return self._app.state()

    def get_popup(self, slot):
        return self._app.popup_payloads.get(slot)

    # ---- חיוג ושיחה
    def dial(self, number):
        base, ext = split_ext(number)
        nums = [strip_suffix(n) for n in extract_numbers(base, lenient=True)]
        if not nums:
            return {"ok": False, "error": "לא זוהה מספר תקין"}
        self._app.dial(nums[0] + ext)
        return {"ok": True}

    def send_dtmf(self, digits):
        return self._app.send_dtmf(digits)

    def test_ring(self, style=None):
        if style:
            self._app.cfg["ring_style"] = style
            self._app.cfg["ring_file"] = ""
        return self._app.test_ring()

    def stop_ring(self):
        self._app.ringer.stop()
        return True

    def pick_ring_file(self):
        win = self._app.main_win
        types = ("קובץ צליל WAV (*.wav)",)
        try:
            res = win.create_file_dialog(webview.FileDialog.OPEN, file_types=types)
        except Exception:
            res = win.create_file_dialog(webview.OPEN_DIALOG, file_types=types)
        if not res:
            return {"ok": False, "cancel": True}
        path = res[0] if isinstance(res, (list, tuple)) else res
        if not path.lower().endswith(".wav"):
            return {"ok": False, "error": "יש לבחור קובץ WAV"}
        try:
            import wave
            with wave.open(path, "rb") as w:
                w.getnframes()
        except Exception:
            return {"ok": False, "error": "הקובץ אינו WAV תקין"}
        os.makedirs(DATA_DIR, exist_ok=True)
        dst = os.path.join(DATA_DIR, "ring_custom.wav")
        import shutil
        shutil.copyfile(path, dst)
        self._app.cfg["ring_file"] = dst
        save_config(self._app.cfg)
        return {"ok": True, "name": os.path.basename(path)}

    def reset_ring_file(self):
        self._app.cfg["ring_file"] = ""
        save_config(self._app.cfg)
        return True

    def call_action(self, name):
        return self._app.call_action(name)

    def close_popup(self, slot, pid=None):
        cur = self._app.popup_payloads.get(slot)
        if pid is not None and cur and cur.get("pid") != pid:
            return  # חלון ישן מנסה לסגור חלון חדש יותר
        self._app.close_popup(slot)

    def bubble_click(self):
        return self._app.bubble_click()

    def open_wifi_settings(self):
        try:
            os.startfile("ms-settings:network-wifi")
        except Exception:
            pass
        return True

    def install_extension(self, browser="chrome"):
        return self._app.install_extension(browser)

    def ext_status(self):
        return self._app.ext_status()

    def drag_begin(self, slot):
        return self._app.drag_begin(slot)

    def drag_move(self, slot, dx, dy):
        return self._app.drag_move(slot, dx, dy)

    def drag_end(self, slot):
        return self._app.drag_end(slot)

    def popup_home(self, slot):
        return self._app.popup_home(slot)

    def popup_fit(self, slot, height, pid=None):
        cur = self._app.popup_payloads.get(slot)
        if pid is not None and cur and cur.get("pid") != pid:
            return
        self._app.popup_fit(slot, height)

    def hide_incall(self):
        self._app.incall_hidden = True
        self._app.close_popup("call")
        return True

    def show_main(self, tab="dial"):
        self._app.show_main(tab)

    # ---- הגדרות
    def save_settings(self, data):
        return self._app.save_settings(data)

    def test_connection(self, data=None):
        return self._app.test_connection(data)

    def setup_phone_events(self):
        return self._app.setup_phone_events()

    def find_phone(self):
        r = self._app.find_phone(interactive=True)
        return r

    def run_diagnostics(self):
        return self._app.run_diagnostics()

    def diag_fix(self, action):
        return self._app.diag_fix(action)

    def fix_firewall(self):
        return self._app.diag_fix("fix_firewall")

    def use_phone(self, info):
        self._app.apply_phone_ip(info, announce=True)
        return self._app.state()

    def test_popup(self):
        port = self._app.cfg.get("event_port", 47652)
        ip = local_ip_towards(self._app.cfg.get("phone_ip"))
        try:
            requests.get(f"http://{ip}:{port}/yl/incoming/test1/sip:0501234567@test/בדיקה", timeout=4)
            time.sleep(3)
            requests.get(f"http://{ip}:{port}/yl/established/test1/sip:0501234567@test/בדיקה", timeout=4)
            requests.get(f"http://{ip}:{port}/yl/terminated/test1/sip:0501234567@test/בדיקה", timeout=4)
            # מחיקת שיחת הבדיקה מההיסטוריה
            st = self._app.store
            with st.lock:
                st.history = [h for h in st.history if h["number"] != "0501234567" or time.time() - h["ts"] > 30]
                st.save_history()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": f"התוכנה לא מצליחה לקבל אירועים בכתובת {ip}:{port} ({e})"}

    def register_tel(self):
        try:
            register_tel_handler()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_clip_text(self):
        t = clip_get() or ""
        return t[:500]

    def copy_text(self, text):
        self._app.suppress_clip_until = time.time() + 2
        clip_set(text)
        return True

    # ---- אנשי קשר
    def search_contacts(self, q=""):
        return self._app.store.search(q, 500)

    def save_contact(self, c):
        item = self._app.store.upsert_contact(c)
        self._app.contacts_changed()
        return item

    def delete_contact(self, cid):
        self._app.store.delete_contact(cid)
        self._app.contacts_changed()
        return True

    def toggle_fav(self, cid):
        for c in self._app.store.contacts:
            if c["id"] == cid:
                c["fav"] = not c.get("fav")
                self._app.store.save_contacts()
                break
        self._app.contacts_changed()
        return True

    def _pick_file(self, save=False, name="", types=()):
        win = self._app.main_win
        try:
            kind = webview.FileDialog.SAVE if save else webview.FileDialog.OPEN
            res = win.create_file_dialog(kind, save_filename=name, file_types=types) if save else \
                win.create_file_dialog(kind, file_types=types)
        except Exception:
            kind = webview.SAVE_DIALOG if save else webview.OPEN_DIALOG
            res = win.create_file_dialog(kind, save_filename=name) if save else win.create_file_dialog(kind)
        if not res:
            return None
        return res[0] if isinstance(res, (list, tuple)) else res

    def import_contacts(self):
        path = self._pick_file(types=("קבצי אנשי קשר (*.xlsx;*.csv;*.vcf)", "כל הקבצים (*.*)"))
        if not path:
            return {"ok": False, "cancel": True}
        try:
            rows = read_contacts_file(path)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        if not Store.rows_have_group(rows):
            # אין עמודת קבוצה: שואלים לאיזו קבוצה לשייך את כל הקובץ
            return {"ok": False, "need_group": True, "path": path, "count": len(rows)}
        return self.import_contacts_path(path, None)

    def import_contacts_path(self, path, group=None):
        try:
            rows = read_contacts_file(path)
            st = self._app.store
            n = st.import_rows(rows, default_group=(group or "").strip() or None)
            if ensure_groups(self._app.cfg, st.last_import_groups):
                save_config(self._app.cfg)
            self._app.contacts_changed()
            return {"ok": True, "added": n, "total": len(st.contacts)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def export_contacts(self):
        path = self._pick_file(save=True, name="אנשי קשר.xlsx", types=("Excel (*.xlsx)",))
        if not path:
            return {"ok": False, "cancel": True}
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        try:
            write_contacts_xlsx(path, self._app.store.contacts, [g["name"] for g in self._app.cfg.get("groups", [])])
            return {"ok": True, "path": path}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def save_template(self):
        path = self._pick_file(save=True, name="תבנית אנשי קשר.xlsx", types=("Excel (*.xlsx)",))
        if not path:
            return {"ok": False, "cancel": True}
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        try:
            write_contacts_xlsx(path, [], [g["name"] for g in self._app.cfg.get("groups", [])], example=True)
            return {"ok": True, "path": path}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ---- קבוצות
    def get_groups(self):
        cfg = self._app.cfg
        ensure_groups(cfg, [c.get("group") for c in self._app.store.contacts])
        counts = {}
        for c in self._app.store.contacts:
            g = c.get("group") or DEFAULT_GROUP
            counts[g] = counts.get(g, 0) + 1
        return [dict(g, count=counts.get(g["name"], 0)) for g in cfg["groups"]]

    def add_group(self, name):
        name = (name or "").strip()
        if not name:
            return {"ok": False, "error": "יש להזין שם"}
        if any(g["name"] == name for g in self._app.cfg.get("groups", [])):
            return {"ok": False, "error": "כבר יש קבוצה בשם הזה"}
        ensure_groups(self._app.cfg, [name])
        save_config(self._app.cfg)
        self._app.contacts_changed()
        return {"ok": True}

    def update_group(self, old, changes):
        cfg = self._app.cfg
        g = next((x for x in cfg.get("groups", []) if x["name"] == old), None)
        if not g:
            return {"ok": False, "error": "הקבוצה לא נמצאה"}
        new = (changes.get("name") or old).strip()
        if new != old:
            if old == DEFAULT_GROUP:
                return {"ok": False, "error": "אי אפשר לשנות את שם הקבוצה כללי"}
            if any(x["name"] == new for x in cfg["groups"]):
                return {"ok": False, "error": "כבר יש קבוצה בשם הזה"}
            g["name"] = new
            st = self._app.store
            with st.lock:
                for c in st.contacts:
                    if c.get("group") == old:
                        c["group"] = new
                st.save_contacts()
        if "color" in changes:
            g["color"] = changes["color"]
        if "show_incoming" in changes:
            g["show_incoming"] = bool(changes["show_incoming"])
        save_config(cfg)
        self._app.contacts_changed()
        return {"ok": True}

    def delete_group(self, name):
        if name == DEFAULT_GROUP:
            return {"ok": False, "error": "אי אפשר למחוק את הקבוצה כללי"}
        cfg = self._app.cfg
        cfg["groups"] = [g for g in cfg.get("groups", []) if g["name"] != name]
        st = self._app.store
        moved = 0
        with st.lock:
            for c in st.contacts:
                if c.get("group") == name:
                    c["group"] = DEFAULT_GROUP
                    moved += 1
            st.save_contacts()
        save_config(cfg)
        self._app.contacts_changed()
        return {"ok": True, "moved": moved}

    def move_to_group(self, cid, group):
        ensure_groups(self._app.cfg, [group])
        save_config(self._app.cfg)
        for c in self._app.store.contacts:
            if c["id"] == cid:
                self._app.store.upsert_contact(dict(c, group=group))
                break
        self._app.contacts_changed()
        return True

    # ---- היסטוריה
    def number_history(self, numbers):
        keys = {digits_key(n) for n in (numbers or []) if digits_key(n)}
        cfg = self._app.cfg
        out = []
        for h in reversed(self._app.store.history[-1000:]):
            n = strip_suffix(h["number"], cfg)
            if digits_key(n) in keys:
                out.append(dict(h, number=n, pretty=pretty(n)))
        return out[:100]

    def get_history(self):
        st = self._app.store
        out = []
        cfg = self._app.cfg
        for h in reversed(st.history[-500:]):
            n = strip_suffix(h["number"], cfg)
            out.append(dict(h, number=n, name=st.name_for(n), pretty=pretty(n)))
        return out

    def mark_history_seen(self):
        self._app.store.mark_seen()
        self._app.update_tray_icon()
        return True

    def delete_history(self, ids):
        ids = set(ids or [])
        st = self._app.store
        with st.lock:
            before = len(st.history)
            st.history = [h for h in st.history if h["id"] not in ids]
            st.save_history()
            n = before - len(st.history)
        self._app.update_tray_icon()
        return n

    def clear_history(self):
        st = self._app.store
        with st.lock:
            st.history = []
            st.save_history()
        self._app.update_tray_icon()
        return True

    # ---- עדכונים
    def check_update(self):
        return self._app.check_update(manual=True)

    def do_update(self):
        return self._app.do_update()


# ============================================================================
# האפליקציה
# ============================================================================
class App:
    def __init__(self, server_sock, initial_number=None, start_hidden=False, selftest=None):
        self.cfg = load_config()
        self.store = Store()
        self.api = Api(self)
        self.server_sock = server_sock
        self.initial_number = initial_number
        self.start_hidden = start_hidden
        self.selftest = selftest
        self.main_win = None
        self.popups = {}            # slot -> window
        self.popup_payloads = {}    # slot -> dict
        self.popup_lock = threading.RLock()
        self.popup_titles = {}
        self.popup_phys_h = {}
        self.hotkey_handle = None
        self.tray = None
        self.last_seq = clipboard_seq()
        self.suppress_clip_until = 0
        self.calls = {}             # key -> info
        self.call_lock = threading.RLock()
        self.incall_hidden = False
        self.seen_events = {}
        self.idle_supported = False
        self.active_call = None
        self.last_dial = None
        self.connected = None
        self.event_server = None
        self.event_error = ""
        self.update_info = None
        self.last_event = None
        self.ringer = Ringer(self)
        self.ducker = AudioDucker() if IS_WIN else None

    # ------------------------------------------------------------------ boot
    def run(self):
        if webview is None:
            raise RuntimeError("pywebview failed to import: " + _WEBVIEW_ERR)
        page = os.path.join(UI_DIR, "index.html")
        self.main_win = webview.create_window(
            APP_TITLE, url=page, js_api=self.api, width=440, height=720,
            min_size=(390, 600), hidden=self.start_hidden and not self.selftest,
            background_color="#F4F6FA")
        self.main_win.events.closing += self._on_main_closing
        icon = os.path.join(UI_DIR, "icon.ico")
        if not os.path.exists(icon):
            icon = None
        # private_mode: בלי מטמון בדיסק, כדי שאחרי עדכון לא ייטענו קבצי מסך ישנים
        kwargs = {"func": self.boot, "private_mode": True}
        if icon:
            kwargs["icon"] = icon
        log.info("starting webview %s", kwargs)
        try:
            webview.start(**kwargs)
        except TypeError:
            kwargs.pop("icon", None)
            webview.start(**kwargs)
        log.info("webview.start returned")
        self._shutdown()

    def boot(self):
        log.info("boot, gui=%s", getattr(webview, "guilib", None))
        threading.Thread(target=self.serve_ipc, daemon=True).start()
        self.start_event_server()
        self.setup_tray()
        self.register_hotkey()
        threading.Thread(target=self.clipboard_loop, daemon=True).start()
        threading.Thread(target=self.status_loop, daemon=True).start()
        threading.Thread(target=self.watchdog_loop, daemon=True).start()
        threading.Thread(target=self.monitor_loop, daemon=True).start()
        if not self.selftest:
            self.start_rclick()
            if os.path.isdir(self.EXT_DIR):
                try:
                    self.write_extension()     # מעדכן את קבצי התוסף אחרי עדכון של התוכנה
                except Exception as e:
                    log.info("extension refresh failed: %s", e)
        if self.cfg.get("auto_update") and getattr(sys, "frozen", False) and not self.selftest:
            threading.Thread(target=lambda: (time.sleep(20), self.check_update()), daemon=True).start()
        if not self.cfg.get("phone_ip") and not self.selftest:
            self.show_main("settings")
        if self.initial_number:
            self.dial(self.initial_number)
        if self.selftest:
            threading.Thread(target=self.run_selftest, daemon=True).start()

    def _on_main_closing(self):
        if getattr(self, "_quitting", False):
            return True
        try:
            self.main_win.hide()
        except Exception:
            pass
        return False

    def quit(self):
        self._quitting = True
        if not self.selftest:
            # רשת ביטחון: אם חלון כלשהו מחזיק את התוכנה פתוחה - יוצאים בכוח אחרי 5 שניות
            threading.Thread(target=lambda: (time.sleep(5), log.info("forced exit after quit"), os._exit(0)),
                             daemon=True).start()
        wins = list(self.popups.values())
        b = self.__dict__.get("_bubble") or {}
        if b.get("win") is not None:
            wins.append(b["win"])
            b["win"] = None
        for w in wins:
            try:
                w.destroy()
            except Exception:
                pass
        try:
            for w in list(webview.windows):
                if w is not self.main_win:
                    w.destroy()
        except Exception:
            pass
        try:
            if self.tray:
                self.tray.stop()
        except Exception:
            pass
        try:
            if keyboard:
                keyboard.unhook_all()
        except Exception:
            pass
        try:
            self.main_win.destroy()
        except Exception:
            pass

    def _shutdown(self):
        if self.selftest and os.path.exists(self.selftest):
            try:
                with open(self.selftest, encoding="utf-8") as f:
                    res = json.load(f)
                for st in res["steps"]:
                    if st["name"] == "app exits cleanly (all windows closed)":
                        st["ok"] = True
                res["ok"] = all(st["ok"] for st in res["steps"])
                with open(self.selftest, "w", encoding="utf-8") as f:
                    json.dump(res, f, ensure_ascii=False, indent=1)
            except Exception:
                pass
        try:
            if self.tray:
                self.tray.stop()
        except Exception:
            pass
        os._exit(0)

    # ------------------------------------------------------------------ state
    def events_ip(self):
        """כתובת המחשב שאליה הטלפון מדווח (יציבה, מעדיפה כבל)."""
        return choose_pc_ip(self.cfg.get("phone_ip"), self.cfg.get("events_pc_ip") or "")

    def own_ips(self):
        ips = {i["ip"] for i in net_interfaces()}
        ips.update({"127.0.0.1", local_ip_towards(self.cfg.get("phone_ip"))})
        return ips

    def event_urls(self):
        ip = self.events_ip()
        port = self.cfg.get("event_port", 47652)
        return {e: f"http://{ip}:{port}/yl/{e}/$call_id/$remote/$display_remote" for e in EVENTS}

    def state(self):
        c = dict(self.cfg)
        return {
            "cfg": c, "version": APP_VERSION, "autostart": get_autostart(),
            "pc_ip": self.events_ip(),
            "event_urls": self.event_urls(), "event_labels": EVENT_LABELS,
            "event_error": self.event_error,
            "connected": self.connected, "active_call": self.active_call, "calls": self.calls_view(),
            "last_dial": self.last_dial, "missed": self.store.unseen_missed(),
            "update": self.update_info, "is_win": IS_WIN, "ring_styles": RING_STYLES, "phone_model": self.cfg.get("phone_model", ""), "groups": self.api.get_groups(), "last_event": self.last_event, "seen_events": self.seen_events,
            "hotkey_ok": keyboard is not None,
        }

    def js(self, code, win=None):
        w = win or self.main_win
        try:
            w.evaluate_js(code)
        except Exception:
            pass

    def refresh_ui(self, what="all"):
        self.js(f"window.onBackend && onBackend({json.dumps(what)})")

    def contacts_changed(self):
        self.refresh_ui("contacts")
        self.update_tray_menu()

    # ------------------------------------------------------------------ windows
    def show_main(self, tab="dial"):
        w = self.main_win
        try:
            w.show()
            w.restore()
            w.on_top = True
            w.on_top = False
        except Exception:
            pass
        self.js(f"window.go && go({json.dumps(tab)})")

    def popup(self, slot, payload, height, focus=False, _try=0):
        """slot: 'toast' או 'call'. payload נשלף מה-JS דרך get_popup."""
        if webview is None:
            return
        meta_all = self.__dict__.setdefault("_popup_meta", {})
        with self.popup_lock:
            m = meta_all.get(slot)
            if _try == 0 and m and not m["loaded"] and slot in self.popups and time.time() - m["created"] < 4:
                # חלון שעוד נטען (למשל הרבה דיווחים בבת אחת): רק מחליפים את התוכן, בלי חלון חדש
                cur = self.popup_payloads.get(slot, {})
                self.popup_payloads[slot] = dict(payload, slot=slot, theme=cur.get("theme"), accent=cur.get("accent"),
                                                 answer_style=cur.get("answer_style"), _h=cur.get("_h", height),
                                                 pid=cur.get("pid"))
                m["raw"] = (dict(payload), height, focus)
                return
            self.close_popup(slot)
            payload = dict(payload, slot=slot, theme=self.cfg.get("theme", "auto"),
                           accent=self.cfg.get("accent", "blue"), answer_style=self.cfg.get("answer_style", "buttons"))
            self.popup_payloads[slot] = payload
            width = 372
            x, y = self._popup_xy(slot, height)
            payload["_h"] = height
            payload["pid"] = getattr(self, "_popup_seq", 0) + 1
            url = os.path.join(UI_DIR, "popup.html")
            kwargs = dict(url=url, js_api=self.api, width=width, height=height, x=x, y=y,
                          frameless=True, on_top=True, resizable=False, focus=focus,
                          easy_drag=False, background_color="#FFFFFF")
            self._popup_seq = getattr(self, "_popup_seq", 0) + 1
            kwargs_title = f"YD-popup-{slot}-{self._popup_seq}"
            try:
                w = webview.create_window(kwargs_title, **kwargs)
            except TypeError:
                for k in ("focus", "easy_drag"):
                    kwargs.pop(k, None)
                w = webview.create_window(kwargs_title, **kwargs)
            title = kwargs_title
            meta = {"pid": payload["pid"], "created": time.time(), "loaded": False, "tries": _try,
                    "raw": (dict((k, v) for k, v in payload.items() if k not in ("slot", "theme", "accent", "answer_style", "_h", "pid")), height, focus)}
            meta_all[slot] = meta

            def _loaded(meta=meta, w=w):
                meta["loaded"] = True
                self._place(slot)
                self.js(f"render({json.dumps(slot)})", w)
                log.info("popup %s shown (%s)%s", slot, payload.get("type"), f" after retry {meta['tries']}" if meta["tries"] else "")
            w.events.loaded += _loaded
            self.popups[slot] = w
            self.popup_titles[slot] = title
            threading.Thread(target=self._popup_watch, args=(slot, meta), daemon=True).start()

    def _popup_watch(self, slot, meta):
        """אם החלון לא נטען תוך 7 שניות (תקלה ב-WebView2) - מנסים שוב, ואם לא - התראה של Windows."""
        time.sleep(7)
        if meta["loaded"] or self.__dict__.get("_popup_meta", {}).get(slot) is not meta:
            return
        payload, height, focus = meta["raw"]
        log.info("popup %s failed to load (try %d)", slot, meta["tries"] + 1)
        if meta["tries"] < 2:
            try:
                self.popup(slot, payload, height, focus, _try=meta["tries"] + 1)
            except Exception as e:
                log.info("popup retry error: %s", e)
            return
        self.close_popup(slot)
        self.notify_fallback(payload)

    def notify_fallback(self, payload):
        t = payload.get("type")
        if t in ("incoming", "waiting"):
            title = "שיחה נכנסת"
            msg = " · ".join(x for x in (payload.get("name"), payload.get("pretty") or pretty(payload.get("number", ""))) if x)
        elif t == "incall":
            return
        else:
            title = payload.get("title") or "חייגן"
            msg = payload.get("message") or ""
        try:
            if self.tray:
                self.tray.notify(msg or " ", title)
                log.info("fallback notification shown: %s", title)
        except Exception as e:
            log.info("fallback notification failed: %s", e)

    def _popup_xy(self, slot, height):
        # הערכה בפיקסלים לוגיים; המיקום המדויק נקבע אחר כך ב-native_place
        sc = system_scale()
        left, top, right, bottom = work_area_phys()
        y = int(bottom / sc) - height - 14
        if slot == "toast" and "call" in self.popups:
            y -= self.popup_payloads.get("call", {}).get("_h", 0) + 12
        return max(0, int(right / sc) - 372 - 14), max(0, y)

    def _place(self, slot):
        title = self.popup_titles.get(slot)
        if not title:
            return
        offset = 0
        if slot == "toast" and "call" in self.popups:
            offset = self.popup_phys_h.get("call", 0) + int(12 * system_scale())
        pos = getattr(self, "_drag_pos", None) if slot == "call" else None
        try:
            h = native_place(title, offset, pos=pos)
            self.popup_phys_h[slot] = h
            if slot == "call" and "toast" in self.popups:
                self._place("toast")
        except Exception as e:
            log.info("native_place failed: %s", e)

    # ------------------------------------------------------------------ גרירת החלון הקטן
    def drag_begin(self, slot):
        r = native_rect(self.popup_titles.get(slot))
        self._drag_origin = (slot, r) if r else None
        return bool(r)

    def drag_move(self, slot, dx, dy):
        o = getattr(self, "_drag_origin", None)
        if not o or o[0] != slot:
            return False
        x, y, w, h = o[1]
        nx, ny = clamp_to_work_area(int(x + dx), int(y + dy), w, h)
        return native_move(self.popup_titles.get(slot), nx, ny)

    def drag_end(self, slot):
        r = native_rect(self.popup_titles.get(slot))
        self._drag_origin = None
        if r and slot == "call":
            self._drag_pos = (r[0], r[1])   # נשמר רק עד סוף השיחה הנוכחית
        return True

    def popup_home(self, slot):
        if slot == "call":
            self._drag_pos = None
        self._place(slot)
        return True

    def popup_fit(self, slot, height):
        try:
            height = max(80, min(int(height), 420))
            w = self.popups.get(slot)
            p = self.popup_payloads.get(slot)
            if not w or not p or abs(p.get("_h", 0) - height) < 3:
                return
            p["_h"] = height
            w.resize(372, height)
            time.sleep(0.05)
            self._place(slot)
        except Exception:
            pass

    def close_popup(self, slot):
        with self.popup_lock:
            w = self.popups.pop(slot, None)
            self.popup_payloads.pop(slot, None)
            self.popup_titles.pop(slot, None)
            self.popup_phys_h.pop(slot, None)
            if slot == "call" and not self.calls:
                self._drag_pos = None   # שיחה חדשה תמיד נפתחת בפינה הרגילה
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass

    def toast(self, title, message, kind="info", actions=None, timeout=6):
        lines = 1 + message.count("\n") + len(message) // 46
        h = 92 + 20 * lines + (48 if actions else 0)
        self.popup("toast", {"type": "toast", "title": title, "message": message, "kind": kind,
                             "actions": actions or [], "timeout": timeout}, min(h, 300))

    def offer(self, numbers, title, timeout=None, focus=False):
        numbers = list(dict.fromkeys(strip_suffix(n) for n in numbers))
        items = []
        for n in numbers:
            items.append({"number": n, "pretty": pretty(n), "name": self.store.name_for(n)})
        self.popup("toast", {"type": "offer", "title": title, "items": items, "timeout": timeout},
                   66 + 64 * len(items), focus=focus)

    # ------------------------------------------------------------------ tray
    def setup_tray(self):
        if pystray is None:
            return
        M = pystray.MenuItem

        def fav_items():
            favs = self.store.favorites()
            if not favs:
                return [M("אין מועדפים עדיין", None, enabled=False)]
            return [M(f"{c['name']}  ({pretty(c['phones'][0])})",
                      (lambda n: (lambda: self.dial(n)))(c["phones"][0])) for c in favs[:15]]

        menu = pystray.Menu(
            M("פתח חייגן", lambda: self.show_main("dial"), default=True),
            M("מועדפים", pystray.Menu(fav_items)),
            M("היסטוריית שיחות", lambda: self.show_main("history")),
            M("אנשי קשר", lambda: self.show_main("contacts")),
            pystray.Menu.SEPARATOR,
            M("מעקב אחרי הלוח", self._toggle_clip, checked=lambda i: self.cfg.get("clipboard_watch")),
            M("הגדרות", lambda: self.show_main("settings")),
            M("בדיקת עדכונים", lambda: threading.Thread(
                target=lambda: self.check_update(manual=True), daemon=True).start()),
            pystray.Menu.SEPARATOR,
            M("יציאה", lambda: self.quit()),
        )
        self.tray = pystray.Icon(APP_NAME, make_icon(64, self.store.unseen_missed() > 0), APP_TITLE, menu)
        try:
            self.tray.run_detached()
        except Exception:
            threading.Thread(target=self.tray.run, daemon=True).start()

    def _toggle_clip(self):
        self.cfg["clipboard_watch"] = not self.cfg.get("clipboard_watch")
        save_config(self.cfg)
        self.refresh_ui("settings")

    def update_tray_menu(self):
        try:
            if self.tray:
                self.tray.update_menu()
        except Exception:
            pass

    def update_tray_icon(self):
        try:
            if self.tray:
                missed = self.store.unseen_missed()
                self.tray.icon = make_icon(64, missed > 0)
                self.tray.title = APP_TITLE + (f" - {missed} שיחות שלא נענו" if missed else "")
        except Exception:
            pass

    # ------------------------------------------------------------------ IPC
    def serve_ipc(self):
        srv = self.server_sock
        while True:
            try:
                conn, _ = srv.accept()
                data = conn.recv(2048).decode("utf-8", "ignore")
                conn.close()
                if data.startswith("DIAL "):
                    self.dial(data[5:])
                elif data.startswith("SHOW"):
                    self.show_main("dial")
            except Exception:
                time.sleep(0.1)

    # ------------------------------------------------------------------ hotkey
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
            self.hotkey_handle = keyboard.add_hotkey(
                hk, lambda: threading.Thread(target=self.hotkey_flow, daemon=True).start())
        except Exception as e:
            self.toast("מקש קיצור", f"מקש הקיצור '{hk}' לא תקין: {e}", "error")

    def hotkey_flow(self):
        for _ in range(40):
            try:
                if not any(keyboard.is_pressed(k) for k in ("shift", "ctrl", "alt", "windows")):
                    break
            except Exception:
                break
            time.sleep(0.05)
        old = clip_get()
        seq = clipboard_seq()
        self.suppress_clip_until = time.time() + 2
        try:
            keyboard.send("ctrl+c")
        except Exception:
            pass
        for _ in range(12):
            time.sleep(0.05)
            if clipboard_seq() != seq:
                break
        changed = clipboard_seq() != seq
        text = clip_get() if changed else ""
        if changed and old is not None:
            time.sleep(0.05)
            clip_set(old)
        time.sleep(0.05)
        self.last_seq = clipboard_seq()
        nums = extract_numbers(text, lenient=True) if text else []
        if not nums:
            self.show_main("dial")
        elif len(nums) == 1 and not self.cfg.get("confirm"):
            self.dial(nums[0])
        else:
            self.offer(nums[:5], "לחייג?", timeout=None, focus=True)

    # ------------------------------------------------------------------ clipboard
    def clipboard_loop(self):
        while True:
            time.sleep(0.7)
            try:
                seq = clipboard_seq()
                if seq == self.last_seq:
                    continue
                self.last_seq = seq
                if time.time() < self.suppress_clip_until or not self.cfg.get("clipboard_watch"):
                    continue
                text = clip_get()
                if text and len(text) <= 3000:
                    nums = extract_numbers(text)
                    if nums:
                        self.offer(nums[:4], "זוהה מספר טלפון שהועתק", timeout=12)
            except Exception:
                pass

    # ------------------------------------------------------------------ status
    def check_phone(self):
        """True אם בכתובת השמורה עונה טלפון Yealink. שומר את ה-MAC והדגם."""
        ip = (self.cfg.get("phone_ip") or "").strip()
        if not ip:
            return False
        info = probe_phone(ip, timeout=3)
        if not info:
            return False
        mac = mac_for_ip(ip)
        if mac and self.cfg.get("phone_mac") and mac != self.cfg["phone_mac"]:
            log.info("device at %s has MAC %s, expected %s", ip, mac, self.cfg["phone_mac"])
            return False   # טלפון אחר (למשל הטלפון השני) קיבל את הכתובת
        changed = False
        if mac and not self.cfg.get("phone_mac"):
            self.cfg["phone_mac"] = mac
            changed = True
        if info.get("model") and info["model"] != self.cfg.get("phone_model"):
            self.cfg["phone_model"] = info["model"]
            changed = True
        if changed:
            save_config(self.cfg)
        return True

    def find_phone(self, interactive=False):
        """מחפש את הטלפון ברשת. מחזיר dict עם תוצאה."""
        if getattr(self, "_finding", False):
            return {"ok": False, "busy": True}
        self._finding = True
        try:
            found = scan_for_phones(self._scan_hosts_for_test) if getattr(self, "_scan_hosts_for_test", None) \
                else scan_for_phones()
            log.info("scan found %s", found)
            mac = self.cfg.get("phone_mac")
            pick = None
            if mac:
                pick = next((f for f in found if f.get("mac") == mac), None)
            elif len(found) == 1:
                pick = found[0]
            if pick:
                self.apply_phone_ip(pick, announce=True)
                return {"ok": True, "phone": pick, "found": found}
            return {"ok": False, "found": found}
        finally:
            self._finding = False

    def apply_phone_ip(self, info, announce=False):
        old = self.cfg.get("phone_ip")
        self.cfg["phone_ip"] = info["ip"]
        self.cfg["https"] = bool(info.get("https"))
        if info.get("mac"):
            self.cfg["phone_mac"] = info["mac"]
        if info.get("model"):
            self.cfg["phone_model"] = info["model"]
        save_config(self.cfg)
        self.connected = True
        self.refresh_ui("status")
        self.refresh_ui("settings")
        if announce and old != info["ip"]:
            self.toast("כתובת הטלפון עודכנה", f"הטלפון נמצא בכתובת חדשה: {info['ip']}\n(הכתובת הקודמת: {old or 'לא הוגדרה'})",
                       "success", timeout=12)
        self.ensure_events_target(force=old != info["ip"])

    def ensure_events_target(self, force=False):
        """אם כתובת המחשב השתנתה מאז שהוגדרו הדיווחים - מעדכן את הטלפון."""
        if not self.cfg.get("events_pc_ip") and not force:
            return
        if self.calls and not force:
            return
        pc = self.events_ip()
        if force or pc != self.cfg.get("events_pc_ip"):
            was = self.cfg.get("events_pc_ip")
            r = self.setup_phone_events()
            log.info("auto events setup (pc ip %s, was %s): %s", pc, was, r)

    def status_loop(self):
        last_scan = 0
        while True:
            if self.cfg.get("phone_ip"):
                ok = False
                try:
                    ok = self.check_phone()
                except Exception:
                    ok = False
                if not ok and self.cfg.get("auto_find_phone", True) and time.time() - last_scan > 120:
                    last_scan = time.time()
                    try:
                        fr = self.find_phone()
                        ok = fr.get("ok", False)
                        if not ok and len(fr.get("found") or []) > 1 and not getattr(self, "_multi_warned", False):
                            self._multi_warned = True
                            self.toast("לא נמצא הטלפון", "נמצאו ברשת כמה טלפוני Yealink. בהגדרות לחץ \"חפש את הטלפון ברשת\" ובחר את הטלפון שלך.",
                                       "error", actions=[{"label": "פתח הגדרות", "action": "settings", "style": "primary"}], timeout=30)
                    except Exception as e:
                        log.info("find_phone failed: %s", e)
                if ok:
                    try:
                        self.ensure_events_target()
                    except Exception:
                        pass
                if ok != self.connected:
                    self.connected = ok
                    self.refresh_ui("status")
            time.sleep(45)

    def _adopt_source(self, src):
        """דיווח הגיע מכתובת אחרת: אם זה הטלפון שלנו (לפי MAC) שקיבל כתובת חדשה - מאמצים אותה."""
        cache = self.__dict__.setdefault("_src_cache", {})
        hit = cache.get(src)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
        phone_ip = (self.cfg.get("phone_ip") or "").split(":")[0]
        ok = False
        mac = ""
        if not phone_ip or same_subnet(src, phone_ip):
            mac = (getattr(self, "_mac_lookup", None) or mac_for_ip)(src)
            want = self.cfg.get("phone_mac")
            if want:
                ok = bool(mac) and mac == want
            else:
                ok = bool(probe_phone(src, timeout=2)) and not probe_phone(phone_ip, timeout=2)
        cache[src] = (time.time(), ok)
        if ok:
            log.info("phone moved: %s -> %s (mac %s)", phone_ip, src, mac)
            info = {"ip": src, "https": bool(self.cfg.get("https")), "mac": mac or self.cfg.get("phone_mac", "")}
            if self.selftest:
                self.cfg["phone_ip"] = src
            else:
                threading.Thread(target=self.apply_phone_ip, args=(info, True), daemon=True).start()
        return ok

    # ------------------------------------------------------------------ חיוג מכל מקום
    def on_local_request(self, path, src_ip):
        """בקשות מהתוסף לכרום: /ping?k=TOKEN , /dial?n=NUMBER&k=TOKEN. רק מהמחשב הזה ועם הסוד."""
        if src_ip not in ("127.0.0.1", "::1"):
            return
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        tok = self.cfg.get("ext_token") or ""
        if not tok or (q.get("k") or [""])[0] != tok:
            log.info("local request rejected (bad token)")
            return
        first = time.time() - (self.cfg.get("ext_seen") or 0) > 3600
        self.cfg["ext_seen"] = time.time()
        if first:
            try:
                save_config(self.cfg)
            except Exception as e:
                log.info("save ext_seen failed: %s", e)
        if path.startswith("/ping"):
            log.info("browser extension connected")
            return
        n = selection_number((q.get("n") or [""])[0])
        log.info("dial from browser extension: %s", n)
        if n:
            self.dial(n)

    def ext_token(self):
        if not self.cfg.get("ext_token"):
            import secrets
            self.cfg["ext_token"] = secrets.token_hex(16)
            save_config(self.cfg)
        return self.cfg["ext_token"]

    EXT_DIR = os.path.join(DATA_DIR, "browser-extension")

    def write_extension(self):
        """מעתיק את התוסף מתוך התוכנה לתיקייה קבועה, עם הפורט והסוד."""
        src = os.path.join(UI_DIR, "chrome_ext")
        os.makedirs(self.EXT_DIR, exist_ok=True)
        for name in os.listdir(src):
            if name == "config.js":
                continue
            shutil.copyfile(os.path.join(src, name), os.path.join(self.EXT_DIR, name))
        cfg = {"port": int(self.cfg.get("event_port", 47652)), "token": self.ext_token(),
               "suffix": (self.cfg.get("strip_suffix") or "") if self.cfg.get("strip_suffix_enable", True) else ""}
        with open(os.path.join(self.EXT_DIR, "config.js"), "w", encoding="utf-8") as f:
            f.write("var CFG = " + json.dumps(cfg) + ";\n")
        return self.EXT_DIR

    def install_extension(self, browser):
        path = self.write_extension()
        clip_set(path)
        self.suppress_clip_until = time.time() + 2
        exe = {"chrome": "chrome.exe", "edge": "msedge.exe"}.get(browser, "chrome.exe")
        url = "edge://extensions/" if browser == "edge" else "chrome://extensions/"
        opened = False
        if IS_WIN:
            try:
                import winreg
                for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                    try:
                        with winreg.OpenKey(root, "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\" + exe) as kk:
                            bpath = winreg.QueryValue(kk, None)
                        subprocess.Popen([bpath, url])
                        opened = True
                        break
                    except OSError:
                        continue
            except Exception as e:
                log.info("open browser failed: %s", e)
            try:
                os.startfile(path)
            except Exception:
                pass
        log.info("extension files written to %s (browser %s opened=%s)", path, browser, opened)
        return {"ok": True, "path": path, "opened": opened}

    def ext_status(self):
        seen = self.cfg.get("ext_seen") or 0
        return {"installed": os.path.isdir(self.EXT_DIR), "seen": seen, "path": self.EXT_DIR}

    # ---- כפתור צף בקליק ימני
    def start_rclick(self):
        if not IS_WIN or self.__dict__.get("_rclick"):
            return
        self._rclick = RightClickWatcher(self.on_right_click, self.on_left_click)
        self._rclick.start()

    def on_right_click(self, x, y):
        if not self.cfg.get("rclick_bubble", True):
            return
        t0 = time.time()
        self._rc_seq = getattr(self, "_rc_seq", 0) + 1
        seq = self._rc_seq
        time.sleep(0.12)
        proc = foreground_process()
        if proc == "self":
            return
        if proc in ("chrome.exe", "msedge.exe") and time.time() - (self.cfg.get("ext_seen") or 0) < 14 * 86400:
            return   # בדפדפן יש את התוסף, שמוסיף "חייג" לתוך התפריט עצמו
        try:
            txt = uia_selected_text((x, y))
        except Exception as e:
            log.info("selection read failed: %s", e)
            return
        n = selection_number(txt)
        if not n or seq != self._rc_seq or time.time() - t0 > 3:
            return
        log.info("right-click on number in %s", proc or "?")
        self.show_bubble(n, x, y)

    def on_left_click(self, x, y):
        b = self.__dict__.get("_bubble")
        if not b or not b.get("num"):
            return
        r = b.get("rect")
        if r and r[0] <= x <= r[0] + r[2] and r[1] <= y <= r[1] + r[3]:
            self.bubble_click()          # קליק אחד מספיק, גם אם התפריט של התוכנה "בולע" אותו
        else:
            time.sleep(0.15)
            self.hide_bubble()

    BUBBLE_TITLE = "YD-bubble"

    def _ensure_bubble(self):
        b = self.__dict__.setdefault("_bubble", {})
        if b.get("win") is not None and (b.get("loaded") or time.time() - b.get("created", 0) < 6):
            return b
        if b.get("win") is not None:
            try:
                b["win"].destroy()
            except Exception:
                pass
        b.update(loaded=False, created=time.time(), num=None)
        w = webview.create_window(self.BUBBLE_TITLE, url=os.path.join(UI_DIR, "bubble.html"), js_api=self.api,
                                  width=250, height=50, x=-4000, y=-4000, frameless=True, on_top=True,
                                  resizable=False, focus=False, easy_drag=False, background_color="#FFFFFF")

        def _loaded():
            b["loaded"] = True
            native_hide_from_taskbar(self.BUBBLE_TITLE)
        w.events.loaded += _loaded
        b["win"] = w
        return b

    def show_bubble(self, n, x, y):
        if webview is None:
            return
        b = self._ensure_bubble()
        for _ in range(60):
            if b.get("loaded"):
                break
            time.sleep(0.05)
        if not b.get("loaded"):
            return
        b["num"] = n
        name = ""
        try:
            name = self.store.name_for(n) or ""
        except Exception:
            pass
        self.js(f"setNum({json.dumps(pretty(n))}, {json.dumps(name)}, {json.dumps(self.cfg.get('theme', 'auto'))}, "
                f"{json.dumps(self.cfg.get('accent', 'blue'))})", b["win"])
        time.sleep(0.05)
        r = native_rect(self.BUBBLE_TITLE)
        if not r:
            return
        bw, bh = r[2], r[3]
        left, top, right, bottom = monitor_work_area(x, y)
        gap = int(14 * system_scale())
        bx = max(left, min(int(x - bw / 2), right - bw))
        if y > top + (bottom - top) * 0.6:
            by = min(bottom - bh, y + gap)        # למטה במסך התפריט נפתח כלפי מעלה: הכפתור מתחת לעכבר
        else:
            by = max(top, y - bh - gap)           # אחרת: הכפתור מעל העכבר, התפריט מתחת
        native_move(self.BUBBLE_TITLE, bx, by)
        b["rect"] = (bx, by, bw, bh)
        b["shown"] = time.time()
        seq = b["shown"]

        def _auto():
            time.sleep(7)
            if b.get("shown") == seq:
                self.hide_bubble()
        threading.Thread(target=_auto, daemon=True).start()

    def hide_bubble(self):
        b = self.__dict__.get("_bubble") or {}
        b["num"] = None
        b["rect"] = None
        b["shown"] = 0
        if b.get("win") is not None:
            native_move(self.BUBBLE_TITLE, -4000, -4000)

    def bubble_click(self):
        b = self.__dict__.get("_bubble") or {}
        n = b.get("num")
        b["num"] = None                       # רק פעם אחת, גם אם הקליק הגיע משני כיוונים
        self.hide_bubble()
        if n:
            log.info("dial from right-click button: %s", n)
            threading.Thread(target=self.dial, args=(n,), daemon=True).start()
        return bool(n)

    def restart_app(self, reason):
        """מפעיל את התוכנה מחדש בשקט (לרקע), למשל כשקבצים זמניים נמחקו."""
        if not (IS_WIN and getattr(sys, "frozen", False)) or self.selftest:
            return False
        log.info("restarting app: %s", reason)
        exe = sys.executable
        bat = os.path.join(os.environ.get("TEMP", DATA_DIR), "yd_restart.bat")
        try:
            with open(bat, "w", encoding="mbcs") as f:
                f.write("@echo off\r\nping 127.0.0.1 -n 7 >nul\r\nset PYINSTALLER_RESET_ENVIRONMENT=1\r\n"
                        f'start "" "{exe}" --tray\r\ndel "%~f0"\r\n')
            subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000, close_fds=True,
                             env=clean_env(), cwd=os.path.dirname(exe))
        except Exception as e:
            log.info("restart failed: %s", e)
            return False
        threading.Thread(target=lambda: (time.sleep(0.3), self.quit()), daemon=True).start()
        return True

    def check_files(self):
        """כל 10 דקות: הקבצים של החלונות ושל התוכנה קיימים? אם לא - מתקנים או מפעילים מחדש."""
        missing = [f for f in UI_CHECK if not os.path.exists(os.path.join(UI_DIR, f))]
        if missing:
            log.info("ui files missing %s - restoring", missing)
            try:
                prepare_ui_dir()
            except Exception:
                pass
        if not temp_files_ok() and not self.calls:
            self.restart_app("temporary files were removed by Windows")

    def watch_outgoing(self, t_start):
        """אחרי חיוג מהתוכנה הטלפון אמור לדווח "שיחה יוצאת" תוך שניות. אם לא - מתריעים (פעם בשעתיים)."""
        time.sleep(20)
        le = self.last_event or {}
        if le.get("from_phone") and le.get("ts", 0) >= t_start - 1:
            return
        if time.time() - getattr(self, "_miss_warn", 0) < 7200:
            return
        self._miss_warn = time.time()
        ip = (self.cfg.get("phone_ip") or "").split(":")[0]
        near = [i for i in net_interfaces() if not ip or same_subnet(i["ip"], ip)]
        cable_only = bool(near) and all(i["kind"] == "wired" for i in near)
        log.info("no outgoing event from phone after dial (cable only=%s, ifaces=%s)", cable_only,
                 [i["ip"] + "/" + i["kind"] for i in near])
        if cable_only:
            self.toast("הטלפון לא דיווח על השיחה",
                       "כשהמחשב מחובר בכבל בלבד, הדיווחים מהטלפון לא מגיעים, ולכן החלונות לא קופצים.\n"
                       "חבר את ה-Wi-Fi (אפשר יחד עם הכבל) והם יחזרו לעבוד.", "error",
                       actions=[{"label": "הגדרות Wi-Fi", "action": "wifi", "style": "primary"}], timeout=25)
        else:
            self.toast("הטלפון לא דיווח על השיחה",
                       "החלון של השיחה לא יקפוץ. כדאי להריץ \"בדיקה מקיפה\" בהגדרות.", "error",
                       actions=[{"label": "הגדרות", "action": "settings", "style": "primary"}], timeout=20)

    # ------------------------------------------------------------------ health / sleep
    def restart_event_server(self, reason=""):
        with self.__dict__.setdefault("_srv_lock", threading.Lock()):
            old = getattr(self, "event_server", None)
            if old:
                old.stop()
                time.sleep(0.5)
            for attempt in range(6):
                try:
                    self.event_server = EventServer(int(self.cfg.get("event_port", 47652)), self.on_phone_event)
                    self.event_server.start()
                    self.event_error = ""
                    log.info("event server restarted (%s)", reason)
                    return True
                except Exception as e:
                    self.event_error = f"לא ניתן להאזין לפורט {self.cfg.get('event_port')}: {e}"
                    time.sleep(2)
            log.info("event server restart failed: %s", self.event_error)
            return False

    def event_server_ok(self):
        srv = getattr(self, "event_server", None)
        if not srv or not srv.is_alive() or srv.stopped:
            return False
        try:
            with socket.create_connection(("127.0.0.1", int(self.cfg.get("event_port", 47652))), timeout=3) as c:
                c.settimeout(3)
                c.sendall(b"GET /health HTTP/1.0\r\n\r\n")
                return c.recv(64).startswith(b"HTTP/1.1 200")
        except Exception:
            return False

    def on_resume(self, gap):
        """המחשב חזר משינה: מחכים לרשת, מפעילים מחדש את ההאזנה, בודקים טלפון וכתובות."""
        self.last_resume = time.time()
        log.info("resume detected (asleep ~%d min) - rechecking", gap // 60)
        phone_ip = (self.cfg.get("phone_ip") or "").split(":")[0]
        for _ in range(24):                 # עד 2 דקות לחזרת הרשת
            ifs = net_interfaces(max_age=0)
            if any(not phone_ip or same_subnet(i["ip"], phone_ip) for i in ifs):
                break
            time.sleep(5)
        time.sleep(3)
        net_interfaces(max_age=0)
        self.restart_event_server("resume")
        ok = False
        try:
            ok = self.check_phone()
            if not ok and self.cfg.get("auto_find_phone", True):
                ok = self.find_phone().get("ok", False)
            if ok:
                self.ensure_events_target()
        except Exception as e:
            log.info("resume check failed: %s", e)
        self.connected = ok
        log.info("after resume: phone ok=%s, events to %s, ips %s", ok, self.cfg.get("events_pc_ip"),
                 [i["ip"] + "/" + i["kind"] for i in net_interfaces()])
        self.refresh_ui("status")
        self.refresh_ui("settings")

    def monitor_loop(self):
        """כל 5 שניות: זיהוי חזרה משינה. כל דקה: בדיקת רכיב ההאזנה. כל 30 דקות: שורת 'חי' ביומן."""
        last = time.time()
        last_health = time.time() - 30
        last_beat = 0
        last_ips = None
        # בהפעלה: מחכים שהבדיקה הראשונה של הטלפון תסתיים ומיד מעדכנים אותו לאן לדווח
        for _ in range(40):
            if self.connected is not None:
                break
            time.sleep(1)
        if self.connected and self.cfg.get("phone_ip") and self.cfg.get("events_pc_ip") and not self.selftest:
            r = self.setup_phone_events()
            log.info("startup events setup -> %s: %s", self.cfg.get("events_pc_ip"), r)
        while True:
            time.sleep(5)
            now = time.time()
            gap = now - last
            last = now
            try:
                if gap > 40:
                    self.on_resume(int(gap))
                    last = last_health = time.time()
                    continue
                if now - last_health > 60:
                    last_health = now
                    ips = sorted(i["ip"] for i in net_interfaces(max_age=0))
                    if not self.event_server_ok():
                        log.info("event server not responding - restarting")
                        self.restart_event_server("health")
                    phone_ok = bool(self.connected) and bool(self.cfg.get("phone_ip"))
                    if last_ips is not None and ips != last_ips and phone_ok:
                        log.info("network changed %s -> %s", last_ips, ips)
                        time.sleep(3)
                        self.ensure_events_target(force=True)
                    elif phone_ok and not self.calls and self.cfg.get("events_pc_ip") \
                            and now - getattr(self, "events_pushed", 0) > 115:
                        # לא סומכים על הזיכרון: כל 2 דקות מוודאים שהטלפון מדווח לכתובת הנכונה
                        r = self.setup_phone_events()
                        log.info("periodic events setup -> %s: %s", self.cfg.get("events_pc_ip"), "ok" if r.get("ok") else r)
                    last_ips = ips
                if now - getattr(self, "_last_files_check", 0) > 600:
                    self._last_files_check = now
                    self.check_files()
                if now - last_beat > 1800:
                    last_beat = now
                    le = self.last_event or {}
                    ago = f"{int((now - le['ts']) / 60)}m" if le.get("ts") else "never"
                    log.info("heartbeat: phone %s ok=%s, events to %s, pc %s, last event %s",
                             self.cfg.get("phone_ip"), self.connected, self.cfg.get("events_pc_ip"),
                             [i["ip"] + "/" + i["kind"] for i in net_interfaces()], ago)
            except Exception as e:
                log.info("monitor error: %s", e)

    # ------------------------------------------------------------------ diagnostics
    def run_diagnostics(self):
        port = int(self.cfg.get("event_port", 47652))
        checks = []

        def add(key, title, status, detail, fix="", fix_label=""):
            checks.append({"key": key, "title": title, "status": status, "detail": detail,
                           "fix": fix, "fix_label": fix_label})

        ip = (self.cfg.get("phone_ip") or "").strip()
        phone_ok = False
        if not ip:
            add("phone", "כתובת הטלפון", "err", "לא הוגדרה כתובת לטלפון.", "find_phone", "חפש את הטלפון")
        else:
            info = probe_phone(ip, timeout=3)
            mac = mac_for_ip(ip) if info else ""
            want = self.cfg.get("phone_mac")
            if not info:
                add("phone", "כתובת הטלפון", "err", f"בכתובת {ip} לא עונה טלפון Yealink.", "find_phone", "חפש את הטלפון")
            elif want and mac and mac != want:
                add("phone", "כתובת הטלפון", "err", f"בכתובת {ip} עונה טלפון אחר (לא שלך).", "find_phone", "חפש את הטלפון")
            else:
                phone_ok = True
                add("phone", "כתובת הטלפון", "ok", f"הטלפון עונה בכתובת {ip}" + (f" ({info.get('model')})" if info.get("model") else "") + ".")
        if phone_ok:
            try:
                r = YealinkPhone(self.cfg).key("phonecfg=get[]")
                if r.status_code == 401:
                    add("auth", "שם משתמש וסיסמה", "err", explain_error(r), "settings", "פתח הגדרות")
                elif r.status_code == 403:
                    add("auth", "שליטה מרחוק", "warn", explain_error(r), "setup_events", "הגדר בטלפון")
                else:
                    add("auth", "שם משתמש וסיסמה", "ok", "הטלפון מקבל פקודות מהמחשב.")
            except Exception as e:
                add("auth", "שם משתמש וסיסמה", "err", explain_error(e))
        srv = self.event_server_ok()
        add("server", "האזנה לדיווחים מהטלפון", "ok" if srv else "err",
            f"התוכנה מאזינה בפורט {port}." if srv else (self.event_error or f"התוכנה לא מאזינה בפורט {port}."),
            "" if srv else "restart_server", "" if srv else "הפעל מחדש")
        ifs = net_interfaces(max_age=0)
        near = [i for i in ifs if not ip or same_subnet(i["ip"], ip)]
        kinds = {"wired": "כבל", "wifi": "Wi-Fi", "other": "חיבור"}
        desc = ", ".join(f"{kinds[i['kind']]} {i['ip']}" for i in near) or "אין"
        if not near:
            add("net", "חיבור המחשב לרשת", "err", "המחשב לא מחובר לרשת של הטלפון.")
        elif len(near) > 1:
            add("net", "חיבור המחשב לרשת", "warn",
                f"המחשב מחובר לרשת הטלפון בכמה חיבורים: {desc}. התוכנה תעדיף את החיבור בכבל ולא תחליף אותו בלי סיבה.")
        else:
            add("net", "חיבור המחשב לרשת", "ok", f"מחובר: {desc}.")
        target = self.events_ip()
        cur = self.cfg.get("events_pc_ip") or ""
        if not cur:
            add("target", "לאן הטלפון מדווח", "err", "הטלפון עוד לא הוגדר לדווח למחשב.", "setup_events", "הגדר בטלפון")
        elif cur != target:
            add("target", "לאן הטלפון מדווח", "err",
                f"הטלפון מדווח לכתובת {cur}, אבל הכתובת הנכונה של המחשב היא {target}.", "setup_events", "עדכן בטלפון")
        else:
            ep = getattr(self, "events_pushed", 0)
            when = f" (נשלח לטלפון לאחרונה ב-{time.strftime('%H:%M', time.localtime(ep))})" if ep else ""
            add("target", "לאן הטלפון מדווח", "ok", f"הטלפון מוגדר לדווח לכתובת {cur}{when}. התוכנה שולחת את זה לטלפון שוב כל 2 דקות.",
                "setup_events", "שלח שוב לטלפון")
        if IS_WIN:
            fw = firewall_rule_ok(port)
            add("firewall", "חומת אש", "ok" if fw else "warn",
                "הפורט פתוח לכל סוגי הרשתות." if fw else
                "לא נמצא אישור קבוע בחומת האש. ייתכן שדיווחים נחסמים, במיוחד ברשת שמוגדרת \"ציבורית\".",
                "" if fw else "fix_firewall", "" if fw else "תקן חומת אש")
            tgt = next((i for i in ifs if i["ip"] == target), None)
            if tgt and tgt.get("category") == "Public":
                add("profile", "סוג הרשת", "ok" if fw else "warn",
                    "Windows מגדיר את הרשת כ\"ציבורית\"." + (" זה בסדר, כי הפורט פתוח לכל הרשתות." if fw else " ברשת כזו חומת האש חוסמת חיבורים נכנסים."),
                    "" if fw else "fix_firewall", "" if fw else "תקן חומת אש")
        le = self.last_event or {}
        if le.get("ts") and le.get("from_phone"):
            mins = int((time.time() - le["ts"]) / 60)
            add("last", "דיווח אחרון מהטלפון", "ok" if mins < 24 * 60 else "info",
                "לפני פחות מדקה." if mins < 1 else (f"לפני {mins} דקות." if mins < 120 else f"לפני {mins // 60} שעות."))
        else:
            add("last", "דיווח אחרון מהטלפון", "info", "מאז שהתוכנה הופעלה לא התקבל דיווח. התקשר לטלפון מנייד כדי לבדוק.")
        lr = getattr(self, "last_resume", 0)
        if lr:
            add("resume", "חזרה משינה", "ok", f"בפעם האחרונה התוכנה זיהתה חזרה משינה ב-{time.strftime('%H:%M', time.localtime(lr))} ובדקה מחדש את החיבור.")
        bad = sum(1 for c in checks if c["status"] == "err")
        warn = sum(1 for c in checks if c["status"] == "warn")
        log.info("diagnostics: %s", [(c["key"], c["status"]) for c in checks])
        return {"checks": checks, "errors": bad, "warnings": warn, "ts": time.time()}

    def diag_fix(self, action):
        port = int(self.cfg.get("event_port", 47652))
        if action == "find_phone":
            r = self.find_phone(interactive=True)
            if not r.get("ok"):
                return {"ok": False, "error": "הטלפון לא נמצא אוטומטית. בהגדרות לחץ \"חפש את הטלפון ברשת\"."}
            return {"ok": True}
        if action == "setup_events":
            return self.setup_phone_events()
        if action == "restart_server":
            return {"ok": self.restart_event_server("manual"), "error": self.event_error}
        if action == "fix_firewall":
            return fix_firewall(port)
        return {"ok": False, "error": "פעולה לא מוכרת"}

    # ------------------------------------------------------------------ dialing
    def dial(self, number):
        number = (number or "").strip()
        if not number:
            return
        number, ext = split_ext(number)
        number = strip_suffix(number.replace("-", "").replace(" ", ""))
        self.close_popup("toast")
        if not self.cfg.get("phone_ip"):
            self.show_main("settings")
            return
        name = self.store.name_for(number)
        self.toast("מחייג...", f"{name + ' · ' if name else ''}{pretty(number)}", "progress", timeout=10)

        def work():
            t_start = time.time()
            try:
                r = YealinkPhone(self.cfg).dial(number)
                ok = r.status_code == 200
                err = "" if ok else explain_error(r)
            except Exception as e:
                ok, err = False, explain_error(e)
                if self.cfg.get("auto_find_phone", True) and \
                        isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
                    self.toast("מחפש את הטלפון...", "הטלפון לא נמצא בכתובת השמורה. מחפש אותו ברשת.", "progress", timeout=30)
                    if self.find_phone().get("ok"):
                        try:
                            r = YealinkPhone(self.cfg).dial(number)
                            ok = r.status_code == 200
                            err = "" if ok else explain_error(r)
                        except Exception as e2:
                            ok, err = False, explain_error(e2)
            if ok:
                self.connected = True
                self.last_dial = {"number": number, "pretty": pretty(number), "name": name, "ts": time.time()}
                self.store.add_history("out", number)
                msg = f"{name + ' · ' if name else ''}{pretty(number)}"
                secs = 8
                if not self.cfg.get("seen_allow_hint"):
                    msg += "\nבפעם הראשונה הטלפון עשוי לשאול 'Allow remote control?' - לחץ OK בטלפון ונסה שוב."
                    secs = 20
                    self.cfg["seen_allow_hint"] = True
                    save_config(self.cfg)
                if ext:
                    msg += f"\nשלוחה {ext.strip(',')} תוקש אוטומטית כשהשיחה תתחבר"
                self.toast("החיוג נשלח לטלפון", msg, "success",
                           actions=[{"label": "שלוחות", "action": "keypad", "style": "ghost"},
                                    {"label": "השתק", "action": "mute", "style": "ghost"},
                                    {"label": "נתק", "action": "hangup", "style": "danger"}],
                           timeout=secs)
                self.refresh_ui("history")
                if not self.selftest:
                    threading.Thread(target=self.watch_outgoing, args=(t_start,), daemon=True).start()
                if ext:
                    self._send_ext(ext, t_start)
            else:
                self.toast("החיוג נכשל", f"{pretty(number)}\n{err}", "error", timeout=15)
        threading.Thread(target=work, daemon=True).start()

    def _send_ext(self, ext, t_start):
        reporting = bool(self.last_event and self.last_event.get("from_phone"))
        # מחכים שהשיחה תתחבר: לפי דיווח מהטלפון אם יש, אחרת 8 שניות
        limit = 60 if reporting else 8
        while time.time() - t_start < limit:
            ac = self.active_call
            if reporting and ac and ac.get("since", 0) >= t_start - 2:
                break
            time.sleep(0.3)
        time.sleep(1.0)
        sent = ""
        for ch in ext:
            if ch == ",":
                time.sleep(2)
                continue
            try:
                YealinkPhone(self.cfg).dtmf(ch)
                sent += ch
            except Exception:
                pass
            time.sleep(0.35)
        if sent:
            self.toast("שלוחה נשלחה", f"הוקש: {sent}", "success", timeout=4)

    def send_dtmf(self, digits):
        ok = True
        err = ""
        for ch in str(digits):
            try:
                r = YealinkPhone(self.cfg).dtmf(ch)
                if r is not None and r.status_code != 200:
                    ok, err = False, explain_error(r)
            except Exception as e:
                ok, err = False, explain_error(e)
            time.sleep(0.12)
        return {"ok": ok, "error": err}

    def _send_ext(self, ext, t_start):
        reporting = bool(self.last_event and self.last_event.get("from_phone"))
        # מחכים שהשיחה תתחבר: לפי דיווח מהטלפון אם יש, אחרת 8 שניות
        limit = 60 if reporting else 8
        while time.time() - t_start < limit:
            ac = self.active_call
            if reporting and ac and ac.get("since", 0) >= t_start - 2:
                break
            time.sleep(0.3)
        time.sleep(1.0)
        sent = ""
        for ch in ext:
            if ch == ",":
                time.sleep(2)
                continue
            try:
                YealinkPhone(self.cfg).dtmf(ch)
                sent += ch
            except Exception:
                pass
            time.sleep(0.35)
        if sent:
            self.toast("שלוחה נשלחה", f"הוקש: {sent}", "success", timeout=4)

    def send_dtmf(self, digits):
        ok = True
        err = ""
        for ch in str(digits):
            try:
                r = YealinkPhone(self.cfg).dtmf(ch)
                if r is not None and r.status_code != 200:
                    ok, err = False, explain_error(r)
            except Exception as e:
                ok, err = False, explain_error(e)
            time.sleep(0.12)
        return {"ok": ok, "error": err}

    def call_action(self, name):
        phone = YealinkPhone(self.cfg)
        if name in ("answer", "reject", "hangup", "hangup_answer"):
            self.ringer.stop()
        try:
            if name == "swap" or name == "resume":
                held = [c for c in self._answered() if c.get("held")]
                tmpl = self.cfg["keys"].get("swap") or "ASW:{held_id}"
                if name == "resume" or not held:
                    r = phone.action("hold")
                elif "{held_id}" in tmpl:
                    hid = held[0].get("call_id") or ""
                    r = phone.key(tmpl.replace("{held_id}", urllib.parse.quote(hid, safe="")))
                else:
                    r = phone.key(tmpl)
            elif name == "hangup_answer":
                r = phone.action("hangup")
                time.sleep(1.5)
                r = phone.action("answer")
            elif name in DEFAULTS["keys"]:
                if name == "hangup":
                    live = [k for k, c in self.calls.items() if c.get("answered") and not c.get("held")]
                    threading.Thread(target=self._force_end_after_hangup, args=(live,), daemon=True).start()
                if name in ("reject",):
                    self.close_popup("call")
                if name == "hangup":
                    self.close_popup("toast")
                r = phone.action(name)
            else:
                return {"ok": False}
            ok = r.status_code == 200
            return {"ok": ok, "error": "" if ok else explain_error(r)}
        except Exception as e:
            return {"ok": False, "error": explain_error(e)}

    def test_ring(self):
        self.ringer.start(max_seconds=4)
        return True

    # ------------------------------------------------------------------ events
    def start_event_server(self):
        try:
            self.event_server = EventServer(int(self.cfg.get("event_port", 47652)), self.on_phone_event)
            self.event_server.start()
            self.event_error = ""
        except Exception as e:
            self.event_error = f"לא ניתן להאזין לפורט {self.cfg.get('event_port')}: {e}"

    def on_phone_event(self, path, src_ip):
        if path.startswith("/dial") or path.startswith("/ping"):
            return self.on_local_request(path, src_ip)
        phone_ip = (self.cfg.get("phone_ip") or "").split(":")[0]
        log.info("event from %s: %s", src_ip, path)
        if phone_ip and src_ip != phone_ip and (not self.selftest or src_ip.startswith("10.99.")) \
                and src_ip not in self.own_ips():
            if not self._adopt_source(src_ip):
                log.info("ignored event from unknown source %s", src_ip)
                return
            phone_ip = src_ip
        ev = parse_event_path(path)
        if not ev:
            return
        self.last_event = {"ts": time.time(), "event": ev["event"], "src": src_ip,
                           "from_phone": src_ip == phone_ip}
        if src_ip == phone_ip:
            self.seen_events[ev["event"]] = time.time()
        self.refresh_ui("settings")
        e = ev["event"]
        num = strip_suffix(ev["number"], self.cfg)
        ev["number"] = num
        key = ev["call_id"] or num
        disp = (ev["display"] or "").strip()
        # שם תצוגה שהוא בעצם מספר (למשל 0533150260201) - לא שם. מתעלמים ממנו.
        if disp and re.fullmatch(r"[\d\s\-+().*#]+", disp):
            disp = ""
        elif disp:
            disp = CANDIDATE_RE.sub(lambda m: strip_suffix(normalize(m.group(0)) or m.group(0)), disp)
        ev["display"] = disp
        name = (self.store.name_for(num) or disp) if num else disp
        with self.call_lock:
            self._handle_event(e, key, num, name, ev)
        self.refresh_ui("call")

    # -------- ניהול שיחות (כולל שיחה ממתינה)
    def _answered(self):
        return [c for c in self.calls.values() if c.get("answered")]

    def _ringing(self):
        return [c for c in self.calls.values() if c.get("dir") == "in" and not c.get("answered")]

    def calls_view(self):
        out = []
        for c in sorted(self._answered(), key=lambda c: c.get("est", 0)):
            out.append({"key": c["key"], "number": c["number"], "pretty": pretty(c["number"]),
                        "name": c.get("name") or "", "since": c.get("est"), "held": bool(c.get("held")),
                        "dir": c.get("dir")})
        return out

    def _recompute_active(self):
        ans = self._answered()
        live = [c for c in ans if not c.get("held")] or ans
        if not live:
            self.active_call = None
            return
        c = max(live, key=lambda c: c.get("est", 0))
        self.active_call = {"number": c["number"], "pretty": pretty(c["number"]), "name": c.get("name") or "",
                            "since": c.get("est"), "dir": c.get("dir"), "held": bool(c.get("held"))}

    def _audio_after_change(self):
        """עצירת צלצול / החזרת מוזיקה כשאין יותר צורך."""
        if not self._ringing() or self._answered():
            self.ringer.stop()
        if self.ducker and not self.calls:
            self.ducker.restore()

    def _handle_event(self, e, key, num, name, ev):
        now = time.time()
        tgt = self.calls.get(key) or (self._find_call(num) if num else None)
        if tgt is not None:
            tgt["last"] = now
        if not self.calls:
            self.incall_hidden = False
        if e == "incoming":
            waiting = bool(self._answered())
            self.calls[key] = {"key": key, "call_id": ev["call_id"], "number": num, "name": name,
                               "start": now, "answered": False, "dir": "in", "held": False}
            known = bool(self.store.find_by_number(num))
            if waiting:
                self.ringer.beep()
                if self.cfg.get("incoming_popup", True):
                    self.popup("call", {"type": "waiting", "number": num, "pretty": pretty(num),
                                        "name": name, "known": known}, 214)
            else:
                if self.ducker and self.cfg.get("duck_when") == "ring":
                    self.ducker.duck(self.cfg.get("duck_mode"))
                if self.cfg.get("ring_enable", True):
                    self.ringer.start()
                if self.cfg.get("incoming_popup", True):
                    c = self.store.find_by_number(num)
                    last = next((h for h in reversed(self.store.history)
                                 if digits_key(h["number"]) == digits_key(num)), None)
                    gname = (c or {}).get("group") or ""
                    ginfo = next((g for g in self.cfg.get("groups", []) if g["name"] == gname), None)
                    tag = {"group": gname, "group_color": ginfo.get("color")} if ginfo and ginfo.get("show_incoming") else {}
                    self.popup("call", dict({"type": "incoming", "number": num, "pretty": pretty(num),
                                        "name": name, "known": known, "note": (c or {}).get("note", ""),
                                        "last_ts": last["ts"] if last else None}, **tag), 236)
        elif e == "outgoing":
            self.calls[key] = {"key": key, "call_id": ev["call_id"], "number": num, "name": name,
                               "start": now, "answered": False, "dir": "out", "held": False}
            self.store.add_history("out", num, source="phone")
            self.refresh_ui("history")
        elif e == "established":
            info = self.calls.get(key) or self._find_call(num)
            if info is None:
                info = {"key": key, "call_id": ev["call_id"], "number": num, "name": name,
                        "dir": "out", "start": now}
                self.calls[key] = info
            # שיחה חדשה שנענתה כשיש שיחה פעילה - הטלפון מעביר את הקודמת להמתנה
            for c in self._answered():
                if c is not info:
                    c["held"] = True
            info["answered"] = True
            info["held"] = False
            info.setdefault("est", now)
            if self.ducker and self.cfg.get("duck_when") == "answer":
                self.ducker.duck(self.cfg.get("duck_mode"))
        elif e in ("hold", "unhold"):
            info = self.calls.get(key) or self._find_call(num)
            if info is None and len(self._answered()) == 1:
                info = self._answered()[0]
            if info:
                info["held"] = (e == "hold")
                if e == "unhold":
                    for c in self._answered():
                        if c is not info:
                            c["held"] = True
        elif e == "terminated":
            info = self.calls.pop(key, None) or self._pop_call(num)
            if info is None and len(self.calls) == 1:
                info = self.calls.pop(next(iter(self.calls)))
            if info is None and self.calls and not num:
                # אין פרטים מזהים: מסיימים את השיחה הפעילה (לא את זו שבהמתנה)
                live = [k for k, c in self.calls.items() if not c.get("held")] or list(self.calls)
                info = self.calls.pop(live[-1])
            if info:
                self._end_call(info, now)
            self.refresh_ui("history")
        elif e == "idle":
            # הטלפון חזר למצב רגיל: אין אף שיחה (הדיווח הכי אמין)
            self.idle_supported = True
            for k in list(self.calls):
                self._end_call(self.calls.pop(k), now)
            self.refresh_ui("history")
        elif e == "busy":
            # הטלפון עבר ממצב רגיל לתפוס: כל שיחה ישנה (שהסיום שלה הלך לאיבוד) - נמחקת
            for k, c in list(self.calls.items()):
                if now - c.get("last", c.get("start", now)) > 3:
                    self._end_call(self.calls.pop(k), now, quiet=True)
        elif e in ("reject", "forward", "remotecancel"):
            # שיחה נכנסת שהסתיימה בלי מענה כאן
            info = tgt if (tgt is not None and not tgt.get("answered")) else None
            if info is None:
                ring = self._ringing()
                info = ring[-1] if ring else None
            if info is not None:
                self.calls.pop(info["key"], None)
                self._end_call(info, now, quiet=(e != "remotecancel"))
                self.refresh_ui("history")
        elif e in ("remotebusy", "cancelout"):
            # שיחה יוצאת שלא התחברה
            outs = [c for c in self.calls.values() if c.get("dir") == "out" and not c.get("answered")]
            info = tgt if (tgt is not None and not tgt.get("answered")) else (outs[-1] if outs else None)
            if info is not None:
                self.calls.pop(info["key"], None)
                self._end_call(info, now)
        elif e == "transfer":
            live = [c for c in self._answered() if not c.get("held")] or self._answered()
            if live:
                info = live[-1]
                self.calls.pop(info["key"], None)
                self._end_call(info, now)
                self.refresh_ui("history")
        elif e == "onhook":
            # השפופרת הונחה. אם הטלפון לא שולח Busy To Idle - בודקים אחרי 3 שניות שלא התחילה פעילות חדשה
            if not self.idle_supported and self.calls:
                threading.Thread(target=self._onhook_check, args=(now,), daemon=True).start()
        self._recompute_active()
        self._audio_after_change()
        self._sync_call_popup()

    def _incall_payload(self):
        cv = self.calls_view()
        if not cv:
            return None
        ac = self.active_call or {}
        main = next((c for c in cv if c["number"] == ac.get("number")), cv[-1])
        held = [c for c in cv if c is not main and c["held"]]
        return {"type": "incall", "number": main["number"], "pretty": main["pretty"], "name": main["name"],
                "since": main["since"], "held": main["held"], "dir": main["dir"],
                "other": held[0] if held else None}

    def _sync_call_popup(self):
        """אחרי כל אירוע: חלון צלצול / שיחה ממתינה / שיחה פעילה / סגירה."""
        if self._ringing():
            return  # חלון צלצול או שיחה ממתינה כבר מוצג
        if self.popup_payloads.get("call", {}).get("type") in ("incoming", "waiting") and not self._answered():
            self.close_popup("call")
        payload = self._incall_payload()
        if not payload or not self.cfg.get("incall_popup", True) or self.incall_hidden:
            if self.popup_payloads.get("call", {}).get("type") in ("incall", "incoming", "waiting") or not payload:
                self.close_popup("call")
            return
        cur = self.popup_payloads.get("call")
        if cur and cur.get("type") == "incall" and "call" in self.popups:
            cur.update(payload)
            self.js("update()", self.popups["call"])
        else:
            self.popup("call", payload, 128)

    def _end_call(self, info, now, quiet=False):
        dur = int(now - info["est"]) if info.get("answered") and info.get("est") else None
        if info.get("dir") == "in":
            if info.get("answered"):
                self.store.add_history("in", info["number"], dur, "phone")
            elif quiet:
                h = self.store.add_history("missed", info["number"], None, "phone")
                h["seen"] = True
                self.store.save_history()
            else:
                self.store.add_history("missed", info["number"], None, "phone")
                self.update_tray_icon()
                nm = info.get("name")
                self.toast("שיחה שלא נענתה", f"{nm + ' · ' if nm else ''}{pretty(info['number'])}",
                           "missed", actions=[{"label": "חזור", "action": "dial:" + info["number"],
                                               "style": "primary"}], timeout=30)
        else:
            self.store.update_last_out(info["number"], dur)

    def _after_change(self):
        self._recompute_active()
        self._audio_after_change()
        self._sync_call_popup()
        self.refresh_ui("call")
        self.refresh_ui("history")

    def _onhook_check(self, t):
        time.sleep(3)
        with self.call_lock:
            if self.idle_supported:
                return
            if any(c.get("last", 0) > t + 0.2 for c in self.calls.values()):
                return
            for k in list(self.calls):
                if not self.calls[k].get("held"):
                    self._end_call(self.calls.pop(k), time.time(), quiet=True)
            log.info("ended calls after on-hook")
        self._after_change()

    def watchdog_loop(self):
        """בדיקה כל 10 שניות: שיחות 'תקועות' שלא קיבלו דיווח סיום."""
        while True:
            time.sleep(10)
            try:
                now = time.time()
                changed = False
                with self.call_lock:
                    for k, c in list(self.calls.items()):
                        age = now - c.get("last", c.get("start", now))
                        if not c.get("answered") and c.get("dir") == "in" and age > RING_TIMEOUT:
                            self._end_call(self.calls.pop(k), now)
                            changed = True
                        elif not c.get("answered") and c.get("dir") == "out" and age > DIAL_TIMEOUT:
                            self.calls.pop(k)
                            changed = True
                if changed:
                    log.info("watchdog cleared stale calls")
                    self._after_change()
            except Exception as e:
                log.info("watchdog error: %s", e)

    def _force_end_after_hangup(self, keys_before):
        """אחרי 'נתק' מהחייגן: אם תוך 5 שניות לא הגיע דיווח סיום - מסיימים בעצמנו."""
        time.sleep(5)
        with self.call_lock:
            changed = False
            for k in keys_before:
                c = self.calls.get(k)
                if c and not c.get("held"):
                    self._end_call(self.calls.pop(k), time.time())
                    changed = True
            if changed:
                log.info("forced end after hangup (no terminated event)")
                self._recompute_active()
                self._audio_after_change()
                self._sync_call_popup()
        if changed:
            self.refresh_ui("call")
            self.refresh_ui("history")

    def _find_call(self, num):
        k = digits_key(num)
        for c in self.calls.values():
            if digits_key(c["number"]) == k:
                return c
        return None

    def _pop_call(self, num):
        k = digits_key(num)
        for key, c in list(self.calls.items()):
            if digits_key(c["number"]) == k or not k:
                return self.calls.pop(key)
        return None

    def setup_phone_events(self):
        target = self.events_ip()
        urls = self.event_urls()
        items = [(EVENT_PARAMS[e], u) for e, u in urls.items()]
        items.append(("features.action_uri_limit_ip", "any"))
        phone = YealinkPhone(self.cfg)
        try:
            for i in range(0, len(items), 8):      # הטלפון מקבל עד 10 פרמטרים בפקודה
                r = phone.set_config(dict(items[i:i + 8]))
                if r.status_code != 200:
                    return {"ok": False, "error": explain_error(r)}
                time.sleep(0.4)
            self.cfg["events_pc_ip"] = target
            self.events_pushed = time.time()
            save_config(self.cfg)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": explain_error(e)}

    # ------------------------------------------------------------------ settings
    def save_settings(self, data):
        old_port = self.cfg.get("event_port")
        if "phone_ip" in data and str(data["phone_ip"]).strip() != (self.cfg.get("phone_ip") or ""):
            self.cfg["phone_mac"] = ""    # הוזנה ידנית כתובת אחרת: נלמד מחדש איזה טלפון זה
            self.cfg["phone_model"] = ""
        for k in ("phone_ip", "username", "password", "hotkey", "prefix", "theme", "duck_mode", "duck_when",
                  "strip_suffix", "ring_style", "accent", "answer_style"):
            if k in data:
                v = data[k]
                self.cfg[k] = v if k == "password" else str(v).strip()
        for k in ("https", "clipboard_watch", "confirm", "incoming_popup", "auto_update", "ring_enable",
                  "incall_popup", "strip_suffix_enable", "auto_find_phone"):
            if k in data:
                self.cfg[k] = bool(data[k])
        if "ring_volume" in data:
            try:
                self.cfg["ring_volume"] = max(0, min(100, int(data["ring_volume"])))
            except Exception:
                pass
        if "event_port" in data:
            try:
                self.cfg["event_port"] = int(data["event_port"])
            except Exception:
                pass
        if isinstance(data.get("keys"), dict):
            self.cfg["keys"].update({k: str(v).strip() for k, v in data["keys"].items() if str(v).strip()})
        save_config(self.cfg)
        self.register_hotkey()
        if "autostart" in data:
            try:
                set_autostart(bool(data["autostart"]))
            except Exception:
                pass
        if self.cfg.get("event_port") != old_port:
            self.event_error = "שינוי הפורט ייכנס לתוקף אחרי הפעלה מחדש של התוכנה."
        threading.Thread(target=self._quick_status, daemon=True).start()
        return self.state()

    def _quick_status(self):
        try:
            YealinkPhone(self.cfg).reachable()
            self.connected = True
        except Exception:
            self.connected = False
        self.refresh_ui("status")

    def test_connection(self, data=None):
        cfg = dict(self.cfg)
        if data:
            cfg.update({k: v for k, v in data.items() if k in ("phone_ip", "username", "password", "https")})
        if not cfg.get("phone_ip"):
            return {"ok": False, "error": "יש להזין כתובת IP."}
        try:
            code = YealinkPhone(cfg).reachable()
            if not probe_phone(cfg["phone_ip"].strip(), timeout=3):
                return {"ok": False, "error": "בכתובת הזו עונה מכשיר שאינו טלפון Yealink. לחץ \"חפש את הטלפון ברשת\"."}
            # בדיקת הרשאה עם פקודה ריקה יחסית (לא מחייגת)
            try:
                r = YealinkPhone(cfg).key("phonecfg=get[]")
                if r.status_code == 401:
                    return {"ok": False, "error": explain_error(r)}
                if r.status_code == 403:
                    return {"ok": True, "warn": explain_error(r)}
            except Exception:
                pass
            return {"ok": True, "code": code}
        except Exception as e:
            return {"ok": False, "error": explain_error(e)}

    # ------------------------------------------------------------------ updates
    def check_update(self, manual=False):
        try:
            r = requests.get(f"https://api.github.com/repos/{REPO}/releases/latest", timeout=10,
                             headers={"Accept": "application/vnd.github+json"})
            data = r.json()
            tag = (data.get("tag_name") or "").lstrip("v")
            asset = next((a["browser_download_url"] for a in data.get("assets", [])
                          if a["name"].lower().endswith(".exe")), None)

            def ver(s):
                return tuple(int(x) for x in re.findall(r"\d+", s)[:3]) or (0,)
            newer = bool(tag) and ver(tag) > ver(APP_VERSION) and asset
            self.update_info = {"available": bool(newer), "version": tag, "url": asset,
                                "notes": data.get("body") or ""}
            if newer:
                self.toast("גרסה חדשה זמינה", f"גרסה {tag} מוכנה להתקנה (כרגע {APP_VERSION}).", "info",
                           actions=[{"label": "עדכן עכשיו", "action": "update", "style": "primary"}],
                           timeout=30)
            elif manual:
                self.toast("עדכונים", f"יש לך את הגרסה העדכנית ({APP_VERSION}).", "success", timeout=5)
            self.refresh_ui("settings")
            return self.update_info
        except Exception as e:
            if manual:
                self.toast("עדכונים", f"לא ניתן לבדוק עדכונים: {e}", "error")
            return {"available": False, "error": str(e)}

    def do_update(self):
        info = self.update_info or self.check_update()
        if not info or not info.get("available"):
            return {"ok": False, "error": "אין עדכון זמין"}
        if not getattr(sys, "frozen", False):
            return {"ok": False, "error": "עדכון אוטומטי זמין רק בגרסת ה-exe"}
        try:
            self.toast("מעדכן...", "מוריד את הגרסה החדשה", "progress", timeout=60)
            tmp = os.path.join(os.environ.get("TEMP", DATA_DIR), "YealinkDialer_new.exe")
            with requests.get(info["url"], stream=True, timeout=60) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        f.write(chunk)
            exe = sys.executable
            bat = os.path.join(os.environ.get("TEMP", DATA_DIR), "yealink_update.bat")
            pid = os.getpid()
            with open(bat, "w", encoding="mbcs" if IS_WIN else "utf-8") as f:
                # מוגבל ל-30 ניסיונות; אחרי 8 ניסיונות סוגר בכוח את הגרסה הישנה. רץ בלי חלון.
                f.write("@echo off\r\n"
                        "set n=0\r\n"
                        "ping 127.0.0.1 -n 4 >nul\r\n"
                        ":retry\r\n"
                        f'move /y "{tmp}" "{exe}" >nul 2>nul && goto ok\r\n'
                        "set /a n+=1\r\n"
                        f"if %n%==8 taskkill /f /pid {pid} >nul 2>nul\r\n"
                        "if %n% geq 30 goto ok\r\n"
                        "ping 127.0.0.1 -n 2 >nul\r\n"
                        "goto retry\r\n"
                        ":ok\r\n"
                        "set PYINSTALLER_RESET_ENVIRONMENT=1\r\n"
                        f'start "" "{exe}"\r\n'
                        'del "%~f0"\r\n')
            # סביבה נקייה: אחרת ה-exe החדש חושב שהוא תהליך-בן של הישן ומחפש את התיקייה הזמנית שלו
            subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000, close_fds=True,
                             env=clean_env(), cwd=os.path.dirname(exe))
            threading.Thread(target=lambda: (time.sleep(0.5), self.quit()), daemon=True).start()
            return {"ok": True}
        except Exception as e:
            self.toast("העדכון נכשל", str(e), "error")
            return {"ok": False, "error": str(e)}

    # ------------------------------------------------------------------ selftest (CI)
    def run_selftest(self):
        res = {"ok": False, "steps": []}
        out = self.selftest

        def step(name, ok, info=""):
            res["steps"].append({"name": name, "ok": bool(ok), "info": str(info)[:300]})

        try:
            time.sleep(6)
            r = self.main_win.evaluate_js(
                "JSON.stringify({tabs: document.querySelectorAll('.tab').length,"
                " keys: document.querySelectorAll('.key').length, api: !!(window.pywebview && pywebview.api),"
                " ver: (document.querySelector('#ver')||{}).textContent||''})")
            info = json.loads(r) if isinstance(r, str) else r
            step("main window rendered", info.get("tabs") == 4 and info.get("keys") == 12 and info.get("api"), info)
            self.store.upsert_contact({"name": "בדיקה", "phones": ["0501234567"], "fav": True})
            self.contacts_changed()
            time.sleep(1)
            self.js("go('contacts')")
            time.sleep(1.5)
            n = self.main_win.evaluate_js("document.querySelectorAll('#contactList .row').length")
            step("contacts list", int(n or 0) >= 1, n)
            # אירוע שיחה נכנסת
            port = self.cfg.get("event_port", 47652)
            requests.get(f"http://127.0.0.1:{port}/yl/incoming/77/sip:0501234567@1.2.3.4/Test", timeout=5)
            time.sleep(4)
            w = self.popups.get("call")
            txt = w.evaluate_js("document.body.innerText") if w else ""
            step("incoming popup", w is not None and "בדיקה" in (txt or ""), txt)
            pm = self.__dict__.get("_popup_meta", {}).get("call") or {}
            r0 = native_rect(self.popup_titles.get("call"))
            self.drag_begin("call"); self.drag_move("call", -200, -150); self.drag_end("call")
            time.sleep(0.3)
            r1 = native_rect(self.popup_titles.get("call"))
            pos_saved = self._drag_pos
            self.popup_home("call"); time.sleep(0.3)
            r2 = native_rect(self.popup_titles.get("call"))
            step("popup drag + double-click home", bool(r0 and r1 and r2) and (r1[0], r1[1]) == (r0[0] - 200, r0[1] - 150)
                 and (r2[0], r2[1]) == (r0[0], r0[1]) and pos_saved and self._drag_pos is None, (r0, r1, r2, pos_saved))
            step("popup load tracked", pm.get("loaded") is True, {k: v for k, v in pm.items() if k != "raw"})
            if IS_WIN:
                u = ctypes.windll.user32
                u.FindWindowW.restype = ctypes.c_void_p
                hwnd = u.FindWindowW(None, self.popup_titles.get("call"))
                rr = _RECT()
                u.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rr))
                L, T, Rr, B = work_area_phys()
                on = hwnd and rr.left >= L and rr.right <= Rr and rr.top >= T and rr.bottom <= B
                step("popup on screen", on, (rr.left, rr.top, rr.right, rr.bottom, (L, T, Rr, B)))
            requests.get(f"http://127.0.0.1:{port}/yl/terminated/77/sip:0501234567@1.2.3.4/Test", timeout=5)
            time.sleep(4)
            missed = [h for h in self.store.history if h["dir"] == "missed"]
            t = self.popups.get("toast")
            ttxt = t.evaluate_js("document.body.innerText") if t else ""
            step("missed call recorded + toast", bool(missed) and "לא נענתה" in (ttxt or ""), ttxt)
            # שיחה ממתינה: A נכנסת ונענית, B נכנסת (ממתינה) ונענית, B מסתיימת, A מסתיימת
            base = f"http://127.0.0.1:{port}/yl"
            g = lambda path: requests.get(base + path, timeout=5)
            g("/incoming/A1/sip:0521111111@x/A"); time.sleep(1.2)
            ring_on = self.ringer.playing
            g("/established/A1/sip:0521111111@x/A"); time.sleep(3)
            ring_off = not self.ringer.playing
            ip = self.popup_payloads.get("call", {})
            itxt = self.popups["call"].evaluate_js("document.body.innerText") if self.popups.get("call") else ""
            step("in-call popup with timer", ip.get("type") == "incall" and re.search(r"\d+:\d\d", itxt or ""), itxt)
            if self.popups.get("call"):
                self.popups["call"].evaluate_js("toggleKeypad()")
                time.sleep(1.5)
                nk = self.popups["call"].evaluate_js("document.querySelectorAll('.pk').length")
                step("in-call keypad opens", int(nk or 0) == 12, nk)
            g("/incoming/B2/sip:0532222222@x/B"); time.sleep(3)
            wp = self.popup_payloads.get("call", {})
            wtxt = self.popups["call"].evaluate_js("document.body.innerText") if self.popups.get("call") else ""
            step("ring starts and stops", ring_on and ring_off, (ring_on, ring_off))
            step("waiting popup", wp.get("type") == "waiting" and "ממתינה" in (wtxt or ""), wtxt)
            g("/established/B2/sip:0532222222@x/B"); time.sleep(0.8)
            cv = self.calls_view()
            step("two calls, first held", len(cv) == 2 and cv[0]["held"] and not cv[1]["held"], cv)
            self.js("go('dial')"); time.sleep(1.2)
            bars = self.main_win.evaluate_js("document.querySelectorAll('#callbar.show, #heldbar.show').length")
            step("callbar shows active + held", int(bars or 0) == 2, bars)
            g("/terminated/B2/sip:0532222222@x/B"); time.sleep(0.8)
            cv2 = self.calls_view()
            step("held call remains after other ends", len(cv2) == 1 and cv2[0]["number"] == "0521111111", cv2)
            g("/terminated/A1/sip:0521111111@x/A"); time.sleep(1.5)
            step("all calls cleared", not self.calls and self.active_call is None, self.calls)
            step("in-call popup closed", "call" not in self.popups, list(self.popups))
            # סיום בלי Terminated: רק Busy To Idle
            g("/incoming/C3/sip:0543333333@x/C"); time.sleep(0.5)
            g("/established/C3/sip:0543333333@x/C"); time.sleep(1.5)
            had = "call" in self.popups
            g("/idle/$call_id/$remote/$display_remote"); time.sleep(1.5)
            step("idle event ends call + closes popup", had and not self.calls and "call" not in self.popups,
                 (had, self.calls, list(self.popups)))
            # תרחישים נוספים
            def scen(name, events):
                for path in events:
                    g(path); time.sleep(0.6)
                time.sleep(1.0)
                step(name, not self.calls and "call" not in self.popups, (list(self.calls), list(self.popups)))
                with self.call_lock:
                    self.calls.clear()
                self._after_change(); time.sleep(0.5)
            scen("reject from phone", ["/incoming/R1/sip:0551000001@x/R", "/reject/R1/sip:0551000001@x/R"])
            scen("caller hung up before answer", ["/incoming/R2/sip:0551000002@x/R", "/remotecancel/R2/sip:0551000002@x/R"])
            scen("forwarded", ["/incoming/R3/sip:0551000003@x/R", "/forward/R3/sip:0551000003@x/R"])
            scen("outgoing busy", ["/outgoing/O1/sip:0551000004@x/O", "/remotebusy/O1/sip:0551000004@x/O"])
            scen("outgoing cancelled", ["/outgoing/O2/sip:0551000005@x/O", "/cancelout/O2/sip:0551000005@x/O"])
            scen("transfer finished", ["/incoming/T1/sip:0551000006@x/T", "/established/T1/sip:0551000006@x/T",
                                       "/transfer/T1/sip:0551000006@x/T"])
            scen("terminated with no ids", ["/incoming/N1/sip:0551000007@x/N", "/established/N1/sip:0551000007@x/N",
                                            "/terminated/$call_id/$remote/$display_remote"])
            g("/incoming/S1/sip:0551000008@x/S"); g("/established/S1/sip:0551000008@x/S"); time.sleep(4)
            g("/busy/$call_id/$remote/$display_remote"); time.sleep(0.3)
            g("/incoming/S2/sip:0551000009@x/S2"); time.sleep(1)
            step("idle-to-busy clears stale call", list(self.calls) == ["S2"], list(self.calls))
            g("/reject/S2/sip:0551000009@x/S2"); time.sleep(1)
            self.idle_supported = False
            g("/outgoing/H1/sip:0551000010@x/H"); g("/established/H1/sip:0551000010@x/H"); time.sleep(1)
            g("/onhook/$call_id/$remote/$display_remote"); time.sleep(4.5)
            step("on-hook ends call when idle not supported", not self.calls and "call" not in self.popups,
                 (list(self.calls), list(self.popups)))
            # סיום בלי שום דיווח, אחרי 'נתק' מהחייגן
            g("/incoming/D4/sip:0544444444@x/D"); time.sleep(0.5)
            g("/established/D4/sip:0544444444@x/D"); time.sleep(1)
            saved_ip = self.cfg.get("phone_ip")
            self.cfg["phone_ip"] = "127.0.0.1:9"   # אין טלפון: הפקודה תיכשל, אבל הניקוי חייב לקרות
            self.call_action("hangup")
            self.cfg["phone_ip"] = saved_ip
            time.sleep(6.5)
            step("hangup without terminated clears call", not self.calls and "call" not in self.popups,
                 (self.calls, list(self.popups)))
            self.js("go('history')")
            time.sleep(1.5)
            hn = self.main_win.evaluate_js("document.querySelectorAll('#historyList .row').length")
            step("history list", int(hn or 0) >= 1, hn)
            self.js("go('settings')")
            time.sleep(1)
            sn = self.main_win.evaluate_js("document.querySelectorAll('#tab-settings input').length")
            step("settings form", int(sn or 0) >= 8, sn)
            ex = extract_numbers("התקשר 050-1234567")
            step("number detection", ex == ["0501234567"], ex)
            got = []
            fake = socket.socket(); fake.bind(("127.0.0.1", 0)); fake.listen(5)
            fport = fake.getsockname()[1]

            def fake_phone():
                for _ in range(6):
                    try:
                        c, _a = fake.accept()
                        d = c.recv(2048).decode("utf-8", "replace")
                        got.append(d.split(" ")[1] if " " in d else d)
                        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                        c.close()
                    except Exception:
                        break
            threading.Thread(target=fake_phone, daemon=True).start()
            saved = dict(self.cfg)
            self.cfg.update(phone_ip=f"127.0.0.1:{fport}", https=False)
            r1 = self.api.send_dtmf("1*#")
            self.cfg.clear(); self.cfg.update(saved)
            step("dtmf send", r1.get("ok") and len(got) == 3 and got[0].endswith("key=1")
                 and got[1].endswith("key=STAR") and got[2].endswith("key=POUND"), (r1, got))
            step("app has dtmf methods", hasattr(self, "_send_ext") and hasattr(self, "send_dtmf")
                 and not hasattr(self.api, "_send_ext"), "")
            c0 = dict(self.cfg, strip_suffix_enable=True, strip_suffix="201")
            ss = [strip_suffix("0501234567201", c0), strip_suffix("035653201", c0), strip_suffix("036123456201", c0),
                  strip_suffix("0501234567201", dict(c0, strip_suffix_enable=False))]
            step("suffix stripping", ss == ["0501234567", "035653201", "036123456", "0501234567201"], ss)
            self.cfg.update(strip_suffix_enable=True, strip_suffix="201"); save_config(self.cfg)
            ex2 = extract_numbers("התקשר ל 0501234567201 בבקשה")
            step("clipboard/hotkey detection strips suffix", ex2 == ["0501234567"], ex2)
            step("suffix default on", DEFAULTS["strip_suffix_enable"] is True, DEFAULTS["strip_suffix_enable"])
            g0 = lambda path: requests.get(f"http://127.0.0.1:{self.cfg.get('event_port', 47652)}/yl" + path, timeout=5)
            g0("/incoming/SX1/sip:0521234567201@x/0521234567201"); time.sleep(3)
            pp = self.popup_payloads.get("call", {})
            step("incoming number shown without suffix", pp.get("number") == "0521234567", pp.get("number"))
            step("numeric display name ignored", pp.get("name") in ("", None), pp.get("name"))
            g0("/terminated/SX1/sip:0521234567201@x/X"); time.sleep(1.5)
            hh = self.api.get_history()
            step("history without suffix", bool(hh) and hh[0]["number"] == "0521234567", hh[:1])
            g0("/outgoing/SX2/sip:0531234567201@x/Y"); time.sleep(0.6)
            g0("/terminated/SX2/sip:0531234567201@x/Y"); time.sleep(1.2)
            hh2 = self.api.get_history()
            step("outgoing without suffix", hh2[0]["number"] == "0531234567" and all("201" != h["number"][-3:] or len(h["number"]) < 12 for h in hh2), hh2[:1])
            self.js("go('history')"); time.sleep(1.2)
            cm = self.main_win.evaluate_js("(function(){var r=document.querySelector('#historyList .row');"
                                           "r.dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,clientX:200,clientY:200}));"
                                           "var m=document.getElementById('ctxMenu');return m&&m.classList.contains('show')?m.querySelectorAll('.mi').length:0})()")
            step("history right-click menu", int(cm or 0) >= 4, cm)
            self.main_win.evaluate_js("document.querySelector('#ctxMenu [data-cmd=edit]').click()"); time.sleep(0.8)
            ev_ = self.main_win.evaluate_js("[document.querySelector('#tab-dial').classList.contains('active'), document.getElementById('dialInput').value]")
            step("edit before dial fills dialer", ev_ and ev_[0] and ev_[1] == self.api.get_history()[0]["number"], ev_)
            import wave as _wave
            okr = []
            for k, _l in RING_STYLES:
                fp = os.path.join(DATA_DIR, f"t_{k}.wav"); synth_ring(k, fp)
                with _wave.open(fp) as wv:
                    okr.append(wv.getnframes() > 22050)
            step("ringtones synthesized", all(okr) and len(okr) == 8, okr)
            self.js("go('contacts')"); time.sleep(1.2)
            tiles = self.main_win.evaluate_js("document.querySelectorAll('#favTiles .tile').length")
            step("favorite tiles", int(tiles or 0) >= 1, tiles)
            self.main_win.evaluate_js("document.querySelector('#contactList .row').click()"); time.sleep(1.2)
            cv = self.main_win.evaluate_js("document.getElementById('card').classList.contains('show') && document.querySelectorAll('#card .cv-ph').length")
            step("contact card opens", int(cv or 0) >= 1, cv)
            self.main_win.evaluate_js("closeCard()")
            for i in range(3):
                self.store.add_history("missed", "0549990001")
            self.js("go('history')"); time.sleep(1.2)
            nb = len(self.store.history)
            self.main_win.evaluate_js("window.confirm=()=>true;(function(){var r=document.querySelector('#historyList .row');"
                                      "r.dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,clientX:200,clientY:200}));"
                                      "document.querySelector('#ctxMenu [data-cmd=delete]').click()})()")
            time.sleep(1.5)
            step("delete history row", len(self.store.history) == nb - 3, (nb, len(self.store.history)))
            for i in range(3):
                self.store.add_history("missed", "0549990001")
            self.js("go('history')"); time.sleep(1.2)
            grp = self.main_win.evaluate_js("[...document.querySelectorAll('#historyList .cnt')].map(e=>e.textContent).join(',')")
            step("history grouping", "(3)" in (grp or ""), grp)
            self.main_win.evaluate_js("applyTheme('black','purple')")
            th = self.main_win.evaluate_js("document.documentElement.dataset.theme + '/' + document.documentElement.dataset.accent")
            step("themes apply", th == "black/purple", th)
            tp = os.path.join(DATA_DIR, "t_template.xlsx")
            write_contacts_xlsx(tp, [], ["כללי"], example=True)
            rr = read_contacts_file(tp)
            r_imp = self.api.import_contacts_path(tp, None)
            gnames = [g["name"] for g in self.api.get_groups()]
            step("excel template import with groups", len(rr) == 2 and r_imp.get("ok") and "מחזור 9" in gnames, (len(rr), r_imp, gnames))
            self.js("go('contacts')"); time.sleep(1.5)
            gch = self.main_win.evaluate_js("[...document.querySelectorAll('#gchips .chip-btn')].map(b=>b.dataset.cf).join('|')")
            step("group filter chips", "g:מחזור 9" in (gch or ""), gch)
            from http.server import BaseHTTPRequestHandler, HTTPServer

            class _Y(BaseHTTPRequestHandler):
                def log_message(self, *a): pass

                def do_GET(self):
                    body = b"<html><title>Yealink SIP-T31G Login</title>Classic IP Phone SIP-T31G</html>"
                    self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

            class _O(BaseHTTPRequestHandler):
                def log_message(self, *a): pass

                def do_GET(self):
                    body = b"<html><title>Printer</title></html>"
                    self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            ys = HTTPServer(("127.0.0.1", 0), _Y); os_ = HTTPServer(("127.0.0.1", 0), _O)
            threading.Thread(target=ys.serve_forever, daemon=True).start()
            threading.Thread(target=os_.serve_forever, daemon=True).start()
            yhost, ohost = f"127.0.0.1:{ys.server_port}", f"127.0.0.1:{os_.server_port}"
            step("identifies yealink vs other device", bool(probe_phone(yhost)) and not probe_phone(ohost),
                 (probe_phone(yhost), probe_phone(ohost)))
            saved = dict(self.cfg)
            self.cfg.update(phone_ip=ohost, phone_mac="", https=False)
            self._scan_hosts_for_test = [ohost, yhost]
            fr = self.find_phone()
            step("finds phone at new address", fr.get("ok") and self.cfg["phone_ip"] == yhost, (fr, self.cfg["phone_ip"]))
            self._scan_hosts_for_test = None
            self.cfg.clear(); self.cfg.update(saved); save_config(self.cfg)
            self.close_popup("toast")
            se = [split_ext("03-5653030,2,1"), split_ext("035653030 שלוחה 12"), split_ext("0501234567")]
            step("extension parsing", se == [("03-5653030", ",2,1"), ("035653030", ",12"), ("0501234567", "")], se)
            # --- 2.9: כתובת מחשב יציבה
            ifs = [{"ip": "192.168.10.12", "kind": "wifi", "category": "Public", "name": "Wi-Fi"},
                   {"ip": "192.168.10.7", "kind": "wired", "category": "Private", "name": "Ethernet"}]
            cp = [choose_pc_ip("192.168.10.5", "", ifs), choose_pc_ip("192.168.10.5", "192.168.10.12", ifs),
                  choose_pc_ip("192.168.10.5", "192.168.10.7", ifs), choose_pc_ip("192.168.10.5", "192.168.10.12", ifs[:1]),
                  choose_pc_ip("192.168.10.5", "192.168.10.99", ifs[:1])]
            step("stable pc ip (prefers wired, no flapping)", cp == ["192.168.10.7", "192.168.10.7", "192.168.10.7",
                                                                     "192.168.10.12", "192.168.10.12"], cp)
            # --- 2.9: טלפון שעבר כתובת - מזוהה לפי MAC
            saved = dict(self.cfg)
            self.cfg.update(phone_ip="10.99.0.4", phone_mac="c4:fc:22:b3:a0:7e")
            self._mac_lookup = lambda ip: {"10.99.0.5": "c4:fc:22:b3:a0:7e", "10.99.0.6": "c4:fc:22:8d:d4:41"}.get(ip, "")
            self._src_cache = {}
            other = self._adopt_source("10.99.0.6")
            mine = self._adopt_source("10.99.0.5")
            step("accepts own phone at new ip by MAC", mine and not other and self.cfg["phone_ip"] == "10.99.0.5",
                 (mine, other, self.cfg["phone_ip"]))
            self._mac_lookup = None
            self.cfg.clear(); self.cfg.update(saved); save_config(self.cfg)
            # --- 2.9: רכיב ההאזנה - בדיקה והפעלה מחדש
            ok1 = self.event_server_ok()
            ok2 = self.restart_event_server("selftest")
            ok3 = self.event_server_ok()
            n_before = len(self.store.history)
            requests.get(f"http://127.0.0.1:{port}/yl/incoming/88/sip:0507777777@1.2.3.4/Test", timeout=5)
            time.sleep(2)
            requests.get(f"http://127.0.0.1:{port}/yl/terminated/88/sip:0507777777@1.2.3.4/Test", timeout=5)
            time.sleep(3)
            step("event server health + restart", ok1 and ok2 and ok3 and len(self.store.history) > n_before,
                 (ok1, ok2, ok3, n_before, len(self.store.history)))
            # --- 2.9: בדיקה מקיפה
            d = self.run_diagnostics()
            keys = [c["key"] for c in d["checks"]]
            srv = next((c for c in d["checks"] if c["key"] == "server"), {})
            step("diagnostics report", "phone" in keys and "target" in keys and srv.get("status") == "ok", d)
            self.js("go('settings'); openDiag()")
            time.sleep(6)
            nrows = self.main_win.evaluate_js("document.querySelectorAll('#diagList .drow').length")
            step("diagnostics window", int(nrows or 0) >= 4, nrows)
            self.js("closeDiag()")
            # --- 2.12: חיוג מכל מקום
            sn = [selection_number(t) for t in ("052-865-0260", " (052) 865.0260 ", "+972 52-865-0260", "052,865,0260",
                                                "0527659638201", "שלום 052-8650260", "12345", "hello")]
            step("selection -> number (ignores separators, only numbers)",
                 sn == ["0528650260", "0528650260", "0528650260", "0528650260", "0527659638", None, None, None], sn)
            import tempfile
            tf = os.path.join(tempfile.gettempdir(), "yd_uia_test.txt")
            with open(tf, "w", encoding="utf-8") as f:
                f.write("call 052-865-0260 now")
            npp = subprocess.Popen(["notepad.exe", tf])
            u32 = ctypes.windll.user32
            u32.FindWindowW.restype = ctypes.c_void_p
            u32.FindWindowExW.restype = ctypes.c_void_p
            u32.FindWindowExW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p]
            u32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
            hwnd_np = edit = None
            for _ in range(40):
                time.sleep(0.25)
                hwnd_np = u32.FindWindowW("Notepad", None)
                if hwnd_np:
                    edit = (u32.FindWindowExW(hwnd_np, None, "Edit", None)
                            or u32.FindWindowExW(hwnd_np, None, "RichEditD2DPT", None))
                    if edit:
                        break
            txt, bub, uia_dbg = "", None, []
            try:
                if edit:
                    u32.SetWindowPos(ctypes.c_void_p(hwnd_np), ctypes.c_void_p(-1), 100, 100, 700, 400, 0x0040)
                    u32.SetForegroundWindow(ctypes.c_void_p(hwnd_np))
                    u32.SendMessageW(edit, 0xB1, 5, 17)          # EM_SETSEL
                    time.sleep(0.8)
                    er = _RECT()
                    u32.GetWindowRect(ctypes.c_void_p(edit), ctypes.byref(er))
                    cx, cy = (er.left + er.right) // 2, (er.top + er.bottom) // 2
                    uia_dbg = []
                    txt = uia_selected_text((cx, cy), dbg=uia_dbg)
                    self.on_right_click(cx, cy)
                    bub = (self.__dict__.get("_bubble") or {}).get("num")
            finally:
                npp.kill()
            step("reads selected text in another program (UI Automation)", selection_number(txt) == "0528650260",
                 {"text": txt, "notepad": bool(hwnd_np), "edit": bool(edit), "dbg": uia_dbg})
            step("right-click on selected number shows the dial button", bub == "0528650260", bub)
            self.hide_bubble()
            # הכפתור עצמו: מוצג ליד העכבר, קליק אחד מחייג
            self.show_bubble("0528650260", 700, 500)
            time.sleep(0.4)
            br = native_rect(self.BUBBLE_TITLE)
            shown_txt = self.__dict__["_bubble"]["win"].evaluate_js("document.getElementById('num').textContent")
            calls_made = []
            orig_dial = self.dial
            self.dial = lambda n: calls_made.append(n)
            try:
                if br:
                    self.on_left_click(br[0] + br[2] // 2, br[1] + br[3] // 2)
                time.sleep(0.6)
                hidden = (self.__dict__["_bubble"].get("rect") is None)
                step("dial button: shows number, one click dials and hides",
                     bool(br) and br[0] > -1000 and shown_txt == "052-865-0260" and calls_made == ["0528650260"] and hidden,
                     {"rect": br, "text": shown_txt, "dialed": calls_made, "hidden": hidden})
                # התוסף לכרום: בקשה מקומית עם הסוד בלבד
                tok = self.ext_token()
                calls_made.clear()
                requests.get(f"http://127.0.0.1:{port}/dial?n=052-865-0260&k=wrong", timeout=5)
                time.sleep(0.4)
                bad = list(calls_made)
                requests.get(f"http://127.0.0.1:{port}/ping?k={tok}", timeout=5)
                requests.get(f"http://127.0.0.1:{port}/dial?n=052-865-0260&k={tok}", timeout=5)
                time.sleep(0.6)
                step("browser extension endpoint (token required)",
                     bad == [] and calls_made == ["0528650260"] and self.cfg.get("ext_seen"), (bad, calls_made))
            finally:
                self.dial = orig_dial
            ed = self.write_extension()
            cfgjs = open(os.path.join(ed, "config.js"), encoding="utf-8").read()
            step("browser extension files", os.path.exists(os.path.join(ed, "manifest.json")) and self.cfg["ext_token"] in cfgjs
                 and os.path.exists(os.path.join(ed, "background.js")), os.listdir(ed))
            # --- 2.13: תפריט קליק ימני בשדות טקסט
            clip_set("052-865-0260")
            self.js("go('dial'); const _i=$('dialInput'); _i.value='0501234567'; _i.setSelectionRange(0,3); "
                    "textMenu({clientX:200, clientY:200}, _i)")
            time.sleep(1.0)
            tm = self.main_win.evaluate_js("[...document.querySelectorAll('#ctxMenu .mi')].map(b => b.textContent.replace(/Ctrl.*/,'') + (b.disabled ? '-' : '+')).join('|')")
            self.js("hideMenu(); $('dialInput').value=''; onDialInput()")
            step("text field right-click menu", tm == "גזור+|העתק+|הדבק+|בחר הכל+", tm)
            # --- 2.14.1: קבצי החלונות בתיקייה קבועה
            if getattr(sys, "frozen", False):
                lad = os.path.join(os.environ.get("LOCALAPPDATA") or DATA_DIR, APP_NAME, "ui", APP_VERSION)
                step("ui files in permanent folder", os.path.normcase(UI_DIR) == os.path.normcase(lad)
                     and all(os.path.exists(os.path.join(UI_DIR, f)) for f in UI_CHECK) and temp_files_ok(), UI_DIR)
                # מדמים את הניקוי של Windows: מוחקים את העותק שבתיקייה הזמנית ופותחים חלון
                try:
                    os.remove(os.path.join(BASE_DIR, "ui", "popup.html"))
                except Exception as e:
                    log.info("selftest remove temp popup failed: %s", e)
                self.toast("בדיקת קבצים", "החלון נטען מהתיקייה הקבועה", "info", timeout=10)
                time.sleep(3)
                tw = self.popups.get("toast")
                ttxt = tw.evaluate_js("document.body.innerText") if tw else ""
                step("popup works after Windows cleaned temp files", "התיקייה הקבועה" in (ttxt or "") and not temp_files_ok(),
                     (ttxt or "")[:120])
            # --- 2.14: מה חדש
            self.js("go('settings'); openNews()")
            time.sleep(0.8)
            nn = self.main_win.evaluate_js("[document.querySelectorAll('#newsList .nv').length, !!document.querySelector('#newsList .cur'), (document.querySelector('#newsList .nv b')||{}).textContent]")
            self.js("closeNews()")
            step("what's new window", bool(nn) and nn[0] >= 25 and nn[1] and nn[2] == f"גרסה {APP_VERSION}", nn)
            res["ok"] = all(s["ok"] for s in res["steps"])
        except Exception as e:
            import traceback
            step("exception", False, traceback.format_exc())
        if IS_WIN and getattr(sys, "frozen", False):
            # בדיקת הפעלה-מחדש כמו אחרי עדכון: התהליך הנוכחי נסגר והחדש עולה אחריו
            ping = os.path.join(os.path.dirname(out), "relaunch_ok.txt")
            bat = os.path.join(os.environ.get("TEMP", DATA_DIR), "yd_relaunch_test.bat")
            with open(bat, "w", encoding="mbcs") as f:
                f.write("@echo off\r\nping 127.0.0.1 -n 6 >nul\r\nset PYINSTALLER_RESET_ENVIRONMENT=1\r\n"
                        f'start "" "{sys.executable}" --ping "{ping}"\r\n')
            subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000, close_fds=True,
                             env=clean_env(), cwd=os.path.dirname(sys.executable))
        # היציאה חייבת להיסגר לבד (בלי os._exit) - אחרת עדכון לא יכול להחליף את הקובץ
        res["steps"].append({"name": "app exits cleanly (all windows closed)", "ok": False,
                             "info": "process still running 12s after quit"})
        res["ok"] = False
        with open(out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        self.quit()
        time.sleep(12)
        log.info("selftest: app did not exit after quit")
        os._exit(1)


# ============================================================================
UI_CHECK = ("index.html", "popup.html", "bubble.html", "common.js", "common.css", "changelog.js")


def prepare_ui_dir():
    """הקבצים של החלונות נשמרים בתיקייה קבועה (AppData\\Local), לא בתיקייה הזמנית של Windows,
    שנוקתה אוטומטית אחרי כמה ימים ("File does not exist")."""
    global UI_DIR
    if not getattr(sys, "frozen", False):
        return UI_DIR
    base = os.path.join(os.environ.get("LOCALAPPDATA") or DATA_DIR, APP_NAME, "ui")
    dst = os.path.join(base, APP_VERSION)
    src = os.path.join(BASE_DIR, "ui")
    try:
        if not all(os.path.exists(os.path.join(dst, f)) for f in UI_CHECK):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        for d in os.listdir(base):
            if d != APP_VERSION:
                shutil.rmtree(os.path.join(base, d), ignore_errors=True)
        if all(os.path.exists(os.path.join(dst, f)) for f in UI_CHECK):
            UI_DIR = dst
    except Exception as e:
        log.info("prepare ui dir failed: %s", e)
    log.info("ui dir: %s", UI_DIR)
    return UI_DIR


def temp_files_ok():
    """בודק שהקבצים שהתוכנה פרסה לתיקייה הזמנית עדיין שם (Windows עלול למחוק אותם)."""
    if not getattr(sys, "frozen", False):
        return True
    need = [os.path.join(BASE_DIR, "ui", "popup.html")]
    try:
        import certifi
        need.append(certifi.where())
    except Exception:
        pass
    return all(os.path.exists(p) for p in need)


def main():
    args = sys.argv[1:]
    if "--ping" in args:
        with open(args[args.index("--ping") + 1], "w", encoding="utf-8") as f:
            f.write("ok " + APP_VERSION)
        return
    selftest = None
    if "--selftest" in args:
        i = args.index("--selftest")
        selftest = args[i + 1] if i + 1 < len(args) else os.path.join(DATA_DIR, "selftest.json")
    start_hidden = "--tray" in args
    tel = next((a for a in args if not a.startswith("--") and a != selftest), "")
    number = parse_tel_uri(tel) if tel else None

    log.info("main args=%s frozen=%s", args, getattr(sys, "frozen", False))
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        srv.bind(("127.0.0.1", IPC_PORT))
        srv.listen(5)
    except OSError:
        log.info("another instance is running")
        try:
            c = socket.create_connection(("127.0.0.1", IPC_PORT), timeout=3)
            c.sendall((f"DIAL {number}" if number else "SHOW").encode("utf-8"))
            c.close()
        except Exception:
            pass
        return

    prepare_ui_dir()
    if selftest:
        threading.Thread(target=lambda: (time.sleep(240), os._exit(3)), daemon=True).start()
    App(srv, initial_number=number, start_hidden=start_hidden, selftest=selftest).run()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        import traceback
        tb = traceback.format_exc()
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(os.path.join(DATA_DIR, "crash.log"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n" + tb + "\n")
        except Exception:
            pass
        if "--selftest" in sys.argv:
            try:
                out = sys.argv[sys.argv.index("--selftest") + 1]
                with open(out, "w", encoding="utf-8") as f:
                    json.dump({"ok": False, "steps": [{"name": "crash", "ok": False, "info": tb}]}, f)
            except Exception:
                pass
        if IS_WIN and "--selftest" not in sys.argv:
            try:
                ctypes.windll.user32.MessageBoxW(None, "התוכנה נתקלה בשגיאה:\n\n" + tb[-900:], APP_TITLE, 0x10)
            except Exception:
                pass
        sys.exit(1)
