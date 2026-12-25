"""v2.59 机构周报研究库（用户决定 2026-12-20）。

两个库、两个账号，互不越权：
  文件库（S03_REPORTS_DOCS_DB，默认 /var/lib/s03-reports/documents.sqlite）：
    `s03ft reports fetch` 由专用系统用户 s03reports 运行，用你个人 Google 账号的只读 OAuth 令牌
    （S03_GDRIVE_TOKEN，默认 /etc/s03/gdrive-token.json，s03reports 0600）扫描指定文件夹（S03_GDRIVE_FOLDER_ID），
    新文件按 SHA-256 保存原件、转成文字，记下系统实际收到的时间。agent 用户只能读这个库，读不到令牌。
  研究库（S03_REPORTS_DB，默认 ~/.local/state/s03/research.sqlite）：
    研究 agent（s03-reports，没有任何工具）读一份报告的文字，返回结构化记录；`s03ft reports record` 校验后写入。
    校验要求：每条信息带原文引文且能在原文里找到，页码在范围内，支撑 / 阻力价位在原文出现，原文没有的留空。

周报没有任何交易权限：本模块不连交易引擎、代理或交易所，所有输出标 executable=false。
时点查询（asof）只用当时已发布、收到并入库的报告，同一来源同一标的只取最新一份，其余标为被取代。
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import unicodedata
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree

PROMPT_VERSION = "s03-reports-v2.59"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
API = "https://www.googleapis.com/drive/v3"
MIME = {
    "application/pdf": ("pdf", None),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ("docx", None),
    "application/vnd.google-apps.document": ("txt", "text/plain"),             # v2.72：Google 文档直接导出文字，不转 PDF
}
MAX_BYTES = 50 * 1024 * 1024
MAX_TEXT = 400_000
BIASES = ("bullish", "bearish", "neutral", "mixed")
BIAS_KEYS = ("market", "macro", "liquidity", "onchain", "etf_flows", "derivatives", "technical")
KINDS = ("data", "opinion", "forecast", "recommendation")
TOPICS = ("macro", "liquidity", "onchain", "etf_flows", "derivatives", "technical", "sector",
          "price_forecast", "trade_idea", "other")
PAGE = "\f"


# ------------------------------------------------------------------ 通用
def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")


def _utc(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        raise ValueError("时间必须包含时区")
    return d.astimezone(timezone.utc)


def _unique(items):
    if len(dict(items)) != len(items):
        raise ValueError("JSON 字段重复")
    return dict(items)


def _norm(s: str) -> str:
    """引文比对：统一全角半角、去掉所有空白、小写。PDF 转文字常把一句话断成几行。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s)).lower()


def _sha_arg(s) -> str:
    if not isinstance(s, str) or not re.fullmatch(r"[0-9a-f]{64}", s):
        raise ValueError("文件编号须为 64 位 SHA-256")
    return s


def docs_db_path() -> Path:
    return Path(os.environ.get("S03_REPORTS_DOCS_DB", "/var/lib/s03-reports/documents.sqlite"))


def research_db_path() -> Path:
    return Path(os.environ.get("S03_REPORTS_DB", Path.home() / ".local/state/s03/research.sqlite"))


DOCS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS documents(
        sha256 TEXT PRIMARY KEY, kind TEXT NOT NULL, size INTEGER NOT NULL, pages INTEGER,
        received_at TEXT NOT NULL, text TEXT, text_error TEXT)""",
    """CREATE TABLE IF NOT EXISTS sightings(
        drive_id TEXT NOT NULL, modified TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
        sha256 TEXT NOT NULL REFERENCES documents(sha256), seen_at TEXT NOT NULL,
        PRIMARY KEY(drive_id, modified))""",
)
RESEARCH_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS extractions(
        doc_sha256 TEXT PRIMARY KEY, record TEXT NOT NULL, record_sha256 TEXT NOT NULL,
        received_at TEXT NOT NULL, recorded_at TEXT NOT NULL)""",
)


