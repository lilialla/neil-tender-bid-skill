"""Business controls. Eligibility, scoring assumptions and actual evidence stay separate."""
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from hashlib import sha256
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
    return "" if v is None else "".join(unicodedata.normalize("NFKC", str(v)).split()).casefold()


def _basis(value):
    return (isinstance(value, str) and not value.lstrip().startswith("=") and
            normalized(value) not in {"", "-", "/", "待核", "待核实", "待补", "待确认", "未填", "待定", "无"})


def compare_facts(data, facts, issues):
    """A canonical value plus any independent readings of its actual occurrences."""
    seen = {}
    expected = {**data.get("units", {}), **UNITS}
    for row in facts:
        key, v = row["key"], row.get("value")
        if row.get("status") == "已停用":
            continue
        if v is None or (isinstance(v, str) and not v.strip()):
            missing = f"事实 {key} 已确认但缺取值或依据"
            if row.get("status") in ("confirmed", "已确认") and missing not in issues:
                issues.append(missing)
            continue
        origin = row.get("where") or row.get("source") or "未记录"
        if row.get("status") not in ("confirmed", "已确认") or not _basis(row.get("source")):
            issues.append(f"{key} 缺确认或来源，位置 {origin}")
        unit = row.get("unit", "")
        if key in expected:
            if unit != expected[key]:
                issues.append(f"{key} 单位应为{expected[key]}，实际为{unit or '空'}，位置 {origin}")
                continue
            try:
                v = number(v)
                if key == "total" and not v:
                    raise ValueError("报价须为正")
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
        for person in sheet.get("members") or []:
            if not isinstance(person, dict):
                issues.append(label + " 存在空白或无法识别的成员记录")
                continue
            key = normalized(person.get("id") or "")
            if key and (not normalized(person.get("firm")) or not normalized(person.get("name"))):
                issues.append(f"{label} {key} 缺机构或姓名")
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
                if field in reference[key] or field in people[key]:
                    a, b = reference[key].get(field), people[key].get(field)
                    if not a or not b or not normalized(a) or not normalized(b):
                        issues.append(f"{label} 与基准 {key} 的 {field} 缺值")
                        continue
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
    duplicates = Counter(normalized(row.get("id")) for row in candidates)
    contracts = Counter(normalized(row.get("contract_ref") or "") for row in candidates)
    start = date.fromisoformat(rule["start"]) if rule.get("start") else date.min
    end = date.fromisoformat(rule["end"]) if rule.get("end") else date.max
    if start > end:
        raise ValueError("业绩窗口的开始日期晚于结束日期")
    accepted, excluded = [], []
    for item in candidates:
        key, ref = normalized(item.get("id")), normalized(item.get("contract_ref") or "")
        why = None
        if not key or not ref:
            why = "缺编号或独立合同标识"
        elif duplicates[key] > 1 or contracts[ref] > 1:
            why = "同一合同或编号重复，先消歧"
        elif item.get("eligible") is not True or not _basis(item.get("basis")):
            why = "有效性或证明未确认"
        elif item.get("group") not in points:
            why = "分类未确认"
        elif any(not _proof((item.get("proof") or {}).get(p)) for p in rule.get("required_proof", [])):
            why = "证明页不完整"
        elif rule.get("start") or rule.get("end"):
            try:
                d = date.fromisoformat(item["date"])
                if not start <= d <= end:
                    why = "日期不在窗口内"
            except (TypeError, KeyError, ValueError):
                why = "所需基准日期待核"
        if why:
            excluded.append({"id": item.get("id"), "reason": why})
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
        if not isinstance(label, str) or not normalized(label) or normalized(label) in seen:
            raise ValueError("每个情景须有独立名称")
        seen.add(normalized(label))
        scores = {k: number(v) for k, v in scenario["scores"].items()}
        if set(scores) != set(caps) - {"price"} or any(v > caps[k] for k, v in scores.items()):
            raise ValueError("情景分项不全或分值超出上限")
        policy = scenario["method"]
        if policy == "manual":
            price = number(scenario["price"])
        elif policy in ("ratio-step", "ratio-end"):
            if scenario.get("quote", total) is None:
                raise ValueError(f"{label} 情景缺报价，未找到金额一致且已确认的 total")
            quote, base = number(scenario.get("quote", total)), number(scenario["base"])
            if not quote or not base:
                raise ValueError(f"{label} 情景报价与基准价须为正")
            if total is not None and quote != number(total):
                raise ValueError(f"{label} 情景报价 {quote} 与共用事实 total {total} 不同")
            # Multiply first for final-only rounding. A recurring ratio can otherwise
            # move an exact half-cent below its rounding threshold (e.g. 1/48 * 30).
            with localcontext() as ctx:
                ctx.prec = 50
                base_capped = min(base, quote)
                if policy == "ratio-step":
                    price = money(money(base_capped / quote) * caps["price"])
                else:
                    price = money(base_capped * caps["price"] / quote)
        else:
            raise ValueError("仅支持明确的基准价比例法或手工价格分")
        if price > caps["price"]:
            raise ValueError("价格分大于上限")
        if not _basis(scenario.get("basis")):
            raise ValueError("情景须注明价格规则、假设和证明采信条件")
        results.append({"label": label, "method": policy, "price": str(price),
                        "scores": {k: str(v) for k, v in scores.items()},
                        "conditional_total": (str(money(sum(scores.values()) + price))
                                              if eligible in ("通过", "假设通过") else None),
                        "basis": scenario["basis"]})
        if policy != "manual":
            results[-1].update(quote=str(quote), base=str(base))
    if not results:
        raise ValueError("缺少评审情景")
    return results


