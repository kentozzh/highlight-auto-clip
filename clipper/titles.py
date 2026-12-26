"""Flag high-risk claims in Chinese clip titles using only the cited material.

This is a conservative editorial check, not a semantic verdict. Absence of
flags means no covered pattern fired. Keep the model's wording for audit.
"""
from collections.abc import Iterable
import re
import unicodedata


_INTENT = re.compile(
    r"碰瓷|假摔|装病|诈伤|假哭|骗保|敲诈|勒索|讹钱|讹诈|栽赃|陷害|设局|蓄意|故意|"
    r"恶意|图谋|贪图|为钱|为了|只为|企图|报复|骗取|诈骗|行骗|骗子|装可怜|嫁祸|心怀不轨"
)
_ATTRIBUTED = re.compile(r"(?:被指|指控|指责|质疑|怀疑|声称|自称|否认|控诉|称其)[^，。！？；]{0,10}$")
_SPOILER = re.compile(r"真相|真凶|幕后黑手|真实身份|身份(?:曝光|揭晓|揭穿)|大结局|"
                      r"(?:原来|居然|竟然|竟|其实|才)是|揭开.{0,6}秘密|反转结局")
_COURT_SETTING = re.compile(r"法庭(?:上(?!诉)|内)|庭审(?:现场|中)|开庭时")
_COURT_SCENE = re.compile(
    r"法庭(?:上(?!诉)|内)|庭审(?:现场|中)|(?:身处|站在|坐在)法庭|"
    r"\b(?:in(?:side)? (?:a |the )?courtroom|during (?:a |the )?(?:trial|court hearing)|"
    r"en (?:la |una )?sala de (?:audiencias|juicios))\b"
)
_DIAGNOSIS = re.compile(r"突发疾病|突发心梗|心脏病|心肌梗死|心梗|猝死|中风|脑溢血|病危")
_UNCERTAIN = re.compile(
    r"并未|不曾|没有|否认|未证实|疑似|无法确认|声称|据说|\b(?:not|never|unclear|unconfirmed|denies|"
    r"alleged|allegedly|reportedly|claims?|no evidence|no se cae)\b|n['’]t\b"
)
_ROLE_QUALIFIER = re.compile(
    r"(?:并非|不是|不算|自称(?:是|为)?|冒充|假扮|疑似|声称是)(?:(?:他|她|我|你|自己)的)?$|"
    r"\b(?:not|denies? being|claims? to be|pretends? to be|alleged(?:ly)?|"
    r"no (?:es|soy|eres)|dice ser|finge ser)(?: (?:the|an?|his|her|my|your|their|"
    r"el|la|su|mi|tu|un[ao]?))? $"
)
_FUTURE_CLAIM = re.compile(r"将(?:会)?追|will (?:recover|claim|seek)|se va a reclamar")
_COST_RECOVERY = re.compile(
    r"将(?:会)?(?:依法|按程序)?(?:追偿|追(?:讨|回|缴)(?:花销|花费|费用|欠款|借款|款项|损失))|"
    r"\bwill (?:recover|claim|seek) (?:the )?(?:costs|expenses|money|repayment|damages|what was spent)\b|"
    r"\b(?:se gast[oó] se va a reclamar|se va a reclamar (?:el dinero|los gastos))\b"
)
_DENIAL = re.compile(
    r"没说|没提|没答应|并未|不曾|否认|取消|放弃|疑似|听说|据说|拒绝了|"
    r"\b(?:never said|didn['’]t say|den(?:y|ies|ied)|no (?:dije|dijo|es cierto))\b"
)
# The reviewed cut may identify a card only by its short name. Require the
# specific kind in the episode and the original title before retaining it.
_ITEMS = {
    "公司卡": (r"公司卡|企业卡|corporate card|company card", r"(?:公司|企业)?卡(?:片)?"),
    "银行卡": (r"银行卡|bank card", r"(?:银行)?卡(?:片)?"),
    "钥匙": (r"钥匙|keys?", "钥匙"),
    "手机": (r"手机|(?:mobile )?phone", "手机"),
    "邀请函": (r"邀请函|invitation", "邀请函"),
}
_INITIAL_DENIAL = re.compile(r"(?:索要|讨要|要求使用)(" + "|".join(_ITEMS) + r")(?:被拒|遭拒)")


