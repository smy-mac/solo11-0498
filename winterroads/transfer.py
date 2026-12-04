from . import material, road, work
from .store import integer, require


def segment_view(items):
    return [dict(item=i['item'], obligation=i['obligation'], direction=i['direction'],
                 start=i['start'], end=i['end'], meters=i['end'] - i['start'],
                 reserved_minutes=i['remaining_minutes'], passes=i.get('passes', 0),
                 target_width=i.get('target_width', 0)) for i in items]


def handover(s, p):
    v = s.get('vehicle', p['vehicle'])
    outgoing, incoming = (s.get('shift', p[key]) for key in ('from_shift','to_shift'))
    require(v['shift'] == outgoing['id'] and outgoing['status'] == 'open' and
            incoming['status'] == 'ready' and incoming['vehicle'] == v['id'] and
            incoming['start_at'] <= s.at < incoming['end_at'], '交接班次状态或窗口不符', 'STATE_CONFLICT')
    require(outgoing['crew'] != incoming['crew'] and p.get('out_signature') == outgoing['crew'] and
            p.get('in_signature') == incoming['crew'], '交接须有双方签认', 'SIGNATURE_REQUIRED')
    require(not work.pending(s, v['id']), '有待核对的实际消耗', 'RECONCILE_REQUIRED')
    given = {k: integer(q, 1) for k,q in p['balances'].items()}
    actual = {b:g for (_,b),(g,_) in material.balances(s, 'vehicle/'+v['id']).items() if g}
    require(given == actual, '签认余量与位置台账不一致', 'BALANCE_DISPUTED')

    # 先在不写入的情况下完成每张原派工的全局选段：按既定稳定原则枚举沿原顺序的
    # 可行子集，避免“先接进去的项把后面的链挤掉”。
    plans = []
    for o in work.orders(s, v['id']):
        if o['shift'] != outgoing['id']:
            continue
        key = f'{p["command_id"]}/{o["id"]}'
        options = work.project_options(s, o, key)
        report = work.choose_selection(s, v, incoming, options, exclude=o['id'], prefix=key)
        final_items = work.selection_items(options, report['chosen_positions'], key)
        planned = work.plan(s, v, incoming, final_items, o['id']) if final_items else []
        plans.append(dict(order=o, key=key, options=options, report=report, planned=planned))

    s.put('vehicle', v['id'], dict(v, shift=incoming['id']))
    s.put('shift', outgoing['id'], dict(outgoing, status='closed', closed_at=s.at))
    s.put('shift', incoming['id'], dict(incoming, status='open'))

    responsibilities = []
    selection_reports = []
    successor_keys = []
    for plan in plans:
        o, key, options, report, planned = (plan[k] for k in ('order', 'key', 'options', 'report', 'planned'))
        chosen = set(report['chosen_positions'])
        selection_reports.append(dict(order=o['id'], key=key, principle=report['principle'],
                                       tie_break=report['tie_break'], chosen=report['winner']['obligations'],
                                       chosen_mask=report['chosen_mask'], candidates=report['candidates']))
        old_items = [dict(i, reserved=0) for i in o['items']]
        if not report['chosen_positions']:
            # 所有剩余项在接班条件下都无法兑现：原派工整体释放，逐项写明核验码。
            for oi, opt in enumerate(options):
                code = (report['singleton'].get(oi) or {}).get('code') or 'HANDOVER_UNAVAILABLE'
                responsibilities.append(dict(obligation=opt['obligation'], order=o['id'], status='released',
                                              reason=code, item=opt['source_item'], segments=segment_view(opt['pieces']),
                                              meters=opt['meters'], reserved_minutes=0))
            s.put('order', o['id'], dict(o, status='released', reason='HANDOVER_UNAVAILABLE', items=old_items))
            continue

        s.put('order', o['id'], dict(o, status='replaced', successor=key, items=old_items))
        s.create('order', key, dict(o, predecessor=o['id'], shift=incoming['id'], items=planned,
                                   status='active', reason=None, dispatched_at=s.at, blade=v['blade']))
        successor_keys.append(key)
        released_positions = [oi for oi in range(len(options)) if oi not in chosen]
        detached = key + '/released' if released_positions else None
        if detached:
            s.create('order', detached, dict(o, predecessor=o['id'], shift=incoming['id'],
                                            items=[dict(options[oi]['source'], reserved=0) for oi in released_positions],
                                            status='released', reason='HANDOVER_UNAVAILABLE',
                                            release_principle=report['principle']))
        # 按原派工顺序逐段出具归属与实际预留，两班可逐段对照签认。
        for oi, opt in enumerate(options):
            if oi in chosen:
                pieces = [i for i in planned if i['obligation'] == opt['obligation']]
                responsibilities.append(dict(obligation=opt['obligation'], order=key, status='inherited',
                                              reason=None, item=pieces[0]['item'] if pieces else opt['source_item'],
                                              segments=segment_view(pieces), meters=opt['meters'],
                                              reserved_minutes=opt['minutes']))
            else:
                singleton = report['singleton'].get(oi) or {}
                code = singleton.get('code') or work.PRIORITY_RELEASE
                detail = None
                if code == work.PRIORITY_RELEASE:
                    detail = '该项单独可兑现；按“剩余里程最大、同里程原顺序优先”的稳定原则让位于中选组合'
                responsibilities.append(dict(obligation=opt['obligation'], order=detached, status='released',
                                              reason=code, item=opt['source_item'],
                                              segments=segment_view(opt['pieces']), meters=opt['meters'],
                                              reserved_minutes=0, detail=detail))

    promises = []
    for d in s.all('decision'):
        if d.get('responsibility') != outgoing['id'] or d['state'] != 'single' or d.get('commitment') or not d['at'] <= s.at < d['until']:
            continue
        current = next(r for r in road.evaluate(s, d['direction'], s.at) if r['direction'] == d['direction'])
        supported = current['state'] == 'single' and current.get('commitment') == d['id']
        can_hold = supported and d['until'] <= incoming['end_at']
        next_owner = incoming['id'] if can_hold else None
        detail = dict(commitment=d['id'], until=d['until'], status='inherited' if can_hold else 'released',
                      reason=None if can_hold else 'SHIFT_WINDOW' if supported else 'EVIDENCE_CHANGED', decision=current)
        promises.append(detail)
        s.put('decision', d['id'], dict(d, responsibility=next_owner))
    result = dict(vehicle=v['id'], from_shift=outgoing['id'], to_shift=incoming['id'], balances=actual,
                  signatures=[p['out_signature'],p['in_signature']], obligations=responsibilities,
                  commitments=promises, selection=selection_reports, successors=successor_keys, at=s.at)
    s.create('handover', p['command_id'], result)
    return dict(result, code='HANDED_OVER', basis=[p['command_id']])
