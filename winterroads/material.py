from fractions import Fraction
from math import ceil, floor

from . import road
from .store import identity, integer, require


def balances(s, location=None, batch=None):
    result = {}
    for row in s.db.execute('SELECT * FROM stock_moves ORDER BY seq,line'):
        if location is not None and row['location'] != location or batch is not None and row['batch'] != batch:
            continue
        key = row['location'], row['batch']
        grams, salt = result.get(key, (0, Fraction()))
        result[key] = grams + row['grams'], salt + Fraction(row['salt'])
    return result


def balance(s, location, batch):
    return balances(s, location, batch).get((location, batch), (0, Fraction()))


def move(s, location, batch, grams, salt, reason, reference):
    s.get('batch', batch)
    s.line += 1
    s.db.execute('INSERT INTO stock_moves VALUES(?,?,?,?,?,?,?,?)',
                 (s.seq, s.line, location, batch, grams, str(salt), reason, reference))


def withdraw(s, location, batch, grams, reason, reference):
    available, salt = balance(s, location, batch)
    require(0 < grams <= available, '位置实物不足', 'STOCK_SHORT')
    portion = salt * grams / available
    move(s, location, batch, -grams, -portion, reason, reference)
    return portion


def capacity(s, location, batch, grams, limit):
    contents = balances(s, location)
    require(all(k == batch or g == 0 for (_, k), (g, _) in contents.items()), '储位已有其他批次', 'BATCH_ISOLATION')
    require(sum(g for g, _ in contents.values()) + grams <= limit, '罐容不足', 'CAPACITY')


def tank(s, p):
    require(type(p.get('isolated', False)) is bool, '隔离标记无效')
    s.create('tank', p['tank'], dict(capacity=integer(p['capacity'], 1), isolated=p.get('isolated', False)))
    return {'code': 'TANK_REGISTERED'}


def receive(s, p):
    grams, salt = integer(p['grams'], 1), integer(p['salt'])
    require(salt <= grams, '有效盐量大于质量')
    require(p['category'] in {'water', 'salt'}, '原料类别须为 water 或 salt')
    require(p['category'] != 'water' or salt == 0, '水原料不能含有效盐')
    s.create('batch', p['batch'], dict(kind='raw', category=p['category'], grams=grams, salt=str(salt), status='raw', parents=[]))
    move(s, '原料', p['batch'], grams, salt, 'receive', p['batch'])
    return {'code': 'RAW_RECEIVED', 'basis': [p['batch']]}


def mix(s, p):
    key = p['batch']
    store = s.get('tank', p['tank'])
    require(not store['isolated'], '混配罐为隔离储位')
    inputs = p['inputs']
    require(isinstance(inputs, list) and inputs, '需要投料明细')
    require(len({i['batch'] for i in inputs}) == len(inputs), '投料批次重复')
    mass = sum(integer(i['grams'], 1) for i in inputs)
    loss = integer(p['loss'])
    require(loss < mass, '损失须小于投料')
    low, high, tolerance = (integer(p[k]) for k in ('min_concentration', 'max_concentration', 'tolerance'))
    require(low <= high <= 10000 and tolerance <= 10000, '浓度规格无效')
    capacity(s, 'tank/' + store['id'], key, mass - loss, store['capacity'])
    salt = Fraction()
    recipe = []
    for entry in inputs:
        require(s.get('batch', entry['batch'])['kind'] == 'raw', '投料须为原料')
        portion = withdraw(s, '原料', entry['batch'], entry['grams'], 'mix_input', key)
        recipe.append(dict(entry, salt=str(portion)))
        salt += portion
    kept = salt * (mass - loss) / mass
    s.create('batch', key, dict(kind='mix', category=identity(p['category']), grams=mass-loss, salt=str(kept), status='pending',
             parents=[i['batch'] for i in inputs], recipe=recipe, loss=loss, loss_salt=str(salt-kept),
             min_concentration=low, max_concentration=high, tolerance=tolerance, frozen_at=None))
    move(s, 'tank/' + store['id'], key, mass-loss, kept, 'mix_output', key)
    return {'code': 'MIXED_PENDING', 'grams': mass-loss, 'salt': str(kept), 'basis': recipe}


def origins(s, key):
    roots, stack = set(), [key]
    while stack:
        b = s.get('batch', stack.pop())
        if b['kind'] in ('return', 'blend'):
            stack.extend(b['parents'])
        else:
            roots.add(b['id'])
    return roots


