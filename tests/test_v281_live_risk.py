"""v2.81（模块 B）：临场单的熔断与冷却。全部离线：临时目录里的 risk.json、假的交易库和总开关状态文件。"""
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from s03ft import live
from s03ft import live_risk as R

ROOT = Path(__file__).resolve().parents[1]
UTC = dt.timezone.utc
NOW = dt.datetime(2027, 1, 13, 12, 0, tzinfo=UTC)
BTC, ETH = "BTC/USDT:USDT", "ETH/USDT:USDT"
H = lambda x: dt.timedelta(hours=x)                                         # noqa: E731


def risk(**kw):
    r = {"daily_loss_pct": 2.0, "loss_streak": {"count": 3, "cooldown_h": 24}, "pair_loss_cooldown_h": 24, "max_data_age_min": 5}
    return {**r, "enabled": True, **kw}                                     # 测试自己的数值，不跟着示例文件变


class Env:
    def __init__(self, tmp, mp):
        self.dir, self.db, self.kill = tmp / "etc", tmp / "trades.sqlite", tmp / "fw_kill.json"
        self.state = tmp / "risk" / "state.json"
        self.dir.mkdir()
        self.state.parent.mkdir()
        mp.setattr(live, "LIVE_DIR", str(self.dir))
        mp.setattr(live, "OWNER_UID", os.getuid())
        mp.setattr(R, "STATE_PATH", str(self.state))
        mp.setattr(R, "TRADES_DB", str(self.db))
        mp.setattr(R, "KILL_FILE", str(self.kill))
        mp.delenv("S03_EQUITY_EVENTS_FILE", raising=False)
        self.bounds()
        self.risk()
        self.equity(1000)
        self.trades()

    def risk(self, **kw):
        p = self.dir / "risk.json"
        p.write_text(json.dumps(risk(**kw)), "utf-8")
        p.chmod(0o644)

    def bounds(self, **kw):
        b = json.loads((ROOT / "deploy/agent-live/bounds.example.json").read_text("utf-8"))
        p = self.dir / "bounds.json"
        p.write_text(json.dumps({**b, **kw}), "utf-8")
        p.chmod(0o644)

    def equity(self, last, now=NOW, start=1000, **kw):
        st = {"day": now.strftime("%Y-%m-%d"), "start_equity": start, "last_equity": last, "updated": now.isoformat(), **kw}
        self.kill.write_text(json.dumps(st), "utf-8")

    def trades(self, *rows):
        """rows：(交易对, 平仓时间或 None, 盈亏)"""
        self.db.unlink(missing_ok=True)
        con = sqlite3.connect(self.db)
        con.execute("create table trades (id integer primary key, pair text, is_open integer, close_date text, close_profit_abs real)")
        for pair, at, pnl in rows:
            con.execute("insert into trades (pair, is_open, close_date, close_profit_abs) values (?,?,?,?)",
                        (pair, int(at is None), at and at.strftime("%Y-%m-%d %H:%M:%S.%f"), pnl))
        con.commit()
        con.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def ask(pair=BTC, side="long", scale=0.5, now=NOW):
    return R.allow_entry(pair, side, scale, now)


def has(rej, text):
    return any(text in x for x in rej)


# ------------------------------------------------------------------ 设定文件
def test_example_is_valid_and_disabled():
    r = json.loads((ROOT / "deploy/agent-live/risk.example.json").read_text("utf-8"))
    assert R.check_risk(r)["enabled"] is False


@pytest.mark.parametrize("bad", [
    {"extra": 1}, {"enabled": "yes"}, {"daily_loss_pct": 0}, {"daily_loss_pct": 100}, {"daily_loss_pct": float("nan")},
    {"daily_loss_pct": True}, {"loss_streak": {"count": 0, "cooldown_h": 1}}, {"loss_streak": {"count": 2.0, "cooldown_h": 1}},
    {"loss_streak": {"count": 2, "cooldown_h": 0}}, {"loss_streak": {"count": 2}}, {"pair_loss_cooldown_h": -1},
    {"max_data_age_min": 0}])
def test_bad_risk_rejected(env, bad):
    with pytest.raises(ValueError):
        R.check_risk(risk(**bad))
    env.risk(**bad)
    assert has(ask(), "risk.json 无效")