def _connect(path: Path, schema, readonly: bool = False):
    if readonly:
        if not path.exists():
            raise ValueError(f"没有找到 {path}")
        return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    for sql in schema:
        db.execute(sql)
    db.commit()
    return db


# ------------------------------------------------------------------ 转文字
def pdf_text(data: bytes) -> tuple[str, int]:
    from io import BytesIO

    from pypdf import PdfReader                       # 可选依赖：pip install -e ".[reports]"

    reader = PdfReader(BytesIO(data))
    pages = [(p.extract_text() or "").replace(PAGE, " ") for p in reader.pages]
    return PAGE.join(pages), len(pages)


def docx_text(data: bytes) -> tuple[str, None]:
    """Word：只读 word/document.xml 的段落文字，不执行宏、不解析外部链接。Word 没有固定页码，pages 为空。"""
    from io import BytesIO

    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(BytesIO(data)) as z:
        info = z.getinfo("word/document.xml")
        if info.file_size > 20 * 1024 * 1024:
            raise ValueError("document.xml 过大")
        root = ElementTree.fromstring(z.read(info))
    paras = ["".join(t.text or "" for t in p.iter(ns + "t")) for p in root.iter(ns + "p")]
    return "\n".join(x for x in paras if x).replace(PAGE, " "), None


def plain_text(data: bytes) -> tuple[str, None]:
    """v2.72：Google 文档导出的纯文字（UTF-8）。没有固定页码，pages 为空；表格单元格按 Google 的导出顺序排成文字。"""
    text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    return text.replace(PAGE, " "), None


def to_text(kind: str, data: bytes) -> tuple[str, int | None]:
    text, pages = {"pdf": pdf_text, "docx": docx_text, "txt": plain_text}[kind](data)
    if not text.strip():
        raise ValueError("没有可提取的文字（可能是扫描件）")
    if len(text) > MAX_TEXT:
        raise ValueError(f"文字超过 {MAX_TEXT} 字")
    return text, pages