def recipe_plan(candidates, target, low, high, limit):
    """在制备批上限内求整数克配方。取舍固定：退料来源优先，同级按申请顺序，
    逐路取到全局可行（总量、浓度区间、制备批上限）的最大量。"""
    order = sorted(range(len(candidates)), key=lambda i: (candidates[i]['kind'] != 'return', i))
    cands = [candidates[i] for i in order]
    n = len(cands)
    suffix = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + cands[i]['cap']

    def relaxed(i, grams):
        pairs = sorted((c['concentration'], c['cap']) for c in cands[i:])
        def fill(seq):
            total, left = Fraction(), grams
            for f, cap in seq:
                take = min(cap, left)
                total += f * take
                left -= take
            return total
        return fill(pairs), fill(pairs[::-1])

    def search(i, grams, lo, hi, roots):
        count = n - i
        if count == 0:
            return [] if grams == 0 and lo <= 0 <= hi else None
        if count == 1:
            c = cands[i]
            if 0 <= grams <= c['cap'] and lo <= c['concentration'] * grams <= hi:
                if grams == 0 or len(roots | c['roots']) <= limit:
                    return [grams]
            return None
        if count == 2:
            a, b = cands[i], cands[i + 1]
            lo_x, hi_x = max(0, grams - b['cap']), min(a['cap'], grams)
            d = a['concentration'] - b['concentration']
            base = b['concentration'] * grams
            if d == 0:
                if not lo <= base <= hi:
                    return None
            else:
                need_lo, need_hi = (lo - base, hi - base) if d > 0 else (hi - base, lo - base)
                lo_x = max(lo_x, ceil(need_lo / d))
                hi_x = min(hi_x, floor(need_hi / d))
            for x in (hi_x, 0):
                if lo_x <= x <= hi_x:
                    used = roots | (a['roots'] if x else set()) | (b['roots'] if grams - x else set())
                    if len(used) <= limit:
                        return [x, grams - x]
            return None
        c = cands[i]
        lo_x, hi_x = max(0, grams - suffix[i + 1]), min(c['cap'], grams)
        for x in range(hi_x, lo_x - 1, -1):
            used = roots | c['roots'] if x else roots
            if len(used) > limit:
                continue
            need = c['concentration'] * x
            rest_lo, rest_hi = relaxed(i + 1, grams - x)
            if rest_hi < lo - need or rest_lo > hi - need:
                continue
            tail = search(i + 1, grams - x, lo - need, hi - need, used)
            if tail is not None:
                return [x] + tail
        return None

    solved = search(0, target, Fraction(low) * target / 10000, Fraction(high) * target / 10000, set())
    if solved is None:
        return None
    amounts = [0] * n
    for i, grams in zip(order, solved):
        amounts[i] = grams
    return amounts


def blend(s, p):
    key = p['batch']
    store = s.get('tank', p['tank'])
    require(not store['isolated'], '混配罐为隔离储位')
    category = identity(p['category'])
    target = integer(p['grams'], 1)
    low, high, tolerance = (integer(p[k]) for k in ('min_concentration', 'max_concentration', 'tolerance'))
    require(low <= high <= 10000 and tolerance <= 10000, '浓度规格无效')
    limit = integer(p['max_batches'], 1)
    sources = p['sources']
    require(isinstance(sources, list) and sources, '需要来源明细')
    require(len({identity(e['tank']) for e in sources}) == len(sources) and
            len({identity(e['batch']) for e in sources}) == len(sources), '来源重复')
    candidates = []
    for entry in sources:
        tank = s.get('tank', entry['tank'])
        require(not tank['isolated'], '来源罐为隔离储位')
        b = s.get('batch', entry['batch'])
        require(b['kind'] != 'raw' and b['status'] == 'released', '来源批次未放行', 'MATERIAL_UNAVAILABLE')
        require(b['category'] == category, '来源类别不一致')
        available, salt = balance(s, 'tank/' + tank['id'], b['id'])
        cap = min(integer(entry['max_grams']), available)
        if cap:
            candidates.append(dict(tank=tank['id'], batch=b['id'], kind=b['kind'], cap=cap,
                                   concentration=salt / available, roots=origins(s, b['id'])))
    capacity(s, 'tank/' + store['id'], key, target, store['capacity'])
    amounts = recipe_plan(candidates, target, low, high, limit)
    require(amounts is not None, '来源上限和制备批上限内无可行配方', 'STOCK_SHORT')
    recipe = []
    salt = Fraction()
    for cand, grams in zip(candidates, amounts):
        if not grams:
            continue
        portion = withdraw(s, 'tank/' + cand['tank'], cand['batch'], grams, 'blend_input', key)
        recipe.append(dict(tank=cand['tank'], batch=cand['batch'], grams=grams, salt=str(portion)))
        salt += portion
    s.create('batch', key, dict(kind='blend', category=category, grams=target, salt=str(salt), status='pending',
             parents=[r['batch'] for r in recipe], recipe=recipe,
             sources=[dict(tank=e['tank'], batch=e['batch'], max_grams=integer(e['max_grams'])) for e in sources],
             origins=sorted({r for c, g in zip(candidates, amounts) if g for r in c['roots']}),
             max_batches=limit, min_concentration=low, max_concentration=high, tolerance=tolerance, frozen_at=None))
    move(s, 'tank/' + store['id'], key, target, salt, 'blend_output', key)
    return {'code': 'BLENDED_PENDING', 'grams': target, 'salt': str(salt), 'basis': recipe}