def _snapshot(path):
    """Use one read for common facts and scoring. _rows replaces formula caches with None."""
    import workbook as w
    raw, parts = w._load(path)
    sheet = w._read(parts)
    sheet["sha256"] = sha256(raw).hexdigest()
    if sheet["format"] != "control":
        return sheet, {}
    paths = w._sheets(parts)
    strings = ([w._strings(i) for i in w._xml(parts, "xl/sharedStrings.xml")]
               if "xl/sharedStrings.xml" in parts else [])
    # Match C10's input range even if a user has moved the total to a different row.
    locations = {w._text(row.get("B")): n for n, row in w._rows(parts, paths["共用事实"], strings).items()
                 if n >= 8}
    for f in sheet["facts"]:
        row = locations.get(f["key"])
        if row:
            f["where"] = f"共用事实!D{row}"
        if f["key"] == "total":
            f["excel_usable"] = bool(row and row <= w.LIMIT and f["status"] == "已确认"
                                     and type(f["value"]) in (int, float))
    rows = w._rows(parts, paths["模拟评审"], strings)
    return sheet, {f"{col}{n}": v for n, row in rows.items() for col, v in row.items()}


def _eligibility(rows, issues):
    states = []
    for q in rows:
        label = q.get("id") or "未编号"
        status = q.get("status")
        if status == "未通过":
            issues.append(f"{label} 资格未通过，不报综合分")
        elif status not in ("通过", "假设通过") or not _basis(q.get("basis")) or not normalized(q.get("id")):
            issues.append(f"{label} 资格待核或缺判断依据，不报综合分")
            status = "待核"
        elif status == "假设通过":
            issues.append(f"{label} 仅假设资格通过，综合分以该假设为条件")
        states.append(status)
    return next((s for s in ("未通过", "待核", "假设通过", "通过") if s in states), "未核")


def _confirmed_quote(facts):
    quotes = set()
    for f in facts:
        if f["key"] != "total" or f.get("status") == "已停用" or f.get("value") in ("", None):
            continue
        if (f.get("status") not in ("已确认", "confirmed") or not _basis(f.get("source"))
                or f.get("unit") != "元" or not f.get("excel_usable", True)):
            return None
        try:
            v = number(f["value"])
        except ValueError:
            return None
        if not v or money(v) != v:
            return None
        quotes.add(v)
    return quotes.pop() if len(quotes) == 1 else None


