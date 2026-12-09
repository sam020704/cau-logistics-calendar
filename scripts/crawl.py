"""CAU international logistics notice crawler. Conservative: abort on unverified pages."""
import argparse
import json
import re
import time
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

import requests
from bs4 import BeautifulSoup

BASE = 'https://log.cau.ac.kr/dm/dm_1.php'
JOBS_BASE = 'https://log.cau.ac.kr/dm/dm_2.php'
ROOT = Path(__file__).resolve().parents[1]
CUTOFF = date(2026, 8, 1)
HEADERS = {'User-Agent': 'CAU-Logistics-Calendar/1.1 (public notice index; low-frequency)'}
ID_RE = re.compile(r"view\(['\"](\d+)['\"]")
DATE_RE = re.compile(r'^(20\d{2})[./-](\d{1,2})[./-](\d{1,2})$')
FULL = r'(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?'
LABEL = re.compile(r'((?:신청|접수|지원|모집|제출)\s*(?:기간|시작일?|마감일?|기한)|(?:행사|진행|운영)\s*기간|(?:행사|개최|면접)\s*(?:일시|일정|일자|일)|(?:결과|합격자|선정결과)\s*발표)\s*[:：]?\s*')


def iso(y, m, d):
    try:
        return date(int(y), int(m), int(d)).isoformat()
    except ValueError:
        return None


def parse_list(html, base=BASE):
    soup = BeautifulSoup(html, 'html.parser')
    table = soup.select_one('table.tb3')
    if not table or not table.select_one('tbody'):
        raise RuntimeError('공지 목록 table.tb3를 찾을 수 없습니다')
    results = []
    for tr in table.select('tbody tr'):
        cells = tr.find_all('td', recursive=False)
        if len(cells) < 4:
            continue
        a = cells[1].find('a')
        if not a:
            continue
        match = ID_RE.search(a.get('href', ''))
        dm = DATE_RE.match(cells[3].get_text(strip=True))
        if not match or not dm:
            continue
        published = iso(*dm.groups())
        if published and published >= CUTOFF.isoformat():
            results.append({'id': match.group(1), 'title': a.get_text(' ', strip=True),
                            'date': published, 'attachment': bool(cells[2].find('img')),
                            'url': base + '?' + urlencode({'p_idx': match.group(1), 'p_mode': 'view'})})
    return results, soup


def student_council_notice(body, notice):
    """Classify notices explicitly connected to the student council."""
    title = notice.get('title', '')
    if re.search(r'학생\s*회|학생자치', title):
        return True
    # Require a leadership/organizer context in the body, not just an incidental mention.
    return bool(re.search(
        r'(?:주최|주관|운영|담당|문의)\s*[:：]?\s*[^\n]{0,45}?(?:학생\s*회|학생자치)'
        r'|(?:학생\s*회|학생자치)[^\n]{0,35}?(?:주최|주관|운영|주최합니다|주관합니다)',
        body
    ))



def parse_labeled_dates(body, label, pattern):
    # Limit extraction to the current field; accept line breaks inside dates.
    raw = body[label.end():label.end()+145]
    next_label = pattern.search(raw)
    if next_label:
        raw = raw[:next_label.start()]
    segment = re.sub(r'\s+', ' ', raw).strip()
    first = re.match(r'\s*' + FULL + r'(?!\d)', segment)
    if not first:
        return None
    start = iso(*first.groups())
    if not start:
        return None
    tail = segment[first.end():]
    # Optional punctuation, weekday and clock before the range separator.
    tail = re.sub(r'^\s*\.?\s*(?:\([월화수목금토일](?:요일)?\))?\s*(?:\d{1,2}:\d{2})?\s*', '', tail)
    sep = re.match(r'(?:[~～∼–—-]|부터)\s*', tail)
    end = start
    if sep:
        rest = tail[sep.end():]
        full = re.match(FULL + r'(?!\d)', rest)
        short = re.match(r'(?:(\d{1,2})\s*[.\-/월]\s*)?(\d{1,2})(?!\d)\s*일?', rest)
        if full:
            end = iso(*full.groups())
        elif short:
            end = iso(first.group(1), short.group(1) or first.group(2), short.group(2))
        else:
            return None
    elif '기간' in label.group(1) and not re.match(r'까지', tail):
        return None
    if not end or end < start or (date.fromisoformat(end)-date.fromisoformat(start)).days > 180:
        return None
    return start, end, segment