@pytest.mark.parametrize("key", sorted(R.FIELDS))
def test_every_field_required(key):
    r = risk()
    del r[key]
    with pytest.raises(ValueError, match="缺"):
        R.check_risk(r)


def test_missing_disabled_or_unprotected_file_blocks_entry(env):
    p = env.dir / "risk.json"
    p.chmod(0o666)
    assert has(ask(), "risk.json 无效")
    env.risk(enabled=False)
    assert has(ask(), "enabled = false")
    p.unlink()
    assert has(ask(), "没有 risk.json")
    p.write_text('{"enabled": true, "enabled": true}', "utf-8")
    assert has(ask(), "重复的键")
    p.unlink()
    p.symlink_to(ROOT / "deploy/agent-live/risk.example.json")
    assert has(ask(), "risk.json 无效")


# ------------------------------------------------------------------ 放行与参数
def test_allows_when_clean(env):
    assert ask() == [] and ask(side="short") == []


@pytest.mark.parametrize("kw,text", [({"pair": "BTC"}, "pair"), ({"pair": None}, "pair"), ({"side": 1}, "side"), ({"side": "buy"}, "side"),
                                     ({"scale": 0}, "risk_scale"), ({"scale": 1.1}, "risk_scale"), ({"scale": "1"}, "risk_scale"),
                                     ({"now": NOW.replace(tzinfo=None)}, "时区"), ({"now": None}, "时区")])
def test_bad_arguments(env, kw, text):
    assert has(ask(**kw), text)


def test_unexpected_error_still_blocks(env, monkeypatch):
    monkeypatch.setattr(R, "account_view", lambda *a: 1 / 0)
    assert has(ask(), "风控检查出错")


# ------------------------------------------------------------------ 当日亏损熔断
def test_daily_loss_threshold_latches_until_next_utc_day(env):
    env.equity(980.1)
    assert ask() == []                                                      # 1.99%
    env.equity(980)
    assert has(ask(), "当日亏损熔断")                                          # 正好 2% 触发
    env.equity(1050)
    assert has(ask(), "当日亏损熔断")                                          # 权益回升也不解除
    late = NOW.replace(hour=23, minute=59)
    env.equity(1050, late)
    assert has(ask(now=late), "当日亏损熔断")
    nxt = dt.datetime(2027, 1, 14, 0, 1, tzinfo=UTC)
    env.equity(1050, nxt, start=1050)
    assert ask(now=nxt) == []


def test_day_is_utc_whatever_the_input_zone(env):
    env.equity(970)
    assert has(ask(now=NOW.astimezone(dt.timezone(H(9) + H(5)))), "当日亏损熔断")
    assert json.loads(env.state.read_text())["halt"]["day"] == "2027-01-13"


def test_kill_switch_blocks_and_latches_even_if_user_clears_it(env):
    env.equity(960, killed=True, updated=(NOW - H(3)).isoformat())           # 触发后文件不再更新
    rej = ask()
    assert has(rej, "总开关已触发") and has(rej, "当日亏损熔断")
    env.equity(1000)                                                        # 你当天解除总开关
    assert has(ask(), "当日亏损熔断") and not has(ask(), "总开关")


def test_kill_switch_from_earlier_day_still_blocks(env):
    env.equity(900, killed=True, day="2027-01-10")
    assert ask() == ["AgentLive 总开关已触发"]


@pytest.mark.parametrize("change", [{"updated": (NOW - H(1)).isoformat()}, {"updated": (NOW + H(1)).isoformat()},
                                    {"updated": "2027-01-13T12:00:00"}, {"day": "2027-01-12"}, {"start_equity": 0},
                                    {"last_equity": None}, {"last_equity": float("nan")}])
def test_bad_equity_data_blocks(env, change):
    env.equity(1000, **change)
    assert has(ask(), "读不到当日权益")


def test_missing_sources_block(env, monkeypatch):
    env.kill.unlink()
    env.db.unlink()
    rej = ask()
    assert has(rej, "读不到当日权益") and has(rej, "读不到已平仓交易")
    assert not env.db.exists()                                              # 只读打开，不会建空库
    monkeypatch.setattr(R, "KILL_FILE", "")
    monkeypatch.setattr(R, "TRADES_DB", "")
    rej = ask()
    assert has(rej, "S03_LIVE_KILL_FILE") and has(rej, "S03_LIVE_TRADES_DB")


