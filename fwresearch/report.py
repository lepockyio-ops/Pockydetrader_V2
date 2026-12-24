"""把检验结果写成 Markdown（给人看，也给 OpenClaw 复盘 / 研究 agent 读）。数字全部来自程序输出。"""
from __future__ import annotations

import json

from typing import Any

import pandas as pd


def _md_table(rows: list[dict], cols: list[str]) -> str:
    if not rows:
        return "（无）"
    df = pd.DataFrame(rows)
    cols = [c for c in cols if c in df.columns]
    head = "| " + " | ".join(cols) + " |\n| " + " | ".join("---" for _ in cols) + " |\n"
    body = "\n".join("| " + " | ".join("" if pd.isna(r[c]) else str(r[c]) for c in cols) + " |"
                     for _, r in df[cols].iterrows())
    return head + body


def factors_md(res: dict[str, Any], top: int = 20) -> str:
    c = res.get("counts", {})
    mode = {"time_series": "时间序列 IC（每个标的内部、按月；检验择时）",
            "cross_section": "截面 Rank IC（跨币种比较；检验在几个币之间挑强弱）"}[res["mode"]]
    lines = [
        "# 因子筛选报告（程序生成）", "",
        f"- 标的：{', '.join(res['assets'])}（{res['n_assets']} 个）；区间 {res['start'][:10]} → {res['end'][:10]}",
        f"- 口径：{mode}；前向 {res['horizon']} 根 K 线收益，不重叠采样",
        f"- 因子 {res['n_factors']} 个：alive {c.get('alive', 0)}、reversed {c.get('reversed', 0)}、dead {c.get('dead', 0)}、"
        f"样本不足 {c.get('insufficient', 0)}（IC 观测 < {res['thresholds'].get('min_ic_obs')}）；"
        f"经 BH 多重检验（FDR {res['thresholds']['fdr']}）仍显著 {res['n_fdr_significant']} 个",
        f"- 分类阈值：{res['threshold_label']}",
        *([f"- 截面样本：{res['coverage']['dates_usable']} 个日期（{res['coverage']['usable_from']} 起，≥ {res['coverage']['min_assets']} 个标的同时有数据）；"
           f"各标的首个有效日期：{', '.join(f'{k} {v}' for k, v in res['coverage']['first_valid'].items())}"]
          if res.get("coverage") and not (res.get("universe") or {}).get("membership") else []),
        *_universe_lines(res.get("universe")),
        *_dup_lines(res),
        "", "## 按 |IR| 排序的前 %d 个" % top, "",
        _md_table(res["table"][:top], ["id", "theme", "ic_mean", "ir", "ic_positive_ratio", "ic_count", "t", "p_adj_bh",
                                       "category", "fdr_significant"]
                  + (["dup_of", "dup_corr", "dup_flag"] if res.get("redundancy") else [])),
        *(["", "## 换皮提示（与已知因子 |相关| ≥ 阈值，最多列 50 个）", "",
            _md_table([r for r in res["table"] if r.get("dup_flag")][:50], ["id", "dup_of", "dup_corr", "category", "ir"])]
          if res.get("redundancy") else []),
        "", "## 怎么读", "",
        "- alive 且 fdr_significant = True 才算“候选”：它只说明因子与之后收益有统计相关，不说明能赚钱。",
        "- 候选因子要写成想法（idea add），再写成策略插件，用本框架回测（含成本、止损、资金费），最后过统计检验。",
        "- reversed 表示方向相反的相关，同样需要先写出机制再用；dead 的因子不要靠调参数“救活”。",
        "- 截面口径每个时刻参与排序的标的越少，单期 IC 噪声越大；只有一两年数据时结论很容易不稳定。",
        "- 截面 IC 只说明“相对强弱”，所有币同涨同跌的部分被抵消；择时型策略请加 --mode time_series 再看一次。",
        "- dup_flag = True 表示它和某个已知因子（dup_of）高度相关，很可能是“换皮”：写想法时要说明它比 dup_of 多了什么，"
        "或者直接用 dup_of。相关低不等于新颖，相关高也不等于无效。",
        "- 一次评估的因子越多，BH 多重检验越严；用 --library all 时显著的因子会比只用 core 少，这是预期行为。",
    ]
    if res.get("skipped"):
        lines += ["", f"跳过 {len(res['skipped'])} 个因子（缺数据列或计算出错），详见 JSON。"]
    return "\n".join(lines) + "\n"