def _control_inputs(cells, issues):
    """Ignore the untouched template's 常规 / 待核 defaults and unused columns."""
    def get(ref):
        return cells.get(ref, "")

    if get("C11") not in ("", "适用", "不适用"):
        issues.append("模拟评审!C11 分摊选择无效或含公式")
    rows = [n for n in range(18, 30) if any(get(f"{c}{n}") != "" for c in "BCDEF")]
    active = rows or any(get(r) != "" for r in ("H5", "C6", "F6", "D16", "E16", "F16", "D17", "E17", "F17"))
    if not active and get("F5") in ("", "待核", "未核") and not get("H6"):
        return None
    meta = {"selected": get("C5"), "eligibility": get("F5"), "basis": get("H6"),
            "rule": get("H5"), "rounding": get("C6"),
            "notes": {f"I{n}": get(f"I{n}") for n in range(16, 30) if get(f"I{n}")}}
    if not active:
        return meta
    meta["scenarios"] = []
    labels = ("保守", "常规", "充分")
    if ([get(c + "15") for c in "BCDEF"] != ["项目", "满分", *labels] or
            get("B16") != "评标基准价（元）" or get("B17") != "手填价格分"):
        issues.append("模拟评审第15至17行表头或列序与底版不符，未测算")
        return meta
    if get("C5") not in labels:
        issues.append("模拟评审!C5 未选择有效情景")
    if not _basis(get("H6")):
        issues.append("模拟评审!H6 缺采购依据或含公式")
    if get("H5") == "手填价格分":
        method, price_row = "manual", 17
    elif get("H5") == "基准价比例":
        method = {"中间保留两位": "ratio-step", "仅结果两位": "ratio-end"}.get(get("C6"))
        price_row = 16
        if not method:
            issues.append("模拟评审!C6 比例舍入方式未确认")
    else:
        issues.append("模拟评审!H5 价格规则未确认")
        return meta
    if not rows:
        issues.append("模拟评审第18至29行缺非价格项")
    if not rows or not method or get("C5") not in labels or not _basis(get("H6")):
        return meta

    def score(ref, *, positive=False, cap=None):
        value = get(ref)
        if type(value) not in (int, float):
            raise ValueError(f"模拟评审!{ref} 请填数值，空白、公式、错误值或文本不能代入")
        try:
            v = number(value)
        except ValueError as error:
            raise ValueError(f"模拟评审!{ref} {error}") from None
        if (positive and not v) or (cap is not None and v > cap):
            raise ValueError(f"模拟评审!{ref} " + ("须为正数" if not v else f"超过满分 {cap}"))
        return str(v)

    try:
        caps = {"price": score("F6", positive=True)}
        names = {}
        for n in rows:
            name = get(f"B{n}")
            if not isinstance(name, str) or not normalized(name) or normalized(name) in map(normalized, caps):
                raise ValueError(f"模拟评审!B{n} 分项名称缺失或重复")
            names[n] = name.strip()
            caps[names[n]] = score(f"C{n}")
    except ValueError as error:
        issues.append(str(error))
        return meta
    meta.update(caps=caps, maximum=str(sum(map(number, caps.values()))))
    for col, label in zip("DEF", labels):
        if label != meta["selected"] and all(get(f"{col}{i}") == "" for i in (price_row, *rows)):
            continue
        try:
            price = ({"price": score(col + "17", cap=number(caps["price"]))} if method == "manual"
                     else {"base": score(col + "16", positive=True)})
            scores = {name: score(f"{col}{n}", cap=number(caps[name])) for n, name in names.items()}
            meta["scenarios"].append({"label": label, "method": method, "basis": meta["basis"],
                                      "scores": scores, **price})
        except ValueError as error:
            issues.append(f"{label} {error}")
    return meta


def _compare_simulations(meta, config, scenarios, issues):
    def values(d):
        return {k: number(v) for k, v in d.items()}

    excel = {x["label"]: x for x in meta["scenarios"]}
    other = {x["label"]: x for x in scenarios}
    if excel.keys() != other.keys():
        issues.append("模拟评审与 JSON 情景不同，分别为 " + "、".join(excel) + " / " + "、".join(other))
    if values(meta.get("caps", {})) != values(config["caps"]):
        issues.append("模拟评审与 JSON 分项名称或满分不同")
    for label in excel:
        if label not in other:
            continue
        a, b = excel[label], other[label]
        different = []
        for key, title in (("method", "算法"), ("base", "基准价"), ("quote", "报价"),
                           ("price", "价格分"), ("scores", "非价格分"), ("basis", "依据")):
            x, y = a.get(key), b.get(key)
            if key == "scores":
                x, y = values(x), values(y)
            elif key in ("base", "quote", "price") and None not in (x, y):
                x, y = number(x), number(y)
            if x != y:
                different.append(title)
        if different:
            issues.append(f"模拟评审与 JSON 的{label}情景不同，核对" + "、".join(different))