# ------------------------------------------------------------------ Google Drive（只读）
def access_token(token_path: Path, http) -> str:
    tok = json.loads(token_path.read_text("utf-8"))
    if tok.get("scope") not in (None, SCOPE):
        raise ValueError("令牌的权限范围不是只读 Drive，拒绝使用")
    r = http.post(TOKEN_URL, data={"client_id": tok["client_id"], "client_secret": tok["client_secret"],
                                   "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}, timeout=30)
    if r.status_code != 200:
        raise ValueError(f"刷新令牌失败：HTTP {r.status_code}")
    return r.json()["access_token"]


def list_folder(folder: str, token: str, http) -> list[dict]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", folder or ""):
        raise ValueError("S03_GDRIVE_FOLDER_ID 无效")
    files, page = [], None
    while True:
        params = {"q": f"'{folder}' in parents and trashed = false", "pageSize": 100,
                  "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,size)",
                  "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
        if page:
            params["pageToken"] = page
        r = http.get(f"{API}/files", params=params, headers={"Authorization": f"Bearer {token}"}, timeout=60)
        if r.status_code != 200:
            raise ValueError(f"列出文件夹失败：HTTP {r.status_code}")
        body = r.json()
        files += body.get("files", [])
        page = body.get("nextPageToken")
        if not page:
            return files


def download(f: dict, token: str, http) -> bytes:
    export = MIME[f["mimeType"]][1]
    url = f"{API}/files/{f['id']}/export" if export else f"{API}/files/{f['id']}"
    params = {"mimeType": export} if export else {"alt": "media", "supportsAllDrives": "true"}
    r = http.get(url, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=120, stream=True)
    if r.status_code != 200:
        raise ValueError(f"下载失败：HTTP {r.status_code}")
    out = bytearray()
    for chunk in r.iter_content(1 << 16):
        out += chunk
        if len(out) > MAX_BYTES:
            raise ValueError("文件超过 50 MB")
    return bytes(out)


def fetch(folder: str, token_path: Path, db_path: Path, raw_dir: Path, http, now: datetime | None = None) -> dict:
    """扫描一次：只下载没见过的（文件编号 + 修改时间）。同一文件修改后算新版本，旧版本保留。"""
    now = now or _now()
    token = access_token(token_path, http)
    files = list_folder(folder, token, http)
    raw_dir.mkdir(parents=True, exist_ok=True)
    new, skipped, errors = [], [], []
    with closing(_connect(db_path, DOCS_SCHEMA)) as db:
        for f in files:
            if f.get("mimeType") not in MIME:
                skipped.append({"name": f.get("name"), "why": f"不支持的类型 {f.get('mimeType')}"})
                continue
            if db.execute("SELECT 1 FROM sightings WHERE drive_id=? AND modified=?",
                          (f["id"], f["modifiedTime"])).fetchone():
                continue
            try:
                data = download(f, token, http)
            except (ValueError, OSError) as e:
                errors.append({"name": f.get("name"), "error": str(e)})
                continue
            sha, kind = _sha(data), MIME[f["mimeType"]][0]
            seen = _stamp(now)
            with db:
                if not db.execute("SELECT 1 FROM documents WHERE sha256=?", (sha,)).fetchone():
                    (raw_dir / f"{sha}.{kind}").write_bytes(data)
                    try:
                        text, pages, err = *to_text(kind, data), None
                    except Exception as e:                   # noqa: BLE001  坏文件不影响其他文件
                        text, pages, err = None, None, f"{type(e).__name__}: {str(e)[:200]}"
                    db.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?)",
                               (sha, kind, len(data), pages, seen, text, err))
                    new.append({"sha256": sha, "name": f["name"], "pages": pages, "text_error": err})
                db.execute("INSERT INTO sightings VALUES (?,?,?,?,?,?)",
                           (f["id"], f["modifiedTime"], f["name"], f["mimeType"], sha, seen))
    return {"new": new, "skipped": skipped, "errors": errors, "files_in_folder": len(files)}


def auth(client_secret: Path, out: Path, port: int) -> dict:
    """一次性授权（由你本人运行，agent 不运行）：在有浏览器的电脑上执行，或经 SSH 端口转发；
    令牌写到 out（0600），再由你放到服务器 /etc/s03/gdrive-token.json（属主 s03reports）。只申请 drive.readonly。"""
    import http.server
    import urllib.parse

    import requests

    cs = json.loads(client_secret.read_text("utf-8"))
    cs = cs.get("installed") or cs.get("web") or cs
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    redirect = f"http://127.0.0.1:{port}/"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": cs["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.end_headers()
            self.wfile.write("授权完成，可以关闭这个页面。".encode())

        def log_message(self, *a):
            pass

    print("在浏览器打开下面的地址，用存放周报的 Google 账号授权（只读）：\n" + url, file=sys.stderr)
    with http.server.HTTPServer(("127.0.0.1", port), H) as srv:
        srv.handle_request()
    if got.get("state") != state or "code" not in got:
        raise ValueError("授权失败或 state 不匹配")
    r = requests.post(TOKEN_URL, data={"code": got["code"], "client_id": cs["client_id"],
                                       "client_secret": cs["client_secret"], "redirect_uri": redirect,
                                       "grant_type": "authorization_code", "code_verifier": verifier}, timeout=30)
    body = r.json()
    if r.status_code != 200 or "refresh_token" not in body:
        raise ValueError(f"换取令牌失败：HTTP {r.status_code}")
    if body.get("scope") != SCOPE:
        raise ValueError("授权范围不是只读 Drive")
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"client_id": cs["client_id"], "client_secret": cs["client_secret"],
                   "refresh_token": body["refresh_token"], "scope": SCOPE}, fh)
    return {"token_file": str(out)}


