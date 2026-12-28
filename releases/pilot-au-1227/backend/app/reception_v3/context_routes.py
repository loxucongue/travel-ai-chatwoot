"""Small, read-only views of the current catalog and route-specific history."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.reception_v3.contact_policy import DELIVERED
from app.reception_v3.route_choice import rejects_current_route


CHECKS = "_route_checks"
CHECK_FIELDS = ("_departure_check", "_offered_departure_check")


def _routes(context):
    return (context.get("skills") or {}).get("routes", {})


def _known(context):
    routes = _routes(context)
    profile = context.get("profile") or {}
    offer = profile.get("_route_offer") or {}

    def enabled(route):
        return route if isinstance(route, str) and route in routes else ""

    current = enabled(context.get("route_variant"))
    accepted = offer.get("route") if offer.get("status") == "accepted" else offer.get("prior_selection")
    # Intake, a replacement presentation and a customer's selection may all
    # use route_variant. Only the latter has acceptance evidence.
    selected = current if current == accepted and not rejects_current_route(current, profile) else ""
    pending = enabled(offer.get("route")) if offer.get("status") == "offered" else ""
    discussion = enabled(profile.get("discussion_route")) or pending
    if (
        offer.get("status") == "rejected"
        and offer.get("route") == discussion
        or rejects_current_route(discussion, profile)
    ):
        discussion = ""
    return current, selected, discussion


def catalog_inquiry(context):
    """A single public product card can identify a topic, never a booking or choice."""
    from app.reception_v3.consultation import product_title_only, source
    from app.reception_v3.route_choice import advertisement_route

    if context.get("event") != "customer_message" or context.get("route_understanding"):
        return ""
    routes = _routes(context)
    pending = context.get("buffered_questions") or []
    if not pending or not routes or context["skills"].get("market") or not all(r.get("name") for r in routes.values()):
        return ""
    profile = context.get("profile") or {}
    offer = profile.get("_route_offer") or {}
    topics = set()
    for item in pending:
        message = source(context.get("messages", []), item.get("id"), "incoming")
        if not message or item.get("private") or message.get("attachments") or item.get("attachments"):
            return ""
        text = message.get("content") or ""
        if not product_title_only(text, routes):
            return ""
        topic = advertisement_route(text, routes, include_campaigns=True)
        if not topic or rejects_current_route(topic, profile) or (
            offer.get("status") == "rejected" and offer.get("route") == topic
        ):
            return ""
        topics.add(topic)
    return next(iter(topics)) if len(topics) == 1 else ""


def preload_routes(context, understanding, market, *, inquiry=None):
    """At most two distinct full skills. The rest are still available via load_skill."""
    routes = _routes(context)
    intent = understanding.get("intent")
    selected = understanding.get("selected_route")
    if intent == "select" and selected in routes:
        return [selected]
    current, _, discussion = _known(context)
    if not understanding and not market:
        topic = catalog_inquiry(context) if inquiry is None else inquiry
        if topic and topic != (current or discussion):
            # Only the newly requested material is necessary for a single
            # product card. The committed choice remains in compact_route_state.
            return [topic]
    focus = []
    if intent in ("inquire", "compare"):
        focus = [r for r in understanding.get("discussed_routes", []) if r in routes]
        if intent == "compare" and market and len(routes) <= 2:
            focus.extend(routes)
    if not focus or intent == "compare":
        focus.extend(r for r in (current, discussion) if r)
    return list(dict.fromkeys(focus))[:2]


def _today(now):
    try:
        return datetime.fromisoformat(now).astimezone(ZoneInfo("Asia/Taipei")).date()
    except (TypeError, ValueError):
        return None


def _window(item, today):
    """Only past query inputs, never cached inventory, quote amounts or customer facts."""
    try:
        start = date.fromisoformat(item.get("start"))
        end = date.fromisoformat(item.get("end"))
    except (TypeError, ValueError):
        return None
    if not today or not today <= start <= end or (end - start).days > 366:
        return None
    window = {"start": start.isoformat(), "end": end.isoformat()}
    if item.get("origin") in ("query", "customer"):
        window["origin"] = item["origin"]
    count = item.get("party_size")
    if type(count) is int and count > 0:
        window["party_size"] = count
    if item.get("group_type") in ("shared", "private", "undecided"):
        window["group_type"] = item["group_type"]
    return window


def _checks(context, updates=None):
    # The projected market catalogs have no departure tool. In particular a
    # matching product ID does not carry Taiwan's departure terms overseas.
    routes = _routes(context)
    today = _today(context.get("now"))
    if not today or (context.get("skills") or {}).get("market"):
        return {}
    profile = context.get("profile") or {}
    calendars = {
        route: spec["version"]
        for route, spec in routes.items()
        if spec.get("version") and (spec.get("departure_availability") or spec.get("seasonal_pricing"))
    }
    saved = {}
    records = profile.get(CHECKS)
    if isinstance(records, dict):
        for route, item in records.items():
            if (
                route not in calendars
                or not isinstance(item, dict)
                or item.get("version") != calendars[route]
            ):
                continue
            window = _window(item, today)
            if window:
                saved[route] = {**window, "version": calendars[route], "checked_at": item.get("checked_at")}
    # Migrate the two existing slots once, without inventing a check time.
    sources = [(profile, None)] if CHECKS not in profile else []
    if updates:
        sources.append((updates, context.get("now")))
    for source, checked_at in sources:
        for field in CHECK_FIELDS:
            check = source.get(field)
            if not isinstance(check, dict):
                continue
            route = check.get("route")
            result = check.get("result")
            if (
                not isinstance(route, str)
                or route not in calendars
                or not isinstance(result, dict)
                or not result.get("status")
                or result.get("route_variant", route) != route
            ):
                continue
            window = _window(check, today)
            if (window and window.get("origin") == "query"
                    and saved.get(route, {}).get("origin") == "customer"):
                # Looking up an alternative cannot replace the customer's window.
                continue
            if window:
                saved[route] = {**window, "version": calendars[route], "checked_at": checked_at}
            else:
                saved.pop(route, None)
    return saved


def remember_checks(memory, context, checks):
    """Archive only the program's two departure-check slots, before a switch clears them."""
    saved = _checks(context, checks)
    if saved or CHECKS in memory:
        memory[CHECKS] = saved


