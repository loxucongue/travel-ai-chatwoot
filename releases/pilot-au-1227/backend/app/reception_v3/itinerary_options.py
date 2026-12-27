"""Source-backed reference plans, available only to the Taiwan Beijing catalog.

Sources are the reviewed business HTML text exports (line numbers are one-based).
A suggestion never adds a route, restores old fares, or changes a booking.
"""

TOOL = "plan_itinerary"
BEIJING = "beijing_micro_5d"
SOURCES = {
    "beijing": {"ref": "business-html-20261206/2.txt:55-112,141-198,249-265",
                "sha256": "ab5a4d65e8d17379bf4e649bec98e78e528fafc2d26e2e12b877b13326674ede"},
    "jiangnan": {"ref": "business-html-20261206/1.txt:569-629,630-746",
                 "sha256": "a55c2f534eafe9ee549cf84efaa67ad6d0743d4ab6068576a39206c1ec89b734"},
}
DESTINATIONS = ("beijing", "jiangnan", "beijing_jiangnan")
INTERESTS = ("elders", "children", "relaxed", "gubei", "universal", "tianjin", "chengde",
             "gardens", "west_lake", "old_shanghai", "disney", "shaoxing", "qiandao")


def tool(bundle):
    if bundle.get("market") or BEIJING not in bundle.get("routes", {}):
        return None
    enabled = bundle.get("routing", {}).get("enabled_route_variants")
    if enabled is not None and BEIJING not in enabled:
        return None
    return {"type": "function", "function": {
        "name": TOOL,
        "description": "北京改天数、接江南或江南参考规划。天数含往返，按客户兴趣选；仅供讨论，不能据此报价、承诺权益或预订。",
        "parameters": {"type": "object", "properties": {
            "destination": {"type": "string", "enum": list(DESTINATIONS)},
            "days": {"type": "integer", "minimum": 1, "maximum": 30},
            "interests": {"type": "array", "items": {"type": "string", "enum": list(INTERESTS)},
                          "uniqueItems": True},
        }, "required": ["destination", "days"], "additionalProperties": False},
    }}


def calculate(bundle, args):
    if tool(bundle) is None:
        raise ValueError("reference_plan_unavailable")
    if not isinstance(args, dict) or set(args) - {"days", "destination", "interests"}:
        raise ValueError("invalid_reference_request")
    days, destination = args.get("days"), args.get("destination")
    interests = args.get("interests", [])
    if (type(days) is not int or not 1 <= days <= 30 or destination not in DESTINATIONS
            or not isinstance(interests, list) or any(i not in INTERESTS for i in interests)
            or len(set(interests)) != len(interests)):
        raise ValueError("invalid_reference_request")
    return _plan(days, destination, set(interests))


# Travel times in minutes are source ranges for the stated direction. A reverse trip,
# airport transfer or ticket connection cannot be derived by doubling a quoted time.
TRANSFERS = {
    "北京城区→慕田峪": ("包车", 90, 90),
    "北京城区→古北水镇": ("包车", 120, 120),
    "北京→天津": ("高铁", 30, 30),
    "北京→承德": ("高铁", 60, 60),
    "北京→上海": ("高铁", 270, 330),
    "上海→乌镇": ("包车", 60, 120),
    "上海→苏州": ("高铁", 30, 30),
    "苏州→乌镇": ("包车", 90, 90),
    "乌镇→南浔": ("包车", 40, 60),
    "杭州→绍兴": ("高铁", 20, 30),
    "杭州→千岛湖": ("包车", 120, 120),
}