# ------------------------------------------------------------------ 研究 agent 的输入与校验
def _document(sha: str) -> dict:
    with closing(_connect(docs_db_path(), DOCS_SCHEMA, readonly=True)) as db:
        row = db.execute("SELECT sha256,kind,pages,received_at,text,text_error FROM documents WHERE sha256=?",
                         (sha,)).fetchone()
        names = [r[0] for r in db.execute("SELECT DISTINCT name FROM sightings WHERE sha256=?", (sha,))]
    if row is None:
        raise ValueError("文件库里没有这份报告")
    keys = ("sha256", "kind", "pages", "received_at", "text", "text_error")
    return {**dict(zip(keys, row)), "names": names}


def agent_input(sha: str) -> dict:
    d = _document(_sha_arg(sha))
    if d["text_error"] or not d["text"]:
        raise ValueError(f"这份报告没有可用文字：{d['text_error']}")
    pages = d["text"].split(PAGE) if d["pages"] else [d["text"]]
    body = "\n".join(f"=== 第 {i} 页 ===\n{p}" for i, p in enumerate(pages, 1)) if d["pages"] else d["text"]
    return {"doc_sha256": d["sha256"], "file_names": d["names"], "kind": d["kind"], "pages": d["pages"],
            "prompt_version": PROMPT_VERSION, "text": body, "executable": False}


def _str(v, n, field, null=False):
    if v is None and null:
        return None
    if not isinstance(v, str) or not v.strip() or len(v) > n:
        raise ValueError(f"{field} 必须是 1–{n} 字的字符串")
    return v


def _num(v, field):
    if type(v) not in (int, float) or not math.isfinite(v) or v <= 0:
        raise ValueError(f"{field} 必须是正数")
    return v


def _number_in_text(v, text: str) -> bool:
    """原文里有没有这个数。v2.103：按完整的数比对，不再是子串（以前原文只有 142000 时 42000 也算找到）。"""
    text = unicodedata.normalize("NFKC", text.replace("，", "， ")).lower()       # 全角逗号是分隔，不是千分位
    if float(v).is_integer():
        i = int(v)
        forms = {str(i), f"{i:,}", f"{i:,}".replace(",", " ")}
        tail = r"(?:\.0+)?"
        if i >= 1000 and i % 1000 == 0:
            forms.add(f"{i // 1000}k")
    else:
        forms, tail = {repr(v), f"{v:,}"}, "0*"
    for f in forms:
        lead = r"(?<!\d)(?<!\d\.)" + (r"(?<!\d,)" if len(re.match(r"\d+", f)[0]) == 3 else "")
        end = "" if f.endswith("k") else tail + r"(?!\d|\.\d|,\d{3}(?!\d))"
        if re.search(lead + re.escape(f).replace(r"\ ", r"\s") + end, text):
            return True
    return False