def conversation_gap(context):
    """Time between customer turns, excluding this turn's buffered messages."""
    if context.get("event") != "customer_message":
        return {}
    pending = [m for m in context.get("buffered_questions", []) if not m.get("private")]
    if not pending or not pending[0].get("id"):
        return {}
    previous = None
    for m in context.get("messages", []):
        if m.get("direction") != "incoming" or m.get("private"):
            continue
        if m.get("id") == pending[0]["id"]:
            try:
                start = datetime.fromisoformat(previous)
                end = datetime.fromisoformat(m.get("created_at"))
                seconds = int((end - start).total_seconds())
            except (TypeError, ValueError):
                return {}
            if seconds < 0 or not start.tzinfo or not end.tzinfo:
                return {}
            return {"seconds_since_previous_customer_turn": seconds}
        previous = m.get("created_at")
    return {}


def _delivered(context, focus, today):
    """Keep a reference to the latest verified quote per product, without its text."""
    offers = {}
    invalidated = set()
    presented = ""
    market = context["skills"].get("market")
    state = context.get("state") or {}
    active = state.get("introduction_route")
    for message in reversed(context.get("messages", [])):
        if (
            message.get("direction") != "outgoing"
            or message.get("private")
            or message.get("status") not in DELIVERED
            or not message.get("id")
        ):
            continue
        reference = message.get("reference_introduction_route") or message.get("overview_route")
        if not presented and not market and reference in focus:
            presented = reference
        if (
            not presented
            and active in focus
            and message.get("introduction_content")
            and state.get("delivery_plan_id")
            and message.get("plan_id") == state["delivery_plan_id"]
        ):
            presented = active
        if message.get("quote_template") and message.get("party_quote"):
            from app.reception_v3.party_quotes import delivered_markers, still_applicable

            markers = delivered_markers(message, context)
            raw = message["party_quote"]
            if not markers and isinstance(raw, dict) and "shared_card" in raw:
                # A changed pair cannot restore either side of an older quote.
                from app.reception_v3.au_fare_card import ROUTES
                if "pair" in raw:
                    invalidated.update(ROUTES)
                elif isinstance(raw.get("route"), str):
                    invalidated.add(raw["route"])
            for marker in markers:
                if (marker.get("route") not in focus or marker["route"] in offers
                        or marker["route"] in invalidated):
                    continue
                if still_applicable(
                    marker, context["skills"], context.get("route_variant", ""), context.get("profile") or {}
                ):
                    offers[marker["route"]] = {
                        "message_id": message["id"],
                        "party_size": marker["party_size"],
                        "group_type": marker["group_type"],
                        "comparison": bool(marker["options"]),
                    }
        offer = message.get("quote_offer") or {}
        route = offer.get("route_variant") if isinstance(offer, dict) else None
        if not market and today and route in focus and route not in offers:
            try:
                first = date.fromisoformat(offer.get("first_quoted_on"))
                last = date.fromisoformat(offer.get("valid_until"))
            except (TypeError, ValueError):
                continue
            if first <= today <= last:
                offers[route] = {"message_id": message["id"], "valid_until": last.isoformat()}
    if not presented and active in focus and active in state.get("completed_introductions", []):
        presented = active
    return presented, offers