def display_deadline(body, notice, label, pattern, start, end, segment):
    name = label.group(1)
    evidence = name + ': ' + segment[:100]
    compact = re.sub(r'\s+', '', name)
    deadline = re.fullmatch(r'(?:신청|접수|지원|모집|채용|제출|서류)(?:마감일?|기한)', compact)
    until = re.fullmatch(r'(?:신청|접수|지원|모집|채용|제출)기간', compact) and '까지' in segment
    if start == end and until:
        name = name.replace('기간', '마감')
    if start == end and (deadline or until):
        # Prefer an explicit start or range over a publication-date fallback.
        for other in LABEL.finditer(body):
            other_name = re.sub(r'\s+', '', other.group(1))
            if not re.fullmatch(r'(?:신청|접수|지원|모집|제출)(?:시작일?|기간)', other_name):
                continue
            parsed = parse_labeled_dates(body, other, LABEL)
            if parsed and parsed[0] <= end and (parsed[0] < parsed[1] and parsed[1] == end or '시작' in other_name):
                return parsed[0], end, name, evidence + ' / 명시된 시작일 사용'
        published = notice['date']
        if published < end:
            start = published
            name += ' (게시일~마감일)'
            evidence += ' / 표시 시작일은 공지 게시일이며 실제 신청 시작일은 미확인.'
    return start, end, name, evidence


def extract_events(body, notice):
    events = []
    council = student_council_notice(body, notice)
    for label in LABEL.finditer(body):
        parsed = parse_labeled_dates(body, label, LABEL)
        if not parsed:
            continue
        start, end, segment = parsed
        start, end, display_name, evidence = display_deadline(body, notice, label, LABEL, start, end, segment)
        text = notice['title'] + ' ' + label.group(1)
        category = ('학생회' if council else '장학금' if '장학' in text else '인턴십' if re.search('인턴|현장실습|채용', text)
                    else '학사' if re.search('수강|학점|등록|졸업|학사', text) else '행사')
        event = {'id': f"{notice['id']}-{start}-{end}-{label.start()}", 'title': notice['title'] + ' · ' + display_name,
                 'start': start, 'end': end, 'category': category, 'url': notice['url'],
                 'notice_id': notice['id'], 'evidence': evidence}
        if not any(e['start'] == start and e['end'] == end and e['title'] == event['title'] for e in events):
            events.append(event)
    # A heading followed by individually dated visits/events (e.g. "견학 및 행사 일정").
    lines = [x.strip() for x in body.splitlines() if x.strip()]
    in_schedule = False
    for i, line in enumerate(lines):
        if re.search(r'견학\s*및\s*행사\s*일정|행사\s*일정', line) and len(line) < 45:
            in_schedule = True
            continue
        if in_schedule and re.match(r'^<[^>]+>$', line):
            in_schedule = False
        if not in_schedule or not line.startswith('- '):
            continue
        # HTML line breaks may split the event name and its date.
        combined = line + (' ' + lines[i+1] if i+1 < len(lines) else '')
        match = re.search(r'(\d{1,2})\s*월\s*(\d{1,2})\s*일', combined)
        if not match:
            continue
        year = int(notice['date'][:4])
        day = iso(year, *match.groups())
        if not day:
            continue
        name = line[2:].rstrip(':：').strip()
        if not name:
            continue
        event = {'id': f"{notice['id']}-{day}-schedule-{i}",
                 'title': name, 'start': day, 'end': day, 'category': '학생회' if council else '행사',
                 'url': notice['url'], 'notice_id': notice['id'],
                 'evidence': combined[:130]}
        if not any(e['title'] == name and e['start'] == day for e in events):
            events.append(event)
    # A first-come-first-served notice with no explicit application dates:
    # show its publication date as an announcement, NOT an application start date.
    # Never infer a deadline from the event date or the publication date.
    if (re.search(r'선착순', body) and re.search(r'신청|모집|접수', body)
            and not any(re.search(r'(?:신청|접수|모집|지원|제출)\s*(?:기간|시작|마감|기한)',
                                  e.get('title', '')) for e in events)):
        published = notice['date']
        if re.fullmatch(r'20\d{2}-\d{2}-\d{2}', published):
            events.append({
                'id': f"{notice['id']}-firstcome-announcement",
                'title': notice['title'] + ' · 선착순 모집 공지 (신청 시작일 미확인)',
                'start': published, 'end': published,
                'category': '학생회' if council else '행사', 'url': notice['url'],
                'notice_id': notice['id'],
                'evidence': '본문에 선착순 모집/신청 표현 확인. 표시 날짜는 신청 시작일이 아닌 공지 게시일.',
            })
    return events


