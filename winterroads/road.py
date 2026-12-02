from .store import covers, identity, integer, overlap, plus, require


def configure(s, p):
    entries = p.get('directions', [p])
    ids = {identity(e['direction']) for e in entries}
    require(len(ids) == len(entries) and p['direction'] in ids, '方向重复或缺少主方向')
    existing = {r['id']: r for r in s.all('direction')}
    for e in entries:
        key = e['direction']
        length = integer(e['length'], 1)
        width = integer(e['physical_width'], 1)
        links = e.get('next', [])
        pair = e.get('pair')
        require(isinstance(links, list) and all(k != key and k in ids | existing.keys() for k in links), '接续无效')
        require(pair is None or (pair != key and pair in ids | existing.keys()), '配对无效')
        require(0 < integer(e['single_width']) <= integer(e['normal_width']) <= width, '通行宽度阈值无效')
        start, end = e['valid_from'], e.get('valid_until')
        require(end is None or start < end, '规则生效期无效')
        for old in s.all('rule'):
            if old['direction'] == key:
                require(end is not None and end <= old['valid_from'] or
                        old['valid_until'] is not None and old['valid_until'] <= start,
                        '规则生效期重叠', 'RULE_OVERLAP')
        materials = e['allowed_materials']
        require(isinstance(materials, list) and all(isinstance(m, str) for m in materials), '材料许可格式无效')
        geometry = dict(length=length, physical_width=width, pair=pair, group=e.get('group'), next=links)
        if key in existing:
            require(all(existing[key][k] == v for k, v in geometry.items()), '已登记方向的几何和接续固定')
            if key != p['direction']:
                require(p.get('versions', {}).get('direction/' + key) == existing[key]['version'], '缺少关联方向版本', 'VERSION_CONFLICT')
        rule = dict(geometry, direction=key, valid_from=start, valid_until=end,
                    single_width=e['single_width'], normal_width=e['normal_width'], allowed_materials=materials,
                    max_snow=integer(e['max_snow']), evidence_minutes=integer(e['evidence_minutes'], 1),
                    retest_minutes=integer(e.get('retest_minutes', 30), 1),
                    service=integer(e.get('service', 0)), priority=integer(e.get('priority', 0)))
        rule_id = f'{key}@{start}'
        s.create('rule', rule_id, rule)
        s.put('direction', key, dict(geometry, latest_rule=rule_id))
    for key in ids:
        direction = s.get('direction', key)
        if direction['pair']:
            pair = s.get('direction', direction['pair'])
            require(pair['pair'] == key and pair['group'] == direction['group'], '方向必须相互配对并使用同组')
        if direction['group']:
            require(direction['pair'], '共享路面必须配对')
    return {'code': 'RULE_PUBLISHED', 'basis': [s.get('direction', k)['latest_rule'] for k in sorted(ids)]}


def rule_at(s, direction, at, known=None, cutoff=None):
    return next((r for r in s.all('rule', known, cutoff) if r['direction'] == direction and
                 r['valid_from'] <= at and (r['valid_until'] is None or at < r['valid_until'])), None)


def segment(s, data):
    road = s.get('direction', data['direction'])
    start, end = integer(data['start']), integer(data['end'], 1)
    require(start < end <= road['length'], '里程区间超出路段')
    return road


def measurements(p, road):
    require(integer(p['width']) <= road['physical_width'], '宽度超出路面')
    require(type(p['ice']) is bool, '冰情必须为布尔值')
    return dict(width=p['width'], snow=integer(p['snow']), ice=p['ice'])


def compliant(e, rule, threshold='normal_width'):
    return not e['ice'] and e['snow'] <= rule['max_snow'] and e['width'] >= rule[threshold]


def evidence(s, key, p, source, rule=None):
    road = segment(s, p)
    sample = p.get('sample_at', s.at)
    require(sample <= s.at, '采样晚于业务记录时点')
    return s.create('evidence', key, dict(measurements(p, road), direction=p['direction'], start=p['start'],
                    end=p['end'], sample_at=sample, recorded_at=s.at, received_at=s.received, source=source,
                    rule=rule['id'] if rule else None, supersedes=p.get('supersedes')))