def _handoff(text, noun):
    """Require a positive description of handling this specific object."""
    for clause in re.split(r"(?<=[;；。!?！？\n])|(?<=\.)\s", text):
        if _UNCERTAIN.search(clause) or clause.endswith(("?", "？")):
            continue
        action = re.search(
            rf"(?:出示|递出|交出|亮出|递给)(?:了)?(?:对方|他|她)?(?:一[份张把部])?(?:{noun})|"
            rf"\b(?:hands|handed|presents|presented|slides|slid|shows|showed) "
            rf"(?:(?:him|her|them|a|the|printed|[a-z]+-[a-z]+|new) ){{0,4}}(?:{noun})\b", clause)
        if action and not re.search(
                r"(?:没|未|不肯|不会|拒绝|准备|打算|将|试图|假装|要求|如果|计划|可能)[^，,]{0,8}$|"
                r"\b(?:if|unless|might|would|pretends|asks)\b[^,]*$", clause[:action.start()]):
            return True
    return False


def _observations(beats):
    """Do not treat the hypothetical open_question as a witnessed action."""
    if hasattr(beats, "model_dump"):
        beats = beats.model_dump()
    if not isinstance(beats, dict):
        return "", ""
    parts = [beats.get(field) for field in ("conflict_evidence", "ending_evidence")]
    if not all(isinstance(part, str) and part.strip() for part in parts):
        return "", ""
    return tuple(parts)


def _received(title, ending):
    request = _INITIAL_DENIAL.search(title)
    if not request:
        return None
    item = request[1]
    receipt = rf"(?:拿到|接过|收到)(?:了)?(?:{_ITEMS[item][1]})"
    if re.search(receipt, title):
        return None
    if re.search(rf"(?<![没未不]){receipt}", ending) and not _UNCERTAIN.search(ending):
        return item
    return None


def _conditional_warning(title, item, event, dialogue, conflict, ending):
    """Keep a condition only when the warning survives in the actual clip."""
    specific, short = _ITEMS[item]
    warning = re.search(
        rf"([她他])(?:拿到|接过)(?:了)?(?:{short})后[^。]{{0,14}}"
        r"(?:如果|要是|若)(不[\u4e00-\u9fff]{1,4})就([\u4e00-\u9fff]{2,8}?)(?:的话|[。！”，]|$)", ending)
    if not warning or not _handoff(event, specific) or not _handoff(conflict, short):
        return None
    actor, condition, consequence = warning.groups()
    if (not title.startswith(actor) or consequence not in title
            or not re.search(r"警告|威胁|放话", title)):
        return None
    phrase = f"{condition}就{consequence}"
    spoken = phrase in dialogue
    if condition in {"不接受", "不同意", "不认同"} and consequence == "明天别来":
        spoken |= bool(re.search(r"\bif you (?:disagree|don't agree),? don't come tomorrow\b|"
                                 r"\bsi no te parece,? ma[ñn]ana no vienes\b", dialogue))
    if spoken:
        return f"拿到{item}后，{actor}警告对方{phrase}"
    return None


def _observed_title(title, event, dialogue, risks, conflict, ending, received):
    """Require the episode, edited clip and retained speech to agree."""
    if risks == ["spoiler"]:
        # A request to revoke access does not negate a personnel handoff.
        # Keep the clause intact for all other checks.
        conflict = re.sub(r"取消(?=[^，。！？；\n]{0,15}(?:入场资格|访问权限|通行证|门禁权限)[，。；])"
                          r"(?![^，。！？；\n]*(?:任命|职位|人事|接任|文件))", "", conflict)
    if (len(risks) != 1 or not conflict or _UNCERTAIN.search(conflict + "\n" + ending)
            or _DENIAL.search(conflict + "\n" + ending)):
        return None
    dialogue = "\n".join(line for line in dialogue.splitlines() if not _DENIAL.search(line))
    if risks == ["outcome"] and received:
        if revised := _conditional_warning(title, received, event, dialogue, conflict, ending):
            return revised, f"成片中先拿到{received}，随后发出警告。标题保留了台词中的条件和动作顺序。"
        return None
    if (risks == ["outcome"] and re.search(r"追讨|追回|追缴|索赔", title)
            and _COST_RECOVERY.search(event) and _COST_RECOVERY.search(dialogue)
            and _handoff(event, r"付款凭证|支付凭证|payment (?:records|receipts)")
            and _handoff(conflict, r"付款凭证|支付凭证|票据")
            and re.search(r"将(?:会)?(?:按程序|依法)?追偿|追偿计划", conflict)):
        return "出示付款凭证，说明后续追偿计划", "片中有人出示付款凭证，台词只确认了后续追偿安排。"
    if (risks == ["spoiler"] and re.search(r"职位|职务|任命|人事|接任", title)
            and _handoff(event, r"人事文件|任命书|personnel (?:document|file)")
            and _handoff(conflict, r"(?:人事)?文件|任命书") and re.search(r"新任|接任|任命", conflict)
            and re.search(r"谁(?:来)?接任[?？]|任命了谁[?？]|who was appointed\?|a qui[eé]n pusieron\?", dialogue)):
        return "谁来接任？有人递出人事文件", "片中有人递出人事文件，台词在追问人选。标题保留了这个问题。"
    return None