def test_halt_kept_when_equity_becomes_unreadable(env):
    env.equity(970)
    ask()
    env.kill.unlink()
    assert has(ask(), "当日亏损熔断") and has(ask(), "读不到当日权益")


def test_state_unwritable_or_corrupt_blocks(env):
    env.state.write_text("坏的", "utf-8")
    assert has(ask(), "熔断状态不可用") and env.state.read_text("utf-8") == "坏的"
    env.equity(900)
    assert has(ask(), "当日亏损 10.00%")                                      # 状态坏了，超限本身仍然写明
    env.equity(1000)
    for text in ("[]", '{"halt": 3}', '{"halt": {"day": "2027-01-13"}}'):
        env.state.write_text(text, "utf-8")
        assert has(ask(), "熔断状态不可用")
    shutil.rmtree(env.state.parent)
    assert has(ask(), "熔断状态不可用")                                        # 没触发熔断时也会暴露目录不可写


# ------------------------------------------------------------------ 冷却
def loss(h, pair=ETH, pnl=-1.0):
    return (pair, NOW - H(h), pnl)


def test_streak_needs_consecutive_losses(env):
    env.trades(loss(5), loss(4))
    assert ask() == []
    env.trades(loss(5), loss(4), loss(3, pnl=2.0), loss(2), loss(1))
    assert ask() == []                                                      # 中间一笔盈利，重新计数
    env.trades(loss(5), loss(4), loss(3, pnl=0.0), loss(2))
    assert ask() == []                                                      # 持平不算亏损
    env.trades(loss(5), loss(4), loss(3))
    assert has(ask(), "连续亏损冷却")
    env.trades(loss(3), loss(5), loss(4), (BTC, None, None))                # 库里的顺序无关；未平仓的不算
    assert has(ask(), "连续亏损冷却")


def test_streak_ends_and_recounts():
    def at(*xs):
        return [{"pair": ETH, "at": NOW + H(h), "profit": p} for h, p in xs]
    base = at((0, -1), (1, -1), (2, -1))
    assert R.streak_until(base, 3, 24) == NOW + H(26)
    assert R.streak_until(base + at((10, 5)), 3, 24) == NOW + H(26)          # 冷却期内盈利平仓不提前解除
    assert R.streak_until(base + at((10, -1)), 3, 24) == NOW + H(34)         # 冷却期内又亏，从那时重新计时
    assert R.streak_until(base + at((27, -1), (28, -1)), 3, 24) == NOW + H(26)   # 结束后从 1 重新数
    assert R.streak_until(base + at((27, -1), (28, -1), (29, -1)), 3, 24) == NOW + H(53)
    assert R.streak_until([], 3, 24) is None


def test_streak_boundary(env):
    env.trades(loss(26), loss(25), loss(24))
    assert ask() == []                                                      # 正好满 24 小时，放行
    env.trades(loss(26), loss(25), loss(23.99))
    assert has(ask(), "连续亏损冷却")


def test_pair_cooldown_only_that_pair_and_only_losses(env):
    env.trades(loss(2, BTC))
    assert has(ask(BTC), "这个合约亏损后冷却") and ask(ETH) == []
    env.trades(loss(30, BTC), loss(2, BTC, 3.0))
    assert ask(BTC) == []
    env.trades(loss(5, BTC), loss(2, BTC, 3.0))
    assert has(ask(BTC), "这个合约亏损后冷却")                                  # 之后盈利不抵消
    env.risk(pair_loss_cooldown_h=0)
    assert ask(BTC) == []


def test_closed_trade_without_profit_blocks(env):
    env.trades(loss(100, pnl=None))
    assert has(ask(), "读不到已平仓交易")


def test_reads_real_freqtrade_schema(env):
    """列名和时间格式以 freqtrade 自己建的库为准。"""
    pytest.importorskip("freqtrade")
    from freqtrade.persistence import Trade, init_db
    env.db.unlink()
    init_db(f"sqlite:///{env.db}")
    t = Trade(pair=BTC, exchange="okx", stake_amount=10, amount=1, open_rate=10, fee_open=0, fee_close=0, is_open=False,
              open_date=NOW - H(5), close_date=NOW - H(1), close_rate=9, close_profit=-0.1, close_profit_abs=-1.0)
    Trade.session.add(t)
    Trade.commit()
    Trade.session.remove()
    assert R.closed_trades(env.db) == [{"pair": BTC, "at": NOW - H(1), "profit": -1.0}]


