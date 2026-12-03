"""Explicitly dictated field labels and Chinese dates/times."""
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import store

DIGITS = "零一二三四五六七八九"
NUMBER = r"[0-9零〇一二两三四五六七八九十]+"
DATE = re.compile(rf"(?:(?P<year>{NUMBER})年)?(?P<month>{NUMBER})月(?P<day>{NUMBER})[日号]")
ISO_DAY = re.compile(r"(\d{4}-\d{2}-\d{2})")
CLOCK = re.compile(rf"(?P<period>凌晨|早上|早晨|上午|中午|下午|傍晚|晚上)?(?P<hour>{NUMBER})"
                   rf"(?:[:：](?P<mm>[0-9]{{2}})|[点时](?:(?P<half>半)|(?P<minute>{NUMBER})分?)?)")


def number(word):
    word = word.replace("两", "二").replace("〇", "零")
    if "十" in word:
        tens, ones = word.split("十")
        return (number(tens) if tens else 1) * 10 + (number(ones) if ones else 0)
    return int("".join(str(DIGITS.index(c)) if c in DIGITS else c for c in word))


def spoken_date(match, year):
    return date(number(match["year"]) if match["year"] else year,
                number(match["month"]), number(match["day"])).isoformat()


def spoken_clock(text):
    match = CLOCK.fullmatch(text)
    if not match:
        return text
    hour = number(match["hour"])
    minute = 30 if match["half"] else number(match["minute"] or match["mm"] or "0")
    period = match["period"]
    if period and not 1 <= hour <= 12:
        raise ValueError()
    if (period in ("下午", "傍晚", "晚上") and hour < 12) or (period == "中午" and hour < 6):
        hour += 12
    if period == "凌晨" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        raise ValueError()
    return f"{hour:02}:{minute:02}"


def voice_values(template, values, existing, today=None):
    """Convert only spoken formats. The store still validates the complete change."""
    today = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    result = dict(values)
    for field in store.fields(template):
        key = field["id"]
        value = result.get(key)
        if not isinstance(value, str):
            continue
        text = re.sub(r"\s+", "", value)
        try:
            if field["type"] == "date" and (match := DATE.fullmatch(text)):
                result[key] = spoken_date(match, today.year)
            elif field["type"] == "time_or_period":
                day = DATE.match(text) or ISO_DAY.match(text)
                if day and template == "leave_request":
                    date_key = key.replace("_time", "_date")
                    paired = result.get(date_key) or existing.get(date_key)
                    year = date.fromisoformat(paired).year if paired else today.year
                    included = spoken_date(day, year) if day.re is DATE else date.fromisoformat(day[1]).isoformat()
                    if paired and paired != included:
                        raise store.DraftError(f"请核对“{field['label']}”中提到的日期。")
                    result[date_key] = included
                    text = text[day.end():].lstrip("T")
                    if not text:
                        del result[key]
                        continue
                elif day:
                    # A custom time field has no implicit companion date field.
                    text = text[day.end():].lstrip("T")
                    if not text:
                        raise ValueError()
                result[key] = spoken_clock(text)
        except store.DraftError:
            raise
        except (ValueError, TypeError):
            raise store.DraftError(f"请核对“{field['label']}”的日期或时间。") from None
    return result


def labeled_values(template, transcript):
    """Return values only when the whole utterance reads as explicit field dictation."""
    fields = store.fields(template)
    if not fields or re.search(r"[？?]|是不是|不是|别填|不填|不用改|不要|暂时|留空|怎么填|填什么|改成什么|不确定|清空|撤销", transcript):
        return {}
    labels = {f["label"]: f for f in fields}
    label_pattern = "|".join(re.escape(k) for k in sorted(labels, key=len, reverse=True))
    start = re.compile(rf"^({label_pattern})\s*(?:[：:]\s*)?(?:改为|改成|更正为|填写为|填写|填为|是|为)?\s*[：:]?\s*")
    command = re.sub(r"^(?:错了|说错了|更正一下)[，,、。\s]*", "", transcript.strip())
    chunks = [part.strip() for part in re.split(r"[，,。；;、\n]+", command) if part.strip()]
    # ASR can omit punctuation between a short value and the next field name.
    clauses = []
    for chunk in chunks:
        while (first := start.match(chunk)) and labels[first[1]]["type"] != "multiline":
            following = re.search(label_pattern, chunk[first.end():])
            if not following or following.start() == 0:
                break
            cut = first.end() + following.start()
            clauses.append(chunk[:cut])
            chunk = chunk[cut:]
        clauses.append(chunk)
    updates = {}
    waiting = None
    for chunk in clauses:
        match = start.match(chunk)
        if match:
            field, value = labels[match[1]], chunk[match.end():].strip()
            waiting = field if not value else None
        elif waiting:
            field, value, waiting = waiting, chunk, None
        else:
            return {}
        if not value:
            continue
        # Leave questions, mixed commands and self-corrections to semantic interpretation.
        if re.search(r"吗$|呢$|多少|是谁|是什么|改成|改为|应该|不对|错了|填错|还是|[：:]$", value) or re.search(label_pattern, value):
            return {}
        updates[field["id"]] = value
    return updates