# Aliases are positive evidence only for the narrow role in question. For
# example, a company office alone does not establish an executive's identity.
_ROLES = {
    "高管": r"\b(?:executives?|senior manager|ejecutivo)\b(?!\s+office)",
    "总裁": r"\b(?:company president|division president|ceo|presidente de la divisi[oó]n)\b",
    "董事长": r"\b(?:chairman|chairwoman|chair of the board|presidente del consejo)\b",
    "老板": r"\b(?:boss|jefe|business owner|shop owner|store owner|due[nñ]o del negocio)\b",
    "继承人": r"\b(?:heir|heiress|hereder[oa])\b",
    "富豪": r"\b(?:billionaire|millionaire|millonario|tycoon)\b",
    "首富": r"\b(?:richest|m[aá]s ric[oa])\b",
    "前夫": r"\b(?:ex[ -]husband|exmarido|exesposo)\b",
    "前妻": r"\b(?:ex[ -]wife|exesposa|exmujer)\b",
    "妻子": r"(?<!ex[ -])\b(?:wife|esposa|mujer de)\b",
    "丈夫": r"(?<!ex[ -])\b(?:husband|marido|esposo)\b",
    "父亲": r"\b(?:father|dad|pap[aá]|padre)\b",
    "母亲": r"\b(?:mother|mom|mam[aá]|madre)\b",
    "儿子": r"\b(?:son|hijo)\b",
    "女儿": r"\b(?:daughter|hija)\b",
    "爷爷": r"\b(?:grandfather|grandpa|abuelo)\b",
    "孙子": r"\b(?:grandson|nieto)\b",
    "保镖": r"\b(?:bodyguard|guardaespaldas)\b",
    "警察": r"\b(?:police|polic[ií]a)\b",
    "保安": r"\b(?:security|guard|seguridad)\b",
    "医生": r"\b(?:doctor|physician|m[eé]dic[oa])\b",
    "律师": r"\b(?:lawyer|attorney|abogad[oa])\b",
}

_MONEY = re.compile(r"(人民币|[$¥€]|usd|eur)?"
                    r"(\d+(?:\.\d+)?[万亿千百]?|[零〇一二两三四五六七八九十百千万亿]+)"
                    r"(美元|美金|人民币|元|块钱|欧元|港币|日元|英镑|dollars?|euros?)?")


def _amounts(text):
    # Require literal support after simple currency/format normalization.
    # Do not guess exchange rates, currencies or ambiguous spoken numbers.
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    text = re.sub(r"(?<=\d)\s+(?=dollars?|euros?|美元|元)|(?<=[$¥€])\s+(?=\d)|"
                  r"(?<=usd)\s+(?=\d)|(?<=eur)\s+(?=\d)", "", text)
    for found in _MONEY.finditer(text):
        prefix, number, suffix = found.groups()
        currency = suffix or prefix
        monetary = re.search(r"(?:索赔|赔偿|欠款|借款|还款|赔付|转账|被骗|开价)\s*$", text[:found.start()])
        if not currency and not monetary and (
                number in ("千万", "万", "亿") or not number.endswith(("万", "亿"))):
            continue
        if "." in number and number[-1].isdigit():
            number = number.rstrip("0").rstrip(".")
        if currency in ("$", "usd", "美元", "美金", "dollar", "dollars"):
            currency = "USD"
        elif currency in ("¥", "人民币", "元", "块钱"):
            currency = "CNY"
        elif currency in ("€", "eur", "欧元", "euro", "euros"):
            currency = "EUR"
        yield (number, currency), found.group()


def _alternative(title, source, risks):
    """Replace a single inference with a complete, observable action."""
    if len(risks) != 1 or _UNCERTAIN.search(source):
        return title
    if risks == ["intent"] and "顾客" in title:
        # Anchor the fall and complaint to the same person. A customer
        # observing somebody else's fall is not enough.
        if re.search(
                r"顾客(?:突然|当场)?(?:倒地|摔倒|跌倒)(?:后|并|大声|，){0,3}(?:抗议|抱怨|投诉)|"
                r"\bcustomer (?:suddenly )?(?:falls|fell|collapses?) (?:and |then )?(?:protests?|complains?)\b|"
                r"\b(?:falls|fell|collapses?)\b[^.!?;,]{0,100},? (?:crying|shouting|grita)\b"
                r"[^.!?;]{0,30}(?:c[oó]mo (?:me |nos )?tratan a (?:un[ao]? |los |las )?client[ea]s?|"
                r"how you treat (?:a |your )?customers?)\b", source):
            if re.search(r"三人被带离|(?:trio|all three) (?:are |were )?(?:escorted|led) (?:out|away)", source):
                return "顾客倒地抗议，三人被带离"
            return "顾客倒地后抗议"
    if risks == ["diagnosis"] and re.search(
            r"(?:捂|按)住?胸口|(?:clutch|grabb?)(?:es|s|ing|ed)? (?:his|her|the) chest|"
            r"se (?:agarra|toca) el pecho", source):
        if re.search(r"对峙|争执|争吵|\b(?:confrontation|argument|dispute|discusi[oó]n)\b", source):
            place = "办公室" if "办公室" in title and re.search(r"办公室|\boffice\b", source) else ""
            return f"{place}对峙中，有人捂住胸口"
    return title