def _dup_lines(res: dict[str, Any]) -> list[str]:
    """v2.74：候选库与换皮检测说明。"""
    out = []
    libs = res.get("libraries") or []
    if len(libs) > 1:
        out.append(f"- 候选因子库：{', '.join(libs)}（alpha158 / alpha101 / haa / gtja191 / academic 为公开因子按原公式重写，见 NOTICE.md）")
    r = res.get("redundancy")
    if r:
        out.append(f"- 换皮检测：与 {r['n_known']} 个已知因子（{', '.join(r['libraries'])}）比较，取 {r['n_dates']} 个时间点；"
                   f"|相关| ≥ {r['threshold']}（{r['label']}）的候选 {r['n_flagged']} 个，见 dup_flag 列")
    return out


def _universe_lines(u: dict[str, Any] | None) -> list[str]:
    """v2.73：研究范围说明。"""
    if not u or u.get("kind") == "list":
        return []
    m = u.get("membership") or {}
    name = {"crypto-top": "加密池（成交额前 N 的永续，每月初按当时数据重选）", "ndx100": "美股池（纳斯达克 100 正股）",
            "us-perps": f"美股永续池（{u.get('exchange')} 实际有永续的美股，永续自己的数据，按上线日期进池）",
            "us-perps-long": f"美股永续股票的正股长历史（{u.get('exchange')} 的永续登记表）"}[u["kind"]]
    out = [f"- 研究范围：{name}；{u.get('label', '')}"]
    if u["kind"] == "crypto-top":
        out.append(f"- 参数：前 {u['top_n']} 个，上市满 {u['min_listing_days']} 天，按过去 {u['liquidity_days']} 天成交额；"
                   f"目录里 {u['found']} 个标的，排除 {len(u.get('dropped') or {})} 个（稳定币或排除名单）")
    elif u["kind"] in ("us-perps", "us-perps-long"):
        extra = f"，上线满 {u['min_listing_days']} 天进池" if u["kind"] == "us-perps" else ""
        out.append(f"- 登记表 {u.get('n_registry')} 只股票{extra}；没有数据的 {u.get('n_missing_data', 0)} 个")
    else:
        out.append(f"- 成分股快照：{', '.join(u.get('snapshots') or [])}；没有数据的成分股 {u.get('n_missing_data', 0)} 个")
    if m:
        out.append(f"- 截面样本：{m['days_usable']} 个日期（{m['usable_from']} 起，每天 ≥ {m['min_assets']} 个标的）；"
                   f"每天 {m['per_day_min']}–{m['per_day_max']} 个；进过池子的标的共 {m['members_ever']} 个")
    out += [f"- 注意：{n}" for n in u.get("notes") or []]
    return out