def test_all_reasons_reported(env):
    env.equity(900)
    env.trades(loss(3, BTC), loss(2, BTC), loss(1, BTC))
    rej = ask()
    assert has(rej, "当日亏损熔断") and has(rej, "连续亏损冷却") and has(rej, "这个合约亏损后冷却") and len(rej) == 3


# ------------------------------------------------------------------ 美股休市与财报（v2.81.2）
NVDA = "NVDA/USDT:USDT"
OPEN = dt.datetime(2027, 1, 13, 18, 0, tzinfo=UTC)                           # 周三，纽约 13:00


@pytest.fixture
def us(env, tmp_path, monkeypatch):
    path = tmp_path / "events.json"
    monkeypatch.setenv("S03_EQUITY_EVENTS_FILE", str(path))

    def put(*times, age_h=1.0, now=OPEN, symbol="NVDA"):
        env.equity(1000, now)
        path.write_text(json.dumps({"generated_at": (now - H(age_h)).isoformat(),
                                    "events": [{"symbol": symbol, "time_utc": t.isoformat(), "type": "earnings"} for t in times]}))
        os.utime(path, (0, next(put.tick)))                                 # 事件文件按修改时间缓存
        return path
    put.tick = iter(range(1, 1000))
    put()
    return put


def test_us_open_session_with_fresh_calendar_passes(us):
    assert ask(NVDA, now=OPEN) == []


@pytest.mark.parametrize("now", [
    dt.datetime(2027, 1, 13, 21, 0, tzinfo=UTC),                            # 正好收盘（纽约 16:00）
    dt.datetime(2027, 1, 13, 14, 29, tzinfo=UTC),                           # 开盘前 1 分钟
    dt.datetime(2027, 1, 16, 18, 0, tzinfo=UTC),                            # 周六
    dt.datetime(2027, 1, 18, 18, 0, tzinfo=UTC)])                           # 马丁·路德·金日
def test_us_closed_blocks_only_us_and_follows_bounds(env, us, now):
    us(now=now)
    assert ask(NVDA, now=now) == ["美股休市时不开仓（us_closed_entry = false）"]
    assert ask(BTC, now=now) == []
    env.bounds(us_closed_entry=True)
    assert ask(NVDA, now=now) == []


@pytest.mark.parametrize("h,blocked", [(24, True), (24.01, False), (-24, True), (-24.01, False), (0, True)])
def test_earnings_window(us, h, blocked):
    us(OPEN + H(h))
    assert has(ask(NVDA, now=OPEN), "财报前后 24 小时内") is blocked


def test_other_stock_earnings_do_not_block(us):
    us(OPEN + H(3), symbol="TSLA")
    assert ask(NVDA, now=OPEN) == [] and has(ask("TSLA/USDT:USDT", now=OPEN), "财报前后")


def test_unusable_earnings_data_blocks_us_only(env, us, monkeypatch):
    us(age_h=71)
    assert ask(NVDA, now=OPEN) == []
    path = us(OPEN + H(3), age_h=73)
    rej = ask(NVDA, now=OPEN)
    assert has(rej, "过期") and has(rej, "财报前后")                           # 过期文件里已知的财报仍然写明
    path.write_text("坏的", "utf-8")
    os.utime(path, (5000, 5000))
    assert has(ask(NVDA, now=OPEN), "财报数据不可用")
    path.unlink()
    assert has(ask(NVDA, now=OPEN), "不存在")
    monkeypatch.delenv("S03_EQUITY_EVENTS_FILE")
    assert has(ask(NVDA, now=OPEN), "未配置") and ask(BTC, now=OPEN) == []
    env.bounds(earnings_block_h=0)
    assert ask(NVDA, now=OPEN) == []                                        # 没设财报限制，就不要求文件


def test_bounds_missing_invalid_or_pair_outside_pool_blocks(env):
    assert has(ask("DOGE/USDT:USDT"), "pair_pool")
    env.bounds(us_closed_entry="no")
    assert has(ask(), "边界文件无效")
    (env.dir / "bounds.json").unlink()
    assert has(ask(), "没有边界文件")