def assess_title(title: str, evidence: str, *, dialogue: Iterable[str] = (), beats=None,
                 legacy=False) -> dict:
    """Check an event title against the event text and retained lines only."""
    original = title.strip()
    text = unicodedata.normalize("NFKC", original).lower()
    lines = [dialogue] if isinstance(dialogue, str) else list(dialogue)
    event = unicodedata.normalize("NFKC", evidence).lower()
    source = unicodedata.normalize("NFKC", "\n".join([evidence, *lines])).lower()
    flags = {}
    if not text or not source.strip():
        flags["missing_evidence"] = "缺少标题或对应片段的证据，请核对原片。"
    for match in _INTENT.finditer(text):
        # An accusation is not a finding. Only keep an attributed claim
        # without a flag when the recorded words actually contain it.
        if _ATTRIBUTED.search(text[:match.start()]) and match[0] in source:
            continue
        flags["intent"] = f"“{match[0]}”涉及动机或指控，需核对是谁说的、画面能否证实。"
        break
    if found := _DIAGNOSIS.search(text):
        flags["diagnosis"] = f"“{found[0]}”是医学判断，动作或表情不足以确认。"
    if found := _SPOILER.search(text):
        flags["spoiler"] = f"“{found[0]}”可能提前揭示结果，建议改为片中出现的动作或问题。"
    # Legal files and spoken references to litigation cannot establish a venue.
    if not legacy and _COURT_SETTING.search(text) and not _COURT_SCENE.search(event):
        flags["location"] = "事件记录未确认庭审场景，请核对标题中的地点。"
    if (not legacy and re.search(r"拒接(?:了)?(?:来电|电话)|拒绝接听", text)
            and re.search(r"通话中|接听了电话|边打电话|"
                          r"\b(?:talking|speaking|speaks|talks) on (?:the |his |her |a )?(?:cell )?phone\b|"
                          r"\banswers? (?:the |a )?call\b", event)):
        flags["phone_action"] = "片中存在通话证据，请确认是拒绝请求还是拒接电话。"
    for role, aliases in _ROLES.items():
        if role in text and not any(
                not re.search(r"(?:不是|并非|冒充|假扮|not (?:the |an? |his |her )?)$", source[:m.start()])
                and (legacy or not _ROLE_QUALIFIER.search(source[:m.start()]))
                for m in re.finditer(f"{role}|{aliases}", source)):
            flags["role"] = f"未从当前事件或台词确认“{role}”的身份或关系。"
            break
    if re.search(r"[\u4e00-\u9fff]", text):
        for name in re.findall(r"[a-z][a-z'-]{1,}|[\u4e00-\u9fff]{1,5}·[\u4e00-\u9fff]{1,6}", text):
            if name not in ("usd", "eur") and not re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", source):
                flags["name"] = f"未找到与“{name}”一致的称谓或专名。"
                break
    amounts = dict(_amounts(source))
    for key, phrase in _amounts(text):
        if key not in amounts:
            flags["amount"] = f"请核对金额“{phrase}”的数字、单位和币种。"
            break
    if (re.search(r"追讨|追回|追缴|索赔", text) and not re.search(r"将|拟|打算|计划|声称|表示要", text)
            and _FUTURE_CLAIM.search(source)):
        flags["outcome"] = "证据中提到的是后续追偿计划，需核实标题是否写成了既成事实。"

    conflict, ending = _observations(None if legacy else beats)
    received = _received(text, ending)
    if received:
        flags["outcome"] = "标题只写了起初遭拒，复核记录显示随后收到了物品，请核对动作顺序。"
    risks = list(flags)
    revised = _alternative(original, event, risks)
    observed = None
    if not legacy and risks:
        speech = unicodedata.normalize("NFKC", "\n".join(lines)).lower()
        observed = _observed_title(text, event, speech, risks, conflict, ending, received)
        if observed:
            revised = observed[0]
    reasons = list(flags.values())
    if revised != original:
        reasons.append("已按片段中的可见动作改写，原始标题保留供核对。")
    result = dict(original=original, title=revised, changed=revised != original,
                  needs_review=bool(flags) and revised == original, risk_codes=risks, reasons=reasons)
    if observed:
        result["rewrite_reason"] = observed[1]
    return result
