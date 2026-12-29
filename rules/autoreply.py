# Made from the Outbox app by make_cloud_rules.py. Do not edit here.
from __future__ import annotations
import re
AUTO_AT = 60
CHAT_AUTO_AT = 50
MAYBE_AT = 35
SUBJECT_START = re.compile('^\\s*(re:\\s*)*(automatic reply|auto[- ]?reply|autoreply|auto-?response|auto:|autosvar|automatische antwort|r[ée]ponse automatique|respuesta autom[áa]tica|out of office|out-of-office|ooo\\b|abwesenheit|vacation (reply|response))', re.I)
SUBJECT_ANY = re.compile("\\b(out of (the )?office|away from (the )?office|on (annual )?leave|vacation|auto[- ]?response|automatic reply|undeliver\\w*|delivery (status|failure|notification)|\\[?ticket\\b|case\\s*#|request (received|logged)|thank you for contacting|thanks for contacting|we('ve| have)? received your)\\b", re.I)
BODY = [(re.compile('\\bout of (the )?office\\b|\\bout-of-office\\b|\\bOOO\\b', re.I), 40), (re.compile('\\b(on|away on) (annual |parental |maternity |paternity |sick |medical )?(leave|vacation|holiday|holidays|sabbatical)\\b', re.I), 40), (re.compile('\\b(will|shall) (be )?(back|return|returning|out until|away until)\\b|\\breturn(ing)? (on|to the office)\\b|\\bback (in the office )?on\\b', re.I), 25), (re.compile('\\b(limited|no) (access to )?(internet|e-?mail|emails)\\b|\\bchecking (my )?(e-?mail|messages) (infrequently|occasionally|sporadically)\\b', re.I), 25), (re.compile('\\bcurrently (away|out|travell?ing|unavailable)\\b', re.I), 30), (re.compile("\\bif (this is |it is |it's )?(urgent|an emergency|time[- ]sensitive)\\b", re.I), 25), (re.compile('\\b(this is|you have received) an? (automat\\w+|auto[- ]?(reply|response|generated))\\b', re.I), 60), (re.compile('\\bauto(matic(ally)?)?[- ]?(reply|response|responder|generated|replied)\\b', re.I), 50), (re.compile('\\bdo not reply (to )?(this|directly)|\\bplease do not reply\\b|\\bno[- ]?reply\\b', re.I), 40), (re.compile('\\b(ticket|case|request|reference|tracking)\\s*(number|no\\.?|id|#)\\s*[:#]?\\s*\\w*\\d', re.I), 40), (re.compile("\\b(your|the) (request|message|inquiry|enquiry|e-?mail|query)( has| was)? (been )?(received|logged|created|submitted|forwarded)\\b|\\bwe('ve| have)? received (your|the) ", re.I), 40), (re.compile('\\bthank(s| you) for (contacting|reaching out( to)?|getting in touch|your (e-?mail|message|inquiry|enquiry|interest))\\b', re.I), 25), (re.compile('\\b(we|someone|a member of (our|the) team|our team|the team)\\b.{0,40}\\b(get back|respond|reply|be in touch|follow up)\\b.{0,40}\\b(within|shortly|soon|as soon as|24|48|business (day|hour)s?)', re.I | re.S), 30), (re.compile('\\b(business|office|working|opening) hours\\b|\\bmon(day)?\\s*(-|to|–)\\s*fri(day)?\\b', re.I), 25), (re.compile('\\btypically (reply|respond|answer)\\b|\\busually (reply|respond|answer)\\b', re.I), 30), (re.compile('\\bunsubscribe\\b', re.I), 25)]
BODY_CAP = 100
SENDER_STRONG = re.compile('^(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|mailer|notifications?|bounces?|autoresponder|auto[-_.]?reply|system)@', re.I)
SENDER_WEAK = re.compile('^(support|help|helpdesk|service|care|customer(s|care|service)?|contact|team|admin|sales|billing)@', re.I)
HUMAN = re.compile("\\b(interested|sounds (good|great|interesting|like)|tell me more|send (it|me|over)|how much|what('s| is) (the )?(price|cost|rate)|pricing|rates?|let'?s (talk|chat|hop|jump|do|set)|call me|my number|schedule|book (a|me)|calendly|can we|could you|would you|do you|are you|who (is|are) you|please (remove|stop|unsubscribe)|remove me|stop (emailing|messaging|sending|contacting)|not interested|no thanks|no thank you|go away|spam|yes\\b|yeah|sure\\b|love to|happy to|i('d| would) like)", re.I)
HUMAN_PENALTY = 60
FAST_REPLY_S = 90
QUICK_REPLY_S = 300