def observe(s, p):
    key = p.get('observation', p['command_id'])
    rule = rule_at(s, p['direction'], p.get('sample_at', s.at))
    if p.get('supersedes'):
        old = s.get('evidence', p['supersedes'])
        require(old['source'] == 'observation' and old['direction'] == p['direction'] and
                old['start'] == p['start'] and old['end'] == p['end'] and
                old['sample_at'] == p.get('sample_at', s.at) and
                not any(e['supersedes'] == old['id'] for e in s.all('evidence')), '观测更正须对应同一采样和区间')
    e = evidence(s, key, p, 'observation', rule)
    dispositions = []
    for old in s.all('evidence'):
        if old['id'] in {key, p.get('supersedes')} or old['direction'] != e['direction'] or not overlap(old, e):
            continue
        if old['sample_at'] == e['sample_at'] and signature(old) != signature(e):
            review = f'冲突/{old["id"]}/{key}'
            create_review(s, review, e, 'conflict', key, e['sample_at'], old)
            dispositions.append(review)
    if p.get('acceptance'):
        acceptance = s.get('acceptance', p['acceptance'])
        accepted = s.get('evidence', acceptance['evidence'])
        original_rule = s.get('rule', acceptance['rule'])
        require(accepted['direction'] == e['direction'] and covers(accepted, e), '验收引用超出同方向验收区间')
        require(accepted['sample_at'] < e['sample_at'] < plus(accepted['sample_at'], original_rule['retest_minutes']), '采样超出验收复测窗')
        require(not compliant(e, original_rule), '证据未显示验收不达标')
        issue = dict(direction=e['direction'], start=e['start'], end=e['end'], evidence=key,
                     acceptance=acceptance['id'], opened_at=accepted['sample_at'], status='open', rule=original_rule['id'])
        s.create('objection', key, issue)
        s.create('rework', key, issue)
        dispositions.append(key)
    return {'code': 'OBSERVED', 'basis': [key, *dispositions]}


def signature(e):
    return e['width'], e['snow'], e['ice']


def create_review(s, key, span, reason, source, at, other=None, sample_after=None):
    return s.get('review', key, True) or s.create('review', key, dict(
        direction=span['direction'], start=max(span['start'], other['start']) if other else span['start'],
        end=min(span['end'], other['end']) if other else span['end'], reason=reason, source=source,
        opened_at=at, sample_after=sample_after or at, closed_at=None))


def inspect(s, p):
    review = s.get('review', p['review'])
    require(review['closed_at'] is None, '复查单已关闭', 'STATE_CONFLICT')
    e = s.get('evidence', p['evidence'])
    require(e['direction'] == review['direction'] and covers(e, review) and
            review['sample_after'] < e['sample_at'] <= s.at, '现场证据须晚于风险并覆盖全区间')
    s.put('review', review['id'], dict(review, closed_at=s.at, inspection=e['id']))
    return {'code': 'REVIEW_CLOSED', 'basis': [e['id']]}


def partitions(length, spans):
    points = sorted({0, length, *(p for span in spans for p in (span['start'], span['end']))})
    return [dict(start=a, end=b) for a, b in zip(points, points[1:])]


