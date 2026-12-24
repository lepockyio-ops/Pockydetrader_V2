"""国泰君安 191 因子（v2.100），由 known.py 注册到已知因子库，id 为 gtja191_001 … gtja191_191。

公式来源：国泰君安证券《基于短周期价量特征的多因子选股体系——数量化专题之九十三》（2017）附录，只复用公式、代码自写；
研报排印有歧义的地方参照 Vibe-Trading（MIT）的读法。来源与许可见 NOTICE.md。

研报的函数在这里的含义：
- SMA(A,n,m)：Y = (A·m + Y前·(n−m)) / n，即 alpha = m/n 的指数平滑（和技术分析里的简单均线不是一回事）；满 n 根才给值。
- WMA(A,n)：权重 0.9^距今根数，归一化。DECAYLINEAR(A,n)：最新权重 n、最旧权重 1，归一化。
- MAX / MIN(A,n)（n 为常数）按 TSMAX / TSMIN；TSRANK 为窗口内百分位；RANK 为截面百分位。
- HIGHDAY / LOWDAY：距窗口内最高 / 最低点的根数（0 = 当前）。
- RET = 收益率；AMOUNT = 成交额（没有就用 vwap × volume）；VWAP 缺省时用 (H+L+C)/3。
"""
from __future__ import annotations

import numpy as np

from fwresearch.factors import ops as o

SKIPPED = {
    30: "需要市场、市值、账面市值比三个风格因子的收益",
    75: "需要基准指数（研报用 A 股指数）的行情",
    143: "递归定义（SELF）没有初值，结果取决于数据从哪天开始",
    149: "需要基准指数（研报用 A 股指数）的行情",
    181: "需要基准指数（研报用 A 股指数）的行情",
    182: "需要基准指数（研报用 A 股指数）的行情",
}
# 数值随标的的报价单位变化（价格或成交量的水平值）：把一个标的的价格乘以 1000（成交量相应除以 1000），它的因子值或排名就会变。
# 由 tests/test_v2100_gtja_academic.py 逐个验证。
UNIT_DEPENDENT: frozenset[int] = frozenset({
    3, 7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 21, 24, 25, 26, 29, 32, 33, 35, 36, 37, 38, 39, 41, 42, 43, 45, 54,
    55, 56, 59, 60, 61, 62, 64, 68, 74, 77, 81, 83, 84, 86, 87, 89, 90, 91, 92, 93, 94, 97, 98, 99, 100, 101,
    104, 105, 106, 107, 108, 111, 113, 114, 116, 119, 120, 121, 122, 124, 125, 126, 129, 130, 131, 134, 137,
    138, 140, 141, 142, 147, 148, 151, 153, 154, 155, 156, 157, 160, 161, 163, 164, 167, 169, 170, 173, 174,
    175, 176, 178, 179, 180, 184, 187, 189, 191,
})
UNIT_NOTE = "数值随报价单位变化（价格或成交量的水平值），跨标的比较会受币价 / 股价高低影响"
NOTES = {
    17: "指数是价格差，价格高的标的容易上溢或下溢成 NaN / 0",
    36: "研报括号位置有歧义，按 RANK(SUM(CORR(…,6),2))",
    165: "研报缺一层括号，按 (最大累计离差−最小累计离差)/标准差",
    166: "照研报原式：分子是离差的一次方和，不是标准偏度",
    183: "研报缺一层括号，按 (最大累计离差−最小累计离差)/标准差",
}


