"""Business controls. Eligibility, scoring assumptions and actual evidence stay separate."""
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import re
import unicodedata

import sources

UNITS = {"total": "元", "share_lead": "元", "share_member": "元", "unit_rate": "元/小时",
         "service_hours": "小时", "extra_hours": "小时", "expiry_days": "日"}


def number(value):
    try:
        v = Decimal(str(value))
        if not v.is_finite() or v < 0 or v > Decimal("1e18"):
            raise ValueError
        return v
    except (ValueError, InvalidOperation):
        raise ValueError("需要独立的非负数值，金额、数量和计量单位分栏") from None


def money(v):
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def normalized(v):
    return "".join(unicodedata.normalize("NFKC", str(v)).split()).casefold()


def compare_facts(data, facts, issues):
    """A canonical value plus any independent readings of its actual occurrences."""
    seen = {}
    expected = {**data.get("units", {}), **UNITS}
    for row in facts:
        key, v = row["key"], row.get("value")
        if row.get("status") == "已停用" or v in ("", None):
            continue
        origin = row.get("where") or row.get("source") or "未记录"
        if row.get("status") not in ("confirmed", "已确认") or not row.get("source"):
            issues.append(f"{key} 缺确认或来源，位置 {origin}")
        unit = row.get("unit", "")
        if key in expected:
            if unit != expected[key]:
                issues.append(f"{key} 单位应为{expected[key]}，实际为{unit or '空'}，位置 {origin}")
                continue
            try:
                v = number(v)
                if unit == "元" and money(v) != v:
                    raise ValueError("金额最多两位小数")
            except ValueError as error:
                issues.append(f"{key} {origin} {error}")
                continue
        elif isinstance(v, str):
            v = v.strip()
        if key in seen and seen[key][:2] != (v, unit):
            issues.append(f"{key} 取值或单位冲突，位置 {seen[key][2]} / {origin}")
        else:
            seen[key] = v, unit, origin
    sums = list(data.get("sums", []))
    if not any(s["total"] == "total" and {"share_lead", "share_member"}.issubset(s["parts"]) for s in sums) and any(
            row["key"] in ("share_lead", "share_member") and row.get("value") not in ("", None)
            and row.get("status") != "已停用" for row in facts):
        sums.append({"total": "total", "parts": ["share_lead", "share_member"]})
    for rel in sums:
        total, parts = rel["total"], rel["parts"]
        if not isinstance(parts, list) or len(parts) < 2 or len(set(parts)) != len(parts) or total in parts:
            raise ValueError("合计关系须指定至少两个不同的分项")
        missing = [k for k in [total, *parts] if k not in seen]
        if missing:
            issues.append("合计缺有效取值：" + "、".join(missing))
        elif (any(not isinstance(seen[k][0], Decimal) or not seen[k][1] for k in [total, *parts]) or
              len({seen[k][1] for k in [total, *parts]}) != 1):
            issues.append(total + " 合计的单位未定义或不一致")
        elif sum(seen[k][0] for k in parts) != seen[total][0]:
            issues.append(total + " 分项之和与总额不符")
    for key, spec in data.get("limits", {}).items():
        if key not in seen or not isinstance(seen[key][0], Decimal) or not spec.get("unit") or seen[key][1] != spec["unit"]:
            issues.append(key + " 缺有效取值或计量口径不一致")
            continue
        v = seen[key][0]
        if ("min" in spec and v < number(spec["min"])) or ("max" in spec and v > number(spec["max"])):
            issues.append(key + " 未满足采购上下限")
    return seen


def roster_checks(rosters, issues):
    """Match stable identities, not positions. Name-only joins are not sufficient for homonyms."""
    reference, labels = {}, []
    for i, sheet in enumerate(rosters):
        label = sheet["label"]
        if label in labels or not label:
            raise ValueError("同一比对中的名单需要不同的有效名称")
        labels.append(label)
        people = {}
        for person in sheet["members"]:
            key = normalized(person.get("id") or "")
            if not key:
                key = normalized(person.get("firm") or "") + "|" + normalized(person.get("name") or "")
                if key.startswith("|") or key.endswith("|"):
                    issues.append(label + " 人员缺稳定编号或机构、姓名")
                    continue
            if key in people:
                issues.append(label + " 同名或同号，须区分人员 " + key)
                continue
            people[key] = person
        if not people:
            issues.append(label + " 缺有效成员")
        if i == 0:
            reference = people
            continue
        for key in sorted(reference.keys() ^ people.keys()):
            issues.append(label + " 与基准存在人员增减 " + key)
        for key in reference.keys() & people.keys():
            for field in ("firm", "name", "role", "languages", "certificate"):
                if field in reference[key] and field in people[key]:
                    a, b = reference[key][field], people[key][field]
                    if field == "languages":
                        a, b = (sorted(normalized(i) for i in (v if isinstance(v, list) else
                                re.split("[,，、/]", str(v)))) for v in (a, b))
                    if normalized(a) != normalized(b):
                        issues.append(f"{label} {key} {field} 取值冲突")
    return {"groups": labels, "baseline_count": len(reference)}