def _latest_quote(context):
    """A single product on the last delivered tariff is a topic, not consent."""
    from app.reception_v3.party_quotes import reference_valid, seasonal_applicable, seasonal_context

    if (context.get('event') != 'customer_message' or not context.get('now')
            or context.get('route_understanding') or context['skills'].get('market')):
        return {}
    profile = context.get('profile') or {}
    rejected = profile.get('_route_offer') or {}
    selected = context.get('route_variant') or ''
    found = {}
    for m in reversed(context.get('messages', [])):
        if m.get('private'):
            continue
        if m.get('direction') == 'incoming' and found:
            break
        if m.get('direction') != 'outgoing' or m.get('status') not in DELIVERED:
            continue
        if 'reference_fare' in m:
            # A public reference has its own binding, not a seasonal template.
            # A stale or malformed newer card must not revive an older product.
            marker = m['reference_fare']
            if (not m.get('id') or m.get('quote_template')
                    or not reference_valid(marker, context['skills'], selected, context['now'], profile)):
                return {}
            route = marker['route']
        elif m.get('quote_template'):
            offers = m.get('seasonal_quotes')
            if not isinstance(offers, list) or not offers or not isinstance(offers[0], dict):
                return {}
            route = offers[0].get('route')
            scope = m.get('seasonal_context')
            if (not isinstance(route, str) or route not in _routes(context)
                    or not isinstance(scope, dict) or not isinstance(scope.get('comparison'), bool)
                    or any(not isinstance(o, dict) or o.get('route') != route for o in offers)
                    or scope != seasonal_context(selected, profile, route, scope.get('comparison'))
                    or not seasonal_applicable(offers, context['skills'], context['now'], profile)):
                return {}
        else:
            if not found and (m.get('reference_introduction_route') or m.get('overview_route')
                              or m.get('introduction_content') or m.get('alternative_offer_route')):
                return {}
            continue
        if ((found and found['route'] != route) or rejects_current_route(route, profile)
                or (rejected.get('status') == 'rejected' and rejected.get('route') == route)):
            return {}
        if not found:
            found = dict(route=route)
            if 'reference_fare' in m:
                found['reference_message_id'] = m['id']
    return found


def last_quoted_product(context):
    return _latest_quote(context).get('route', '')


def mark_checked_alternatives(parts, checked, bundle, route):
    """Remember which other catalog entry was actually shown, never its terms."""
    if not route or not checked or bundle.get('market'):
        return
    alternatives = {q['route'] for q in checked if isinstance(q, dict) and q.get('route') != route
                    and q.get('route') in bundle['routes'] and q.get('terms')}
    for part in parts:
        text = part.get('content') or ''
        if not text or part.get('quote_template') or part.get('proactive'):
            continue
        matches = [r for r in alternatives if (name := bundle['routes'][r].get('name')) and name in text]
        if len(matches) == 1:
            spec = bundle['routes'][matches[0]]
            if spec.get('version'):
                part['checked_alternative'] = dict(product=matches[0], version=spec['version'], current=route)