def descendants(s, key):
    affected = {key}
    batches = s.all('batch')
    while True:
        expanded = affected | {b['id'] for b in batches
                               if b['kind'] in ('return', 'blend') and affected.intersection(b['parents'])}
        if expanded == affected:
            return affected
        affected = expanded


def risk(s, receipt, batch, source):
    key = f'材料/{batch}/{receipt["id"]}'
    return road.create_review(s, key, receipt, 'material', source, s.at, sample_after=receipt['end_at'])['id']


def freeze_tree(s, key, source, at):
    affected = descendants(s, key)
    reviews = []
    for batch in sorted(affected):
        b = s.get('batch', batch)
        s.create('batch_freeze', f'{s.seq}/{batch}', dict(batch=batch, at=at, source=source))
        s.put('batch', batch, dict(b, status='frozen', frozen_at=b['frozen_at'] or at,
                                  freeze_recorded_at=s.at, last_freeze_seq=s.seq))
    for order in s.all('order'):
        if order['status'] in {'active', 'blocked', 'paused'} and any(i['batch'] in affected and i['remaining_grams'] for i in order['items']):
            items = [dict(i, reserved=0) if i['batch'] in affected else i for i in order['items']]
            s.put('order', order['id'], dict(order, items=items, status='blocked', reason='MATERIAL_FROZEN'))
    for r in s.all('receipt'):
        if r.get('batch') in affected and r['grams'] and not r.get('superseded_by'):
            reviews.append(risk(s, r, r['batch'], source))
    return reviews


def freeze(s, p):
    b = s.get('batch', p['batch'])
    require(b['kind'] != 'raw', '原料不适用成品冻结')
    return {'code': 'FROZEN', 'basis': freeze_tree(s, b['id'], p['command_id'], s.at)}


def qc(s, p):
    b = s.get('batch', p['batch'])
    require(b['kind'] != 'raw', '原料不适用成品质检')
    measured = integer(p['concentration'])
    sample = p.get('sample_at', s.at)
    require(sample <= s.at and measured <= 10000, '质检时点或测值无效')
    exact = Fraction(b['salt']) * 10000 / b['grams']
    passed = b['min_concentration'] <= measured <= b['max_concentration'] and abs(measured-exact) <= b['tolerance']
    key = p.get('qc', p['command_id'])
    s.create('qc', key, dict(batch=b['id'], sample_at=sample, concentration=measured, exact=str(exact), passed=passed))
    if passed:
        latest = s.get('qc', b['last_qc'], True) if b.get('last_qc') else None
        if latest is None or latest['sample_at'] <= sample:
            s.put('batch', b['id'], dict(b, last_qc=key, status='frozen' if b['status'] == 'frozen' else 'released'))
        return {'code': 'QC_PASSED', 'basis': [key]}
    reviews = freeze_tree(s, b['id'], key, s.at)
    s.put('batch', b['id'], dict(s.get('batch', b['id']), last_qc=key))
    return {'code': 'QC_FAILED', 'basis': [key, *reviews]}