def proof_pages(spec, root, issues):
    path = root / spec["pdf"]
    pages = sources.pdf_texts(path)
    names = [normalized(x) for x in spec["names"]]
    if len(names) != len(set(names)) or not all(names) or not names:
        issues.append("官网留证名单为空、重名或有缺失，请按执业编号复核")
    if not pages or len(pages) != len(names):
        issues.append("登记名单人数与证明页数不符")
    matched = 0
    for i, (name, page) in enumerate(zip(names, pages), 1):
        text = normalized(page)
        if not name or name not in text or any(normalized(s) not in text for s in spec.get("required_text", [])):
            issues.append(f"登记证明第{i}页缺姓名、机构或必要文字，须查看原页")
        elif spec.get("require_url", True) and not re.search(r"https?://[a-z0-9.-]+", text):
            issues.append(f"登记证明第{i}页缺可核网址")
        else:
            matched += 1
    return {"page_count": len(pages), "name_matches": matched, "sha256": sources.sha256(path),
            "scope": "仅核一人一页的文字层，另核证件、原页、有效期和采信要求"}


def portfolio(rule):
    cap = number(rule["cap"])
    points = {k: number(v) for k, v in rule["weights"].items()}
    if not cap or not points or not all(points.values()):
        raise ValueError("分值及上限须大于零")
    candidates = rule["candidates"]
    duplicates = Counter(normalized(row["id"]) for row in candidates)
    contracts = Counter(normalized(row.get("contract_ref") or "") for row in candidates)
    accepted, excluded = [], []
    for item in candidates:
        key, ref = normalized(item["id"]), normalized(item.get("contract_ref") or "")
        why = None
        if not key or not ref:
            why = "缺编号或独立合同标识"
        elif duplicates[key] > 1 or contracts[ref] > 1:
            why = "同一合同或编号重复，先消歧"
        elif item.get("eligible") is not True or not (item.get("basis") or "").strip():
            why = "有效性或证明未确认"
        elif item.get("group") not in points:
            why = "分类未确认"
        elif any(not _proof(item.get("proof", {}).get(p)) for p in rule.get("required_proof", [])):
            why = "证明页不完整"
        elif rule.get("start") or rule.get("end"):
            try:
                d = date.fromisoformat(item["date"])
                if not (date.fromisoformat(rule.get("start", "0001-01-01")) <= d
                        <= date.fromisoformat(rule.get("end", "9999-12-31"))):
                    why = "日期不在窗口内"
            except (TypeError, KeyError, ValueError):
                why = "所需基准日期待核"
        if why:
            excluded.append({"id": item["id"], "reason": why})
        else:
            accepted.append((item["id"], points[item["group"]]))
    accepted.sort(key=lambda x: -x[1])
    ceiling = rule.get("max_count", len(accepted))
    if type(ceiling) is not int or ceiling < 0:
        raise ValueError("提交数量限制须为非负整数")
    eligible = accepted[:ceiling]
    total = sum((v for _, v in eligible), Decimal(0))
    needed, resilient, running = None, None, Decimal(0)
    for i, (_, v) in enumerate(eligible, 1):
        running += v
        if running >= cap and needed is None:
            needed = i
        if running - eligible[0][1] >= cap and resilient is None:
            resilient = i
    return {"considered": [k for k, _ in eligible], "excluded": excluded,
            "above_count_limit": [k for k, _ in accepted[ceiling:]],
            "estimated": str(min(cap, total)), "minimum_for_cap": needed,
            "worst_if_one_rejected": str(min(cap, total - (eligible[0][1] if eligible else 0))),
            "minimum_for_one_loss": resilient, "scope": "同一分组赋分、按项累加封顶，不推定采购人认可"}