def validate(rec: dict, doc: dict) -> None:
    """研究 agent 的输出只记录报告里写了的内容。不认的、找不到出处的一律拒绝，不替它修补。"""
    if set(rec) != {"doc_sha256", "source", "title", "published_at", "model", "prompt_version", "views", "items"}:
        raise ValueError("字段不对：须恰好包含 doc_sha256 / source / title / published_at / model / prompt_version / views / items")
    if rec["doc_sha256"] != doc["sha256"]:
        raise ValueError("doc_sha256 与报告不符")
    if rec["prompt_version"] != PROMPT_VERSION:
        raise ValueError(f"prompt_version 须为 {PROMPT_VERSION}")
    _str(rec["source"], 100, "source")
    _str(rec["title"], 300, "title", null=True)
    _str(rec["model"], 100, "model")
    if rec["published_at"] is not None:
        if _utc(_str(rec["published_at"], 40, "published_at")) > _utc(doc["received_at"]) + timedelta(days=1):
            raise ValueError("发布时间晚于收到时间")
    text = doc["text"]
    full = _norm(text)
    pages = [_norm(p) for p in text.split(PAGE)] if doc["pages"] else None
    if not isinstance(rec["items"], list) or not isinstance(rec["views"], list) or len(rec["items"]) > 200:
        raise ValueError("views、items 必须是数组（items 最多 200 条）")
    for i, it in enumerate(rec["items"]):
        f = f"items[{i}]"
        if not isinstance(it, dict) or set(it) != {"kind", "topic", "asset", "text", "quote", "pages"}:
            raise ValueError(f"{f} 须恰好包含 kind / topic / asset / text / quote / pages")
        if it["kind"] not in KINDS or it["topic"] not in TOPICS:
            raise ValueError(f"{f}：kind 只能是 {KINDS}，topic 只能是 {TOPICS}")
        _str(it["asset"], 30, f + ".asset", null=True)
        _str(it["text"], 500, f + ".text")
        q = _norm(_str(it["quote"], 300, f + ".quote"))
        if len(q) < 4 or q not in full:
            raise ValueError(f"{f}.quote 在原文里找不到（须逐字摘录）")
        if not isinstance(it["pages"], list) or any(type(p) is not int for p in it["pages"]):
            raise ValueError(f"{f}.pages 须为整数数组")
        if pages is None:
            if it["pages"]:
                raise ValueError(f"{f}：Word 文件和 Google 文档没有固定页码，pages 须为空数组")
        else:
            if not it["pages"] or any(not 1 <= p <= len(pages) for p in it["pages"]):
                raise ValueError(f"{f}.pages 须在 1–{len(pages)} 之间")
            if not any(q in pages[p - 1] for p in it["pages"]):
                raise ValueError(f"{f}.quote 不在所写的页码上")
    for i, v in enumerate(rec["views"]):
        f = f"views[{i}]"
        keys = {"asset", "horizon", "biases", "key_support", "key_resistance", "invalidation", "key_risks"}
        if not isinstance(v, dict) or set(v) != keys:
            raise ValueError(f"{f} 须恰好包含 {sorted(keys)}")
        _str(v["asset"], 30, f + ".asset")
        _str(v["horizon"], 60, f + ".horizon", null=True)
        if not isinstance(v["biases"], dict) or set(v["biases"]) != set(BIAS_KEYS) or any(
                b is not None and b not in BIASES for b in v["biases"].values()):
            raise ValueError(f"{f}.biases 须含 {BIAS_KEYS}，取值 {BIASES} 或 null（原文没写就 null）")
        for key in ("key_support", "key_resistance"):
            if not isinstance(v[key], list) or len(v[key]) > 10:
                raise ValueError(f"{f}.{key} 须为数组")
            for x in v[key]:
                if not _number_in_text(_num(x, f"{f}.{key}"), text):
                    raise ValueError(f"{f}.{key} 的 {x} 在原文里找不到")
        _str(v["invalidation"], 300, f + ".invalidation", null=True)
        if not isinstance(v["key_risks"], list) or len(v["key_risks"]) > 10:
            raise ValueError(f"{f}.key_risks 须为数组")
        for r in v["key_risks"]:
            _str(r, 200, f + ".key_risks")


def record(sha: str, raw: str, now: datetime | None = None) -> dict:
    doc = _document(_sha_arg(sha))
    if doc["text_error"] or not doc["text"]:
        raise ValueError("这份报告没有可用文字")
    if len(raw) > 200_000:
        raise ValueError("记录过长")
    rec = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(rec, dict):
        raise ValueError("记录必须是 JSON 对象")
    validate(rec, doc)
    body = _json(rec)
    with closing(_connect(research_db_path(), RESEARCH_SCHEMA)) as db, db:
        if db.execute("SELECT 1 FROM extractions WHERE doc_sha256=?", (sha,)).fetchone():
            raise ValueError("这份报告已有记录，禁止覆盖")
        db.execute("INSERT INTO extractions VALUES (?,?,?,?,?)",
                   (sha, body, _sha(body.encode()), doc["received_at"], _stamp(now or _now())))
    return {"doc_sha256": sha, "record_sha256": _sha(body.encode()), "items": len(rec["items"]),
            "views": len(rec["views"])}


