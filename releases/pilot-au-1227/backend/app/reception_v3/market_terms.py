"""Reconcile unsupported commercial claims with the selected product.

This has no access to customer words or marketing source. It never issues a
quote, a booking, eligibility, a discount, or a manual transfer. The same
projection is used for a new reply and an old draft at delivery.
"""
import re
from unicodedata import normalize


_SCRIPT = str.maketrans("優價導遊華語費數額東確贈須團訂滿達餘還個賠償幣證辦補貼門時間長機執會內議認經發夠購濃約違資強顧問佔請兩講獨這雙",
                        "优价导游华语费数额东确赠须团订满达余还个赔偿币证办补贴门时间长机执会内议认经发够购浓约违资强顾问占请两讲独这双")
_NUMBER = r"(?:\d+(?:[.,]\d+)*|[一二两兩三四五六七八九十百千万萬]+)"
# Scope a number to the benefit it would create. Percentages about walking,
# time, weather or the customer's own budget aren't supplier offers.
_RATE = re.compile(rf"{_NUMBER}\s*(?:%|折|percent\b)|百分之{_NUMBER}")
_MONEY = re.compile(rf"(?:人民币|[$¥]|rmb|cny|aud|usd)\s*{_NUMBER}|{_NUMBER}\s*(?:元|块|塊|yuan|cny|rmb|dollars?)")
_PENDING = re.compile(
    r"不(?:含|包含|赠|送|收取|强制|強制|一定|代表|等于|等於|能|可|确定|保证|承[诺諾]|清楚|知道)|"
    r"待核|[另再需]核|未(?:核|查|确认|成团|确定|必)|[没沒]有?(?:查|确认|承[诺諾]|说|說)|"
    r"有[没沒]有|是否|有[无無]|能否|可否|[无無]法|[并並]非|假[如設设]|如果|(?<!只)要是|可能|"
    r"(?:还|仍|尚|都)?(?:需|要|等|得)(?:要)?(?:另行|再|另|先|进一步|進一步)?(?:核|查|确认|[顾顧][问問])|"
    r"(?:您的|你的|您说的|您說的)(?:[预預]算|目标|目標|假[設设])|"
    r"\b(?:not|cannot|never|unconfirmed|whether|pending|if|unless|may|might|could|subject to|"
    r"need(?:s)? (?:checking|to (?:check|confirm|be)|confirmation)|your (?:own )?(?:budget|target))\b|n['’]t\b")
_SEPARATE = re.compile(r"(?:自[理付]|自行[支付]|另[计計付]|不另含|[自心]愿|自願|按意愿|随意|隨意|"
                       r"\b(?:optional|voluntary|separate(?:ly)?|at your (?:discretion|expense)|up to you)\b)")
_INCLUDED = re.compile(r"包[含括了]|[全都已均也有包又並并给为]含|全包|[团费价]含|含[早中午晚正三两兩]|"
                       r"免[费收]|赠|[不無无]加[收费价]?|不另[收费]|[不無无]需(?:再|另)?付|"
                       r"\b(?:free|included?|includes|including|complimentary|covers?|covered|provide[ds]? at no|"
                       r"no (?:extra |additional )?(?:cost|charge|fee)|without (?:extra |additional )?(?:cost|charge))\b")
_DEAL = re.compile(r"优惠|减免|折扣|折[让讓]|立减|打[0-9一二三四五六七八九]|"
                   r"\b(?:discount(?:ed|s)?|off|save|rebate|promotion|fan offer)\b")
_REQUIRED = re.compile(r"必[须付收給交给]|[需应應]付|一定要|[强強]制|固定(?:[收费]|为|[給给付])|[统統]一[收给給]|"
                       r"\b(?:required|mandatory|compulsory|must|obligatory|have to|need to pay)\b")