def conditions(s, direction, at, known=None, cutoff=None):
    rule = rule_at(s, direction['id'], at, known, cutoff)
    result = dict(direction=direction['id'], rule=rule['id'] if rule else None, coverage=[],
                  reasons=[], normal=False, single=False, expires_at=None)
    if not rule:
        result['reasons'].append('NO_RULE')
        return result
    def relevant(kind):
        return [v for v in s.all(kind, known, cutoff) if v['direction'] == direction['id']]
    all_evidence = {e['id']:e for e in relevant('evidence')}
    observations = [e for e in all_evidence.values() if e['sample_at'] <= at]
    replaced = {e['supersedes'] for e in observations if e['supersedes']}
    replaced.update(v['evidence'] for v in s.all('evidence_void', known, cutoff) if v['at'] <= at)
    observations = [e for e in observations if e['id'] not in replaced]
    reviews = [r for r in relevant('review') if r['opened_at'] <= at and (not r['closed_at'] or at < r['closed_at'])]
    objections = [r for r in relevant('objection') if r['opened_at'] <= at and r['acceptance'] not in replaced]
    expires = [rule['valid_until']] if rule['valid_until'] else []
    for span in partitions(rule['length'], observations + reviews + objections):
        candidates = [e for e in observations if covers(e, span)]
        reasons = []
        latest = max((e['sample_at'] for e in candidates), default=None)
        top = [e for e in candidates if e['sample_at'] == latest]
        if not top:
            reasons.append('INSUFFICIENT_EVIDENCE')
        else:
            values = [signature(e) for e in top]
            expiry = plus(latest, rule['evidence_minutes'])
            expires.append(expiry)
            span.update(width=min(v[0] for v in values), snow=max(v[1] for v in values), ice=any(v[2] for v in values))
            if at >= expiry:
                reasons.append('EVIDENCE_EXPIRED')
            if len(set(values)) > 1:
                reasons.append('CONFLICTING_EVIDENCE')
            if span['ice']:
                reasons.append('ICE')
            if span['snow'] > rule['max_snow']:
                reasons.append('SNOW')
            if span['width'] < rule['single_width']:
                reasons.append('NARROW')
        blocking = [r['id'] for r in reviews if overlap(r, span) and
                    (r['reason'] != 'conflict' or latest is None or latest <= r['opened_at'])]
        if blocking:
            reasons.append('REVIEW_OPEN')
        disputed = []
        for issue in objections:
            if overlap(issue, span):
                adverse = all_evidence[issue['evidence']]
                if not top or latest <= adverse['sample_at'] or not any(compliant(e, rule) for e in top):
                    disputed.append(issue['id'])
        if disputed:
            reasons.append('ACCEPTANCE_DISPUTED')
        result['coverage'].append(dict(span, evidence=[e['id'] for e in top], reviews=blocking,
                                       objections=disputed, reasons=reasons))
    result['reasons'] = sorted({r for span in result['coverage'] for r in span['reasons']})
    result['single'] = not result['reasons']
    result['normal'] = result['single'] and all(span['width'] >= rule['normal_width'] for span in result['coverage'])
    result['expires_at'] = min(expires, default=None)
    result['rank'] = [-rule['service'], -rule['priority'], direction['id']]
    return result


def evaluate(s, key, at, known=None, cutoff=None, until=None):
    directions = {e['id']: e for e in s.all('direction', known, cutoff)}
    require(key in directions, '找不到路段方向', 'NOT_FOUND')
    direction = directions[key]
    keys = sorted({key, direction['pair']} - {None})
    results = [conditions(s, directions[k], at, known, cutoff) for k in keys]
    commitments = [d for d in s.all('decision', known, cutoff) if d['direction'] in keys and d['state'] == 'single'
                   and not d.get('commitment') and d['at'] <= at < d['until']]
    active = sorted(commitments, key=lambda d: (d['at'], d['seq'], d['id']), reverse=True)
    for result in results:
        result.update(state='normal' if result['normal'] else 'closed', until=None)
    if direction['group'] and not all(r['normal'] for r in results):
        eligible = {r['direction']: r for r in results if r['single']}
        prior = next((d for d in active if d['direction'] in eligible), None)
        winner = eligible[prior['direction']] if prior else min(eligible.values(), key=lambda r: r['rank'], default=None)
        for result in results:
            result['state'] = 'closed'
            if result is not winner and result['single']:
                result['reasons'].append('SHARED_LANE_RESERVED')
        if winner and (until or prior):
            bounds = [winner['expires_at'], *(v for v in (until, prior['until'] if prior else None) if v)]
            winner.update(state='single', until=min(bounds), commitment=prior['id'] if prior else None)
        elif winner:
            winner['reasons'].append('NO_ACTIVE_COMMITMENT')
    for result in results:
        if result['state'] == 'closed' and not result['reasons']:
            result['reasons'].append('NORMAL_WIDTH')
    return results


def assess(s, p):
    at = p.get('effective_at', s.at)
    end = p.get('until_at')
    require(end is None or at < end, '承诺截止须晚于核验时点')
    if p.get('shift'):
        shift = s.get('shift', p['shift'])
        require(shift['status'] == 'open' and shift['start_at'] <= at < shift['end_at'],
                '承诺责任须由有效班次承担', 'SHIFT_WINDOW')
    results = evaluate(s, p['direction'], at, s.received, until=end)
    for result in results:
        key = f'{p["command_id"]}/{result["direction"]}'
        s.create('decision', key, dict(result, at=at, responsibility=p.get('shift')))
    direction = s.get('direction', p['direction'])
    s.put('direction', direction['id'], direction)
    return {'code': 'ASSESSED', 'decisions': results, 'basis': sorted({e for r in results for c in r['coverage'] for e in c['evidence']})}
