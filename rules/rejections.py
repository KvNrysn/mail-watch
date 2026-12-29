# Made from the Outbox app by make_cloud_rules.py. Do not edit here.
from __future__ import annotations
import contextlib
import re
import threading
AI = None
_local = threading.local()

@contextlib.contextmanager
def rules_only():
    was = getattr(_local, 'rules', False)
    _local.rules = True
    try:
        yield
    finally:
        _local.rules = was

def ai_says(text: str) -> str | None:
    if AI is None or getattr(_local, 'rules', False):
        return None
    said = own_words(text)
    return AI(said) if said and said != '(marked by hand)' else None

def machine_wrote(text: str) -> bool:
    return not is_opt_out(text) and ai_says(text) == 'auto'
DEFAULT_TEXT = ''
MAX_LEN = 500
OPT_OUT_MAX = 2000
_OBJ = '(?:me|us|myself|ourselves|(?:my|our|this|that)\\s+(?:e-?mail\\s+address|e-?mail|address|name|info(?:rmation)?|personal\\s+data|data|details|contact(?:\\s+info)?|number))'
OPT_OUT_ASK = re.compile(f"\n    \\bun-?sub(?:scribe)?\\b\n  | \\b(?:remove|delete|erase|drop|scrub|purge|wipe|lose)\\s+{_OBJ}\\b\n  | \\btake\\s+{_OBJ}\\s+(?:off|out)\\b\n  | \\bopt(?:ing|ed)?\\s*-?\\s*out\\b\n  | \\b(?:stop|quit|cease|discontinue)\\s+(?:all\\s+|any\\s+)?(?:e-?mailing|contacting|messaging|sending|spamming|writing|bothering|harassing|mailing\n        |texting|contact|communication|e-?mails?|messages?)\\b\n  | \\b(?:do\\s+not|don'?t|never)\\s+(?:ever\\s+)?(?:e-?mail|contact|message|write\\s+to|reach\\s+out|send\\s+(?:me|us)|bother|spam)\\b\n  | \\bno\\s+more\\s+(?:e-?mails?|messages?|contact|outreach|follow-?ups?)\\b\n  | \\b(?:do\\s+not|don'?t)\\s+(?:want|wish)\\b[^.!?]{{0,40}}?\\b(?:e-?mails?|messages?|hear\\s+from\\s+you|be\\s+contacted)\\b\n  | \\bprefer\\s+not\\s+to\\s+(?:receive|get|be\\s+contacted|hear)\\b\n  | \\b(?:mailing|e-?mail|contact|marketing)\\s+list\\b\n  | \\b(?:never|didn'?t|did\\s+not)\\s+(?:sign(?:ed)?\\s+up|subscribe[d]?|opt(?:ed)?\\s+in|ask(?:ed)?\\s+(?:for|to\\s+be))\\b\n  | \\b(?:gdpr|ccpa)\\b\n  | \\bcease\\s+and\\s+desist\\b\n  | \\bleave\\s+(?:me|us)\\s+alone\\b\n  | ^\\W*(?:please\\s+)?(?:stop|remove|removed|unsub)(?:\\W+(?:please|pls|now|thanks?|thank\\s+you|me|it))*\\W*$\n", re.X)
REDIRECT = re.compile("\n    \\b(?:e-?mail|contact|reach|write\\s+to|message|call|text)\\s+(?:me|us)\\s+(?:at|on|instead|directly|via)\\b | \\binstead\\b\n  | \\buse\\s+(?:my|our|this|the)\\b | \\b(?:my|our)\\s+(?:other|new|personal|business|work|main|correct|right)\\s+(?:e-?mail|address|inbox|one)\\b\n  | \\b(?:add|sign)\\s+(?:me|us)\\b | \\bsubscribe\\s+(?:me|us)\\b | \\bjoin\\b | \\b(?:until|till|unless|except)\\b\n  | \\b(?:would\\s+love|i'?d\\s+love|love\\s+to|let'?s\\s+(?:talk|chat|hop|jump|set\\s+up|book)|sounds\\s+(?:good|great|interesting)|tell\\s+me\\s+more\n       |book\\s+a\\s+call|interested\\s+in\\s+(?:the|your|this|that|what))\\b\n", re.X)
HOSTILE = re.compile('\n    \\bgo\\s+away\\b | \\bget\\s+lost\\b | \\bback\\s+off\\b | \\bbuzz\\s+off\\b\n  | \\b(?:piss|bugger|sod|screw|f+u+c+k+|f\\*+k)\\s+(?:off|you)\\b | \\bf\\s*[*.]+\\s*(?:off|you)\\b\n  | \\b(?:fuck|fucking|fucked|shit|bullshit|asshole|bastard|moron|idiot|dickhead|wtf|stfu)\\b | \\bthe\\s+hell\\b | \\bhell\\s+no\\b\n  | \\breport(?:ed|ing)?\\s+(?:you\\s+|this\\s+|it\\s+)?(?:as|for|to)\\s+spam\\b | \\bmark(?:ed|ing)?\\s+(?:you|this|it)\\s+as\\s+spam\\b\n  | ^\\W*spam\\W*$\n', re.X)
STATEMENT = re.compile("\\b(?:this\\s+is\\s+(?:a\\s+)?(?:spam|scam)|you(?:'re|\\s+are)\\s+(?:a\\s+)?(?:spam|scam)(?:mer)?|spammer|scammer)\\b")
NO_WORDS = re.compile("\n    \\bnot\\s+(?:at\\s+all\\s+|really\\s+|very\\s+|too\\s+)?interested\\b\n  | \\bno\\s+longer\\s+interested\\b\n  | \\b(?:uninterested|no\\s+interest)\\b\n  | \\bnot\\s+(?:for\\s+me|for\\s+us|a\\s+(?:good\\s+)?fit)\\b\n  | \\bno,?\\s+thank(?:s|\\s+you)\\b\n  | \\b(?:i'?ll|we'?ll|i\\s+will|we\\s+will|i'?m\\s+going\\s+to|gonna|i'?d\\s+rather|we'?d\\s+rather)\\s+pass\\b(?!\\s+(?:it|this|that|along|on|your))\n", re.X)
BARE_NO = re.compile('^\\W*(?:no|nope|nah|no\\s+thanks?|no\\s+thank\\s+you|not\\s+interested|pass)\\W*$')
SOFT = re.compile('\n    \\b(?:later|future|next\\s+(?:week|month|quarter|year)|right\\s+now|at\\s+the\\s+moment|for\\s+now|currently|circle\\s+back|check\\s+back\n       |reach\\s+out\\s+(?:again|in)|touch\\s+base|get\\s+back\\s+to\\s+you|wrong\\s+person|right\\s+person|who\\s+handles|refer|colleague|friend\n       |someone\\s+else|forward(?:ed)?\\s+(?:this|your|it)|pricing|how\\s+much|more\\s+info(?:rmation)?|tell\\s+me\\s+more|send\\s+(?:me|over)\n       |call\\s+me|schedule|calendar|zoom|however|unless|except|if\\s+you)\\b\n', re.X)