_EXTRA = re.compile(r"小费|服务费|服務费|\b(?:tips?|tipping|gratuity|gratuities|service fee)\b")
_STAFF = re.compile(r"医[生師师护]|醫[生師护護]|[護护]士|\b(?:doctors?|physicians?|medics?|nurses?|medical staff)\b")
_ASSIGNED = re.compile(r"[随隨]团|跟团|[随隨]行|全程(?:[陪跟]|都?(?:配|有))|[驻駐]店|"
                       r"\b(?:(?:we|trips?|tours?|hotels?) (?:has|have|provide[sd]?|includes?)|on.site|travels? with|accompan(?:y|ying|ies|ied)|"
                       r"on (?:the |your |our |every |each )?(?:tour|trip|bus|coach)|with (?:you|us))\b")
_MATERIAL = re.compile(r"行程|地[图圖]|[资資]料|文件|附件|[图圖]片|照片|路[线線][图圖]|"
                       r"\b(?:itinerar(?:y|ies)|maps?|files?|pdf|attachments?|pictures?|photos?|brochures?)\b")
_DISPATCH = re.compile(r"(?:(?:已|刚|剛|先前|之前)(?:经|剛|刚|才)?(?:[给給][你您])?(?:发|寄|[傳传]|送)|"
                       r"(?:发|寄|[傳传])(?:送)?(?:给|給)[您你]了|"
                       r"\b(?:sent|delivered|emailed|have attached|have shared|already shared)\b)")
_LANGUAGE = re.compile(r"(?:英文|英语|[双雙]语)(?:旅游)?(?:导游|[讲講]解|[嚮向]导|服务|服務|陪同)|"
                       r"\b(?:english(?:[- ]speaking)?|bilingual)\s+(?:tour |driver[- ])?(?:guid(?:es?|ing)|interpreters?)\b")
_MEAL = re.compile(r"午餐|午[、和及跟与與]?晚餐|晚餐|中餐|[三正]餐|全餐|[中午晚]饭|[中午晚]飯|"
                   r"\b(?:lunch(?:es)?|dinners?|suppers?|full board|all (?:three )?meals)\b")
_PAYOUT = re.compile(r"赔[付款偿]|赔[0-9一二三四五六七八九十百千万人]|退[还款费]|违约金|"
                     r"\b(?:compensat(?:ion|e)|reimburse(?:ment)?|refund(?:ed)?|we(?:['’]ll| will) pay)\b")
_COVERAGE = re.compile(r"全[部额]|[双一两二三]倍|保[证障]|一定|"
                       r"\b(?:guarantee[ds]?|double|full(?:y)?|in full|all costs)\b")
_PERSONAL = re.compile(r"(?:[您你]的?(?:[计計][划劃]|打算|准[备備]|自己)?(?:(?:每[天人日位晚]|按天|一天){0,2}[预預][留算]|[计計][划劃]给))|"
                       r"\b(?:your (?:own )?(?:tip(?:ping)? |personal )?budget|you(?:'ve| have)? "
                       r"(?:budgeted|set aside|planned to spend))\b")
_OXYGEN = re.compile(r"氧[气氣]?|\boxygen\b")
_MEASURE = re.compile(rf"{_NUMBER}\s*(?:个?小[时時]|[时時]|h(?:rs?)?\b|hours?\b|%|percent\b)|全天候|整晚|"
                      r"\b(?:continuous|round.the.clock|all night|24/7)\b")
_DEPARTURE = re.compile(
    r"(?:[已確确能有保會会准]定|确定|确认|[已保能会]|肯定|一定|保证|确保|[顺順]利)(?:经|經|可|能|会|可以|正常|能[够夠]){0,3}(?:出团|成团|发团)|"
    r"(?:成团|出团|[发發]团)(?:了|[已确保没沒稳穩]|肯定)|"
    r"(?:日|号|號|[当當]天)(?:[这這]天)?(?:有团|有[开開]团)|"
    r"\b(?:(?:tour|departure|trip|group)s? (?:is |has |will |are |already |been )*(?:confirmed|guaranteed|formed|go ahead|run)|"
    r"(?:confirmed|guaranteed) (?:departure|tour|group)|(?:will|guarantee to) (?:definitely )?(?:depart|run|go ahead))\b")
