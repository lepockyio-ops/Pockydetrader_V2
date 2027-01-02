"""v2.59 机构周报研究库（用户决定 2026-12-20）；v2.109 起原文直接入库，不再经 LLM 整理（用户决定 2027-01-02）。

文件库（S03_REPORTS_DOCS_DB，默认 /var/lib/s03-reports/documents.sqlite）：
  `s03ft reports fetch` 由专用系统用户 s03reports 运行，用你个人 Google 账号的只读 OAuth 令牌
  （S03_GDRIVE_TOKEN，默认 /etc/s03/gdrive-token.json，s03reports 0600）扫描指定文件夹（S03_GDRIVE_FOLDER_ID），
  新文件按 SHA-256 保存原件、转成文字，记下系统实际收到的时间。agent 用户只能读这个库，读不到令牌。

行情快照要周报时（--sources … research），`excerpts` 由程序从原文截取：每个币取最近几份提到它的报告，只截开头和提到它的段落。
周报没有任何交易权限：本模块不连交易引擎、代理或交易所，所有输出标 executable=false。截取只用当时已收到的报告。
v2.108 及以前由研究 agent 整理的记录（~/.local/state/s03/research.sqlite）不再读写，文件保留在原处。
"""
from __future__ import annotations

import base64
import hashlib
import json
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
# 截取的范围：用户 2027-01-02 采纳的推荐值，都是示例值，没有经过数据验证
WINDOW_DAYS = 14          # 只看近 14 天的报告
MAX_REPORTS = 2           # 每个币最多 2 份
MAX_CHARS = 12_000        # 每个币合计最多 12,000 字
OPENING = 1_500           # 每份开头最多截这么多（通常是摘要）
BEFORE, AFTER = 250, 450  # 提到该币的地方，前后各留多少字
BLOCK = 1_500             # 单段最长；更长的切开，便于挑选
# 代码以外的常见写法。没列出的币只按代码找（区分大小写，避免把普通单词当成币）
ALIASES = {"BTC": ("bitcoin", "比特币"), "ETH": ("ethereum", "以太坊"), "SOL": ("solana",), "BNB": ("币安币",), "XRP": ("ripple", "瑞波币"),
           "DOGE": ("dogecoin", "狗狗币"), "HYPE": ("hyperliquid",), "LINK": ("chainlink",), "AVAX": ("avalanche",), "ADA": ("cardano",),
           "NVDA": ("nvidia", "英伟达"), "TSLA": ("tesla", "特斯拉"), "AAPL": ("apple", "苹果"), "MSFT": ("microsoft", "微软"),
           "AMZN": ("amazon", "亚马逊"), "GOOGL": ("google", "alphabet", "谷歌"), "META": ("meta platforms",), "MSTR": ("microstrategy",),
           "COIN": ("coinbase",)}
PAGE = "\f"


# ------------------------------------------------------------------ 通用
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


def _norm(s: str) -> str:
    """引文比对：统一全角半角、去掉所有空白、小写。PDF 转文字常把一句话断成几行。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s)).lower()


def _sha_arg(s) -> str:
    if not isinstance(s, str) or not re.fullmatch(r"[0-9a-f]{64}", s):
        raise ValueError("文件编号须为 64 位 SHA-256")
    return s


def docs_db_path() -> Path:
    return Path(os.environ.get("S03_REPORTS_DOCS_DB", "/var/lib/s03-reports/documents.sqlite"))


DOCS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS documents(
        sha256 TEXT PRIMARY KEY, kind TEXT NOT NULL, size INTEGER NOT NULL, pages INTEGER,
        received_at TEXT NOT NULL, text TEXT, text_error TEXT)""",
    """CREATE TABLE IF NOT EXISTS sightings(
        drive_id TEXT NOT NULL, modified TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
        sha256 TEXT NOT NULL REFERENCES documents(sha256), seen_at TEXT NOT NULL,
        PRIMARY KEY(drive_id, modified))""",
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