def stats_md(res: dict[str, Any], title: str = "统计检验报告") -> str:
    cov = res.get("coverage") or {}
    lines = [f"# {title}（程序生成）", "", f"- 交易笔数：{res['n_trades']}（R 有效）" +
             (f"；全部 {cov['n_total']} 笔，R 未知 {cov['n_r_unknown']} 笔，未知部分净盈亏 {cov['unknown_pnl']}" if cov.get("n_r_unknown") else ""),
             f"- 结论：**{res['verdict']}**"
             + (f"（{res.get('reason')}）" if res.get("reason") else ""),
             f"- 阈值：{res['gate_label']}"]
    if res.get("failed"):
        lines.append(f"- 未通过：{', '.join(res['failed'])}")
    ch = res.get("checks", {})
    names = {"bootstrap_mean_R": "期望 R 的 Bootstrap 区间下限 > 0",
             "segment_consistency": "分段一致性：期望 R > 0 的时间段占比（同一批结果切段，不是训练-测试验证）",
             "block_bootstrap": "按周汇总 R 的 Bootstrap 区间下限 > 0", "holdout": "样本外段期望 R > 0",
             "deflated_sharpe": "Deflated Sharpe（按尝试次数折扣）", "risk_known": "每笔初始风险都能确认（R 未知的交易不能被排除）"}
    if ch:
        lines += ["", "| 检验 | 结果 | 关键数字 |", "| --- | --- | --- |"]
        for k, c in ch.items():
            p = {True: "通过", False: "不通过", None: "未判定"}[c.get("pass")]
            if k == "bootstrap_mean_R":
                num = f"期望 R {c['mean_R']}，{int(c['confidence'] * 100)}% 区间 [{c['ci_lower']}, {c['ci_upper']}]"
            elif k == "sign_flip":
                num = f"p = {c['p_value']}"
            elif k == "segment_consistency":
                num = (f"{c.get('profitable_windows')}/{c.get('windows_with_trades')} 个窗口为正"
                       if "error" not in c else c["error"])
            elif k == "block_bootstrap":
                num = (f"{c['blocks']} 个时间块，区间 [{c['ci_lower']}, {c['ci_upper']}]" if "error" not in c else c["error"])
            elif k == "risk_known":
                num = (f"共 {c['n_total']} 笔，R 有效 {c['n_r_known']} 笔，未知 {c['n_r_unknown']} 笔"
                       + (f"（净盈亏 {c['unknown_pnl']}）" if c.get("n_r_unknown") else ""))
            elif k == "holdout":
                num = (f"自 {c['start']} 起入场 {c['n']} 笔，期望 R {c['mean_R']}；跨边界排除 {c.get('n_straddle_excluded')} 笔，"
                       f"占时间 {c.get('holdout_time_frac')}" if "mean_R" in c else c.get("error") or c.get("note", ""))
            else:
                num = (f"DSR = {c.get('deflated_sharpe_ratio')}，尝试 {c.get('n_trials')} 次，运气门槛 Sharpe {c.get('expected_maximum_sharpe')}"
                       if "deflated_sharpe_ratio" in c else c.get("note") or c.get("error", ""))
            lines.append(f"| {names.get(k, k)} | {p} | {num} |")
    if res.get("reference", {}).get("sign_flip"):
        sfr = res["reference"]["sign_flip"]
        lines += ["", f"参考（不参与判定）：符号翻转检验 p = {sfr['p_value']}。{sfr['note']}。"]
    if "sharpe" in res:
        s = res["sharpe"]
        lines += ["", f"每笔 Sharpe {s['sharpe_per_trade']}，偏度 {s['skew']}，峰度 {s['kurtosis']}，"
                      f"PSR(>0) {s.get('psr_vs_0', s.get('psr_error'))}。"]
    if "monte_carlo_path" in res and "error" not in res["monte_carlo_path"]:
        m = res["monte_carlo_path"]
        lines += [f"Monte Carlo 排列（只检验回撤路径，不检验优势）：实际最大回撤 {m['actual_max_dd']}，"
                  f"随机顺序的中位数 {m['simulated_max_dd_median']}、最差 5% {m['simulated_max_dd_p5']}。"]
    elif "monte_carlo_path" in res:
        lines += [f"Monte Carlo 排列：没有计算（{res['monte_carlo_path']['error']}）。"]
    if res.get("checks", {}).get("segment_consistency", {}).get("windows"):
        lines += ["", "## 分段一致性", "", _md_table(res["checks"]["segment_consistency"]["windows"],
                                                   ["window", "start", "end", "trades", "expectancy_R", "sum_R", "win_rate"])]
    lines += ["", "通过统计检验只说明“这段历史里的结果不太像运气”，不保证未来收益；上线仍须按 G0–G9 依次通过。"]
    return "\n".join(lines) + "\n"