def fields_from_form(soup):
    form = soup.select_one('form[name="frm"]')
    if not form:
        raise RuntimeError('목록 form[name=frm] 없음')
    return {x.get('name'): x.get('value', '') for x in form.select('input[name]')}


def request_page(session, fields, base=BASE, **overrides):
    data = dict(fields)
    data.update(overrides)
    r = session.post(base, data=data, timeout=25)
    r.raise_for_status()
    r.encoding = r.apparent_encoding or 'utf-8'
    return r.text


def detail_text(html, expected_id):
    soup = BeautifulSoup(html, 'html.parser')
    # Do not mistake a returned list page for a detail page.
    if soup.select_one('table.tb3 tbody tr'):
        raise RuntimeError(f'{expected_id}: 상세 요청이 목록 페이지를 반환했습니다. view() 함수 확인 필요')
    for selector in ['#bo-cont', '.view-cont', '.view_content', '.board-view-content', '.bo-view-content',
                     '.bo_view .content', '.tb-view', '.view_con', '.board_view', '.view_contents', '.contents']:
        node = soup.select_one(selector)
        if node and len(node.get_text(' ', strip=True)) > 20:
            return node.get_text('\n', strip=True)
    raise RuntimeError(f'{expected_id}: 상세 본문 선택자 미확인. HTML 구조를 확인해 주세요')