# ------------------------------------------------------------------ 查询与截取
def _rows(when: datetime) -> list[dict]:
    """当时已经收到的报告，每个 Drive 文件只留最新一版，同一份内容只算一次；最新的在前。
    日期用 Drive 的修改时间：第一次扫描会把文件夹里的旧报告一起收进来，按收到时间排不出新旧。"""
    path = docs_db_path()
    if not path.exists():
        return []
    with closing(_connect(path, DOCS_SCHEMA, readonly=True)) as db:
        rows = db.execute("SELECT s.drive_id,s.modified,s.name,s.seen_at,d.sha256,d.kind,d.pages,d.received_at,d.text_error,d.text "
                          "FROM sightings s JOIN documents d ON d.sha256=s.sha256").fetchall()
    keys = ("drive_id", "modified", "name", "seen_at", "doc_sha256", "kind", "pages", "received_at", "text_error", "text")
    latest = {}
    for r in (dict(zip(keys, row)) for row in rows):
        r["at"] = _utc(r["modified"])
        if _utc(r["seen_at"]) <= when and (r["drive_id"] not in latest or latest[r["drive_id"]]["at"] < r["at"]):
            latest[r["drive_id"]] = r
    out = {}
    for r in sorted(latest.values(), key=lambda r: (r["at"], r["drive_id"]), reverse=True):
        out.setdefault(r["doc_sha256"], r)
    return list(out.values())


def pattern(asset: str) -> re.Pattern:
    """一个币在报告里的写法：代码（区分大小写，可带 USDT / USD 后缀）和常见全称。单个字母的代码要写成 $X 才算。"""
    code = re.escape(asset.upper())
    code = rf"\${code}" if len(asset) == 1 else rf"(?<![A-Za-z0-9]){code}"
    names = "".join(rf"|(?i:(?<![a-z0-9]){re.escape(n)}(?![a-z0-9]))" if n.isascii() else "|" + re.escape(n) for n in ALIASES.get(asset.upper(), ()))
    return re.compile(rf"{code}(?:[/-]?USD[TC]?)?(?![A-Za-z0-9]){names}")