def matrix_md(res: dict[str, Any]) -> str:
    t = res["trials_eval"]
    lines = ["# 研究矩阵统计检验（程序生成）", "",
             f"- 方案（尝试）{t['n_trials']} 个，加上想法登记簿里回测过的想法，计入 DSR 的尝试次数：{res['n_trials_used']}",
             f"- 各方案 Sharpe 离散度：{res['trial_sharpe_std']}（{res['trial_sharpe_std_label']}）", "",
             "## 各方案", "", _md_table([{"方案": k, **v} for k, v in t["trials"].items()],
                                       ["方案", "n_trades", "expectancy_R", "sharpe_per_trade"])]
    pbo = t.get("pbo", {})
    if "pbo" in pbo:
        lines += ["", f"PBO（过拟合概率）= {round(pbo['pbo'], 3)}，按 {pbo['months']} 个月、{pbo['n_splits']} 种切分；"
                      f"样本内 → 样本外的 Sharpe 斜率 {round(pbo['performance_degradation'], 3)}（负数说明越挑越差）。"]
    else:
        lines += ["", f"PBO：{pbo.get('note') or pbo.get('error')}"]
    for s in res.get("stress_all") or []:
        lines += ["", f"压力方案（{s['variant']}）：{s['n']} 笔，期望 R {s.get('mean_R')}，区间下限 {s.get('ci_lower')}。"]
    if res.get("verdict_parts"):
        lines += ["", f"**总判定：{res['verdict']}**（各部分：{json.dumps(res['verdict_parts'], ensure_ascii=False, default=str)}）",
                  f"_{res.get('note', '')}_"]
    lines += ["", stats_md(res["pooled"], f"基准方案（{res['base_variant']}）合并检验").replace("# ", "## ", 1)]
    return "\n".join(lines)


def _exposure_md(ec: dict | None) -> list[str]:
    if not ec:
        return []
    lines = ["", "## 同等持仓对照（v2.92，只报告、不影响判定）", "",
             "对照组一直持有策略的平均净仓位，不择时。策略比它多赚的部分，才是入场和离场时机的贡献。", ""]
    if ec.get("error"):
        return lines + [f"没有计算：{ec['error']}。"]
    for key, name in (("all", "整段"), ("holdout", "样本外段")):
        c = ec.get(key)
        if not c:
            continue
        if c.get("error"):
            lines.append(f"- {name}：没有计算（{c['error']}）")
            continue
        lines.append(f"- {name}：**{c['status']}**。策略 {c['strategy_R']} R，对照 {c['control_R']} R；每周相差 {c['diff_R_per_week']} R，"
                     f"{c['confidence']:.0%} 区间 {c['ci_lower']} 到 {c['ci_upper']}（{c['weeks']} 周）"
                     + ("。可能只要一直持有同样的仓位就能得到相近结果" if c["status"] == "分不出高下" else "")
                     + (f"。对照未计资金费（缺数据）：{'、'.join(c['no_funding'])}" if c["no_funding"] else ""))
    return lines


def _reuse_md(r: dict | None) -> list[str]:
    if not r or r.get("error"):
        return []
    lines = ["", "## 样本外段是否被别的想法看过（v2.92，只报告、不影响判定）", ""]
    if r["prior"]:
        lines.append(f"- **已被看过**：登记之前，{'、'.join(r['prior'])} 的回测已经用过 {r['start']} 之后的数据。"
                     "这次的样本外结果不能当成没看过的数据，建议再用模拟盘的新数据验证")
    if r["later"]:
        lines.append(f"- 登记之后，{'、'.join(r['later'])} 也用过这段数据：几个想法里挑最好的一个时，要当成多次尝试")
    if r["unknown"]:
        lines.append(f"- 无法确认：{'、'.join(r['unknown'])} 的回测记录没有时间段")
    if len(lines) == 3:
        lines.append("- 登记簿里没有其他想法用过这段数据")
    return lines


