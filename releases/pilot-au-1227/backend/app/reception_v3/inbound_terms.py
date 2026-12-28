"""Restrict a shared fare to the service and published dates reviewed for this edition."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta

from app.reception_v3.seasonal_quotes import validate_availability


def reference_calendar(scope, original, fare):
    # A binding can narrow a parent. It never creates a date, service or price.
    if not original or not scope or scope["base_price_cny"] != fare.get("base_price_cny"):
        raise ValueError("market_rate_basis_mismatch")
    year = scope["year"]
    if year not in original["years"] or not scope["listed"]:
        raise ValueError("market_rate_year_mismatch")
    days = [date.fromisoformat(f"{year}-{day}") for day in scope["listed"]]
    if days != sorted(set(days)):
        raise ValueError("market_date_conflict")
    for day, raw in zip(days, scope["listed"], strict=True):
        if day.weekday() not in original["weekdays"] or not any(a <= raw <= b for a, b in original["ranges"]):
            raise ValueError("market_date_not_in_parent")
    policy = {
        "years": [year], "ranges": [[day, day] for day in scope["listed"]],
        "weekdays": deepcopy(original["weekdays"]),
        "minimum_notice_days": max(scope["minimum_notice_days"], original["minimum_notice_days"]),
        "source_ref": scope["source_ref"],
    }
    validate_availability(policy)
    return policy


def project_terms(spec, item, parent):
    scope = item.get("fare_scope")
    if not scope or not spec.get("party_pricing_enabled"):
        return
    calendar = reference_calendar(scope, parent.get("departure_availability"), spec["party_pricing"])
    spec["departure_availability"] = calendar
    spec["rate_service"] = scope["service"]
    spec["guidance"] += (
        "仅以下已列日期可作中文导游参考报价，其他日期另核，不表示售罄。"
        f"{scope['year']} 年 " + "、".join(scope["listed"]) + "。"
    )


def school_periods(spec, summary):
    """Place every listed start and itinerary end next to the calculated school margins."""
    policy = spec["departure_availability"]
    year, = policy["years"]
    length = spec["itinerary_days"]
    windows = []
    for start, end in policy["ranges"]:
        if start != end:
            raise ValueError("expected_listed_market_date")
        first = date.fromisoformat(f"{year}-{start}")
        last = first + timedelta(days=length - 1)
        windows.append(f"{first:%m/%d}→{last:%m/%d}")
    heading = f"{year} 华语{length}日，已列出发日→行程末日（不含航班） " + "、".join(windows)
    return {**summary, "text": heading + "。\n" + summary["text"]}


def page_catalog(context):
    """Pre-read a small published comparison set, without selecting either product.

    This is a projection of the same localized skills, not a tool result for any
    requested day. An edition with assets, extra scripts or different calendars
    uses the full registry path instead.
    """
    from app.reception_v3 import au_fare_card, markets, seasonal_quotes

    bundle = context["skills"]
    market = bundle.get("market") or {}
    routes = bundle["routes"]
    if (context.get("event") != "customer_message" or not context.get("now")
            or market.get("id") != "au_page" or routes.keys() != au_fare_card.ROUTES.keys()
            or not (terms := au_fare_card.approved_terms(bundle))):
        return None
    today = seasonal_quotes._calendar_day(bundle, context["now"])
    edition = markets.for_market(market["id"])
    products = {}
    for key, spec in routes.items():
        policy = spec["departure_availability"]
        year, = policy["years"]
        if (any(a != b for a, b in policy["ranges"])
                or any(not s.get("quote_group_type") for s in spec["scripts"])
                or set(spec["groups"]) != {"overview", "highlights"}
                or any(g["assets"] for g in spec["groups"].values())):
            return None
        days = [date.fromisoformat(f"{year}-{a}") for a, _ in policy["ranges"]]
        listed = seasonal_quotes._available_departures(spec, days, today)
        if not listed or len(listed) != len(days):
            # Do not reinterpret past or short-notice dates as newly approved.
            return None
        item = edition["products"][key]
        facts = [f["text"] for f in spec["facts"]]
        if facts[:2] != list(item[market["locale"]][1:3]):
            return None
        products[key] = {
            "days": spec["itinerary_days"],
            "facts": facts,
            # The page defaults to English. Supply the actual published place
            # names even when the first customer's writing system is different.
            "other_languages": {lang: item[lang][1:3] for lang in markets.LOCALES if lang != market["locale"]},
        }
    # Reuse the send-time product scope. A known mismatch may narrow the
    # offers; it must never select an alternative product or suppress advice.
    from app.reception_v3.route_choice import _title_conflicts
    mismatch = _title_conflicts(context, routes, None, None)
    return dict(products=products, fare_routes=[k for k in products if k not in mismatch],
                listed_arrivals=listed, guide=spec["rate_service"],
                shared_card=dict(first=au_fare_card.INTRO[market["locale"]],
                                 coverage=terms["coverage"], solo=terms["shared"]["solo"]))


def page_reply(task, catalog):
    """A single delivery view. Keep checks, tools and saved customer state unchanged."""
    # Prices, campaign internals and the old lower-price protection are still
    # checked by the original calculator and the send-time validation.
    evidence = {}
    for key, table in task.get("pricing_evidence", {}).items():
        if key not in catalog["fare_routes"]:
            evidence[key] = {"status": "different_product"}
            continue
        # Both the initial tariff and a checked departure use this wire format.
        # Never reintroduce the legacy action IDs after a tool call.
        if "per_person_prices" not in table or not (table.get("departure_scope") or table.get("checked_scope")):
            evidence[key] = table
            continue
        # Keep current effective rates visible for the advisor. The customer
        # sees prices only through the calculator. A missing party tier in one
        # service must not silently fall through to another service's rate.
        entry = {k: v for k, v in table.items() if k not in (
            "source_ref", "base_price_cny", "departure_scope", "per_person_prices", "usage",
            "reference_script_id", "delivery")}
        if (entry.get("party_terms") or {}).get("reference_scripts"):
            entry["party_terms"] = {k: v for k, v in entry["party_terms"].items() if k != "reference_scripts"}
        rates = {}
        for row in table["per_person_prices"]:
            rates.setdefault(row["group_type"], {})[str(row["party_size"])] = row["price_cny"]
        entry["per_person_cny_by_party_size"] = rates
        protected = [[row["group_type"], row["party_size"]] for row in table["per_person_prices"]
                     if row.get("honors_prior_lower_quote")]
        if protected:
            entry["honors_prior_lower_quote"] = protected
        evidence[key] = entry
    task["pricing_evidence"] = evidence
    task["quote_delivery"] = (
        "fare.sizes 填客户询价人数，按所问团型和人数匹配 per_person_cny_by_party_size。未给人数时 basis=reference，sizes=[]。"
        "指定团型没有对应档位时也用 fare，系统按实际询价条件返回缺价说明和已公布的费用范围。"
        "团费仅限已列日期中文导游团，外币和其他服务另核。"
        "试算不改变客户选择。"
    )
    if not catalog["fare_routes"]:
        task["quote_delivery"] = "本次所问产品没有对应价表，用 answer 简答待核部分。其他产品的价格不适用。"
    response = {"calendar": "listed_arrivals 是两条桃花线共用的已列林芝抵达日。成团、余位、办件另核。"}
    if catalog["fare_routes"]:
        response["price_card"] = "shared_card 已覆盖是否要自己凑团、含和不含。fare 本身就是给客户的答复。"
    task["conversation_focus"]["response"] = response


def current_request(task, context, *, catalog=None):
    """Present previous pricing terms separately from the latest customer statement.

    Calculators have already been given the saved profile. This projection
    changes neither the source messages nor the conditions used for revalidation.
    """
    from app.reception_v3.contact_policy import fresh_questions

    if context.get("event") != "customer_message":
        return
    visible = {m.get("id"): m["content"] for m in context.get("messages", [])
               if m.get("direction") == "incoming" and m.get("content") and not m.get("private")
               and m.get("status") not in ("deleted", "withdrawn", "cancelled", "failed")}
    active = [{"id": m["id"], "text": m["content"]} for m in fresh_questions(context)
              if m.get("id") and m.get("content") and m["content"] == visible.get(m["id"])]
    if not active:
        return
    focus = {"current_questions": active}
    profile = task["profile"]
    selected = context.get("route_variant") or profile.get("discussion_route")
    spec = context["skills"]["routes"].get(selected, {})
    if (spec.get("rate_service") == "chinese_guide"
            and profile.get("group_type") in ("shared", "private") and not profile.get("group_type_evidence")):
        focus["prior_pricing"] = {"group_type": profile.pop("group_type"),
                                  "usage": "上次核价条件。团型、导游语言、聊天语言各自独立，选择看客户最新原话。"}
    task["conversation_focus"] = focus
    if catalog:
        # Short corrections need the customer's own previous sentence. An
        # agent's interpretation in between is not evidence of a new choice.
        selected_ids = {q['id'] for q in active}
        from app.reception_v3.consultation import customer_input
        previous = next(((m['id'], m['content']) for m in reversed(context.get('messages') or [])
                         if m.get('id') in visible and m['id'] not in selected_ids and customer_input(m)), None)
        if previous and len(previous[1]) <= 160:
            focus['previous_customer'] = {'id': previous[0], 'text': previous[1],
                                          'use': '接续上句的更正保留原意，含否定和限定。歧义只问关键一点。'}
        if previous_locale := profile.pop('reply_locale', None):
            focus['previous_reply_locale'] = previous_locale
            focus['language'] = '按客户本人最新用语及繁简体填 profile.reply_locale，广告按钮不固定后续语言。'
        page_reply(task, catalog)


def reference_party(spec, count, group):
    """The tariff, not capacity or a calendar match, supplies eligible group types."""
    if (spec.get("rate_service") != "chinese_guide" or type(count) is not int or count < 1
            or group not in ("undecided", "shared", "private")):
        return None
    options = {s["quote_group_type"]: s["id"] for s in spec.get("scripts", ())
               if s.get("status") == "active" and s.get("price_cny")
               and s.get("quote_group_type") in {"shared", "private"}
               and s["party_size_min"] <= count <= s["party_size_max"]
               and group in {"undecided", s["quote_group_type"]}}
    return dict(party_size=count, requested_group=group, reference_scripts=options,
                formation_confirmed=False, inventory_confirmed=False)


def shared_fare_terms(spec):
    """Keep the common coverage once. Only the scoped tariff owns amounts and IDs."""
    policy = spec.get("party_pricing") or {}
    if not spec.get("shared_notice") or spec.get("rate_service") != "chinese_guide":
        return None
    bodies = []
    for kind in ("shared", "private"):
        template = policy.get(kind + "_template") or ""
        if "{amount}" not in template:
            return None
        terms = template.split("{amount}", 1)[1].partition("\n")[2]
        if not terms:
            return None
        bodies.append(terms)
    if bodies[0] != bodies[1]:
        return None
    return dict(coverage=bodies[0], shared=spec["shared_notice"])


def requested_fare(check, spec):
    """Return only the exact party terms of this lookup, never the saved party."""
    if not check or not spec.get("shared_notice") or not spec.get("party_pricing_enabled"):
        return None
    result = check.get("result") or {}
    if (result.get("status") != "not_seasonal" or not result.get("availability_checked")
            or not result.get("departure_examples") or check.get("group_type") not in ("shared", "private", "undecided")):
        return None
    terms = reference_party(spec, check.get("party_size"), check["group_type"])
    return terms if terms and result.get("party_terms") == terms else None


def fare_selection(table, check, terms, window):
    """Keep the customer record outside the set of executable price references."""
    references = set(terms["reference_scripts"].values())
    view = {"source_ref": table["source_ref"], "departure_examples": window["departure_examples"]}
    view["party_terms"] = terms
    view["checked_scope"] = {k: check[k] for k in ("route", "start", "end", "party_size", "group_type")}
    view["per_person_prices"] = [row for row in table.get("per_person_prices", []) if row["script_id"] in references]
    if not references:
        view.update(status="unpriced_party", usage="本次询价组合没有对应价档。先说明费用待核，其他方案单独查。")
    else:
        view["usage"] = "本次询价的中文导游参考价，仅适用于已列团期。试算不改变原选择。"
    return view


def missing_rate(locale, size, group, *, inquiry=False):
    """Describe a missing tariff, without implying a reservation or a transfer."""
    if group not in ("shared", "private") or type(size) is not int or size < 1:
        return ""
    names = {
        "en": ("shared tour", "private tour"),
        "zh-Hans": ("拼团", "包团"),
        "zh-Hant": ("併團", "包團"),
    }
    if locale not in names:
        return ""
    name = names[locale][group == "private"]
    if inquiry:
        return {
            "en": f"The {name} rate for {size} {'traveller' if size == 1 else 'travellers'} needs a separate quote.",
            "zh-Hans": f"{size} 人{name}没有公布价，费用需要单独核实。",
            "zh-Hant": f"{size} 人{name}沒有公布價，費用需要另外確認。",
        }[locale]
    return {
        "en": f"There’s no published {name} rate for {size} {'traveller' if size == 1 else 'travellers'} on this itinerary. "
              "The exact price needs a separate check. This enquiry doesn’t change your current plans.",
        "zh-Hans": f"这条线路目前没有公布 {size} 人{name}的价格，具体费用需要单独核实。这次询价不会变更您原来的安排。",
        "zh-Hant": f"這條行程目前沒有公布 {size} 人{name}的報價，實際團費需要另外確認。這次詢價不會更動您原本的安排。",
    }[locale]


def departure_contract(tool):
    """The traveler calendar is a duration check, not an inventory or private departure calendar."""
    tool["description"] = (
        "按客户提出的出发日或出发月份查已列的中文导游参考团期。start、end 均为出发日边界，"
        "问整月传整月，往返假期另核交通。ask_date 列候选，check_required 仅待核，unavailable 超出本季。"
        "not_seasonal 表示日期在表内，有 party_terms 时按 reference_scripts 对应人数和团型取参考价。"
        "成团、名额和办件另核，包团也只适用已列日。"
    )
    tool["parameters"]["properties"]["party_size"]["description"] = (
        "本方案的确切询价人数，可试算，未确定或仅有人数范围时省略。"
    )


def quote_note(spec, selections):
    """One scoped footer for an individual card or any comparison containing a shared option."""
    notice = spec.get("shared_notice")
    if not notice:
        return ""
    shared = [s for s in selections if s["quote_group_type"] == "shared"]
    if not shared:
        return ""
    solo = any(s["party_size_min"] == 1 for s in shared)
    return "\n" + notice["formation"] + (" " + notice["solo"] if solo else "")


def label_quotes(spec):
    """The amount is computed by the parent tariff. Its promise belongs to this edition."""
    if not spec.get("shared_notice"):
        return
    for script in spec["scripts"]:
        if not script.get("quote_group_type"):
            continue
        group = "拼团" if script["quote_group_type"] == "shared" else "独团"
        script["name"] = f"{script['party_size_min']}位{group}参考团费"
        script["usage_note"] = "按本次询价人数和团型提供已列出发日的人均参考价。成团和余位另核。"
        script["answer_text"] += quote_note(spec, [script])


def terms(item, locale, body):
    """Keep scope, inclusions, exclusions and the actual amount on the same card."""
    if not (scope := item.get("fare_scope")):
        return body
    amount, exclusions = body.split("\n", 1)
    if locale == "en":
        amount += " (indicative)"
    return "\n".join([amount, scope["terms"][locale], exclusions])


def party_basis(text, count, locale):
    """A single card must carry its own calculation basis when forwarded."""
    if type(count) is not int or count < 1:
        return text
    title, separator, rate = text.partition("\n")
    if not separator:
        return text
    basis = {
        "en": f"Based on {count} " + ("traveller" if count == 1 else "travellers") + " · ",
        "zh-Hans": f"按 {count} 位测算 · ",
        "zh-Hant": f"按 {count} 位試算 · ",
    }[locale]
    return title + separator + basis + rate