def _clean(text: str) -> str:
    t = (text or '').lower().replace('’', "'").replace('‘', "'")
    return re.sub('\\s+', ' ', t).strip()
SIG_LINE = re.compile('^\\s*(?:\n    --\\s*$ | —\\s*$ | _{3,} | -{5,} | ={5,}\n  | sent\\s+(?:from|via|with)\\s+(?:my\\b|mail\\s+for\\b|outlook\\b|yahoo\\b|proton\\s*mail\\b|the\\s+\\S+\\s+app\\b|gmail\\b)\n  | get\\s+outlook\\s+for\\b\n  | (?:confidentiality|disclaimer)\\s*(?:notice)?\\s*:\n  | this\\s+(?:e-?mail|message)\\b.{0,80}\\b(?:confidential|privileged|intended\\s+(?:only|solely))\n)', re.X | re.I)
BARE_OPT_OUT = re.compile('^\\W*(?:(?:please|pls|plz|kindly)\\W+)?\n    (?:stop|remove|removed|unsub|unsubscribe|unsubscribed|remove\\s+me|take\\s+me\\s+off|opt\\s*-?\\s*out|stop\\s+please)\n    (?:\\W+(?:please|pls|plz|now|thanks?|thank\\s+you|me|it))*\\W*$', re.X | re.I)
GREETING = re.compile('^\\s*(?:hi|hey|hello|dear|good\\s+(?:morning|afternoon|evening))\\b[^.!?]{0,40}[,!:.]?\\s*$', re.I)