def _last_alternative(context, current):
    """One adjacent, delivered reply can save a tool read, never select or price a route."""
    if (not current or context.get('event') != 'customer_message' or context.get('route_understanding')
            or context['skills'].get('market') or context.get('state', {}).get('handoff')):
        return ''
    pending = {q['id'] for q in context.get('buffered_questions', []) if q.get('id') and not q.get('private')}
    if not pending:
        return ''
    profile = context.get('profile') or {}
    offer = profile.get('_route_offer') or {}
    found = set()
    for m in reversed(context.get('messages', [])):
        if m.get('private') or m.get('id') in pending:
            continue
        if m.get('direction') == 'incoming':
            break
        if m.get('direction') != 'outgoing' or m.get('status') not in DELIVERED:
            continue
        if (m.get('attribution') in ('human', 'inferred_human') or m.get('proactive')
                or m.get('introduction_content') or m.get('quote_template')):
            return ''
        marker = m.get('checked_alternative')
        if not isinstance(marker, dict) or marker.get('current') != current:
            continue
        route = marker.get('product')
        spec = _routes(context).get(route) if isinstance(route, str) else None
        if (spec and spec.get('version') and marker.get('version') == spec['version']
                and spec.get('name') and spec['name'] in (m.get('content') or '')
                and not rejects_current_route(route, profile)
                and not (offer.get('status') == 'rejected' and offer.get('route') == route)):
            found.add(route)
    return next(iter(found)) if len(found) == 1 else ''


def route_context(context):
    """Committed state before this turn, plus evidence only for the products in focus."""
    current, selected, discussion = _known(context)
    # A first card can supply the working material just like a later one.
    # Preloading it neither commits a selection nor starts a presentation.
    topic = catalog_inquiry(context)
    focus = preload_routes(context, context.get("route_understanding") or {}, context["skills"].get("market"),
                           inquiry=topic)
    # A comparison can leave an older recommendation in profile. Make the
    # actual quoted product visible without overwriting either customer fact.
    latest = _latest_quote(context) if not topic else {}
    quoted = latest.get('route', '')
    # Retain the tariff for follow-up calculations. On its own a reference
    # card only tells us which example the advisor gave, not the customer's plan.
    example = quoted if latest.get('reference_message_id') and not (current or discussion) else ''
    if quoted and quoted not in focus:
        # Keep the current product. A third, older suggestion can still be
        # retrieved through load_skill without displacing the delivered one.
        focus = focus[:1] + [quoted]
    alternative = ''
    if not topic and not discussion and focus == [current]:
        alternative = _last_alternative(context, current)
        if alternative and alternative != current:
            focus.append(alternative)
    presented, offers = _delivered(context, focus, _today(context.get("now")))
    checks = _checks(context)
    from app.reception_v3.fare_scenario import delivered_trial
    from app.reception_v3.product_notes import history
    profile = context.get('profile') or {}
    by_route = {}
    for route in focus:
        evidence = {}
        if route in checks:
            query = {
                k: v for k, v in checks[route].items() if k != "version" and v is not None
            }
            # The lookup origin authenticates dates only. The seasonal
            # pre-pricer consumes this same view on the following turn.
            if (_routes(context)[route].get('seasonal_pricing') or {}).get('group_pricing'):
                for field in ('party_size', 'group_type'):
                    if query.get(field) != profile.get(field):
                        query.pop(field, None)
            evidence["previous_departure_query"] = query
        if (len(focus) > 1 or len((context.get('profile') or {}).get('_product_notes', {})) > 1) and (notes := history(context, route)):
            evidence['previous_customer_words'] = notes
        if route == quoted and latest.get('reference_message_id'):
            evidence["delivered_reference"] = {
                "message_id": latest['reference_message_id'],
                "scope": "仅为该产品的参考价，人数、团型与日期未由此确认，不沿用其他产品的试算条件。",
            }
        elif trial := delivered_trial(context, route):
            evidence["delivered_trial"] = {
                **trial,
                "scope": "仅为上次实际送达的试算条件。实际人数、团型按客户资料和本人新说明，"
                         "同行关系不能确认人数、房数或独团意愿。涉及价格需重新核对。",
            }
        elif route in offers:
            evidence["delivered_quote"] = offers[route]
        if evidence:
            by_route[route] = evidence
    return focus, {
        "current_route": current,
        "selected_route": selected,
        "discussion_route": discussion,
        "presented_route": presented,
        "by_route": by_route,
        **({"inquiry_route": topic} if topic else {}),
        **({"last_quoted_route": quoted} if quoted else {}),
        **({"example_route": example} if example else {}),
        **({"previous_alternative": alternative} if alternative else {}),
    }


def compact_route_state(context):
    return route_context(context)[1]