def _plan(days, destination, interests):
    result = {
        "status": "needs_confirmation", "days": days, "nights": days - 1,
        "destination": destination, "plan": [], "stays": [], "transport": [],
        "checks": ["仅供讨论，另核交通、住宿、门票、日期和费用。不可沿用标准团报价或承诺包含项目。"],
        "source_refs": [v.copy() for k, v in SOURCES.items() if k in destination],
    }
    combined = destination == "beijing_jiangnan"
    if combined and days < 8:
        result["checks"].append("跨区高铁约4.5至5.5小时，建议至少8天或先选一个区域。")
        return result
    if days > (15 if combined else 7):
        result["checks"].append("现有参考组合不足，先确认延伸城市、进出点，额外天数另排。")
        if not combined and days <= 15:
            result["alternative"] = "可讨论北京接江南，另留一天给京沪高铁和站点接驳。"
        return result
    if combined:
        # Reserve one day for station transfers and the train. Both regions get
        # at least three days. Give an extra day to the requested northern stop if feasible.
        preferred = 7 if "chengde" in interests else 6 if "tianjin" in interests else 4 if "gubei" in interests else 3
        north = min(days - 4, max((days - 1) // 2, preferred))
        south = days - 1 - north
        rows = _beijing(north, interests) + [("上海", [], ["北京→上海"])] + _jiangnan(south, interests)
        result["region_days"] = {"beijing": north, "transfer": 1, "jiangnan": south}
    else:
        rows = (_beijing if destination == "beijing" else _jiangnan)(days, interests)
    result["status"] = "reference"
    result["days_vs_five_day_example"] = days - 5
    result["checks"].append("首尾日预留接送机，核进出城市、航班与可游时段。车程不含候车、接驳或机场时间。")
    if days == 1:
        result["checks"].append("按当地一日游考虑，若当天往返航班则需重核时间。")
    for number, (city, stops, legs) in enumerate(rows, 1):
        day = {"day": number, "area": city, "stops": stops}
        if number == 1 and days == 1:
            day["arrival"] = city
        elif number == 1:
            day["arrival"] = "上海" if destination == "jiangnan" else "北京"
        if number == days:
            day["departure"] = city
        result["plan"].append(day)
        if number < days:
            if result["stays"] and result["stays"][-1]["area"] == city:
                result["stays"][-1]["nights"] += 1
            else:
                result["stays"].append({"area": city, "nights": 1})
        for leg in legs:
            transport = {"day": number, "leg": leg}
            if leg in TRANSFERS:
                kind, lo, hi = TRANSFERS[leg]
                transport.update(mode=kind, minutes=[lo, hi])
            else:
                transport.update(minutes=None)
            result["transport"].append(transport)
    result["hotel_changes"] = max(0, len(result["stays"]) - 1)
    if any(s["nights"] == 1 and s["area"] not in ("古北水镇", "乌镇") for s in result["stays"]) and days > 2:
        result["checks"].append("存在单晚停留，怕换酒店可删减城市或增加天数。")
    if any(not t["minutes"] for t in result["transport"]):
        result["checks"].append("未给时长的转场待核，不可按零分钟或照搬反向车程。")
    if interests & {"elders", "relaxed"}:
        result["checks"].append("每天至多两个主要景点，优先保留休息和换乘时间。")
    names = {"gubei": "古北水镇", "universal": "环球影城", "tianjin": "天津", "chengde": "承德",
             "gardens": "拙政园", "west_lake": "西湖", "old_shanghai": "武康路", "disney": "迪士尼",
             "shaoxing": "绍兴", "qiandao": "千岛湖"}
    missing = [label for key, label in names.items() if key in interests and
               not any(label in city or any(label in stop for stop in stops) for city, stops, _ in rows)]
    if missing:
        result.update(status="needs_confirmation", not_included=missing)
        result["checks"].append("所列偏好尚未排入，先说明取舍并确认优先顺序。")
    return result


# Each block records the end-of-day city, optional activities, and necessary
# transfers. Stay totals and connections are computed after choosing the blocks.
def _beijing(days, interests):
    family = bool(interests & {"children", "universal"})
    slow = bool(interests & {"elders", "relaxed"})
    palace = ("北京", ["故宫", "什刹海胡同"] if not slow else ["故宫"], [])
    wall = ("北京", ["慕田峪长城"] if not family else ["慕田峪长城", "滑道体验待核"],
            ["北京城区→慕田峪", "慕田峪→北京"])
    temple = ("北京", ["天坛"] if slow else ["天坛", "颐和园"], [])
    park = ("北京", ["环球影城"], [])
    if days == 1:
        return [wall if family else palace]
    if days == 2:
        return [palace, wall]
    if days == 3:
        return [palace, park if "universal" in interests else wall, temple]
    rows = [("古北水镇", ["古北水镇夜景"], ["北京城区→古北水镇"]),
            ("北京", ["司马台长城"], ["司马台→北京"]), palace]
    if days == 4:
        return rows + [temple]
    # Put the theme park on a full day; the last day may have a return flight.
    rows.append(park)
    if days == 6:
        rows.append(("北京", ["天津一日"], ["北京→天津", "天津→北京"]))
    if days == 7:
        rows.extend([("承德", ["避暑山庄"], ["北京→承德"]),
                     ("北京", ["普陀宗乘之庙"], ["承德→北京"])])
    return rows + [temple]


def _jiangnan(days, interests):
    old = "old_shanghai" in interests
    family = bool(interests & {"children", "disney"})
    slow = bool(interests & {"elders", "relaxed"})
    city = ("上海", ["武康路", "外滩"] if old else ["南京路", "外滩"], [])
    lake = ("杭州", ["西湖游船"] if slow else ["西湖游船", "花港观鱼"], ["乌镇→杭州"])
    water = ("乌镇", ["乌镇西栅夜景"], ["上海→乌镇"])
    gardens = ("苏州", ["拙政园"] if slow else ["拙政园", "山塘街"], ["上海→苏州"])
    back = ("上海", ["武康路" if old else "南京路"], ["杭州→上海"])
    if days == 1:
        if "west_lake" in interests:
            return [("杭州", lake[1], [])]
        if "gardens" in interests:
            return [("苏州", gardens[1], [])]
        return [city]
    if days == 2:
        return [water, ("上海", ["南浔古镇", "苏州拙政园"], ["乌镇→南浔", "南浔→苏州", "苏州→上海"])]
    if days == 3:
        if old:
            return [water, ("苏州", ["拙政园", "山塘街"], ["乌镇→苏州"]), ("上海", city[1], ["苏州→上海"])]
        return [("乌镇", ["拙政园", "乌镇夜景"], ["上海→苏州", "苏州→乌镇"]), lake, back]
    # Keep a full day for Disney. A traveler flying in does not also get a
    # full park day, so the extra day replaces the second Suzhou day if needed.
    park_day = family and (days == 7 or (days == 6 and not interests & {"shaoxing", "qiandao"}))
    rows = [city, ("上海", ["上海迪士尼"], []), gardens] if park_day else [gardens]
    if days >= 5 and not park_day:
        rows.append(("苏州", ["寒山寺", "耦园"], []))
    rows += [("乌镇", ["乌镇西栅夜景"], ["苏州→乌镇"]), lake]
    if len(rows) < days - 1:
        rows.append(("杭州", ["千岛湖"], ["杭州→千岛湖", "千岛湖→杭州"]) if "qiandao" in interests
                    else ("杭州", ["绍兴乌篷船"], ["杭州→绍兴", "绍兴→杭州"]))
    if len(rows) < days - 1:
        if {"qiandao", "shaoxing"} <= interests:
            rows.append(("杭州", ["绍兴乌篷船"], ["杭州→绍兴", "绍兴→杭州"]))
        else:
            rows.append(("杭州", ["西溪湿地"], []))
    if park_day:
        back = ("上海", [], ["杭州→上海"])
    return rows + [back]