def own_words(text: str) -> str:
    out: list[str] = []
    for line in str(text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        if SIG_LINE.match(line) and any((x.strip() for x in out)):
            break
        out.append(line)
    return '\n'.join(out).strip()

def _lines(text: str) -> list[str]:
    got = [x.strip() for x in own_words(text).split('\n') if x.strip()]
    return got[1:] if len(got) > 1 and GREETING.match(got[0]) else got

def is_opt_out(text: str) -> bool:
    if any((BARE_OPT_OUT.match(_clean(line)) for line in _lines(text)[:12])):
        return True
    t = _clean(own_words(text))
    return bool(t) and len(t) <= OPT_OUT_MAX and bool(OPT_OUT_ASK.search(t)) and (not REDIRECT.search(t))

def _bare_no_with_sign_off(text: str) -> bool:
    lines = _lines(text)
    if len(lines) < 2 or len(lines) > 5 or (not BARE_NO.match(_clean(lines[0]))):
        return False
    rest = _clean(' '.join(lines[1:]))
    return all((len(x) <= 60 and '?' not in x for x in lines[1:])) and (not SOFT.search(rest)) and (not POSITIVE.search(rest))

def is_rejection(text: str) -> bool:
    t = _clean(own_words(text))
    if not t:
        return False
    if is_opt_out(text):
        return True
    if len(t) > MAX_LEN:
        return False
    if BARE_NO.match(t) or _bare_no_with_sign_off(text):
        return True
    if HOSTILE.search(t) or (STATEMENT.search(t) and '?' not in t):
        return not SOFT.search(t) and (not POSITIVE.search(NO_WORDS.sub(' ', t)))
    return bool(NO_WORDS.search(t)) and (not SOFT.search(t))
POSITIVE = re.compile("\n    \\b(?:interested | sounds?\\s+(?:good|great|interesting|perfect) | tell\\s+me\\s+more | more\\s+(?:info|information|details)\n       | send\\s+(?:me\\s+)?(?:the\\s+|over\\s+|your\\s+|some\\s+)?(?:details|info|information|more|pricing|rates|samples?|portfolio|examples?|proposal)\n       | let'?s\\s+(?:talk|chat|connect|hop|jump|set\\s+up|schedule|book|do\\s+it) | (?:book|schedule|set\\s+up)\\s+(?:a\\s+)?(?:call|time|meeting|chat)\n       | how\\s+much | what(?:'s|\\s+is|\\s+are)\\s+(?:your\\s+|the\\s+)?(?:pricing|price|rates?|cost) | love\\s+to | would\\s+love | yes | yeah | yep\n       | sure | please\\s+do | go\\s+ahead | i'?m\\s+in | count\\s+me\\s+in | free\\s+(?:on|for|this|next|tomorrow))\\b\n", re.X)
HOLD = re.compile("\\b(?:not|no|never|don't|dont|stop|unsubscribe|remove|later|spam|scam|but|however|unless)\\b|n't\\b")

def reply_kind(text: str) -> str:
    if is_opt_out(text):
        return 'negative'
    ai = ai_says(text)
    if ai:
        return {'yes': 'positive', 'soft_no': 'negative', 'hard_no': 'negative'}.get(ai, '')
    if is_rejection(text):
        return 'negative'
    t = _clean(own_words(text))
    if t and len(t) <= MAX_LEN and POSITIVE.search(t) and (not HOLD.search(t)):
        return 'positive'
    return ''
SOFT_TEXT = ''
RECONTACT_DAYS = 91

def no_kind(text: str) -> str:
    ai = None if is_opt_out(text) else ai_says(text)
    if ai in ('soft_no', 'hard_no'):
        return ai.split('_')[0]
    t = _clean(own_words(text))
    return 'hard' if OPT_OUT_ASK.search(t) or HOSTILE.search(t) or STATEMENT.search(t) or is_opt_out(text) else 'soft'
SIGN_OFF = '(?:best(?:\\s+(?:wishes|regards))?|kind\\s+regards|warm(?:est)?\\s+regards|regards|thanks(?:\\s+(?:so\\s+much|again|a\\s+lot))?|thank\\s+you|cheers|sincerely|yours(?:\\s+truly|\\s+sincerely)?|warmly|take\\s+care|all\\s+the\\s+best|respectfully|many\\s+thanks|talk\\s+soon|peace|appreciate\\s+it)'
_SIGN_LINE = re.compile(f'^\\W*{SIGN_OFF}\\W*$', re.I)
_SIGN_SAME_LINE = re.compile(f'^\\W*{SIGN_OFF}\\s*[,!.\\-–—]\\s*(?P<n>[^\\n]{{1,40}})$', re.I)
_NOT_A_NAME = set('team support sales info admin management office staff inc llc ltd co company sent from the your yours regards best thanks thank you cheers sincerely warmly studio studios productions agency'.split())

def _name_from(line: str) -> str:
    seg = re.split('\\s*[|•·,/]\\s*|\\s+[-–—]\\s+|\\s{2,}', line.strip())[0].strip(' .!*_~-')
    words = seg.split()
    if not 1 <= len(words) <= 3 or len(seg) > 30 or re.search('[\\d@:/\\\\]', seg):
        return ''
    for w in words:
        w2 = w.strip(".'’")
        if not w2 or not all((c.isalpha() or c in "'’-." for c in w)) or w2.lower() in _NOT_A_NAME or (not w2[0].isupper()):
            return ''
    first = words[0].strip(".'’")
    return first if 2 <= len(first) <= 20 and (first == first.title() or first.istitle() or first[1:].islower()) else ''

def signed_name(reply: str) -> str:
    lines = [x.strip() for x in own_words(reply).split('\n')]
    for i, line in enumerate(lines):
        if not line:
            continue
        m = _SIGN_SAME_LINE.match(line)
        if m and (not _SIGN_LINE.match(line)):
            return _name_from(m.group('n'))
        if _SIGN_LINE.match(line):
            nxt = next((x for x in lines[i + 1:] if x), '')
            return _name_from(nxt) if nxt else ''
    return ''
WEBSITE = ''
WEBSITE_LINE = ''
ANGRY = re.compile('\n    \\b(?:how\\s+many\\s+times|i\\s+(?:already\\s+)?(?:told|asked)\\s+you|last\\s+warning|leave\\s+me\\s+(?:the\\s+hell\\s+)?alone|harass(?:ing|ment)?\n       |sue\\s+you|legal\\s+action|my\\s+(?:lawyer|attorney)|police|fed\\s+up|sick\\s+of|so\\s+annoying|annoying|pathetic|disgusting|unacceptable\n       |ridiculous|stalk(?:ing|er)?|creep(?:y)?|scum|garbage|trash|losers?)\\b | !{3,}\n', re.X)

def is_angry(reply: str) -> bool:
    own = own_words(reply)
    t = _clean(own)
    if not t:
        return False
    if HOSTILE.search(t) or (STATEMENT.search(t) and '?' not in t) or ANGRY.search(t):
        return True
    letters_ = [c for c in own if c.isalpha()]
    return len(letters_) >= 12 and sum((c.isupper() for c in letters_)) / len(letters_) > 0.7

def with_website(text: str) -> str:
    body = (text or '').strip()
    if WEBSITE.split('//')[1] in body:
        return body
    paras = body.split('\n\n')
    if len(paras) >= 3 and len(paras[-1].split()) <= 6 and ('\n' not in paras[-1].strip()):
        return '\n\n'.join(paras[:-1] + [WEBSITE_LINE, paras[-1]])
    return body + '\n\n' + WEBSITE_LINE

def goodbye(text: str, first_name: str, reply: str | None=None) -> str:
    name = signed_name(reply) if reply else ''
    name = name or (first_name or '').strip()
    out = re.sub('\\{\\{\\s*first_name\\s*(?:\\|([^{}]*))?\\}\\}|(?<!\\{)\\{\\s*first_name\\s*(?:\\|([^{}]*))?\\}(?!\\})', lambda m: name or (m.group(1) or m.group(2) or 'there').strip(), text or DEFAULT_TEXT).strip()
    return out if reply and is_angry(reply) else with_website(out)