def _proof(value):
    return (value is True or (type(value) is int and value > 0) or
            (isinstance(value, list) and bool(value) and all(type(v) is int and v > 0 for v in value)))


def simulate(config, eligible, total=None):
    caps = {k: number(v) for k, v in config["caps"].items()}
    if "price" not in caps or not caps["price"] or sum(caps.values()) != number(config["maximum"]):
        raise ValueError("分项上限之和与总分不符或缺少价格权重")
    seen, results = set(), []
    for scenario in config["scenarios"]:
        label = scenario["label"]
        if not label or label in seen:
            raise ValueError("每个情景须有独立名称")
        seen.add(label)
        scores = {k: number(v) for k, v in scenario["scores"].items()}
        if set(scores) != set(caps) - {"price"} or any(v > caps[k] for k, v in scores.items()):
            raise ValueError("情景分项不全或分值超出上限")
        policy = scenario["method"]
        if policy == "manual":
            price = number(scenario["price"])
        elif policy in ("ratio-step", "ratio-end"):
            quote, base = number(scenario.get("quote", total)), number(scenario["base"])
            if not quote or not base or (total is not None and quote != number(total)):
                raise ValueError("报价必须大于零并与共同事实一致，基准价须为正")
            ratio = min(Decimal(1), base / quote)
            price = money((money(ratio) if policy == "ratio-step" else ratio) * caps["price"])
        else:
            raise ValueError("仅支持明确的基准价比例法或手工价格分")
        if price > caps["price"]:
            raise ValueError("价格分大于上限")
        if not str(scenario.get("basis") or "").strip():
            raise ValueError("情景须注明价格规则、假设和证明采信条件")
        results.append({"label": label, "method": policy, "price": str(price),
                        "conditional_total": None if eligible == "未通过" else str(money(sum(scores.values()) + price)),
                        "basis": scenario["basis"]})
    if not results:
        raise ValueError("缺少评审情景")
    return results


def evaluate(data, root=Path("."), control=None):
    issues = []
    result = {"issues": issues, "scope": "内部条件测算。存在缺口按影响处理，不能替代资格审查或评委意见。"}
    facts = list(data.get("facts", []))
    if control:
        import workbook
        sheet = workbook.read_control(control)
        issues.extend(sheet["issues"])
        facts += sheet["facts"]
        if data.get("as_of"):
            when = date.fromisoformat(data["as_of"])
            for ev in sheet["evidence"]:
                if ev.get("due"):
                    try:
                        if date.fromisoformat(str(ev["due"])[:10]) < when:
                            issues.append(str(ev["id"]) + " 证件或证明已过所选日期")
                    except ValueError:
                        issues.append(str(ev["id"]) + " 期限待核")
    if not any((facts, data.get("rosters"), data.get("directory"), data.get("portfolio"),
                data.get("simulation"), data.get("eligibility"), data.get("limits"), data.get("sums"))):
        raise ValueError("未提供可检查的事项")
    known = compare_facts(data, facts, issues)
    result["fact_count"] = len(known)
    if "rosters" in data:
        result["rosters"] = roster_checks(data["rosters"], issues)
    if "directory" in data:
        result["directory"] = proof_pages(data["directory"], root, issues)
    if "portfolio" in data:
        result["portfolio"] = portfolio(data["portfolio"])
        if result["portfolio"]["excluded"]:
            issues.append("有业绩未纳入估分，详见 excluded")
    eligibility = data.get("eligibility", [])
    state = "通过" if eligibility else "未核"
    for q in eligibility:
        if q.get("status") == "未通过":
            state = "未通过"
        elif q.get("status") != "通过" or not str(q.get("basis") or "").strip():
            if state != "未通过":
                state = "待核"
        else:
            continue
        issues.append(str(q["id"]) + " 资格条件未通过或缺判断依据")
    result["eligibility"] = state
    if "simulation" in data:
        if state != "通过":
            issues.append("资格未核定时只能条件测算，明确不通过时不报综合分")
        result["scenarios"] = simulate(data["simulation"], state, known.get("total", (None,))[0])
    result["status"] = "partial" if issues else "ok"
    return result


def register(sub):
    parser = sub.add_parser("review", help="比较事实及人员、核对证明页、计算有条件的得分和业绩容错")
    parser.add_argument("--data", type=Path)
    parser.add_argument("--control", type=Path)
    parser.set_defaults(handler=lambda a: evaluate(sources.read_json(a.data) if a.data else {},
                                                  a.data.resolve().parent if a.data else Path("."), a.control))