def _get(headers, name: str) -> str:
    if headers is None:
        return ''
    try:
        v = headers.get(name)
    except Exception:
        v = None
    if v is None and isinstance(headers, dict):
        low = {str(k).lower(): x for k, x in headers.items()}
        v = low.get(name.lower())
    return str(v or '').strip()

def classify(headers=None, subject: str='', body: str='', from_addr: str='', gap: float | None=None, chat: bool=False) -> dict:
    why: list[str] = []
    score = 0
    kind = ''
    definitive = False
    subject, body, from_addr = (str(subject or ''), str(body or ''), str(from_addr or '').strip().lower())
    if not chat:
        sub = _get(headers, 'Auto-Submitted').lower()
        if sub and sub != 'no':
            score += 100
            definitive = True
            why.append(f'header Auto-Submitted: {sub}')
        for h in ('X-Autoreply', 'X-Autorespond', 'X-Auto-Reply', 'X-Autoresponder', 'X-Vacation', 'X-Auto-Response'):
            if _get(headers, h):
                score += 100
                definitive = True
                why.append(f'header {h}')
                break
        prec = _get(headers, 'Precedence').lower()
        if prec in ('auto_reply', 'auto-reply', 'autoreply'):
            score += 100
            definitive = True
            why.append('header Precedence: auto_reply')
        elif prec in ('bulk', 'junk', 'list'):
            score += 60
            why.append(f'header Precedence: {prec}')
        if _get(headers, 'X-Auto-Response-Suppress'):
            score += 40
            why.append('header X-Auto-Response-Suppress')
        if _get(headers, 'Return-Path') == '<>':
            score += 80
            why.append('empty Return-Path')
        if _get(headers, 'List-Id') or _get(headers, 'List-Unsubscribe'):
            score += 40
            why.append('a mailing / ticket system (List-Id / List-Unsubscribe)')
        ctype = _get(headers, 'Content-Type').lower()
        if 'report-type=delivery-status' in ctype or 'multipart/report' in ctype:
            score += 100
            definitive = True
            kind = 'bounce'
            why.append('a delivery report')
        if re.search('(mailer-daemon|postmaster)', from_addr):
            score += 100
            definitive = True
            kind = 'bounce'
            why.append('from the mail system')
        if from_addr:
            if SENDER_STRONG.match(from_addr):
                score += 60
                why.append('sent from a no-reply style address')
            elif SENDER_WEAK.match(from_addr):
                score += 15
                why.append('sent from a shared inbox')
        if gap is not None:
            if gap <= FAST_REPLY_S:
                score += 50
                why.append(f'answered {int(max(gap, 0))} s after our email')
            elif gap <= QUICK_REPLY_S:
                score += 20
                why.append('answered within 5 minutes')
        if SUBJECT_START.search(subject):
            score += 80
            why.append('subject says automatic reply / out of office')
        elif SUBJECT_ANY.search(subject):
            score += 50
            why.append('subject looks like an auto-response or ticket')
    text = re.sub('\\s+', ' ', body)[:4000]
    hits = []
    got = 0
    for pat, w in BODY:
        if pat.search(text):
            got += w
            hits.append(pat.pattern[:30])
    got = min(got, BODY_CAP)
    if got:
        score += got
        why.append(f"{len(hits)} automatic-reply phrase{('s' if len(hits) != 1 else '')} in the text")
        if re.search('out of (the )?office|on (annual )?leave|vacation|holiday|will (be )?(back|return)|return(ing)? on', text, re.I):
            kind = kind or 'out_of_office'
        else:
            kind = kind or 'autoresponder'
    if not definitive and HUMAN.search(text) and (score > 0):
        score -= HUMAN_PENALTY
        why.append("a person's words in it (interested / question / no thanks)")
    if definitive and (not kind):
        kind = 'autoresponder'
    score = max(score, 0)
    bar = CHAT_AUTO_AT if chat else AUTO_AT
    auto = definitive or score >= bar
    maybe = not auto and score >= MAYBE_AT
    if not auto:
        kind = '' if not maybe else kind
    return {'auto': bool(auto), 'maybe': bool(maybe), 'score': int(score), 'kind': kind, 'why': why[:5], 'unsure': bool(auto and (not definitive) and (score < 80))}

def is_auto(*a, **k) -> bool:
    return classify(*a, **k)['auto']