# ------------------------------------------------------------------ 管理持仓
def test_manage_never_blocks_risk_reduction(env):
    env.equity(500, killed=True)
    (env.dir / "risk.json").unlink()
    for a in live.MANAGE:
        assert R.allow_manage(BTC, a, NOW) == []
    for a in ("enter_long", "loosen", "", None, []):
        assert R.allow_manage(BTC, a, NOW)


# ------------------------------------------------------------------ 命令行、安装、没有下单接口
def test_cli_is_read_only(env, monkeypatch, capsys):
    import s03ft.cli as c
    monkeypatch.setenv("S03_LIVE_NOW", NOW.isoformat())
    env.equity(970)
    env.trades(loss(1, BTC))
    assert c.main(["live-risk", "check", "--pair", ETH]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["allowed"] is False and has(out["rejections"], "当日亏损熔断")
    assert c.main(["live-risk", "status"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["account"]["loss_pct"] == pytest.approx(3) and list(out["pair_cooldowns"]) == [BTC] and out["closed_trades"] == 1
    assert list(env.state.parent.iterdir()) == []                           # 查询不写熔断状态
    (env.dir / "risk.json").unlink()
    assert c.main(["live-risk", "status"]) == 0 and "没有 risk.json" in capsys.readouterr().out
    (env.dir / "risk.json").write_text("{}")
    assert c.main(["live-risk", "status"]) == 1


@pytest.mark.skipif(shutil.which("bash") is None, reason="需要 bash")
def test_install_only_places_example(tmp_path):
    fr = tmp_path / "root"
    r = subprocess.run(["bash", str(ROOT / "deploy/install.sh"), "--prefix", str(fr)], capture_output=True, text=True,
                       env={**os.environ, "SUDO_USER": "pocky"})
    assert r.returncode == 0, r.stderr[-2000:]
    assert (fr / "etc/s03/agent-live/risk.example.json").exists() and not (fr / "etc/s03/agent-live/risk.json").exists()
    assert (fr / "var/lib/s03-live-risk").is_dir() and not list((fr / "var/lib/s03-live-risk").iterdir())
    assert 'own "s03trader:$OC_GROUP" "$R/var/lib/s03-live-risk"' in (ROOT / "deploy/install.sh").read_text("utf-8")


def test_defaults_match_module_a_instance():
    """v2.81.1：不设环境变量时，读的就是 AgentLive 的交易库和总开关文件。"""
    out = subprocess.run([sys.executable, "-c", "from s03ft import live_order as o, live_risk as r;"
                          "print(o.ROOT == r._ROOT, r.TRADES_DB, r.KILL_FILE, r.STATE_PATH)"], cwd=ROOT, capture_output=True, text=True,
                         env={k: v for k, v in os.environ.items() if not k.startswith("S03_LIVE")})
    assert out.stdout.split() == ["True", "/var/lib/s03-ft-live/tradesv3.agent-live-testnet.sqlite",
                                  "/var/lib/s03-ft-live/user_data/fw_kill.json", "/var/lib/s03-live-risk/state.json"], out.stderr
    for p in ("s03ft/live_preflight.py", "user_data/strategies/AgentLive.py"):
        assert "tradesv3.agent-live-testnet.sqlite" in (ROOT / p).read_text("utf-8")


def test_service_can_write_halt_state():
    """v2.81.1：模块 A 的单元是 ProtectSystem=strict，状态目录必须由单元或附加配置放开。"""
    d = ROOT / "deploy/agent-live"
    unit = (d / "s03-freqtrade-live.service.example").read_text("utf-8")
    drop = (d / "s03-freqtrade-live.service.d/risk.conf.example").read_text("utf-8")
    assert "User=s03trader" in unit and "ProtectSystem=strict" in unit
    paths = " ".join(re.findall(r"^ReadWritePaths=(.*)$", unit + "\n" + drop, re.M)).split()
    assert str(Path("/var/lib/s03-live-risk/state.json").parent) in paths


def test_no_order_interface():
    src = (ROOT / "s03ft/live_risk.py").read_text("utf-8")
    assert not re.search(r"force_?enter|force_?exit|create_order|ccxt|/api/v1/|requests|subprocess", src)