def register(reg) -> None:
    """reg(id, theme, formula, fn, notes)：由 known.py 传入。"""
    from fwresearch.factors import known as k

    R, TR, CORR, COV, DL = o.rank, o.ts_rank, o.ts_corr, o.ts_cov, o.decay_linear
    SUM, MEAN, STD, TMAX, TMIN, D, REF = o.ts_sum, o.ts_mean, o.ts_std, o.ts_max, o.ts_min, o.delta, o.ref
    div, lt, gt, where, emax, emin = o.safe_div, k.lt, k.gt, k.where, k.emax, k.emin
    F: dict[int, tuple[str, str, object]] = {}

    def a(i, theme, formula):
        def deco(fn):
            if i in F:
                raise ValueError(f"重复的编号：{i}")
            F[i] = (theme, formula, fn)
            return fn
        return deco

    class X:
        """一次计算用到的行情列。"""

        def __init__(self, p):
            self.o, self.h, self.l, self.c, self.v = k._ohlcv(p)
            self.w = k.vwap(p)
            self.p = p

        @property
        def pc(self):
            return REF(self.c, 1)

        @property
        def ret(self):
            return self.c / self.pc - 1

        @property
        def amt(self):
            return self.p["amount"].astype(float) if "amount" in self.p else self.w * self.v

    def sma(x, n, m):
        return x.ewm(alpha=m / n, adjust=False, min_periods=n).mean().where(x.notna())

    def wma(x, n):
        w = 0.9 ** np.arange(n - 1, -1, -1, dtype=float)
        w /= w.sum()
        return o._apply_win(x, n, lambda z: z @ w)

    def since_high(x, n):                                   # HIGHDAY；并列时取最近的一根
        return o._apply_win(x, n, lambda z: np.argmax(z[..., ::-1], axis=-1).astype(float))

    def since_low(x, n):
        return o._apply_win(x, n, lambda z: np.argmin(z[..., ::-1], axis=-1).astype(float))

    def chg(x, n):                                          # n 期涨跌幅
        return div(x - REF(x, n), REF(x, n))

    def tr(x):
        return emax(emax(x.h - x.l, (x.h - x.pc).abs()), (x.l - x.pc).abs())

    def clv(x):                                             # 收盘在当根高低之间的位置，−1 … 1
        return div((x.c - x.l) - (x.h - x.c), x.h - x.l)

    def signed_vol(x):                                      # 上涨记 +成交量，下跌记 −成交量
        return np.sign(D(x.c, 1)) * x.v

    def kd(x, n=9):
        return div(x.c - TMIN(x.l, n), TMAX(x.h, n) - TMIN(x.l, n)) * 100

    def wr(x, n=6):
        return div(TMAX(x.h, n) - x.c, TMAX(x.h, n) - TMIN(x.l, n)) * 100

    def rsi(x, n):
        d = D(x, 1)
        return div(sma(d.clip(lower=0), n, 1), sma(d.abs(), n, 1)) * 100

    def rel(x, n):                                          # 相对均线的偏离（%）
        return div(x - MEAN(x, n), MEAN(x, n)) * 100

    def updn(x):                                            # 049 / 050 / 051 共用：上行、下行波动的 12 期和
        hl, phl = x.h + x.l, REF(x.h, 1) + REF(x.l, 1)
        mv = emax(D(x.h, 1).abs(), D(x.l, 1).abs())
        return SUM(where(gt(hl, phl), mv, 0.0), 12), SUM(where(lt(hl, phl), mv, 0.0), 12)

    def acd(x):                                             # 003 / 059
        d = D(x.c, 1)
        base = where(gt(d, 0), emin(x.l, x.pc), emax(x.h, x.pc))
        return where((d != 0).astype(float).mask(d.isna()), x.c - base, 0.0)

    def asi(x):                                             # 055 / 137：Wilder 摆动指数的单期值
        a_, b, e = (x.h - x.pc).abs(), (x.l - x.pc).abs(), (x.h - REF(x.l, 1)).abs()
        g = (x.pc - REF(x.o, 1)).abs() / 4
        den = (e + g).where(~((b > e) & (b > a_)), b + a_ / 2 + g).where(~((a_ > b) & (a_ > e)), a_ + b / 2 + g)
        return 16 * div(x.c - x.pc + (x.c - x.o) / 2 + x.pc - REF(x.o, 1), den) * emax(a_, b)

    def dx(x):                                              # 172 / 186
        hd, ld, t = D(x.h, 1), -D(x.l, 1), SUM(tr(x), 14)
        p = div(SUM(where(gt(ld, 0) * gt(ld, hd), ld, 0.0), 14) * 100, t)
        m = div(SUM(where(gt(hd, 0) * gt(hd, ld), hd, 0.0), 14) * 100, t)
        return MEAN(div((p - m).abs(), p + m) * 100, 6)

    def rs(x, n):                                           # 165 / 183：重标极差；累计和在 n 根窗口内
        s = SUM(x - MEAN(x, n), n)
        return div(TMAX(s, n) - TMIN(s, n), STD(x, n))

    def log3(x):
        return sma(sma(sma(np.log(x), 13, 2), 13, 2), 13, 2)

    def macd(x):
        m = sma(x, 13, 2) - sma(x, 27, 2)
        return m - sma(m, 10, 2)

    def mid(x):
        return (x.h + x.l) / 2

    def typ(x):
        return (x.h + x.l + x.c) / 3

    def r(i, theme, formula, fn):
        a(i, theme, formula)(fn)

    r(1, "volume", "-CORR(RANK(DELTA(LOG(VOLUME),1)),RANK((CLOSE-OPEN)/OPEN),6)",
      lambda x: -CORR(R(D(np.log(x.v.where(x.v > 0)), 1)), R((x.c - x.o) / x.o), 6))
    r(2, "candle", "-DELTA(((CLOSE-LOW)-(HIGH-CLOSE))/(HIGH-LOW),1)", lambda x: -D(clv(x), 1))
    r(3, "momentum", "SUM(CLOSE=DELAY(CLOSE,1)?0:CLOSE-(CLOSE>DELAY(CLOSE,1)?MIN(LOW,DELAY(CLOSE,1)):MAX(HIGH,DELAY(CLOSE,1))),6)",
      lambda x: SUM(acd(x), 6))

    @a(4, "reversal", "MEAN(CLOSE,8)+STD(CLOSE,8)<MEAN(CLOSE,2)?-1:(MEAN(CLOSE,2)<MEAN(CLOSE,8)-STD(CLOSE,8)?1:(VOLUME/MEAN(VOLUME,20)>=1?1:-1))")
    def _(x):
        m, s, q = MEAN(x.c, 8), STD(x.c, 8), MEAN(x.c, 2)
        vr = div(x.v, MEAN(x.v, 20))
        tail = where((vr >= 1).astype(float).mask(vr.isna()), 1.0, -1.0)
        return where(lt(m + s, q), -1.0, where(lt(q, m - s), 1.0, tail))

    r(5, "volume", "-TSMAX(CORR(TSRANK(VOLUME,5),TSRANK(HIGH,5),5),3)", lambda x: -TMAX(CORR(TR(x.v, 5), TR(x.h, 5), 5), 3))
    r(6, "reversal", "-RANK(SIGN(DELTA(OPEN*0.85+HIGH*0.15,4)))", lambda x: -R(np.sign(D(x.o * 0.85 + x.h * 0.15, 4))))
    r(7, "volume", "(RANK(MAX(VWAP-CLOSE,3))+RANK(MIN(VWAP-CLOSE,3)))*RANK(DELTA(VOLUME,3))",
      lambda x: (R(TMAX(x.w - x.c, 3)) + R(TMIN(x.w - x.c, 3))) * R(D(x.v, 3)))
    r(8, "reversal", "-RANK(DELTA((HIGH+LOW)/2*0.2+VWAP*0.8,4))", lambda x: -R(D(mid(x) * 0.2 + x.w * 0.8, 4)))
    r(9, "momentum", "SMA(((HIGH+LOW)/2-(DELAY(HIGH,1)+DELAY(LOW,1))/2)*(HIGH-LOW)/VOLUME,7,2)",
      lambda x: sma(D(mid(x), 1) * div(x.h - x.l, x.v), 7, 2))
    r(10, "volatility", "RANK(MAX((RET<0?STD(RET,20):CLOSE)^2,5))",
      lambda x: R(TMAX(where(lt(x.ret, 0), STD(x.ret, 20), x.c) ** 2, 5)))
    r(11, "volume", "SUM(((CLOSE-LOW)-(HIGH-CLOSE))/(HIGH-LOW)*VOLUME,6)", lambda x: SUM(clv(x) * x.v, 6))
    r(12, "reversal", "-RANK(OPEN-MEAN(VWAP,10))*RANK(ABS(CLOSE-VWAP))",
      lambda x: -R(x.o - MEAN(x.w, 10)) * R((x.c - x.w).abs()))
    r(13, "candle", "(HIGH*LOW)^0.5-VWAP", lambda x: (x.h * x.l) ** 0.5 - x.w)
    r(14, "momentum", "CLOSE-DELAY(CLOSE,5)", lambda x: D(x.c, 5))
    r(15, "candle", "OPEN/DELAY(CLOSE,1)-1", lambda x: x.o / x.pc - 1)
    r(16, "volume", "-TSMAX(RANK(CORR(RANK(VOLUME),RANK(VWAP),5)),5)", lambda x: -TMAX(R(CORR(R(x.v), R(x.w), 5)), 5))
    r(17, "momentum", "RANK(VWAP-MAX(VWAP,15))^DELTA(CLOSE,5)", lambda x: k.spow(R(x.w - TMAX(x.w, 15)), D(x.c, 5)))
    r(18, "momentum", "CLOSE/DELAY(CLOSE,5)", lambda x: x.c / REF(x.c, 5))
    r(19, "momentum", "CLOSE<DELAY(CLOSE,5)?DELTA(CLOSE,5)/DELAY(CLOSE,5):(CLOSE=DELAY(CLOSE,5)?0:DELTA(CLOSE,5)/CLOSE)",
      lambda x: where(lt(D(x.c, 5), 0), chg(x.c, 5), D(x.c, 5) / x.c))
    r(20, "momentum", "(CLOSE-DELAY(CLOSE,6))/DELAY(CLOSE,6)*100", lambda x: chg(x.c, 6) * 100)
    r(21, "trend", "REGBETA(MEAN(CLOSE,6),SEQUENCE(6))", lambda x: o.ts_slope(MEAN(x.c, 6), 6))
    r(22, "reversal", "SMA(CLOSE/MEAN(CLOSE,6)-1-DELAY(CLOSE/MEAN(CLOSE,6)-1,3),12,1)",
      lambda x: sma(D(x.c / MEAN(x.c, 6) - 1, 3), 12, 1))

    @a(23, "volatility", "SMA(CLOSE>DELAY(CLOSE,1)?STD(CLOSE,20):0,20,1)/(同左+SMA(CLOSE<=DELAY(CLOSE,1)?STD(CLOSE,20):0,20,1))*100")
    def _(x):
        s, up = STD(x.c, 20), gt(D(x.c, 1), 0)
        u, d = sma(s * up, 20, 1), sma(s * (1 - up), 20, 1)
        return div(u, u + d) * 100

    r(24, "momentum", "SMA(CLOSE-DELAY(CLOSE,5),5,1)", lambda x: sma(D(x.c, 5), 5, 1))
    r(25, "momentum", "-RANK(DELTA(CLOSE,7)*(1-RANK(DECAYLINEAR(VOLUME/MEAN(VOLUME,20),9))))*(1+RANK(SUM(RET,250)))",
      lambda x: -R(D(x.c, 7) * (1 - R(DL(div(x.v, MEAN(x.v, 20)), 9)))) * (1 + R(SUM(x.ret, 250))))
    r(26, "reversal", "MEAN(CLOSE,7)-CLOSE+CORR(VWAP,DELAY(CLOSE,5),230)",
      lambda x: MEAN(x.c, 7) - x.c + CORR(x.w, REF(x.c, 5), 230))
    r(27, "momentum", "WMA((CLOSE/DELAY(CLOSE,3)-1)*100+(CLOSE/DELAY(CLOSE,6)-1)*100,12)",
      lambda x: wma((chg(x.c, 3) + chg(x.c, 6)) * 100, 12))
    r(28, "momentum", "3*SMA(K,3,1)-2*SMA(SMA(K,3,1),3,1)，K=(CLOSE-TSMIN(LOW,9))/(TSMAX(HIGH,9)-TSMIN(LOW,9))*100",
      lambda x: 3 * sma(kd(x), 3, 1) - 2 * sma(sma(kd(x), 3, 1), 3, 1))
    r(29, "volume", "(CLOSE-DELAY(CLOSE,6))/DELAY(CLOSE,6)*VOLUME", lambda x: chg(x.c, 6) * x.v)
    r(31, "trend", "(CLOSE-MEAN(CLOSE,12))/MEAN(CLOSE,12)*100", lambda x: rel(x.c, 12))
    r(32, "volume", "-SUM(RANK(CORR(RANK(HIGH),RANK(VOLUME),3)),3)", lambda x: -SUM(R(CORR(R(x.h), R(x.v), 3)), 3))
    r(33, "momentum", "(-TSMIN(LOW,5)+DELAY(TSMIN(LOW,5),5))*RANK((SUM(RET,240)-SUM(RET,20))/220)*TSRANK(VOLUME,5)",
      lambda x: -D(TMIN(x.l, 5), 5) * R((SUM(x.ret, 240) - SUM(x.ret, 20)) / 220) * TR(x.v, 5))
    r(34, "trend", "MEAN(CLOSE,12)/CLOSE", lambda x: MEAN(x.c, 12) / x.c)
    r(35, "volume", "-MIN(RANK(DECAYLINEAR(DELTA(OPEN,1),15)),RANK(DECAYLINEAR(CORR(VOLUME,OPEN*0.65+OPEN*0.35,17),7)))",
      lambda x: -emin(R(DL(D(x.o, 1), 15)), R(DL(CORR(x.v, x.o, 17), 7))))
    r(36, "volume", "RANK(SUM(CORR(RANK(VOLUME),RANK(VWAP),6),2))", lambda x: R(SUM(CORR(R(x.v), R(x.w), 6), 2)))
    r(37, "reversal", "-RANK(SUM(OPEN,5)*SUM(RET,5)-DELAY(SUM(OPEN,5)*SUM(RET,5),10))",
      lambda x: -R(D(SUM(x.o, 5) * SUM(x.ret, 5), 10)))
    r(38, "reversal", "MEAN(HIGH,20)<HIGH?-DELTA(HIGH,2):0", lambda x: where(lt(MEAN(x.h, 20), x.h), -D(x.h, 2), 0.0))
    r(39, "volume", "-(RANK(DECAYLINEAR(DELTA(CLOSE,2),8))-RANK(DECAYLINEAR(CORR(VWAP*0.3+OPEN*0.7,SUM(MEAN(VOLUME,180),37),14),12)))",
      lambda x: R(DL(CORR(x.w * 0.3 + x.o * 0.7, SUM(MEAN(x.v, 180), 37), 14), 12)) - R(DL(D(x.c, 2), 8)))

    @a(40, "volume", "SUM(CLOSE>DELAY(CLOSE,1)?VOLUME:0,26)/SUM(CLOSE<=DELAY(CLOSE,1)?VOLUME:0,26)*100")
    def _(x):
        up = gt(D(x.c, 1), 0)
        return div(SUM(x.v * up, 26), SUM(x.v * (1 - up), 26)) * 100

    r(41, "reversal", "-RANK(MAX(DELTA(VWAP,3),5))", lambda x: -R(TMAX(D(x.w, 3), 5)))
    r(42, "volatility", "-RANK(STD(HIGH,10))*CORR(HIGH,VOLUME,10)", lambda x: -R(STD(x.h, 10)) * CORR(x.h, x.v, 10))
    r(43, "volume", "SUM(CLOSE>DELAY(CLOSE,1)?VOLUME:(CLOSE<DELAY(CLOSE,1)?-VOLUME:0),6)", lambda x: SUM(signed_vol(x), 6))
    r(44, "volume", "TSRANK(DECAYLINEAR(CORR(LOW,MEAN(VOLUME,10),7),6),4)+TSRANK(DECAYLINEAR(DELTA(VWAP,3),10),15)",
      lambda x: TR(DL(CORR(x.l, MEAN(x.v, 10), 7), 6), 4) + TR(DL(D(x.w, 3), 10), 15))
    r(45, "volume", "RANK(DELTA(CLOSE*0.6+OPEN*0.4,1))*RANK(CORR(VWAP,MEAN(VOLUME,150),15))",
      lambda x: R(D(x.c * 0.6 + x.o * 0.4, 1)) * R(CORR(x.w, MEAN(x.v, 150), 15)))
    r(46, "trend", "(MEAN(CLOSE,3)+MEAN(CLOSE,6)+MEAN(CLOSE,12)+MEAN(CLOSE,24))/(4*CLOSE)",
      lambda x: (MEAN(x.c, 3) + MEAN(x.c, 6) + MEAN(x.c, 12) + MEAN(x.c, 24)) / (4 * x.c))
    r(47, "momentum", "SMA((TSMAX(HIGH,6)-CLOSE)/(TSMAX(HIGH,6)-TSMIN(LOW,6))*100,9,1)", lambda x: sma(wr(x), 9, 1))
    r(48, "volume", "-RANK(SIGN(DELTA(CLOSE,1))+DELAY(SIGN(DELTA(CLOSE,1)),1)+DELAY(SIGN(DELTA(CLOSE,1)),2))*SUM(VOLUME,5)/SUM(VOLUME,20)",
      lambda x: -R(SUM(np.sign(D(x.c, 1)), 3)) * div(SUM(x.v, 5), SUM(x.v, 20)))
    ud = "SUM(MAX(ABS(DELTA(HIGH,1)),ABS(DELTA(LOW,1))),12)，按 HIGH+LOW 比上一根高 / 低分成 上 / 下"
    r(49, "trend", f"下/(上+下)；上、下 = {ud}", lambda x: (lambda u, d: div(d, u + d))(*updn(x)))
    r(50, "trend", f"(上-下)/(上+下)；上、下 = {ud}", lambda x: (lambda u, d: div(u - d, u + d))(*updn(x)))
    r(51, "trend", f"上/(上+下)；上、下 = {ud}", lambda x: (lambda u, d: div(u, u + d))(*updn(x)))
    r(52, "trend", "SUM(MAX(0,HIGH-DELAY((HIGH+LOW+CLOSE)/3,1)),26)/SUM(MAX(0,DELAY((HIGH+LOW+CLOSE)/3,1)-LOW),26)*100",
      lambda x: div(SUM((x.h - REF(typ(x), 1)).clip(lower=0), 26), SUM((REF(typ(x), 1) - x.l).clip(lower=0), 26)) * 100)
    r(53, "momentum", "COUNT(CLOSE>DELAY(CLOSE,1),12)/12*100", lambda x: MEAN(gt(D(x.c, 1), 0), 12) * 100)
    r(54, "candle", "-RANK(STD(ABS(CLOSE-OPEN),10)+(CLOSE-OPEN)+CORR(CLOSE,OPEN,10))",
      lambda x: -R(STD((x.c - x.o).abs(), 10) + (x.c - x.o) + CORR(x.c, x.o, 10)))
    r(55, "momentum", "SUM(Wilder 摆动指数单期值,20)：16*(CLOSE-DELAY(CLOSE,1)+(CLOSE-OPEN)/2+DELAY(CLOSE,1)-DELAY(OPEN,1))/R*MAX(ABS(HIGH-DELAY(CLOSE,1)),ABS(LOW-DELAY(CLOSE,1)))",
      lambda x: SUM(asi(x), 20))
    r(56, "volume", "RANK(OPEN-TSMIN(OPEN,12))<RANK(RANK(CORR(SUM((HIGH+LOW)/2,19),SUM(MEAN(VOLUME,40),19),13))^5)",
      lambda x: lt(R(x.o - TMIN(x.o, 12)), R(R(CORR(SUM(mid(x), 19), SUM(MEAN(x.v, 40), 19), 13)) ** 5)))
    r(57, "momentum", "SMA((CLOSE-TSMIN(LOW,9))/(TSMAX(HIGH,9)-TSMIN(LOW,9))*100,3,1)", lambda x: sma(kd(x), 3, 1))
    r(58, "momentum", "COUNT(CLOSE>DELAY(CLOSE,1),20)/20*100", lambda x: MEAN(gt(D(x.c, 1), 0), 20) * 100)
    r(59, "momentum", "同 003，窗口 20", lambda x: SUM(acd(x), 20))
    r(60, "volume", "SUM(((CLOSE-LOW)-(HIGH-CLOSE))/(HIGH-LOW)*VOLUME,20)", lambda x: SUM(clv(x) * x.v, 20))
    r(61, "volume", "-MAX(RANK(DECAYLINEAR(DELTA(VWAP,1),12)),RANK(DECAYLINEAR(RANK(CORR(LOW,MEAN(VOLUME,80),8)),17)))",
      lambda x: -emax(R(DL(D(x.w, 1), 12)), R(DL(R(CORR(x.l, MEAN(x.v, 80), 8)), 17))))
    r(62, "volume", "-CORR(HIGH,RANK(VOLUME),5)", lambda x: -CORR(x.h, R(x.v), 5))
    r(63, "momentum", "SMA(MAX(DELTA(CLOSE,1),0),6,1)/SMA(ABS(DELTA(CLOSE,1)),6,1)*100", lambda x: rsi(x.c, 6))

    @a(64, "volume", "-MAX(RANK(DECAYLINEAR(CORR(RANK(VWAP),RANK(VOLUME),4),4)),RANK(DECAYLINEAR(MAX(CORR(RANK(CLOSE),RANK(MEAN(VOLUME,60)),4),13),14)))")
    def _(x):
        b, m = R(x.c), R(MEAN(x.v, 60))
        # 两个排名在 4 根内常常不变，相关无定义；记 0，否则几乎全为 NaN（与 alpha101_096 的处理一致）
        inner = CORR(b, m, 4).fillna(0.0).where(SUM(b + m, 4).notna())
        return -emax(R(DL(CORR(R(x.w), R(x.v), 4), 4)), R(DL(TMAX(inner, 13), 14)))

    r(65, "trend", "MEAN(CLOSE,6)/CLOSE", lambda x: MEAN(x.c, 6) / x.c)
    r(66, "trend", "(CLOSE-MEAN(CLOSE,6))/MEAN(CLOSE,6)*100", lambda x: rel(x.c, 6))
    r(67, "momentum", "SMA(MAX(DELTA(CLOSE,1),0),24,1)/SMA(ABS(DELTA(CLOSE,1)),24,1)*100", lambda x: rsi(x.c, 24))
    r(68, "momentum", "同 009，SMA(…,15,2)", lambda x: sma(D(mid(x), 1) * div(x.h - x.l, x.v), 15, 2))

    @a(69, "trend", "S>B?(S-B)/S:(S=B?0:(S-B)/B)；S=SUM(OPEN<=DELAY(OPEN,1)?0:MAX(HIGH-OPEN,DELTA(OPEN,1)),20)，B=SUM(OPEN>=DELAY(OPEN,1)?0:MAX(OPEN-LOW,DELTA(OPEN,1)),20)")
    def _(x):
        d = D(x.o, 1)
        s = SUM(where(gt(d, 0), emax(x.h - x.o, d), 0.0), 20)
        b = SUM(where(lt(d, 0), emax(x.o - x.l, d), 0.0), 20)
        return div(s - b, emax(s, b))

    r(70, "volume", "STD(AMOUNT,6)", lambda x: STD(x.amt, 6))
    r(71, "trend", "(CLOSE-MEAN(CLOSE,24))/MEAN(CLOSE,24)*100", lambda x: rel(x.c, 24))
    r(72, "momentum", "SMA((TSMAX(HIGH,6)-CLOSE)/(TSMAX(HIGH,6)-TSMIN(LOW,6))*100,15,1)", lambda x: sma(wr(x), 15, 1))
    r(73, "volume", "-(TSRANK(DECAYLINEAR(DECAYLINEAR(CORR(CLOSE,VOLUME,10),16),4),5)-RANK(DECAYLINEAR(CORR(VWAP,MEAN(VOLUME,30),4),3)))",
      lambda x: R(DL(CORR(x.w, MEAN(x.v, 30), 4), 3)) - TR(DL(DL(CORR(x.c, x.v, 10), 16), 4), 5))
    r(74, "volume", "RANK(CORR(SUM(LOW*0.35+VWAP*0.65,20),SUM(MEAN(VOLUME,40),20),7))+RANK(CORR(RANK(VWAP),RANK(VOLUME),6))",
      lambda x: R(CORR(SUM(x.l * 0.35 + x.w * 0.65, 20), SUM(MEAN(x.v, 40), 20), 7)) + R(CORR(R(x.w), R(x.v), 6)))
    # 不用 safe_div：|RET|/VOLUME 本来就极小，会被当成分母接近 0
    r(76, "liquidity", "STD(ABS(RET)/VOLUME,20)/MEAN(ABS(RET)/VOLUME,20)",
      lambda x: (lambda z: STD(z, 20) / MEAN(z, 20).where(lambda m: m > 0))(x.ret.abs() / x.v.where(x.v > 0)))
    r(77, "volume", "MIN(RANK(DECAYLINEAR((HIGH+LOW)/2+HIGH-(VWAP+HIGH),20)),RANK(DECAYLINEAR(CORR((HIGH+LOW)/2,MEAN(VOLUME,40),3),6)))",
      lambda x: emin(R(DL(mid(x) - x.w, 20)), R(DL(CORR(mid(x), MEAN(x.v, 40), 3), 6))))
    r(78, "momentum", "(T-MEAN(T,12))/(0.015*MEAN(ABS(CLOSE-MEAN(T,12)),12))，T=(HIGH+LOW+CLOSE)/3",
      lambda x: div(typ(x) - MEAN(typ(x), 12), 0.015 * MEAN((x.c - MEAN(typ(x), 12)).abs(), 12)))
    r(79, "momentum", "SMA(MAX(DELTA(CLOSE,1),0),12,1)/SMA(ABS(DELTA(CLOSE,1)),12,1)*100", lambda x: rsi(x.c, 12))
    r(80, "volume", "(VOLUME-DELAY(VOLUME,5))/DELAY(VOLUME,5)*100", lambda x: chg(x.v, 5) * 100)
    r(81, "volume", "SMA(VOLUME,21,2)", lambda x: sma(x.v, 21, 2))
    r(82, "momentum", "SMA((TSMAX(HIGH,6)-CLOSE)/(TSMAX(HIGH,6)-TSMIN(LOW,6))*100,20,1)", lambda x: sma(wr(x), 20, 1))
    r(83, "volume", "-RANK(COV(RANK(HIGH),RANK(VOLUME),5))", lambda x: -R(COV(R(x.h), R(x.v), 5)))
    r(84, "volume", "同 043，窗口 20", lambda x: SUM(signed_vol(x), 20))
    r(85, "volume", "TSRANK(VOLUME/MEAN(VOLUME,20),20)*TSRANK(-DELTA(CLOSE,7),8)",
      lambda x: TR(div(x.v, MEAN(x.v, 20)), 20) * TR(-D(x.c, 7), 8))

    @a(86, "reversal", "Q=(DELAY(CLOSE,20)-DELAY(CLOSE,10))/10-(DELAY(CLOSE,10)-CLOSE)/10；0.25<Q?-1:(Q<0?1:-DELTA(CLOSE,1))")
    def _(x):
        q = (REF(x.c, 20) - REF(x.c, 10)) / 10 - (REF(x.c, 10) - x.c) / 10
        return where(gt(q, 0.25), -1.0, where(lt(q, 0), 1.0, -D(x.c, 1)))

    r(87, "candle", "-(RANK(DECAYLINEAR(DELTA(VWAP,4),7))+TSRANK(DECAYLINEAR((LOW-VWAP)/(OPEN-(HIGH+LOW)/2),11),7))",
      lambda x: -(R(DL(D(x.w, 4), 7)) + TR(DL(div(x.l - x.w, x.o - mid(x)), 11), 7)))
    r(88, "momentum", "(CLOSE-DELAY(CLOSE,20))/DELAY(CLOSE,20)*100", lambda x: chg(x.c, 20) * 100)
    r(89, "trend", "2*(M-SMA(M,10,2))，M=SMA(CLOSE,13,2)-SMA(CLOSE,27,2)", lambda x: 2 * macd(x.c))
    r(90, "volume", "-RANK(CORR(RANK(VWAP),RANK(VOLUME),5))", lambda x: -R(CORR(R(x.w), R(x.v), 5)))
    r(91, "volume", "-RANK(CLOSE-MAX(CLOSE,5))*RANK(CORR(MEAN(VOLUME,40),LOW,5))",
      lambda x: -R(x.c - TMAX(x.c, 5)) * R(CORR(MEAN(x.v, 40), x.l, 5)))
    r(92, "volume", "-MAX(RANK(DECAYLINEAR(DELTA(CLOSE*0.35+VWAP*0.65,2),3)),TSRANK(DECAYLINEAR(ABS(CORR(MEAN(VOLUME,180),CLOSE,13)),5),15))",
      lambda x: -emax(R(DL(D(x.c * 0.35 + x.w * 0.65, 2), 3)), TR(DL(CORR(MEAN(x.v, 180), x.c, 13).abs(), 5), 15)))
    r(93, "candle", "SUM(OPEN>=DELAY(OPEN,1)?0:MAX(OPEN-LOW,OPEN-DELAY(OPEN,1)),20)",
      lambda x: SUM(where(lt(D(x.o, 1), 0), emax(x.o - x.l, D(x.o, 1)), 0.0), 20))
    r(94, "volume", "同 043，窗口 30", lambda x: SUM(signed_vol(x), 30))
    r(95, "volume", "STD(AMOUNT,20)", lambda x: STD(x.amt, 20))
    r(96, "momentum", "SMA(SMA((CLOSE-TSMIN(LOW,9))/(TSMAX(HIGH,9)-TSMIN(LOW,9))*100,3,1),3,1)", lambda x: sma(sma(kd(x), 3, 1), 3, 1))
    r(97, "volume", "STD(VOLUME,10)", lambda x: STD(x.v, 10))

    @a(98, "reversal", "DELTA(MEAN(CLOSE,100),100)/DELAY(CLOSE,100)<=0.05?-(CLOSE-TSMIN(CLOSE,100)):-DELTA(CLOSE,3)")
    def _(x):
        return where(gt(D(MEAN(x.c, 100), 100) / REF(x.c, 100), 0.05), -D(x.c, 3), TMIN(x.c, 100) - x.c)

    r(99, "volume", "-RANK(COV(RANK(CLOSE),RANK(VOLUME),5))", lambda x: -R(COV(R(x.c), R(x.v), 5)))
    r(100, "volume", "STD(VOLUME,20)", lambda x: STD(x.v, 20))
    r(101, "volume", "-(RANK(CORR(CLOSE,SUM(MEAN(VOLUME,30),37),15))<RANK(CORR(RANK(HIGH*0.1+VWAP*0.9),RANK(VOLUME),11)))",
      lambda x: -lt(R(CORR(x.c, SUM(MEAN(x.v, 30), 37), 15)), R(CORR(R(x.h * 0.1 + x.w * 0.9), R(x.v), 11))))
    r(102, "volume", "SMA(MAX(DELTA(VOLUME,1),0),6,1)/SMA(ABS(DELTA(VOLUME,1)),6,1)*100", lambda x: rsi(x.v, 6))
    r(103, "timing", "(20-LOWDAY(LOW,20))/20*100", lambda x: (20 - since_low(x.l, 20)) * 5)
    r(104, "volume", "-DELTA(CORR(HIGH,VOLUME,5),5)*RANK(STD(CLOSE,20))", lambda x: -D(CORR(x.h, x.v, 5), 5) * R(STD(x.c, 20)))
    r(105, "volume", "-CORR(RANK(OPEN),RANK(VOLUME),10)", lambda x: -CORR(R(x.o), R(x.v), 10))
    r(106, "momentum", "CLOSE-DELAY(CLOSE,20)", lambda x: D(x.c, 20))
    r(107, "candle", "-RANK(OPEN-DELAY(HIGH,1))*RANK(OPEN-DELAY(CLOSE,1))*RANK(OPEN-DELAY(LOW,1))",
      lambda x: -R(x.o - REF(x.h, 1)) * R(x.o - x.pc) * R(x.o - REF(x.l, 1)))
    r(108, "volume", "-RANK(HIGH-MIN(HIGH,2))^RANK(CORR(VWAP,MEAN(VOLUME,120),6))",
      lambda x: -(R(x.h - TMIN(x.h, 2)) ** R(CORR(x.w, MEAN(x.v, 120), 6))))
    r(109, "volatility", "SMA(HIGH-LOW,10,2)/SMA(SMA(HIGH-LOW,10,2),10,2)",
      lambda x: (lambda s: div(s, sma(s, 10, 2)))(sma(x.h - x.l, 10, 2)))
    r(110, "trend", "SUM(MAX(0,HIGH-DELAY(CLOSE,1)),20)/SUM(MAX(0,DELAY(CLOSE,1)-LOW),20)*100",
      lambda x: div(SUM((x.h - x.pc).clip(lower=0), 20), SUM((x.pc - x.l).clip(lower=0), 20)) * 100)
    r(111, "volume", "SMA(A,11,2)-SMA(A,4,2)，A=VOLUME*((CLOSE-LOW)-(HIGH-CLOSE))/(HIGH-LOW)",
      lambda x: sma(clv(x) * x.v, 11, 2) - sma(clv(x) * x.v, 4, 2))
    r(112, "momentum", "(SUM(涨幅,12)-SUM(跌幅,12))/(SUM(涨幅,12)+SUM(跌幅,12))*100，涨跌幅 = 收盘价差",
      lambda x: div(SUM(D(x.c, 1), 12), SUM(D(x.c, 1).abs(), 12)) * 100)
    r(113, "volume", "-RANK(MEAN(DELAY(CLOSE,5),20))*CORR(CLOSE,VOLUME,2)*RANK(CORR(SUM(CLOSE,5),SUM(CLOSE,20),2))",
      lambda x: -R(MEAN(REF(x.c, 5), 20)) * CORR(x.c, x.v, 2) * R(CORR(SUM(x.c, 5), SUM(x.c, 20), 2)))
    r(114, "volume", "RANK(DELAY(A,2))*RANK(RANK(VOLUME))/(A/(VWAP-CLOSE))，A=(HIGH-LOW)/MEAN(CLOSE,5)",
      lambda x: (lambda q: div(R(REF(q, 2)) * R(R(x.v)) * (x.w - x.c), q))((x.h - x.l) / MEAN(x.c, 5)))
    r(115, "volume", "RANK(CORR(HIGH*0.9+CLOSE*0.1,MEAN(VOLUME,30),10))^RANK(CORR(TSRANK((HIGH+LOW)/2,4),TSRANK(VOLUME,10),7))",
      lambda x: R(CORR(x.h * 0.9 + x.c * 0.1, MEAN(x.v, 30), 10)) ** R(CORR(TR(mid(x), 4), TR(x.v, 10), 7)))
    r(116, "trend", "REGBETA(CLOSE,SEQUENCE,20)", lambda x: o.ts_slope(x.c, 20))
    r(117, "volume", "TSRANK(VOLUME,32)*(1-TSRANK(CLOSE+HIGH-LOW,16))*(1-TSRANK(RET,32))",
      lambda x: TR(x.v, 32) * (1 - TR(x.c + x.h - x.l, 16)) * (1 - TR(x.ret, 32)))
    r(118, "candle", "SUM(HIGH-OPEN,20)/SUM(OPEN-LOW,20)*100", lambda x: div(SUM(x.h - x.o, 20), SUM(x.o - x.l, 20)) * 100)
    r(119, "volume", "RANK(DECAYLINEAR(CORR(VWAP,SUM(MEAN(VOLUME,5),26),5),7))-RANK(DECAYLINEAR(TSRANK(MIN(CORR(RANK(OPEN),RANK(MEAN(VOLUME,15)),21),9),7),8))",
      lambda x: R(DL(CORR(x.w, SUM(MEAN(x.v, 5), 26), 5), 7)) - R(DL(TR(TMIN(CORR(R(x.o), R(MEAN(x.v, 15)), 21), 9), 7), 8)))
    r(120, "candle", "RANK(VWAP-CLOSE)/RANK(VWAP+CLOSE)", lambda x: R(x.w - x.c) / R(x.w + x.c))
    r(121, "volume", "-RANK(VWAP-MIN(VWAP,12))^TSRANK(CORR(TSRANK(VWAP,20),TSRANK(MEAN(VOLUME,60),2),18),3)",
      lambda x: -(R(x.w - TMIN(x.w, 12)) ** TR(CORR(TR(x.w, 20), TR(MEAN(x.v, 60), 2), 18), 3)))
    r(122, "momentum", "(S-DELAY(S,1))/DELAY(S,1)，S=SMA(SMA(SMA(LOG(CLOSE),13,2),13,2),13,2)", lambda x: chg(log3(x.c), 1))
    r(123, "volume", "-(RANK(CORR(SUM((HIGH+LOW)/2,20),SUM(MEAN(VOLUME,60),20),9))<RANK(CORR(LOW,VOLUME,6)))",
      lambda x: -lt(R(CORR(SUM(mid(x), 20), SUM(MEAN(x.v, 60), 20), 9)), R(CORR(x.l, x.v, 6))))
    r(124, "candle", "(CLOSE-VWAP)/DECAYLINEAR(RANK(TSMAX(CLOSE,30)),2)", lambda x: (x.c - x.w) / DL(R(TMAX(x.c, 30)), 2))
    r(125, "volume", "RANK(DECAYLINEAR(CORR(VWAP,MEAN(VOLUME,80),17),20))/RANK(DECAYLINEAR(DELTA(CLOSE*0.5+VWAP*0.5,3),16))",
      lambda x: R(DL(CORR(x.w, MEAN(x.v, 80), 17), 20)) / R(DL(D(x.c * 0.5 + x.w * 0.5, 3), 16)))
    r(126, "price", "(CLOSE+HIGH+LOW)/3", typ)
    r(127, "volatility", "MEAN((100*(CLOSE-MAX(CLOSE,12))/MAX(CLOSE,12))^2,12)^0.5",
      lambda x: MEAN((100 * (x.c / TMAX(x.c, 12) - 1)) ** 2, 12) ** 0.5)

    @a(128, "volume", "100-100/(1+SUM(T>DELAY(T,1)?T*VOLUME:0,14)/SUM(T<DELAY(T,1)?T*VOLUME:0,14))，T=(HIGH+LOW+CLOSE)/3")
    def _(x):
        t, d = typ(x), D(typ(x), 1)
        return 100 - 100 / (1 + div(SUM(t * x.v * gt(d, 0), 14), SUM(t * x.v * lt(d, 0), 14)))

    r(129, "momentum", "SUM(DELTA(CLOSE,1)<0?ABS(DELTA(CLOSE,1)):0,12)", lambda x: SUM((-D(x.c, 1)).clip(lower=0), 12))
    r(130, "volume", "RANK(DECAYLINEAR(CORR((HIGH+LOW)/2,MEAN(VOLUME,40),9),10))/RANK(DECAYLINEAR(CORR(RANK(VWAP),RANK(VOLUME),7),3))",
      lambda x: R(DL(CORR(mid(x), MEAN(x.v, 40), 9), 10)) / R(DL(CORR(R(x.w), R(x.v), 7), 3)))
    r(131, "volume", "RANK(DELTA(VWAP,1))^TSRANK(CORR(CLOSE,MEAN(VOLUME,50),18),18)",
      lambda x: R(D(x.w, 1)) ** TR(CORR(x.c, MEAN(x.v, 50), 18), 18))
    r(132, "volume", "MEAN(AMOUNT,20)", lambda x: MEAN(x.amt, 20))
    r(133, "timing", "(20-HIGHDAY(HIGH,20))/20*100-(20-LOWDAY(LOW,20))/20*100", lambda x: (since_low(x.l, 20) - since_high(x.h, 20)) * 5)
    r(134, "volume", "(CLOSE-DELAY(CLOSE,12))/DELAY(CLOSE,12)*VOLUME", lambda x: chg(x.c, 12) * x.v)
    r(135, "momentum", "SMA(DELAY(CLOSE/DELAY(CLOSE,20),1),20,1)", lambda x: sma(REF(x.c / REF(x.c, 20), 1), 20, 1))
    r(136, "volume", "-RANK(DELTA(RET,3))*CORR(OPEN,VOLUME,10)", lambda x: -R(D(x.ret, 3)) * CORR(x.o, x.v, 10))
    r(137, "momentum", "055 的单期值（不求和）", asi)
    r(138, "volume", "-(RANK(DECAYLINEAR(DELTA(LOW*0.7+VWAP*0.3,3),20))-TSRANK(DECAYLINEAR(TSRANK(CORR(TSRANK(LOW,8),TSRANK(MEAN(VOLUME,60),17),5),19),16),7))",
      lambda x: TR(DL(TR(CORR(TR(x.l, 8), TR(MEAN(x.v, 60), 17), 5), 19), 16), 7) - R(DL(D(x.l * 0.7 + x.w * 0.3, 3), 20)))
    r(139, "volume", "-CORR(OPEN,VOLUME,10)", lambda x: -CORR(x.o, x.v, 10))
    r(140, "volume", "MIN(RANK(DECAYLINEAR(RANK(OPEN)+RANK(LOW)-RANK(HIGH)-RANK(CLOSE),8)),TSRANK(DECAYLINEAR(CORR(TSRANK(CLOSE,8),TSRANK(MEAN(VOLUME,60),20),8),7),3))",
      lambda x: emin(R(DL(R(x.o) + R(x.l) - R(x.h) - R(x.c), 8).round(9)), TR(DL(CORR(TR(x.c, 8), TR(MEAN(x.v, 60), 20), 8), 7), 3)))
    r(141, "volume", "-RANK(CORR(RANK(HIGH),RANK(MEAN(VOLUME,15)),9))", lambda x: -R(CORR(R(x.h), R(MEAN(x.v, 15)), 9)))
    r(142, "volume", "-RANK(TSRANK(CLOSE,10))*RANK(DELTA(DELTA(CLOSE,1),1))*RANK(TSRANK(VOLUME/MEAN(VOLUME,20),5))",
      lambda x: -R(TR(x.c, 10)) * R(D(D(x.c, 1), 1)) * R(TR(div(x.v, MEAN(x.v, 20)), 5)))

    @a(144, "liquidity", "SUMIF(ABS(RET)/AMOUNT,20,CLOSE<DELAY(CLOSE,1))/COUNT(CLOSE<DELAY(CLOSE,1),20)")
    def _(x):
        dn = lt(D(x.c, 1), 0)
        n = SUM(dn, 20)
        return SUM(x.ret.abs() / x.amt.where(x.amt > 0) * dn, 20) / n.where(n > 0)

    r(145, "volume", "(MEAN(VOLUME,9)-MEAN(VOLUME,26))/MEAN(VOLUME,12)*100",
      lambda x: div(MEAN(x.v, 9) - MEAN(x.v, 26), MEAN(x.v, 12)) * 100)
    r(146, "momentum", "MEAN(E,20)*E/SMA(E^2,60,2)，E=RET-SMA(RET,61,2)",
      lambda x: (lambda e: div(MEAN(e, 20) * e, sma(e ** 2, 60, 2)))(x.ret - sma(x.ret, 61, 2)))
    r(147, "trend", "REGBETA(MEAN(CLOSE,12),SEQUENCE(12))", lambda x: o.ts_slope(MEAN(x.c, 12), 12))
    r(148, "volume", "-(RANK(CORR(OPEN,SUM(MEAN(VOLUME,60),9),6))<RANK(OPEN-TSMIN(OPEN,14)))",
      lambda x: -lt(R(CORR(x.o, SUM(MEAN(x.v, 60), 9), 6)), R(x.o - TMIN(x.o, 14))))
    r(150, "volume", "(CLOSE+HIGH+LOW)/3*VOLUME", lambda x: typ(x) * x.v)
    r(151, "momentum", "SMA(CLOSE-DELAY(CLOSE,20),20,1)", lambda x: sma(D(x.c, 20), 20, 1))
    r(152, "momentum", "SMA(MEAN(S,12)-MEAN(S,26),9,1)，S=DELAY(SMA(DELAY(CLOSE/DELAY(CLOSE,9),1),9,1),1)",
      lambda x: (lambda s: sma(MEAN(s, 12) - MEAN(s, 26), 9, 1))(REF(sma(REF(x.c / REF(x.c, 9), 1), 9, 1), 1)))
    r(153, "price", "(MEAN(CLOSE,3)+MEAN(CLOSE,6)+MEAN(CLOSE,12)+MEAN(CLOSE,24))/4",
      lambda x: (MEAN(x.c, 3) + MEAN(x.c, 6) + MEAN(x.c, 12) + MEAN(x.c, 24)) / 4)
    r(154, "volume", "-(VWAP-MIN(VWAP,16)<CORR(VWAP,MEAN(VOLUME,180),18))", lambda x: -lt(x.w - TMIN(x.w, 16), CORR(x.w, MEAN(x.v, 180), 18)))
    r(155, "volume", "M-SMA(M,10,2)，M=SMA(VOLUME,13,2)-SMA(VOLUME,27,2)", lambda x: macd(x.v))
    r(156, "reversal", "-MAX(RANK(DECAYLINEAR(DELTA(VWAP,5),3)),RANK(DECAYLINEAR(-DELTA(B,2)/B,3)))，B=OPEN*0.15+LOW*0.85",
      lambda x: (lambda b: -emax(R(DL(D(x.w, 5), 3)), R(DL(-D(b, 2) / b, 3))))(x.o * 0.15 + x.l * 0.85))
    r(157, "reversal", "MIN(PROD(RANK(RANK(LOG(SUM(TSMIN(RANK(RANK(-RANK(DELTA(CLOSE-1,5)))),2),1)))),1),5)+TSRANK(DELAY(-RET,6),5)",
      lambda x: TMIN(R(np.log(TMIN(R(-R(D(x.c, 5))), 2))), 5) + TR(REF(-x.ret, 6), 5))
    r(158, "volatility", "((HIGH-SMA(CLOSE,15,2))-(LOW-SMA(CLOSE,15,2)))/CLOSE", lambda x: (x.h - x.l) / x.c)

    @a(159, "momentum", "[T(6)*12*24+T(12)*6*24+T(24)*6*24]*100/(6*12+6*24+12*24)，T(n)=(CLOSE-SUM(MIN(LOW,DELAY(CLOSE,1)),n))/SUM(MAX(HIGH,DELAY(CLOSE,1))-MIN(LOW,DELAY(CLOSE,1)),n)")
    def _(x):
        lo, hi = emin(x.l, x.pc), emax(x.h, x.pc)

        def t(n):
            return div(x.c - SUM(lo, n), SUM(hi - lo, n))
        return (t(6) * 12 * 24 + t(12) * 6 * 24 + t(24) * 6 * 24) * 100 / (6 * 12 + 6 * 24 + 12 * 24)

    r(160, "volatility", "SMA(CLOSE<=DELAY(CLOSE,1)?STD(CLOSE,20):0,20,1)", lambda x: sma(STD(x.c, 20) * (1 - gt(D(x.c, 1), 0)), 20, 1))
    r(161, "volatility", "MEAN(MAX(MAX(HIGH-LOW,ABS(DELAY(CLOSE,1)-HIGH)),ABS(DELAY(CLOSE,1)-LOW)),12)", lambda x: MEAN(tr(x), 12))
    r(162, "momentum", "(S-MIN(S,12))/(MAX(S,12)-MIN(S,12))，S=SMA(MAX(DELTA(CLOSE,1),0),12,1)/SMA(ABS(DELTA(CLOSE,1)),12,1)*100",
      lambda x: (lambda s: div(s - TMIN(s, 12), TMAX(s, 12) - TMIN(s, 12)))(rsi(x.c, 12)))
    r(163, "volume", "RANK(-RET*MEAN(VOLUME,20)*VWAP*(HIGH-CLOSE))", lambda x: R(-x.ret * MEAN(x.v, 20) * x.w * (x.h - x.c)))

    @a(164, "momentum", "SMA((I-MIN(I,12))/(HIGH-LOW)*100,13,2)，I=CLOSE>DELAY(CLOSE,1)?1/DELTA(CLOSE,1):1")
    def _(x):
        d = D(x.c, 1)
        i = where(gt(d, 0), 1 / d.where(d > 0, 1.0), 1.0)
        return sma(div(i - TMIN(i, 12), x.h - x.l) * 100, 13, 2)

    r(165, "volatility", "(MAX(SUMAC(CLOSE-MEAN(CLOSE,48)))-MIN(SUMAC(CLOSE-MEAN(CLOSE,48))))/STD(CLOSE,48)", lambda x: rs(x.c, 48))
    r(166, "statistical", "-20*19^1.5*SUM(RET-MEAN(RET,20),20)/(19*18*SUM(RET^2,20)^1.5)",
      lambda x: div(-20 * 19 ** 1.5 * SUM(x.ret - MEAN(x.ret, 20), 20), 19 * 18 * SUM(x.ret ** 2, 20) ** 1.5))
    r(167, "momentum", "SUM(MAX(DELTA(CLOSE,1),0),12)", lambda x: SUM(D(x.c, 1).clip(lower=0), 12))
    r(168, "volume", "-VOLUME/MEAN(VOLUME,20)", lambda x: -div(x.v, MEAN(x.v, 20)))
    r(169, "momentum", "SMA(MEAN(S,12)-MEAN(S,26),10,1)，S=DELAY(SMA(DELTA(CLOSE,1),9,1),1)",
      lambda x: (lambda s: sma(MEAN(s, 12) - MEAN(s, 26), 10, 1))(REF(sma(D(x.c, 1), 9, 1), 1)))
    r(170, "volume", "RANK(1/CLOSE)*VOLUME/MEAN(VOLUME,20)*(HIGH*RANK(HIGH-CLOSE)/MEAN(HIGH,5))-RANK(VWAP-DELAY(VWAP,5))",
      lambda x: div(R(1 / x.c) * x.v, MEAN(x.v, 20)) * (x.h * R(x.h - x.c) / MEAN(x.h, 5)) - R(D(x.w, 5)))
    r(171, "candle", "-(LOW-CLOSE)*OPEN^5/((CLOSE-HIGH)*CLOSE^5)", lambda x: -div(x.l - x.c, x.c - x.h) * (x.o / x.c) ** 5)
    r(172, "trend", "MEAN(ABS(P-M)/(P+M)*100,6)（14 期 DMI；P、M 为正负趋向指标）", dx)
    r(173, "price", "3*SMA(CLOSE,13,2)-2*SMA(SMA(CLOSE,13,2),13,2)+SMA(SMA(SMA(LOG(CLOSE),13,2),13,2),13,2)",
      lambda x: 3 * sma(x.c, 13, 2) - 2 * sma(sma(x.c, 13, 2), 13, 2) + log3(x.c))
    r(174, "volatility", "SMA(CLOSE>DELAY(CLOSE,1)?STD(CLOSE,20):0,20,1)", lambda x: sma(STD(x.c, 20) * gt(D(x.c, 1), 0), 20, 1))
    r(175, "volatility", "同 161，窗口 6", lambda x: MEAN(tr(x), 6))
    r(176, "volume", "CORR(RANK((CLOSE-TSMIN(LOW,12))/(TSMAX(HIGH,12)-TSMIN(LOW,12))),RANK(VOLUME),6)",
      lambda x: CORR(R(kd(x, 12)), R(x.v), 6))
    r(177, "timing", "(20-HIGHDAY(HIGH,20))/20*100", lambda x: (20 - since_high(x.h, 20)) * 5)
    r(178, "volume", "(CLOSE-DELAY(CLOSE,1))/DELAY(CLOSE,1)*VOLUME", lambda x: x.ret * x.v)
    r(179, "volume", "RANK(CORR(VWAP,VOLUME,4))*RANK(CORR(RANK(LOW),RANK(MEAN(VOLUME,50)),12))",
      lambda x: R(CORR(x.w, x.v, 4)) * R(CORR(R(x.l), R(MEAN(x.v, 50)), 12)))
    r(180, "volume", "MEAN(VOLUME,20)<VOLUME?-TSRANK(ABS(DELTA(CLOSE,7)),60)*SIGN(DELTA(CLOSE,7)):-VOLUME",
      lambda x: where(lt(MEAN(x.v, 20), x.v), -TR(D(x.c, 7).abs(), 60) * np.sign(D(x.c, 7)), -x.v))
    r(183, "volatility", "(MAX(SUMAC(CLOSE-MEAN(CLOSE,24)))-MIN(SUMAC(CLOSE-MEAN(CLOSE,24))))/STD(CLOSE,24)", lambda x: rs(x.c, 24))
    r(184, "candle", "RANK(CORR(DELAY(OPEN-CLOSE,1),CLOSE,200))+RANK(OPEN-CLOSE)",
      lambda x: R(CORR(REF(x.o - x.c, 1), x.c, 200)) + R(x.o - x.c))
    r(185, "candle", "RANK(-(1-OPEN/CLOSE)^2)", lambda x: R(-(1 - x.o / x.c) ** 2))
    r(186, "trend", "(A172+DELAY(A172,6))/2", lambda x: (dx(x) + REF(dx(x), 6)) / 2)
    r(187, "candle", "SUM(OPEN<=DELAY(OPEN,1)?0:MAX(HIGH-OPEN,OPEN-DELAY(OPEN,1)),20)",
      lambda x: SUM(where(gt(D(x.o, 1), 0), emax(x.h - x.o, D(x.o, 1)), 0.0), 20))
    r(188, "volatility", "(HIGH-LOW-SMA(HIGH-LOW,11,2))/SMA(HIGH-LOW,11,2)*100",
      lambda x: (lambda s: div(x.h - x.l - s, s) * 100)(sma(x.h - x.l, 11, 2)))
    r(189, "volatility", "MEAN(ABS(CLOSE-MEAN(CLOSE,6)),6)", lambda x: MEAN((x.c - MEAN(x.c, 6)).abs(), 6))

    @a(190, "statistical", "LOG((COUNT(RET>G,20)-1)*SUMIF((RET-G)^2,20,RET<G)/(COUNT(RET<G,20)*SUMIF((RET-G)^2,20,RET>G)))，G=(CLOSE/DELAY(CLOSE,19))^(1/20)-1")
    def _(x):
        g = (x.c / REF(x.c, 19)) ** (1 / 20) - 1
        up, dn, sq = gt(x.ret, g), lt(x.ret, g), (x.ret - g) ** 2
        q = div((SUM(up, 20) - 1) * SUM(sq * dn, 20), SUM(dn, 20) * SUM(sq * up, 20))
        return np.log(q.where(q > 0))

    r(191, "volume", "CORR(MEAN(VOLUME,20),LOW,5)+(HIGH+LOW)/2-CLOSE", lambda x: CORR(MEAN(x.v, 20), x.l, 5) + mid(x) - x.c)

    for i, (theme, formula, fn) in sorted(F.items()):
        notes = [n for n in (NOTES.get(i), UNIT_NOTE if i in UNIT_DEPENDENT else None) if n]
        reg(i, theme, formula, lambda p, fn=fn: fn(X(p)), "；".join(notes))