def verdict_md(res: dict[str, Any]) -> str:
    lines = ["# 上线判定（程序生成）", "", f"- 想法：{res.get('idea')}", f"- **结论：{res['verdict']}**",
             f"- 不通过：{', '.join(res['failed']) or '无'}；无法判定：{', '.join(res['missing']) or '无'}",
             f"- 策略声明的必需压力方案：{', '.join(res['required_stress']) or '（无）'}", "",
             "| 压力方案 | 状态 | 笔数 | 期望 R | 结果 |", "| --- | --- | --- | --- | --- |"]
    for k, v in res["stress"].items():
        p = {True: "通过", False: "不通过", None: "无法判定"}[v.get("pass")]
        lines.append(f"| {k} | {v.get('state')} | {v.get('n', '')} | {v.get('mean_R', '')} | {p}：{v.get('error', '')} |")
    pc = res.get("pbo") or {}
    lines += ["", f"- 过拟合概率 PBO：{pc.get('pbo', '—')}（门槛 < {pc.get('gate', '—')}，"
                  f"{ {True: '通过', False: '不通过', None: '无法判定'}[pc.get('pass')] }"
                  f"{'：' + pc['error'] if pc.get('error') else ''}）；DSR 尝试次数 {res.get('n_trials', '—')}"]
    cr = res.get("candidates_risk_known") or {}
    if cr.get("error"):
        lines += [f"- 候选方案风险完整性：无法判定（{cr['error']}）"]
    tr = res.get("trials") or {}
    if tr:
        lines += [f"- Sharpe 离散度：{tr.get('trial_sharpe_std')}（来源：{tr.get('trial_sharpe_std_source')}）"]
    if pc.get("source"):
        lines += [f"- PBO 来源：{pc['source']}"]
    if res.get("stress_waivers"):
        lines += [f"- 策略去掉的默认压力方案及理由：{res['stress_waivers']}"]
    hb = res.get("holdout_binding") or {}
    if hb.get("error"):
        lines += [f"- 样本外登记：{hb['error']}"]
    if res.get("experiment"):
        lines += [f"- 实验：{res['experiment']}"]
    if res.get("data_gaps"):
        lines += ["", "研究数据缺口（存在时最多判“证据不足”）：", ""] + [f"- {g}" for g in res["data_gaps"]]
    if res.get("notes"):                                             # v2.51：研究提示（不改变判定，但读结论时要考虑）
        lines += ["", "研究提示（不影响判定，读结论时要考虑）：", ""] + [f"- {g}" for g in res["notes"]]
    lines += _exposure_md(res.get("exposure_control")) + _reuse_md(res.get("holdout_reuse"))   # v2.92：只报告
    pv = res.get("prevalidate")
    if pv:                                                           # v2.75：预验证只显示，不改变判定
        lines += ["", f"预验证（v2.75，只显示、不改变判定）：**{pv.get('verdict')}**"
                  + (f"（{pv['mode']}）" if pv.get("mode") else "")
                  + (f"；各项 {pv['checks']}" if pv.get("checks") else "")
                  + (f"；开发段 {pv['timerange']}" if pv.get("timerange") else "")
                  + (f"；{pv['note']}" if pv.get("note") else "")]
    lines += ["", "运行记录：", ""] + [f"- {k}：{v}" for k, v in res.get("runs", {}).items()]
    lines += ["", stats_md(res["base"], "基准组合回测的检验").replace("# ", "## ", 1), "", f"_{res.get('note', '')}_"]
    return "\n".join(lines) + "\n"