# ------------------------------------------------------------------ 查询
def _rows():
    path = research_db_path()
    if not path.exists():
        return []
    with closing(_connect(path, RESEARCH_SCHEMA, readonly=True)) as db:
        rows = db.execute("SELECT doc_sha256,record,record_sha256,received_at,recorded_at FROM extractions").fetchall()
    out = []
    for sha, body, digest, received, recorded in rows:
        if _sha(body.encode()) != digest:
            raise ValueError(f"记录 {sha[:12]} 校验失败")
        rec = json.loads(body, object_pairs_hook=_unique)
        if rec["doc_sha256"] != _sha_arg(sha):
            raise ValueError("报告与研究记录不匹配")
        out.append({"doc_sha256": sha, "record": rec, "received_at": received, "recorded_at": recorded})
    return out


def pending() -> list[str]:
    with closing(_connect(docs_db_path(), DOCS_SCHEMA, readonly=True)) as db:
        docs = [r[0] for r in db.execute(
            "SELECT sha256 FROM documents WHERE text IS NOT NULL AND text_error IS NULL ORDER BY received_at")]
    done = {r["doc_sha256"] for r in _rows()}
    return [d for d in docs if d not in done]


def horizon_days(h: str | None) -> float | None:
    """“1-4 weeks”“2 周”“30 days”“1 个月”→ 上限天数；看不懂返回 None（不判断是否过期）。"""
    if not h:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:[-–~至到]\s*(\d+(?:\.\d+)?))?\s*(days|day|weeks|week|months|month|个月|天|周|月|d|w)(?![a-z])",
                  h.lower())
    if not m:
        return None
    n = float(m.group(2) or m.group(1))
    unit = m.group(3)
    return n * (1 if unit in ("day", "days", "d", "天") else 7 if unit in ("week", "weeks", "w", "周") else 30)


def available_at(row):
    return max(_utc(row["received_at"]), _utc(row["recorded_at"]),
               _utc(row["record"]["published_at"] or row["received_at"]))


def asof(when: datetime, asset: str | None = None) -> dict:
    """时点查询：只看当时已可用的报告；同一来源同一标的最新一份为当前观点，较早的标为被取代；
    按观点周期上限推算已过期的标为过期（周期看不懂的不标）。"""
    rows = [r for r in _rows() if available_at(r) <= when]
    rows.sort(key=lambda r: (r["received_at"], r["doc_sha256"]))
    latest, views = {}, []
    for r in rows:
        for i, v in enumerate(r["record"]["views"]):
            if asset and v["asset"].upper() != asset.upper():
                continue
            key = (r["record"]["source"], v["asset"].upper())
            entry = {"source": r["record"]["source"], "doc_sha256": r["doc_sha256"], "received_at": r["received_at"],
                     "published_at": r["record"]["published_at"], "view_index": i, **v}
            latest[key] = entry
            views.append(entry)
    current = {id(e) for e in latest.values()}
    for e in views:
        days = horizon_days(e["horizon"])
        start = _utc(e["published_at"] or e["received_at"])
        e["status"] = ("superseded" if id(e) not in current
                       else "expired" if days is not None and start + timedelta(days=days) < when else "current")
    return {"as_of": _stamp(when), "views": views, "executable": False}


def snapshot_views(when: datetime, asset: str) -> list[dict]:
    """v2.60 行情快照用：只取该标的当前有效的观点（每个来源最新一份），附上同一份报告里该标的
    和宏观（asset 为空）的原文摘录。编号 = 报告哈希前 16 位 + 观点序号，判断只能用这个编号引用观点。"""
    got = asof(when, asset)
    records = {r["doc_sha256"]: r["record"] for r in _rows() if available_at(r) <= when}
    out = []
    for v in got["views"]:
        if v["status"] != "current":
            continue
        items = [it for it in records[v["doc_sha256"]]["items"]
                 if it["asset"] is None or it["asset"].upper() == asset.upper()]
        view = {k: v[k] for k in v if k not in ("status", "view_index")}
        out.append({"view_id": f"{v['doc_sha256'][:16]}-{v['view_index']}", **view, "items": items})
    return sorted(out, key=lambda x: x["view_id"])