def crawl_board(max_pages=30, delay=3.0, base=BASE, jobs=False):
    session = requests.Session()
    session.headers.update(HEADERS)
    # A single bounded retry; do not hammer a server that refuses connections.
    retry = Retry(
        total=1, connect=1, read=1, status=1,
        backoff_factor=2,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(['GET']),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('https://', adapter)
    session.mount('http://', adapter)
    response = session.get(base, timeout=25)
    response.raise_for_status()
    response.encoding = response.apparent_encoding or 'utf-8'
    initial = response.text
    first_entries, soup = parse_list(initial, base)
    if not first_entries:
        raise RuntimeError(f'{base}: 첫 페이지에 2026-08 이후 공지가 없습니다')
    fields = fields_from_form(soup)
    all_notices = {}
    all_events = {}
    old_notices = {n['id']: n for n in load('notices.json') if (n.get('source') == '채용공고') == jobs}
    old_events = {e['id']: e for e in load('events.json') if (e.get('source') == '채용공고') == jobs}
    previous_signature = None
    for page in range(1, max_pages+1):
        html = initial if page == 1 else request_page(session, fields, base=base, p_page=str(page))
        entries, page_soup = parse_list(html, base)
        signature = tuple((a.get('href'), a.get_text(' ', strip=True)) for a in page_soup.select('table.tb3 tbody tr:not(.notice) td:nth-child(2) a'))
        if page > 1 and (not signature or signature == previous_signature):
            raise RuntimeError('GoPage 페이지 이동이 동작하지 않습니다. JS 요청 방식 확인 필요')
        previous_signature = signature
        # pinned notices repeat; only non-pinned rows establish page progression
        normal_rows = page_soup.select('table.tb3 tbody tr:not(.notice)')
        normal_dates = []
        for row in normal_rows:
            td = row.find_all('td', recursive=False)
            if len(td) >= 4:
                m = DATE_RE.match(td[3].get_text(strip=True))
                if m:
                    normal_dates.append(iso(*m.groups()))
        for notice in entries:
            if jobs:
                notice['id'] = 'jobs-' + notice['id']
                notice['source'] = '채용공고'
            all_notices[notice['id']] = notice
        print(f'page={page} qualifying={len(entries)} normal_dates={normal_dates[:2]}')
        if page > 1 and not normal_dates:
            raise RuntimeError('페이지 이동 결과가 비정상입니다. GoPage() 구현 확인 필요')
        if normal_dates and max(normal_dates) < CUTOFF.isoformat():
            break
        if page == max_pages:
            raise RuntimeError('최대 페이지에 도달했습니다. 수집 완전성을 확인하고 max-pages를 늘리세요')
        time.sleep(delay)
    detail_ok = 0
    detail_failed = 0
    restored_events = 0
    for i, notice in enumerate(all_notices.values()):
        # POST with p_mode=view is a hypothesis based on form fields; fail closed on mismatch.
        try:
            # The saved official detail page uses GET query parameters, not POST.
            params = dict(fields)
            params.update(p_idx=notice['id'].removeprefix('jobs-') if jobs else notice['id'], p_mode='view')
            response = session.get(base, params=params, timeout=25)
            response.raise_for_status()
            response.encoding = response.apparent_encoding or 'utf-8'
            detail = response.text
            body = detail_text(detail, notice['id'])
            detail_ok += 1
            for event in (extract_job_events(body, notice) if jobs else extract_events(body, notice)):
                all_events[event['id']] = event
        except (requests.RequestException, RuntimeError) as exc:
            detail_failed += 1
            print(f'WARN detail {notice["id"]}: {exc}')
            # Preserve previously verified events when detail temporarily fails.
            for event in old_events.values():
                if event.get('notice_id') == notice['id']:
                    if not jobs and student_council_notice('', notice):
                        event = {**event, 'category': '학생회'}
                    all_events[event['id']] = event
                    restored_events += 1
        time.sleep(delay)
    if not all_notices:
        raise RuntimeError('저장할 공지가 없습니다')
    print(f'DETAIL_SUMMARY success={detail_ok} failed={detail_failed} '
          f'preserved_events={restored_events}')
    if detail_ok == 0:
        # Do not publish misleading 'successful' fresh data when the site is inaccessible.
        raise RuntimeError('모든 공지 상세 페이지 접근 실패: 기존 JSON 파일을 유지합니다')
    # Retain previous notices if temporarily missing from the source, avoiding destructive updates.
    all_notices = {**old_notices, **all_notices}
    return list(all_notices.values()), list(all_events.values())



# 채용공고: 명시적인 지원/접수/모집기간 또는 마감일만 일정으로 생성.
# 게시일, 행사일, 선착순 문구만으로는 캘린더 일정을 만들지 않습니다.
JOB_LABEL = re.compile(
    r'((?:신청|지원|접수|모집|채용|제출)\s*기간|'
    r'(?:신청|지원|접수|모집|제출|서류)\s*(?:마감(?:일)?|기한))\s*[:：]?\s*'
)


def extract_job_events(body, notice):
    events = []
    for label in JOB_LABEL.finditer(body):
        parsed = parse_labeled_dates(body, label, JOB_LABEL)
        if not parsed:
            continue
        start, end, segment = parsed
        start, end, display_name, evidence = display_deadline(body, notice, label, JOB_LABEL, start, end, segment)
        event = {
            'id': f"{notice['id']}-{start}-{end}-{label.start()}",
            'title': notice['title'] + ' · ' + display_name,
            'start': start, 'end': end, 'category': '인턴십',
            'source': '채용공고', 'url': notice['url'],
            'notice_id': notice['id'], 'evidence': evidence
        }
        if not any(e['start'] == start and e['end'] == end and e['title'] == event['title'] for e in events):
            events.append(event)
    return events


def crawl(max_pages=30, delay=3.0):
    # 어느 한 게시판이 실패해도 잘못된 부분 데이터로 JSON을 덮어쓰지 않도록
    # 두 게시판 모두 수집이 끝난 후 main()에서 저장합니다.
    notices1, events1 = crawl_board(max_pages, delay, BASE, jobs=False)
    notices2, events2 = crawl_board(max_pages, delay, JOBS_BASE, jobs=True)
    notices = {n['id']: n for n in notices1 + notices2}
    events = {e['id']: e for e in events1 + events2}
    return sorted(notices.values(), key=lambda n: (n['date'], str(n['id'])), reverse=True), list(events.values())

def load(filename):
    path = ROOT / 'data' / filename
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, list):
        raise ValueError(filename + ' must contain an array')
    return data


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--max-pages', type=int, default=30)
    p.add_argument('--delay', type=float, default=3.0)
    args = p.parse_args()
    if args.max_pages < 2 or args.delay < 0.5:
        p.error('max-pages >= 2 and delay >= 0.5 required')
    notices, events = crawl(args.max_pages, args.delay)
    (ROOT/'data').mkdir(exist_ok=True)
    for filename, data in [('notices.json', notices), ('events.json', events)]:
        (ROOT/'data'/filename).write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(f'OK notices={len(notices)} events={len(events)}')


if __name__ == '__main__':
    main()
