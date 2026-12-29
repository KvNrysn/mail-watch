# Made from the Outbox app by make_cloud_rules.py. Do not edit here.
from __future__ import annotations
import html
import re
import rejections as RJ
OPT_OUT_LINE = "Not for you? Just reply \"remove\" and I won't email again."
def part_text(part) -> str:
    data = part.get_payload(decode=True)
    if data is None:
        got = part.get_payload()
        return got if isinstance(got, str) else ''
    try:
        return data.decode(part.get_content_charset() or 'utf-8', 'replace')
    except (LookupError, ValueError):
        return data.decode('utf-8', 'replace')

def html_text(h: str) -> str:
    h = re.sub('(?is)<(style|script|head)\\b.*?</\\1\\s*>', ' ', h)
    h = re.split('(?is)<div[^>]+(?:class|id)\\s*=\\s*["\']?(?:gmail_quote|gmail_attr|appendonsend|divRplyFwdMsg|yahoo_quoted|moz-cite-prefix)', h)[0]
    for _ in range(5):
        h, n = re.subn('(?is)<blockquote\\b(?:(?!<blockquote\\b).)*?</blockquote\\s*>', '\n', h)
        if not n:
            break
    h = re.sub('(?i)<br\\s*/?>|</(p|div|li|tr|h[1-6]|table)\\s*>', '\n', h)
    h = html.unescape(re.sub('(?s)<[^>]*>', '', h)).replace('\xa0', ' ')
    return re.sub('[ \\t]+\\n', '\n', re.sub('\\n{3,}', '\n\n', h)).strip()

def body_text(msg) -> str:
    if msg.is_multipart():
        plain, rich = ([], [])
        for part in msg.walk():
            if part.is_multipart() or 'attachment' in str(part.get('Content-Disposition', '')):
                continue
            kind = part.get_content_type()
            if kind == 'text/plain':
                plain.append(part_text(part))
            elif kind == 'text/html':
                rich.append(part_text(part))
        got = next((x for x in plain if x.strip()), '')
        return got or next((t for t in (html_text(x) for x in rich) if t.strip()), '')
    text = part_text(msg)
    return html_text(text) if msg.get_content_type() == 'text/html' else text
QUOTE_HEAD = re.compile('^\\s*(?:-{2,}\\s*(?:original message|forwarded message)\\b|_{8,}\\s*$)', re.I)

def _attribution(lines: list[str], i: int) -> int:
    if not re.match('^\\s*On\\s.+', lines[i]):
        return i + 1 if re.match('^\\s*\\S.{0,100}\\bwrote:\\s*$', lines[i]) and i + 1 < len(lines) and lines[i + 1].lstrip().startswith('>') else 0
    for j in range(i, min(i + 3, len(lines))):
        if re.search('\\bwrote:\\s*$', lines[j]):
            return j + 1
    return 0

def strip_quote(text: str, ours: tuple=()) -> str:
    lines = str(text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')
    mine = [' '.join(x.lower().split()) for x in (*ours, OPT_OUT_LINE) if x and x.strip()]
    out, i = ([], 0)
    while i < len(lines):
        ln = lines[i]
        if ln.lstrip().startswith('>'):
            i += 1
            continue
        after = _attribution(lines, i)
        if after:
            while after < len(lines) and (not lines[after].strip()):
                after += 1
            if after < len(lines) and lines[after].lstrip().startswith('>'):
                i = after
                continue
            break
        if QUOTE_HEAD.match(ln) or (re.match('^\\s*\\*?From:\\*?\\s', ln) and any((re.match('^\\s*\\*?(Sent|Date|To|Subject):', x) for x in lines[i + 1:i + 5]))):
            break
        said = ' '.join(ln.lower().split())
        if not (len(said) >= 12 and any((said in x or x in said for x in mine))):
            out.append(ln)
        i += 1
    return '\n'.join(out).strip()[:4000]

def words_of(text: str, subj: str) -> str:
    own = re.sub('^\\s*(?:(?:re|fwd?|aw)\\s*:\\s*)+', '', subj or '', flags=re.I).strip()
    if RJ.BARE_OPT_OUT.match(own):
        return 'remove\n' + text
    if not text.strip() and own == (subj or '').strip() and (0 < len(own) <= 60):
        return own
    return text