def _clean(text: str) -> str:
    """去掉看不见的控制字符和方向符（可能用来藏指令），合并多余空白。"""
    text = "".join(c if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cn") else " " for c in text)
    return re.sub(r"\n\s*\n\s*", "\n\n", re.sub(r"[^\S\n]+", " ", text)).strip()


def _snap(text: str, start: int, end: int) -> tuple[int, int]:
    """把边界挪到附近的句末或换行，不把句子切断；附近没有就不挪。"""
    left = max((text.rfind(c, max(0, start - 150), start) + len(c) for c in "\n。！？" if text.rfind(c, max(0, start - 150), start) >= 0), default=start)
    right = min((text.find(c, end, end + 150) + 1 for c in "\n。！？" if text.find(c, end, end + 150) >= 0), default=min(end, len(text)))
    return left if start > 0 else 0, right


def excerpt(text: str, pages: int | None, rx: re.Pattern, budget: int) -> dict | None:
    """从一份报告里截取：开头 + 提到该币的段落。没提到该币返回 None。超出字数时先留提到次数多的段落。"""
    parts = [_clean(p) for p in text.split(PAGE)] if pages else [_clean(text)]
    hits = [[m.start() for m in rx.finditer(p)] for p in parts]
    if not any(hits):
        return None
    spans, left = [], OPENING
    for i, p in enumerate(parts):                                   # 开头可能跨过只有标题的封面页
        if p and left > 0:
            spans.append((i, 0, _snap(p, 0, left)[1] if len(p) > left else len(p), True))
            left -= len(p)
    for i, p in enumerate(parts):
        at = []
        for h in hits[i]:
            a, b = _snap(p, max(0, h - BEFORE), h + AFTER)
            a = max([a, *(e for j, _, e, _ in spans if j == i)])    # 已经在开头里的不重复
            if at and a <= at[-1][1]:
                at[-1][1] = max(at[-1][1], b)
            elif a < b and h >= a:
                at.append([a, b])
        spans += [(i, x, min(x + BLOCK, b), False) for a, b in at for x in range(a, b, BLOCK)]
    count = lambda s: sum(s[1] <= h < s[2] for h in hits[s[0]])      # noqa: E731
    keep, used = [], 0
    for s in sorted(spans, key=lambda s: (not s[3], -count(s), s)):
        size = min(s[2] - s[1], budget - used)
        if size < min(200, s[2] - s[1]):
            continue
        keep.append((s[0], s[1], s[1] + size))
        used += size
    blocks = [{"page": i + 1 if pages else None, "text": parts[i][a:b].strip()} for i, a, b in sorted(keep)]
    shown = sum(a <= h < b for i, a, b in keep for h in hits[i])
    return {"excerpts": [b for b in blocks if b["text"]], "mentions": sum(map(len, hits)), "mentions_shown": shown}


def excerpts(when: datetime, asset: str) -> list[dict]:
    """行情快照用：近 WINDOW_DAYS 天里提到该标的的最新 MAX_REPORTS 份报告，原文截取，不经 LLM。编号 = 报告哈希前 16 位。"""
    rx, found = pattern(asset), []
    for r in _rows(when):
        if len(found) == MAX_REPORTS or r["at"] <= when - timedelta(days=WINDOW_DAYS):
            break
        if r["text"] and not r["text_error"] and rx.search(r["text"]):
            found.append(r)
    out = []
    for r in found:
        got = excerpt(r["text"], r["pages"], rx, MAX_CHARS // len(found))
        if got:
            out.append({"view_id": r["doc_sha256"][:16], "source": _clean(r["name"])[:200], "doc_sha256": r["doc_sha256"], "asset": asset.upper(),
                        "modified_at": _stamp(r["at"]), "received_at": r["received_at"], "pages": r["pages"], **got})
    return out


def quote_found(quote: str, view: dict) -> bool:
    """引句是否逐字出现在给过的截取段落里（忽略空白和全角半角）。"""
    q = _norm(quote)
    return len(q) >= 6 and any(q in _norm(b["text"]) for b in view["excerpts"])


# ------------------------------------------------------------------ 命令行
def run(a) -> dict:
    if a.action == "fetch":
        import requests

        folder = os.environ.get("S03_GDRIVE_FOLDER_ID", "")
        token = Path(os.environ.get("S03_GDRIVE_TOKEN", "/etc/s03/gdrive-token.json"))
        db = docs_db_path()
        raw = Path(os.environ.get("S03_REPORTS_RAW", db.parent / "raw"))
        return fetch(folder, token, db, raw, requests.Session())
    if a.action == "auth":
        return auth(Path(a.client_secret), Path(a.out), a.port)
    if a.action == "list":
        return {"reports": [{k: r[k] for k in ("doc_sha256", "name", "modified", "received_at", "kind", "pages", "text_error")} for r in _rows(_now())]}
    if a.action == "show":
        hit = [r for r in _rows(_now()) if r["doc_sha256"] == _sha_arg(a.doc)]
        if not hit:
            raise ValueError("文件库里没有这份报告，或已有更新的版本")
        return {k: hit[0][k] for k in ("doc_sha256", "name", "modified", "received_at", "pages", "text_error", "text")}
    if a.action == "excerpt":
        when = _utc(a.time) if a.time else _now()
        return {"as_of": _stamp(when), "asset": a.asset.upper(), "window_days": WINDOW_DAYS, "reports": excerpts(when, a.asset)}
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
    act.add_parser("list", help="已入库的报告")
    c = act.add_parser("show", help="一份报告的全文")
    c.add_argument("--doc", required=True, help="报告的 SHA-256")
    q = act.add_parser("excerpt", help="某个币在某一时刻会给交易计划看的原文截取")
    q.add_argument("--asset", required=True, help="例如 BTC")
    q.add_argument("--time", help="含时区的 ISO 时间；不填 = 现在")