def evaluate(data, root=Path("."), control=None):
    issues = []
    result = {"issues": issues, "scope": "仅按录入依据作内部测算。资格选择不代表真实批准、采购人认可或评委打分。"}
    facts = [dict(f, where="JSON " + str(f.get("where") or f.get("source") or "未记录"))
             for f in data.get("facts", [])]
    meta = None
    if control:
        sheet, cells = _snapshot(control)
        result["control_sha256"] = sheet["sha256"]
        issues.extend(sheet["issues"])
        facts += sheet["facts"]
        meta = _control_inputs(cells, issues)
        if cells.get("C11") == "适用" and not any(
                f["key"] in ("share_lead", "share_member") and f["value"] not in ("", None)
                and f["status"] != "已停用" for f in sheet["facts"]):
            issues.append("模拟评审!C11 选择适用分摊，共用事实缺双方分摊金额")
        if data.get("as_of"):
            when = date.fromisoformat(data["as_of"])
            result["as_of"] = when.isoformat()
            dated = [ev for ev in sheet["evidence"] if ev.get("due")]
            result["dated_evidence"] = len(dated)
            for ev in dated:
                try:
                    if datetime.fromisoformat(str(ev["due"])).date() < when:
                        issues.append(f"{ev['id']} 证件或证明已过所选日期 {when}")
                except ValueError:
                    issues.append(str(ev["id"]) + " 期限待核")
        elif any(ev.get("due") for ev in sheet["evidence"]):
            result["scope"] += "未指定 as_of，未核对证据有效期。"
    result["fact_count"] = len(compare_facts(data, facts, issues))
    if not any((result["fact_count"], meta, data.get("rosters"), data.get("directory"), data.get("portfolio"),
                data.get("simulation"), data.get("eligibility"), data.get("limits"), data.get("sums"),
                result.get("dated_evidence"), issues)):
        if not control and not facts:
            raise ValueError("未提供可检查的事项")
        issues.append("未填写可核对的事实或评审事项")
    if "rosters" in data:
        result["rosters"] = roster_checks(data["rosters"], issues)
    if "directory" in data:
        result["directory"] = proof_pages(data["directory"], root, issues)
    if "portfolio" in data:
        result["portfolio"] = portfolio(data["portfolio"])
        if result["portfolio"]["excluded"]:
            issues.append("有业绩未纳入估分，详见 excluded")
    eligibility = list(data.get("eligibility", []))
    if meta:
        result["control_review"] = meta
        if eligibility:
            json_state = _eligibility(eligibility, [])
            if json_state != meta["eligibility"]:
                issues.append(f"模拟评审与 JSON 资格不同，分别为 {meta['eligibility']} / {json_state}")
        eligibility.append({"id": "模拟评审!F5", "status": meta["eligibility"], "basis": meta["basis"]})
    state = result["eligibility"] = _eligibility(eligibility, issues)
    if meta and "scenarios" in meta:
        if meta["scenarios"]:
            total = _confirmed_quote(sheet["facts"])
            if meta["rule"] == "基准价比例" and total is None:
                issues.append("模拟评审比例法需共用事实 total 为已确认、有依据的正数金额，单位元，最多两位小数")
                meta["scenarios"] = []
            else:
                if meta["rule"] == "基准价比例":
                    quote = next(f for f in sheet["facts"] if f["key"] == "total")
                    meta.update(quote_basis=quote["source"], quote_cell=quote["where"])
                meta["scenarios"] = simulate(meta, state, total)
        if "simulation" not in data:
            result["scenarios"] = meta.pop("scenarios")
    if "simulation" in data:
        if state == "未核":
            issues.append("未提供资格条件，不报综合分")
        total = _confirmed_quote(facts)
        # A JSON scenario may supply its own hypothetical quote only where no
        # inconsistent or pending common quotation has been recorded.
        blocked = total is None and any(f["key"] == "total" and f.get("status") != "已停用"
                                       and (f.get("value") not in ("", None) or f.get("status")) for f in facts)
        try:
            result["scenarios"] = simulate(data["simulation"], state, total)
        except (ValueError, KeyError, TypeError) as error:
            if not meta and not blocked:
                raise
            issues.append(f"JSON 情景无法复算，核对输入及共用事实 {error}")
            result["scenarios"] = []
        else:
            if blocked:
                for scenario in result["scenarios"]:
                    if scenario["method"] != "manual":
                        scenario["conditional_total"] = None
                        issues.append(f"{scenario['label']} 共用报价待核，JSON 情景报价仅供试算价格分")
            if meta and "scenarios" in meta:
                _compare_simulations(meta, data["simulation"], result["scenarios"], issues)
    result["status"] = "partial" if issues else "ok"
    return result


def register(sub):
    parser = sub.add_parser("review", help="复算控制表评审情景，比较事实及人员、核对证明页和业绩容错")
    parser.add_argument("--data", type=Path, help="按需补充核查数据或独立估分的 JSON")
    parser.add_argument("--control", type=Path, help="只读控制表，按模拟评审输入格复算已填情景")
    parser.set_defaults(handler=lambda a: evaluate(sources.read_json(a.data) if a.data else {},
                                                  a.data.resolve().parent if a.data else Path("."), a.control))
