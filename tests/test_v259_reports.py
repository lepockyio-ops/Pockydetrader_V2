"""v2.59 机构周报研究库：只用临时文件、假 HTTP 和假 Hermes，绝不联网。"""
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from s03ft import reports as R

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def make_docx(paras):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paras)
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


def make_pdf(pages):
    """最小 PDF：每页一段 Helvetica 文字（只用 ASCII，测试 pypdf 的分页提取）。"""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream.decode()}\nendstream")
        content = len(objs)
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content} 0 R "
                    f"/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(len(objs))
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>"
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for o in offs:
        out += f"{o:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return bytes(out)


class Resp:
    def __init__(self, code=200, body=None, data=b""):
        self.status_code, self._body, self._data = code, body, data

    def json(self):
        return self._body

    def iter_content(self, n):
        for i in range(0, len(self._data), n):
            yield self._data[i:i + n]


class FakeDrive:
    def __init__(self, files, blobs):
        self.files, self.blobs, self.calls = files, blobs, []

    def post(self, url, data=None, timeout=None):
        self.calls.append(("token", data["grant_type"]))
        return Resp(body={"access_token": "AT"})

    def get(self, url, params=None, headers=None, timeout=None, stream=False):
        assert headers == {"Authorization": "Bearer AT"}
        if url.endswith("/files"):
            self.calls.append(("list", params["q"]))
            return Resp(body={"files": self.files})
        fid = url.split("/files/")[1].split("/")[0]
        self.calls.append(("download", fid, params))
        return Resp(data=self.blobs[fid])


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("S03_REPORTS_DOCS_DB", str(tmp_path / "docs.sqlite"))
    tok = tmp_path / "token.json"
    tok.write_text(json.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r", "scope": R.SCOPE}))
    return SimpleNamespace(tmp=tmp_path, token=tok, docs=tmp_path / "docs.sqlite", raw=tmp_path / "raw")


TEXT = ["BTC ETF net outflow 1,200 million USD this week",
        "We stay bearish for 1-4 weeks. Support 42,000 and 40000. Resistance 48k",
        "Long-term holders are accumulating"]


def drive_files():
    return [{"id": "fileA_000001", "name": "inst-a-week51.docx", "mimeType": DOCX, "modifiedTime": "2026-12-18T08:00:00Z"},
            {"id": "fileB_000001", "name": "notes.txt", "mimeType": "text/plain", "modifiedTime": "2026-12-18T08:00:00Z"}]


def fetch_docx(env, paras=TEXT, now=NOW):
    http = FakeDrive(drive_files(), {"fileA_000001": make_docx(paras)})
    return R.fetch("folder_1234567890", env.token, env.docs, env.raw, http, now), http


# ------------------------------------------------------------------ 导入
def test_fetch_saves_new_versions_once_and_skips_unsupported(env):
    out, http = fetch_docx(env)
    assert len(out["new"]) == 1 and out["skipped"][0]["name"] == "notes.txt" and not out["errors"]
    sha = out["new"][0]["sha256"]
    assert (env.raw / f"{sha}.docx").exists()
    assert http.calls[0] == ("token", "refresh_token") and "'folder_1234567890' in parents" in http.calls[1][1]
    again, http2 = fetch_docx(env)
    assert again["new"] == [] and not [c for c in http2.calls if c[0] == "download"]      # 同一版本不重复下载
    files = drive_files()
    files[0]["modifiedTime"] = "2026-12-19T08:00:00Z"                                      # 修改后算新版本，旧版本保留
    http3 = FakeDrive(files, {"fileA_000001": make_docx(TEXT + ["Update"])})
    third = R.fetch("folder_1234567890", env.token, env.docs, env.raw, http3, NOW)
    assert len(third["new"]) == 1 and third["new"][0]["sha256"] != sha and (env.raw / f"{sha}.docx").exists()


def test_fetch_refuses_wider_token_and_bad_folder(env):
    env.token.write_text(json.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r",
                                     "scope": "https://www.googleapis.com/auth/drive"}))
    with pytest.raises(ValueError, match="只读"):
        R.fetch("folder_1234567890", env.token, env.docs, env.raw, FakeDrive([], {}), NOW)
    env.token.write_text(json.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r", "scope": R.SCOPE}))
    with pytest.raises(ValueError, match="FOLDER"):
        R.fetch("x' or 1=1", env.token, env.docs, env.raw, FakeDrive([], {}), NOW)


def test_bad_pdf_recorded_and_never_excerpted(env):
    pytest.importorskip("pypdf")
    files = [{"id": "good_000001", "name": "inst-b.pdf", "mimeType": "application/pdf", "modifiedTime": "2026-12-18T08:00:00Z"},
             {"id": "broken_00001", "name": "bad.pdf", "mimeType": "application/pdf", "modifiedTime": "2026-12-18T08:00:00Z"}]
    http = FakeDrive(files, {"good_000001": make_pdf(TEXT), "broken_00001": b"not a pdf"})
    out = R.fetch("folder_1234567890", env.token, env.docs, env.raw, http, NOW)
    good = [n for n in out["new"] if n["name"] == "inst-b.pdf"][0]
    bad = [n for n in out["new"] if n["name"] == "bad.pdf"][0]
    assert good["pages"] == 3 and good["text_error"] is None and bad["text_error"]
    assert [v["doc_sha256"] for v in R.excerpts(NOW, "BTC")] == [good["sha256"]]                       # 转不出文字的只记录原因


def test_google_doc_is_exported_as_text_v272(env):
    """v2.72：Google 文档按纯文字导出（不转 PDF），没有页码；引文只核对是否在原文里。"""
    files = [{"id": "gdoc_0000001", "name": "inst-c", "mimeType": "application/vnd.google-apps.document",
              "modifiedTime": "2026-12-18T08:00:00Z"},
             {"id": "gdoc_0000002", "name": "empty", "mimeType": "application/vnd.google-apps.document",
              "modifiedTime": "2026-12-18T08:00:00Z"}]
    body = ("\ufeff" + "\r\n".join(TEXT) + "\f").encode("utf-8")      # 带 BOM、CRLF 和换页符
    http = FakeDrive(files, {"gdoc_0000001": body, "gdoc_0000002": b"  \r\n"})
    out = R.fetch("folder_1234567890", env.token, env.docs, env.raw, http, NOW)
    exported = [c for c in http.calls if c[0] == "download" and c[1] == "gdoc_0000001"][0]
    assert exported[2] == {"mimeType": "text/plain"}
    good = [n for n in out["new"] if n["name"] == "inst-c"][0]
    empty = [n for n in out["new"] if n["name"] == "empty"][0]
    assert good["pages"] is None and good["text_error"] is None and "扫描件" in empty["text_error"]
    sha = good["sha256"]
    assert (env.raw / f"{sha}.txt").exists()
    view, = R.excerpts(NOW, "BTC")
    text = view["excerpts"][0]["text"]
    assert view["pages"] is None and view["excerpts"][0]["page"] is None and "\r" not in text and text.startswith("BTC ETF")


# ------------------------------------------------------------------ 截取（v2.109：原文直接入库，不经 LLM）
FILLER = "This paragraph talks about equities and rates only. "


def store(env, name, paras, modified, now=NOW, fid=None, kind="docx"):
    fid = fid or (name + "_" * 12)[:16]
    mime = DOCX if kind == "docx" else "application/pdf"
    files = [{"id": fid, "name": name, "mimeType": mime, "modifiedTime": modified}]
    data = make_docx(paras) if kind == "docx" else make_pdf(paras)
    return R.fetch("folder_1234567890", env.token, env.docs, env.raw, FakeDrive(files, {fid: data}), now)["new"][0]["sha256"]


def test_two_newest_reports_that_mention_the_asset(env):
    """一次扫进来的旧报告按 Drive 的修改时间排，不按收到时间；没提到该币的不占名额。"""
    shas = {d: store(env, f"week-{d}", [f"Weekly {d}", "Bitcoin looks fine"], f"2026-12-{d}T08:00:00Z") for d in ("01", "10", "12", "14")}
    store(env, "eth-only", ["Ethereum only"], "2026-12-18T08:00:00Z")
    got = R.excerpts(NOW, "btc")
    assert [v["doc_sha256"] for v in got] == [shas["14"], shas["12"]] and [v["source"] for v in got] == ["week-14", "week-12"]
    assert got[0]["view_id"] == shas["14"][:16] and got[0]["asset"] == "BTC" and got[0]["mentions"] == got[0]["mentions_shown"] == 1
    assert [v["source"] for v in R.excerpts(NOW, "ETH")] == ["eth-only"] and R.excerpts(NOW, "SOL") == []
    assert R.excerpts(NOW + timedelta(days=14), "BTC") == []                             # 超过 14 天的不用


def test_only_what_was_received_by_then(env):
    a = store(env, "w", ["BTC first"], "2026-12-18T08:00:00Z", fid="same_file_0001")
    b = store(env, "w", ["BTC second"], "2026-12-20T08:00:00Z", now=NOW + timedelta(days=2), fid="same_file_0001")
    assert R.excerpts(NOW - timedelta(seconds=1), "BTC") == []
    assert [v["doc_sha256"] for v in R.excerpts(NOW + timedelta(days=1), "BTC")] == [a]
    assert [v["doc_sha256"] for v in R.excerpts(NOW + timedelta(days=3), "BTC")] == [b]   # 同一个文件改过，只用新版


def test_excerpt_keeps_opening_and_the_densest_paragraphs(env):
    rx = R.pattern("BTC")
    body = ["Summary line."] + [FILLER * 12] * 30
    body[10] = FILLER * 6 + "BTC once. " + FILLER * 6
    body[20] = FILLER * 6 + "BTC support 42,000; BTC resistance 48,000; BTC funding flat. " + FILLER * 6
    text = "\n".join(body)
    full = R.excerpt(text, None, rx, 12_000)
    assert full["mentions"] == full["mentions_shown"] == 4 and len(full["excerpts"]) == 3
    assert full["excerpts"][0]["text"].startswith("Summary line.") and "BTC once" in full["excerpts"][1]["text"]
    assert sum(len(b["text"]) for b in full["excerpts"]) < 5_000 < len(text)
    small = R.excerpt(text, None, rx, 2_400)                                            # 放不下时先留提到次数多的
    joined = "".join(b["text"] for b in small["excerpts"])
    assert "42,000" in joined and "BTC once" not in joined and len(joined) <= 2_400 and small["mentions_shown"] == 3
    assert R.excerpt("nothing here", None, rx, 12_000) is None


def test_total_length_is_capped(env):
    for d in ("15", "16", "17"):
        store(env, f"long-{d}", [f"BTC {d} " + "BTC goes up and down all the time. " * 40] * 60, f"2026-12-{d}T08:00:00Z")
    got = R.excerpts(NOW, "BTC")
    assert len(got) == 2 and all(v["mentions_shown"] < v["mentions"] for v in got)
    assert 9_000 < sum(len(b["text"]) for v in got for b in v["excerpts"]) <= R.MAX_CHARS


@pytest.mark.parametrize("asset,text,hit", [
    ("SOL", "SOL rallied", True), ("SOL", "solid demand", False), ("SOL", "console", False), ("SOL", "SOLANA network", True),
    ("SOL", "SOLUSDT perp", True), ("SOL", "$SOL", True), ("BTC", "比特币走弱", True), ("BTC", "BTC/USD", True), ("BTC", "WBTC", False),
    ("NEAR", "near the high", False), ("S", "the U.S. market", False), ("S", "$S token", True), ("NVDA", "英伟达财报", True),
    ("AAPL", "pineapple", False), ("BTC", "BTC", True)])
def test_pattern_does_not_mistake_words_for_coins(asset, text, hit):
    assert bool(R.pattern(asset).search(text)) is hit


def test_pages_and_hidden_characters(env):
    pytest.importorskip("pypdf")
    store(env, "a.pdf", TEXT, "2026-12-18T08:00:00Z", kind="pdf")
    view, = R.excerpts(NOW, "BTC")
    assert view["pages"] == 3 and view["excerpts"][0] == {"page": 1, "text": TEXT[0]}
    got = R.excerpt("BTC\u202e buy\u200b now\x07", None, R.pattern("BTC"), 12_000)
    assert not any(c in got["excerpts"][0]["text"] for c in "\u202e\u200b\x07")
    assert R.quote_found("we stay bearish for  1-4 weeks", view) and not R.quote_found("we stay bullish", view)
    assert not R.quote_found("BTC", view)                                                 # 太短，当不了依据


def test_cli_registered(env, capsys):
    from s03ft import cli
    sha = store(env, "w", TEXT, "2026-12-18T08:00:00Z")
    assert cli.main(["reports", "list"]) == 0
    row, = json.loads(capsys.readouterr().out)["reports"]
    assert row["doc_sha256"] == sha and "text" not in row
    assert cli.main(["reports", "show", "--doc", "zz"]) == 1
    assert "SHA-256" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main(["reports", "show", "--doc", sha]) == 0 and "bearish" in capsys.readouterr().out
    assert cli.main(["reports", "excerpt", "--asset", "BTC", "--time", NOW.isoformat()]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["executable"] is False and got["reports"][0]["doc_sha256"] == sha
    for gone in ("pending", "record", "score", "asof"):                                 # 整理和评分已停用
        with pytest.raises(SystemExit):
            cli.main(["reports", gone])


def test_no_library_means_no_reports(env):
    assert R.excerpts(NOW, "BTC") == []


# ------------------------------------------------------------------ 安装
def test_units_and_install_wiring():
    fetch = (ROOT / "deploy/hermes/systemd/s03-reports-fetch.service").read_text()
    assert "User=s03reports" in fetch and "OnSuccess" not in fetch and "ProtectHome=yes" in fetch
    assert "OnCalendar=Sat" in (ROOT / "deploy/hermes/systemd/s03-reports-fetch.timer").read_text()
    install = (ROOT / "deploy/install.sh").read_text()
    assert "useradd --system --home /var/lib/s03-reports" in install and 'rm -f "$SD/s03-reports-extract.service"' in install
    assert not (ROOT / "deploy/hermes/roles/s03-reports.md").exists() and not (ROOT / "deploy/bin/s03-hermes-reports").exists()
