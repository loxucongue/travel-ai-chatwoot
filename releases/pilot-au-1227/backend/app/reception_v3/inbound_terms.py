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


def current_request(task, context):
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