_INVENTORY = re.compile(
    rf"(?:[余剩有]下?|还剩|尚[有余]|[僅仅]剩)\s*(?:{_NUMBER}\s*[个席位人张張]?)?(?:空位|余位|名额|席位|位置|座位)|"
    r"(?:空位|余位|名额|席位|座位)(?:还|十分|很|已|仍|[还剩有])*(?:足|充足|够|[满滿]|确认|有|[宽寬]裕|剩)|"
    r"售[罄完]|[已全]满[团员]|"
    r"\b(?:sold out|fully booked|(?:spaces?|spots?|seats?|places?|slots?|availability) "
    r"(?:are |is |still |now |already |has been )*(?:available|left|confirmed|guaranteed|open|reserved)|"
    r"(?:have|has|are|is) (?:still |only |plenty of |just )?(?:\d+ |one |two |three |four |five |six )?"
    r"(?:open |free |available )?(?:spaces?|spots?|seats?|places?|availability|slots?))\b")


def claims(text):
    """Identify volunteered offers, without deciding what the guest wants."""
    normalized = normalize("NFKC", text).casefold().translate(_SCRIPT)
    topics = []
    for sentence in re.split(r"[。!;\n]|(?<!\d)\.(?!\d)", normalized):
        for clause in re.split(r"(?<!\d),|,(?!\d)|\bbut\b|但是|不过|不過", sentence):
            if not clause.strip() or "?" in clause or _PENDING.search(clause):
                continue
            separate = _SEPARATE.search(clause)
            amount = _MONEY.search(clause)
            if _STAFF.search(clause) and _ASSIGNED.search(clause):
                topics.append("medical_staff")
            if _MATERIAL.search(clause) and _DISPATCH.search(clause):
                topics.append("material_receipt")
            if _DEAL.search(clause) and (_RATE.search(clause) or amount):
                topics.append("fan_terms")
            if _PAYOUT.search(clause) and (amount or _RATE.search(clause) or _COVERAGE.search(clause)):
                topics.append("compensation")
            if _EXTRA.search(clause) and (_REQUIRED.search(clause) or (amount and not _PERSONAL.search(clause))):
                topics.append("tips")
            if not separate and _INCLUDED.search(clause):
                if _LANGUAGE.search(clause):
                    topics.append("service_language")
                if _MEAL.search(clause):
                    topics.append("meals")
            if _OXYGEN.search(clause) and _MEASURE.search(clause):
                topics.append("oxygen")
            if _DEPARTURE.search(clause) or _INVENTORY.search(clause):
                topics.append("inventory")
    return tuple(dict.fromkeys(topics))

# For unsupported services the only fallback is an informative limitation.
# Affirmative terms come from the product, never a model-provided fact ID.
_WAIT = {
    "medical_staff": ("随团医护人员要按具体团期核实，酒店设施不能代表有医生随行。",
                      "隨團醫護人員要依實際團期確認，飯店設施不代表有醫師隨行。",
                      "Medical staffing needs checking for your departure. Hotel facilities do not mean a doctor travels with the group."),
    "material_receipt": ("我目前无法确认资料是否送达。", "目前還無法確認資料是否送達。",
                         "I can’t confirm delivery of the material yet."),
    "fan_terms": ("优惠资格和金额还要核实。", "優惠資格和金額還要核實。",
                  "I’d need to verify eligibility and the amount of any offer."),
    "compensation": ("赔付条件要以适用合同为准。", "賠付條件要以適用合約為準。",
                     "Compensation depends on the applicable contract."),
    "tips": ("小费的具体安排还要核实。", "小費的具體安排還要核實。", "Tipping arrangements need checking."),
    "service_language": ("导游语言和费用需按具体服务核实。", "導遊語言與費用需依服務內容核實。",
                         "The guide language and cost need checking for the service you want."),
    "meals": ("哪些餐食包含在团费内还要核实。", "團費包含哪些餐食還要核實。",
              "Which meals are included still needs checking."),
    "oxygen": ("供氧设备的实际配置还要核实。", "供氧設備的實際配置還要核實。",
               "The actual oxygen equipment needs checking."),
    "inventory": ("行程和参考团期可以先比较，是否成团和实际余位还要核实。",
                  "可先比較行程和參考團期，是否成團和實際餘位還要核實。",
                  "We can compare itineraries, but the departure and available places still need confirmation."),
}
_INDEX = {"zh-Hans": 0, "zh-Hant": 1, "en": 2}


