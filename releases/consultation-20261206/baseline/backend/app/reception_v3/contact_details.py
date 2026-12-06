"""Contact usability and sourced, place-specific answers for itinerary inquiries."""
import re

RAW_WECHAT = re.compile(r'(?<![a-z0-9_])wxid_[a-z0-9_]+', re.I)
RAW_ID_REPLY = '這個是微信原始ID，搜不到的，方便提供您QRCode給我嗎～～'
INSTRUCTION = '''
2026-11-22业务纠正，优先于旧产品配文：
已识别的客户分享广告图片或来源信息与本轮文字指向不同目的地时，先判断客户是否明确主动换目的地。没有明确换线且两者冲突，应简短确认想了解哪一个，不擅自认定广告或按钮文字必然优先；仅有Shared post字样、无可识别图片或来源时不能猜广告内容。广告人数仍是产品容量，不是客户人数。
桃花9日、11日不赠送藏服写真/藏装旅拍，赠送的是旱地拔葱拍摄影片。
历史对话若我方曾错误承诺免费藏服摄影、专业摄影师或服装品质，本轮再次询问时应简短致歉纠正，不能为了维持前后口径继续承诺。
客户想拍藏服写真，可说明八廓街有店家自行选择，可向导游咨询并配合自由活动时间安排；不保证免费、服装套数、拍摄张数，不将下午茶等同藏服摄影套餐。
两小床/两张单人床即双床标间。桃花行程可以协助两位同行预订一间双床房；单人可以协助拼房但不保证拼成，房差按实际产品规则。绒布旅馆房间少需提早安排；有房型不等于指定日期已订成功，不能说全部只能等当天随机安排。
比较其他旅行社价格时，价格可能与团型、住宿、供氧、购物安排及包含项有关，不能说完全无关，也不能断言便宜团都有购物或同行酒店差/会断氧。介绍我方合同明确的无购物承诺，赔偿按有效条款；不宣称行业唯一。
客户讨论行程不等于拒绝联络，不能仅因「考虑/再看看/讨论」设contact_capture_declined、stop_followup或将lead_review.contact_status设为deferred；只有明确拒绝联系/暂停消息/约定联系时间才按相应状态处理。已有介绍和实质咨询或报价后，若尚未邀请且无可用联系方式，可在当轮自然邀请一次（purpose=contact_invitation），不等待收齐资料；遵守已有邀请去重与客户渠道偏好。
业务补充规则（所有线路，优先于普通留资确认）：
1. 客户提供wxid_开头的微信原始ID，不能当作可搜索的微信号、有效留资或已经添加。
将原始ID保存在profile.wechat_raw_id，contact_status="raw_id_needs_qr"，不要存入contact_value。
若只有这个原始ID而没有其他可用联系方式，不notify_contact，不因留资转人工、不停接待，
回复「這個是微信原始ID，搜不到的，方便提供您QRCode給我嗎～～」，purpose="contact_invitation"。
这是修正客户已提供的不可用资料，即使先前邀请过私讯，也可请求这一次补充二维码。
同轮的行程问题仍先回答。客户已给二维码或另一可用渠道时按该有效资料正常留资，不再追要；
客户拒绝补充或只愿在原平台聊则尊重，不反复索取。普通可搜索微信号不适用此规则。
2. 客户主动索取详细行程、PDF、住宿饭店安排和团期等完整资料：先回答已知内容，
本轮末尾自然邀请一次联系方式，不必等报价后五分钟。可说：
「方便提供您LINE、微信或WhatsApp其中一個的QRCode嗎？這樣比較方便傳送詳細行程資料，讓您和同行親友一起參考😊」
邀请单独一条messages、purpose="contact_invitation"，不要再附加另一条人数或月份问句。
已邀请且未回应、已留可用联系方式、已给二维码、已拒绝或只愿当前平台交流时不重复邀请。
客户指定Email等其他渠道时遵从。不要以加好友为提供已知行程的前提。
没有实际发送失败证据，不声称平台卡、大文件传不出去；未核实文件版本不保证已制作或已发送PDF。
3. 已核实的地理事实：林芝市区（八一镇）海拔约2900米；林芝米林机场海拔2949米。
市区来源：https://xab.xizang.gov.cn/xwzx/zsyz/201709/t20170911_108821.html
机场来源：https://linzhi.gov.cn/linzhi/zmlz/201812/960b90a6bba94ec98886aa736ce5febe.shtml
客户只问「林芝高度？」时先直接答「林芝市區（八一鎮）海拔約2,900公尺」，
可补充机场约2949米以及其他景点不同。不因林芝范围广就只说待确认或转人工。
这些数值不是整条线路的海拔、景点最高点或所有酒店的海拔；其他地点没有资料时不编数字。
不得由较低海拔推导不会高反或保证任何人的健康安全。
'''


from app.reception_v3.reference_introduction import INSTRUCTION as REFERENCE_INSTRUCTION
INSTRUCTION += '\n' + REFERENCE_INSTRUCTION