def thaw(s, p):
    b = s.get('batch', p['batch'])
    q = s.get('qc', p['qc'])
    require(b['status'] == 'frozen' and q['batch'] == b['id'] and q['passed'] and b.get('last_qc') == q['id'] and
            q['seq'] > b['last_freeze_seq'] and q['sample_at'] >= b['freeze_recorded_at'], '解冻须有冻结后新合格质检', 'STATE_CONFLICT')
    s.create('thaw', p['command_id'], dict(batch=b['id'], qc=q['id'], at=s.at))
    s.put('batch', b['id'], dict(b, status='released', frozen_at=None))
    return {'code': 'THAWED', 'basis': [q['id'], p['command_id']]}


def permitted(s, batch, direction, at):
    rule = road.rule_at(s, direction, at)
    require(rule and batch['category'] in rule['allowed_materials'], '方向规则禁止该材料', 'MATERIAL_FORBIDDEN')
    return rule


def load(s, p):
    v = s.get('vehicle', p['vehicle'])
    b = s.get('batch', p['batch'])
    tank = s.get('tank', p['tank'])
    grams = integer(p['grams'], 1)
    require(b['status'] == 'released', '批次未放行', 'MATERIAL_UNAVAILABLE')
    require(not any(r['vehicle'] == v['id'] and r['status'] == 'pending' for r in s.all('reconcile')), '车辆有待对账事实', 'RECONCILE_REQUIRED')
    supplied = p.get('directions', [])
    require(isinstance(supplied, list), '目标方向必须为列表')
    directions = {identity(direction) for direction in supplied}
    for order in s.all('order'):
        if order['vehicle'] == v['id'] and order['status'] in {'active','blocked','paused'}:
            directions.update(i['direction'] for i in order['items'] if i['remaining_grams'])
    require(directions, '装车需要目标方向')
    rules = [permitted(s, b, d, s.at)['id'] for d in sorted(directions)]
    location = 'vehicle/' + v['id']
    capacity(s, location, b['id'], grams, v['capacity'])
    salt = withdraw(s, 'tank/' + tank['id'], b['id'], grams, 'load_out', p['command_id'])
    move(s, location, b['id'], grams, salt, 'load_in', p['command_id'])
    s.create('allocation', p['command_id'], dict(vehicle=v['id'], batch=b['id'], tank=tank['id'], grams=grams, rules=rules))
    s.put('vehicle', v['id'], v)
    return {'code': 'LOADED', 'basis': rules}


def reserved(s, vehicle, batch, exclude=None):
    return sum(i['reserved'] for o in s.all('order') if o['id'] != exclude and o['vehicle'] == vehicle
               and o['status'] in {'active','blocked','paused'} for i in o['items'] if i['batch'] == batch)


def return_material(s, p):
    b = s.get('batch', p['batch'])
    v = s.get('vehicle', p['vehicle'])
    t = s.get('tank', p['tank'])
    grams = integer(p['grams'], 1)
    require(not any(r['vehicle'] == v['id'] and r['status'] == 'pending' for r in s.all('reconcile')), '车辆有待对账事实', 'RECONCILE_REQUIRED')
    key = p['return_batch']
    risky = b['status'] != 'released'
    require(not risky or t['isolated'], '可疑退料须进隔离储位', 'ISOLATION_REQUIRED')
    location = 'vehicle/' + v['id']
    require(balance(s, location, b['id'])[0] - reserved(s, v['id'], b['id']) >= grams, '退料量侵占作业预留', 'STOCK_SHORT')
    capacity(s, 'tank/' + t['id'], key, grams, t['capacity'])
    salt = withdraw(s, location, b['id'], grams, 'return_out', key)
    s.create('batch', key, dict(kind='return', category=b['category'], grams=grams, salt=str(salt), parents=[b['id']],
                status='frozen' if risky else 'pending', frozen_at=s.at if risky else None,
                freeze_recorded_at=s.at, last_freeze_seq=s.seq, source_status=b['status'],
                **{k:b[k] for k in ('min_concentration','max_concentration','tolerance')}))
    move(s, 'tank/' + t['id'], key, grams, salt, 'return_in', key)
    s.put('vehicle', v['id'], v)
    return {'code': 'RETURN_ISOLATED' if risky else 'RETURN_PENDING', 'basis': [b['id'], key]}