# ------------------------------------------------------------------ 命令行
def run(a, stdin=None) -> dict:
    if a.action == "score":
        from s03ft.report_score import score

        return score(a, _now())
    if a.action == "fetch":
        import requests

        folder = os.environ.get("S03_GDRIVE_FOLDER_ID", "")
        token = Path(os.environ.get("S03_GDRIVE_TOKEN", "/etc/s03/gdrive-token.json"))
        db = docs_db_path()
        raw = Path(os.environ.get("S03_REPORTS_RAW", db.parent / "raw"))
        return fetch(folder, token, db, raw, requests.Session())
    if a.action == "auth":
        return auth(Path(a.client_secret), Path(a.out), a.port)
    if a.action == "pending":
        return {"pending": pending()}
    if a.action == "input":
        return agent_input(a.doc)
    if a.action == "record":
        return record(a.doc, (stdin or sys.stdin).read(200_001))
    if a.action == "list":
        return {"reports": [{"doc_sha256": r["doc_sha256"], "source": r["record"]["source"],
                             "title": r["record"]["title"], "published_at": r["record"]["published_at"],
                             "received_at": r["received_at"], "views": len(r["record"]["views"]),
                             "items": len(r["record"]["items"])} for r in _rows()]}
    if a.action == "show":
        sha = _sha_arg(a.doc)
        hit = [r for r in _rows() if r["doc_sha256"] == sha]
        if not hit:
            raise ValueError("研究库里没有这份报告的记录")
        return hit[0]
    if a.action == "asof":
        return asof(_utc(a.time) if a.time else _now(), a.asset)
    raise ValueError("未知动作")


def add_parser(sub, emit):
    def command(a):
        try:
            return emit({"ok": True, "executable": False, **run(a)}, True)
        except (ValueError, TypeError, KeyError, OverflowError, OSError, sqlite3.Error, ImportError, zipfile.BadZipFile) as exc:
            msg = str(exc) if type(exc) is ValueError else type(exc).__name__
            return emit({"ok": False, "executable": False, "error": msg}, True)

    p = sub.add_parser("reports", help="机构周报研究库（只读 Google Drive 指定文件夹，没有交易权限）")
    p.set_defaults(fn=command)
    act = p.add_subparsers(dest="action", required=True)
    au = act.add_parser("auth", help="一次性授权（由你本人运行），生成只读令牌")
    au.add_argument("--client-secret", required=True, help="Google Cloud 下载的 OAuth 客户端 JSON（桌面应用）")
    au.add_argument("--out", default="gdrive-token.json")
    au.add_argument("--port", type=int, default=8765)
    act.add_parser("fetch", help="扫描文件夹、保存新报告并转文字（s03reports 用户运行）")
    act.add_parser("pending", help="还没有结构化记录的报告")
    for name in ("input", "record", "show"):
        c = act.add_parser(name)
        c.add_argument("--doc", required=True, help="报告的 SHA-256")
    q = act.add_parser("asof", help="某一时刻能用的机构观点（按收到时间）")
    q.add_argument("--time", help="含时区的 ISO 时间；不填 = 现在")
    q.add_argument("--asset")
    act.add_parser("list")
    score = act.add_parser("score", help="用本地已收盘日线复核机构观点，输出逐条依据和去重汇总")
    score.add_argument("--pair", required=True)
    score.add_argument("--benchmark-pair", help="可选，同计价和结算币种的市场基准")
    score.add_argument("--venue", required=True, help="本地行情来源，须由使用者确认")
    score.add_argument("--data-dir", type=Path, required=True)
    score.add_argument("--format", choices=("feather", "csv"), default="feather")
    score.add_argument("--time", required=True, help="评估截止时间，须带时区")