def is_raw_id(value):
    return bool(RAW_WECHAT.search(str(value or '')))


def unusable_contact(profile):
    # This prefix is a WeChat constraint, not a ban on email/LINE identifiers.
    channel = str(profile.get('contact_channel') or '').casefold().strip()
    return channel in ('', 'wechat', 'weixin', '微信') and is_raw_id(profile.get('contact_value'))


def validation_error(decision, context):
    profile = {**context.get('profile', {}), **decision.get('profile', {})}
    texts = '\n'.join(m.get('text', '') for m in decision.get('messages', []))
    question = ''.join(m.get('content', '') for m in context.get('buffered_questions', []))
    route = decision.get('route_variant') or context.get('route_variant') or profile.get('discussion_route')
    discussed_rongbuk = not route and any(any(w in str(m.get('content', '')) for w in ('絨布', '绒布')) for m in context.get('messages', [])[-20:])
    if (route == 'peach_11d_2027' or discussed_rongbuk) and re.search(r'兩小床|两小床|2小床|雙床|双床|兩張單人床|两张单人床', question) and texts and not any(w in texts for w in ('絨布', '绒布')):
        return '客户问桃花11日双床：说明有双床标间、两位可协助预订一间；必须提醒绒布旅馆房间少，需提早安排。不要仅说备注或等酒店当天安排；不保证库存或已订成功。'
    if ('購物' in question or '购物' in question) and re.search(r'\d+\s*[萬万]|便宜|低價|低价', question) and texts and not any(w in texts for w in ('不一定','不能只','無法只','无法只','可能','要看','需看')):
        return '先直接回答客户关于低价与购物的关系：不能只凭价格判断一定购物，差价可能与团型、酒店、包含项及购物安排有关；再说明我方合同承诺，不只重复自家不购物。'
    if re.search(r'(?:(?:團費|团费|價格|价格).{0,18}(?:購物|购物)|(?:購物|购物).{0,18}(?:團費|团费|價格|价格)).{0,8}(?:沒有關係|没有关系|無關|无关)', texts):
        return '不能断言团费与购物完全无关；说明价格可能受团型、酒店、包含项及购物安排影响，但不能只凭价格判定某团一定购物。'
    if re.search(r'(?:安排|名額|名额|房間|房间|拼房).{0,8}(?:留著|留着|保留)', texts) and not profile.get('booking_confirmed'):
        return '尚未核实订位，不得说为客户保留了拼房、名额或出发安排；仅记录咨询意向。'
    if closure_invitation_due(context) and decision.get('action') in ('reply', 'wait') and not any(m.get('purpose') == 'contact_invitation' for m in decision.get('messages', [])):
        return '客户已实质咨询/报价后简短致谢或考虑，本会话尚未邀请且未拒绝；本轮应承接并自然邀请一次联系方式，purpose=contact_invitation，不等收齐人数月份。'
    if unusable_contact(profile):
        return 'wxid_是微信原始ID，不能写入contact_value或当作有效留资；改存wechat_raw_id，清空不可用contact_value并请求二维码。'
    if (profile.get('contact_status') == 'raw_id_needs_qr' and not profile.get('contact_value')
            and (decision.get('notify_contact') or decision.get('action') == 'handoff'
                 and decision.get('handoff_type') == 'contact')):
        return '只有原始微信ID，尚无可用联系方式，不得发送留资成功通知或仅因此转人工。'
    return None


def closure_invitation_due(context):
    """Bounded closing expressions; never reinterpret an explicit channel refusal."""
    if context.get('event') != 'customer_message':
        return False
    p = context.get('profile', {})
    if (p.get('contact_value') or p.get('contact_capture_declined') or p.get('contact_status') in
            ('captured', 'provided', 'self_reported_added', 'attachment_pending_verification')):
        return False
    if any(context.get('state', {}).get(k) for k in ('human_followup','handoff','opt_out','lead_assist')):
        return False
    incoming = context.get('buffered_questions', [])
    compact = re.sub(r'[\s，。！!～~、,😊🙏]', '', ''.join(m.get('content', '') for m in incoming))
    if compact not in ('謝謝','谢谢','謝謝您','谢谢您','好的謝謝','好的谢谢','我思考一下','我考慮一下','我考虑一下','我先看看','我再看看','我討論一下','我讨论一下','我跟朋友討論一下','我和朋友討論一下'):
        return False
    sent = [m for m in context.get('messages', []) if m.get('direction') == 'outgoing' and m.get('status') in
            ('submitted','sent','delivered','read','simulated_delivered')]
    if any(m.get('contact_invitation') or re.search(r'(?:方便|提供|留|加).{0,24}(?:LINE|line|微信|WhatsApp|QR\s?Code|二維碼|二维码)', m.get('content', '')) for m in sent):
        return False
    from app.reception_v3.seasonal_quotes import contains_trip_quote
    return any(contains_trip_quote(m.get('content', '')) for m in sent)