def independent_service_terms(context, route, locale, draft):
    """Keep a sourced service comparison when a combined amount is not supported.

    This cannot place an order or change a traveler's service. Both the
    current referenced inquiry and the proposed reply must be about the
    same service. A previous question or a language switch is insufficient.
    """
    from app.reception_v3.contact_policy import fresh_questions

    bundle = context["skills"]
    spec = bundle.get("routes", {}).get(route, {})
    if spec.get("family") != "au" or spec.get("rate_service") != "chinese_guide":
        return None

    def about_guide(text):
        return _LANGUAGE.search(normalize("NFKC", text or "").casefold().translate(_SCRIPT))

    if not about_guide(draft):
        return None
    visible = {m.get("id"): m.get("content") for m in context.get("messages", [])
               if m.get("direction") == "incoming" and not m.get("private")
               and m.get("status") not in ("deleted", "withdrawn", "cancelled", "failed")}
    if any(q.get("id") and q.get("content") == visible.get(q["id"]) and about_guide(q.get("content"))
           for q in fresh_questions(context)):
        return bundle["market"].get("guide_terms", {}).get(locale)


def _reply(view, route, topic, locale):
    spec = view.get("routes", {}).get(route, {})
    if topic == "service_language" and spec.get("family") == "au":
        if terms := view["market"].get("guide_terms", {}).get(locale):
            return terms
    for fact in spec.get("facts", []):
        if fact.get("service_term") == topic and fact.get("source_ref"):
            # Conditions are internal. Never expose the instruction prefix.
            if topic != "fan_terms":
                return fact["text"]
    return _WAIT[topic][_INDEX[locale]]


def _project_parts(text, view, route, locale, used):
    """A distinct statement survives a disputed offer in the same bubble.

    The projection never extracts substrings around a keyword or splits a
    dependent clause on a comma. Keep original punctuation and amounts.
    """
    lines, reviewed = [], set()
    for unit in re.split(r"(?<=[。！!？?；;\n])|(?<=\.)(?=\s|$)", text):
        if not (subjects := claims(unit)):
            lines.append(unit)
            continue
        reviewed.update(subjects)
        whitespace = unit[:len(unit) - len(unit.lstrip())]
        terms = []
        for topic in subjects:
            answer = _reply(view, route, topic, locale)
            if (route, answer) not in used:
                terms.append(answer)
                used.add((route, answer))
        if terms:
            lines.append(whitespace + (" " if locale == "en" else "").join(terms))
    return "".join(lines).strip(), reviewed


def project(context, decision, log):
    """Validate optional benefits, independently from confirmed prices and advice."""
    from app.reception_v3 import markets
    from app.reception_v3.message_references import message_route
    from app.reception_v3.party_quotes import structured_quote
    from app.reception_v3.route_choice import reply_route
    from app.reception_v3.route_understanding import DecisionContractError

    bundle = context["skills"]
    if not bundle.get("market") or not any(r.get("family") for r in bundle.get("routes", {}).values()):
        return
    locale = markets.reply_locale(bundle, context.get("profile"), decision.get("profile"))
    default = reply_route(decision, context.get("profile"), context.get("route_variant", ""))
    projected, output, used = [], [], set()
    view = None
    for message in decision["messages"]:
        text = message.get("text")
        if not text or not claims(text):
            output.append(message)
            continue
        if (locale not in _INDEX or context.get("event") != "customer_message" or structured_quote(message)
                or any(message.get(k) for k in ("asset_keys", "material_rule_id", "script_id", "budget"))
                or message.get("purpose", "reply") != "reply"):
            raise DecisionContractError("费用、可订状态和额外权益分别核实。只交付有依据的独立内容。")
        if view is None:
            view = markets.localized_view(bundle, locale)
        route = message_route(view, message, default)
        body, reviewed = _project_parts(text, view, route, locale, used)
        projected.extend(reviewed)
        if body:
            output.append(dict(message, text=body))
    if projected:
        decision["messages"] = output
        log["market_terms_reviewed"] = sorted(set(projected))
