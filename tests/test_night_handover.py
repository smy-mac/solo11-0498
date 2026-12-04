"""夜班接清雪车的交接选段与交接后补报回归（离线 SQLite，经公开 CLI）。

稳定优先原则（本回归固化的选择）：
  在班次窗口、班次分钟、预计刀耗、材料与路线接续全部可兑现的、沿原派工
  顺序的剩余项子集中，先最大化本班仍能完成的剩余里程；里程相同时沿原派工
  顺序优先保留更靠前的项，再比较预留分钟与掩码，保证同一台账永远得到同一
  安排。该原则保证：
    * 甲(70m/4min，仅接乙) 与 乙丙(40+40m，各3min，乙接丙) 在接班只剩
      6 分钟时是两份互不包含的极大可行安排；里程优先选择乙丙(80m)；
    * 若甲因实际刀耗达不到目标宽度，则含甲的安排全部核验失败，仍接乙丙，
      不会因原路线第一项落选而退掉后两项；
    * 交接签认固定当时整段归属与预留分钟；交接后白班补报只按同一义务身份
      重投影接班派工，已释放的甲不会被重新占回；
    * 补报后剩余项若在当前刀况/分钟/路线下不能全部兑现，复用同一原则保留
      可兑现子集并显式释放其余段。
"""

import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PYTHON = sys.executable or shutil.which('python3') or '/usr/local/bin/python3'
ROOT = Path(__file__).resolve().parent.parent


def at(minute):
    return f'2026-01-08T{8 + minute // 60:02d}:{minute % 60:02d}:00Z'


class NightHandoverRegression(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / 'night.sqlite'
        self.prefix = [PYTHON, '-B', '-m', 'winterroads', '--db', str(self.database)]
        self.call('init')

    def call(self, *args, body=None, error=None):
        cp = subprocess.run(self.prefix + list(args), input=json.dumps(body) if body is not None else None,
                            capture_output=True, text=True, cwd=ROOT)
        self.assertFalse(cp.stderr, cp.stderr)
        response = json.loads(cp.stdout)
        if error:
            self.assertEqual((cp.returncode, response['code']), (2, error), response)
        else:
            self.assertEqual(cp.returncode, 0, response)
        return response

    def cmd(self, cid, minute, version, op, error=None, **data):
        body = dict(command_id=cid, actor='夜班回归调度', at=at(minute), received_at=at(minute),
                    expected_version=version, **data)
        return self.call(*op.split(), body=body, error=error)

    def show(self, kind, key):
        return self.call('show', kind, key)

    def configure_chain(self, prefix, wear_per_pass=10, blade_wear=0):
        """甲70m(4min) -> 乙40m(3min) -> 丙40m(3min)；甲不能直达丙。"""
        roads = [
            dict(direction='甲', length=70, next=['乙']),
            dict(direction='乙', length=40, next=['丙']),
            dict(direction='丙', length=40),
        ]
        directions = []
        for road in roads:
            entry = dict(direction=road['direction'], length=road['length'], physical_width=450,
                         single_width=200, normal_width=300, max_snow=2, evidence_minutes=120,
                         allowed_materials=['盐水'], valid_from=at(0))
            if 'next' in road:
                entry['next'] = road['next']
            directions.append(entry)
        self.cmd(f'{prefix}-road', 0, 0, 'road configure', direction='甲', directions=directions)
        self.cmd(f'{prefix}-vehicle', 0, 0, 'work vehicle', vehicle='夜车', capacity=4000)
        self.cmd(f'{prefix}-blade', 0, 1, 'work blade', vehicle='夜车', blade='夜刀',
                 rated=400, wear_per_pass=wear_per_pass, wear=blade_wear)
        self.cmd(f'{prefix}-day', 0, 0, 'work shift-open', shift='白班', vehicle='夜车',
                 crew='白班员', end_at=at(60), budget=60)
        self.cmd(f'{prefix}-night', 1, 0, 'work shift-open', shift='夜班', vehicle='夜车',
                 crew='夜班员', start_at=at(5), end_at=at(15), budget=6)

    def dispatch_abc(self, cid='dispatch-abc', minute=2, a_target=300, b_target=260, c_target=260):
        return self.cmd(cid, minute, 0, 'work dispatch', order='原派工', vehicle='夜车', shift='白班',
                        items=[
                            dict(direction='甲', start=0, end=70, minutes=4, passes=1, target_width=a_target),
                            dict(direction='乙', start=0, end=40, minutes=3, passes=1, target_width=b_target),
                            dict(direction='丙', start=0, end=40, minutes=3, passes=1, target_width=c_target),
                        ])

    def handover_bc(self, cid, minute=9):
        vehicle_version = self.show('vehicle', '夜车')['version']
        return self.cmd(cid, minute, vehicle_version, 'work handover', vehicle='夜车',
                        from_shift='白班', to_shift='夜班', out_signature='白班员',
                        in_signature='夜班员', balances={})

    def obligation(self, handover, obligation_id):
        return next(o for o in handover['obligations'] if o['obligation'] == obligation_id)

    def test_first_handover_picks_max_meters_bc_and_reserves_minutes_on_successor(self):
        self.configure_chain('ho1')
        self.dispatch_abc()
        ho = self.handover_bc('ho-1')

        self.assertEqual(ho['code'], 'HANDED_OVER')
        report = ho['selection'][0]
        self.assertEqual(report['principle'], 'max_remaining_meters')
        self.assertEqual(report['chosen'], ['原派工/2', '原派工/3'])
        candidates = {tuple(c['obligations']): c for c in report['candidates'] if c['obligations']}
        self.assertEqual((candidates[('原派工/1',)]['feasible'], candidates[('原派工/1',)]['meters'],
                          candidates[('原派工/1',)]['minutes']), (True, 70, 4))
        self.assertEqual((candidates[('原派工/2', '原派工/3')]['feasible'],
                          candidates[('原派工/2', '原派工/3')]['meters'],
                          candidates[('原派工/2', '原派工/3')]['minutes']), (True, 80, 6))
        self.assertFalse(candidates[('原派工/1', '原派工/2', '原派工/3')]['feasible'])
        self.assertEqual(candidates[('原派工/1', '原派工/2', '原派工/3')]['code'], 'TIME_BUDGET')

        # 回执按原派工顺序逐段给出归属与实际预留分钟。
        self.assertEqual([o['obligation'] for o in ho['obligations']],
                         ['原派工/1', '原派工/2', '原派工/3'])
        a = self.obligation(ho, '原派工/1')
        b = self.obligation(ho, '原派工/2')
        c = self.obligation(ho, '原派工/3')
        self.assertEqual((a['status'], a['reason'], a['order']),
                         ('released', 'HANDOVER_PRIORITY', 'ho-1/原派工/released'))
        self.assertEqual((a['segments'][0]['direction'], a['segments'][0]['start'],
                          a['segments'][0]['end'], a['meters']), ('甲', 0, 70, 70))
        self.assertEqual((b['status'], b['order'], b['item'], b['reserved_minutes']),
                         ('inherited', 'ho-1/原派工', 'ho-1/原派工/1', 3))
        self.assertEqual((b['segments'][0]['direction'], b['segments'][0]['start'],
                          b['segments'][0]['end']), ('乙', 0, 40))
        self.assertEqual((c['status'], c['order'], c['item'], c['reserved_minutes']),
                         ('inherited', 'ho-1/原派工', 'ho-1/原派工/2', 3))
        self.assertEqual((c['segments'][0]['direction'], c['segments'][0]['end']), ('丙', 40))

        # 实际继承的义务与预留分钟核到接班派工。
        order = self.show('order', 'ho-1/原派工')['data']
        self.assertEqual(order['status'], 'active')
        self.assertEqual(order['shift'], '夜班')
        self.assertEqual([(i['item'], i['obligation'], i['direction'], i['start'], i['end'],
                           i['remaining_minutes']) for i in order['items']],
                         [('ho-1/原派工/1', '原派工/2', '乙', 0, 40, 3),
                          ('ho-1/原派工/2', '原派工/3', '丙', 0, 40, 3)])
        released = self.show('order', 'ho-1/原派工/released')['data']
        self.assertEqual((released['status'], released['reason']), ('released', 'HANDOVER_UNAVAILABLE'))
        self.assertEqual([i['obligation'] for i in released['items']], ['原派工/1'])

        # 6 分钟窗口被乙丙的 3+3 预留占满；同一辆车转到夜班。
        shift = self.show('shift', '夜班')
        self.assertEqual(shift['data']['status'], 'open')
        self.assertEqual(shift['data']['budget'], 6)
        self.assertEqual(shift['remaining_minutes'], 0)
        self.assertEqual(self.show('vehicle', '夜车')['data']['shift'], '夜班')

        # 交接签认文档本身可查当时的整段归属。
        doc = self.show('handover', 'ho-1')['data']
        self.assertEqual([(o['obligation'], o['status'], o['reserved_minutes']) for o in doc['obligations']],
                         [('原派工/1', 'released', 0), ('原派工/2', 'inherited', 3),
                          ('原派工/3', 'inherited', 3)])
        self.assertEqual(self.call('verify')['errors'], [])

    def test_first_handover_blade_failure_on_first_segment_keeps_later_chain(self):
        self.configure_chain('ho2')
        self.dispatch_abc(a_target=360, b_target=300, c_target=300)
        # 甲在交接前有一笔真实作业回执（首 10 米、5 遍），实际刀耗使刀磨耗到 50：
        # 额定 400、每遍 10，甲目标宽度 360 已达不到（可用 350），乙丙目标 300 仍满足。
        self.cmd('wear-a', 5, 1, 'work receipt', order='原派工', item='原派工/1',
                 start=0, end=10, start_at=at(3), end_at=at(4), minutes=2,
                 clear='success', passes=5, width=380, snow=0, ice=False)
        self.assertEqual(self.show('blade', '夜刀')['data']['wear'], 50)

        ho = self.handover_bc('ho-2')
        report = ho['selection'][0]
        self.assertEqual(report['chosen'], ['原派工/2', '原派工/3'])
        a_candidate = next(c for c in report['candidates'] if c['obligations'] == ['原派工/1'])
        self.assertEqual((a_candidate['feasible'], a_candidate['code']), (False, 'BLADE_LIMIT'))

        a = self.obligation(ho, '原派工/1')
        b = self.obligation(ho, '原派工/2')
        c = self.obligation(ho, '原派工/3')
        self.assertEqual((a['status'], a['reason']), ('released', 'BLADE_LIMIT'))
        self.assertEqual((a['segments'][0]['start'], a['segments'][0]['end']), (10, 70))
        self.assertEqual((b['status'], b['reason'], b['reserved_minutes'], b['segments'][0]['end']),
                         ('inherited', None, 3, 40))
        self.assertEqual((c['status'], c['reason'], c['reserved_minutes'], c['segments'][0]['end']),
                         ('inherited', None, 3, 40))
        order = self.show('order', 'ho-2/原派工')['data']
        self.assertEqual([(i['obligation'], i['direction'], i['start'], i['end'],
                           i['remaining_minutes']) for i in order['items']],
                         [('原派工/2', '乙', 0, 40, 3), ('原派工/3', '丙', 0, 40, 3)])
        self.assertEqual(self.call('verify')['errors'], [])

    def test_second_signed_handover_bc_late_day_receipts_then_c_completes(self):
        self.configure_chain('ho3')
        self.dispatch_abc()
        ho = self.handover_bc('ho-3')
        self.assertEqual(ho['selection'][0]['chosen'], ['原派工/2', '原派工/3'])
        signed_b = self.obligation(ho, '原派工/2')
        self.assertEqual((signed_b['status'], signed_b['reserved_minutes'],
                          signed_b['segments'][0]['start'], signed_b['segments'][0]['end']),
                         ('inherited', 3, 0, 40))

        # 第一笔白班补报：实际作业在交接前，只覆盖乙的前 20 米。
        order_version = self.show('order', '原派工')['version']
        body_r1 = dict(command_id='late-b1', actor='白班调度补报', at=at(10), received_at=at(10),
                       expected_version=order_version, order='原派工', item='原派工/2',
                       start=0, end=20, start_at=at(6), end_at=at(8), minutes=2, clear='success',
                       passes=1, width=320, snow=0, ice=False)
        r1 = self.call('work', 'receipt', body=body_r1)
        self.assertEqual(r1['code'], 'RECEIPT_RECORDED')
        adj1 = r1['adjustment']
        self.assertEqual(adj1['code'], 'HANDOVER_ADJUSTED')
        self.assertEqual([(i['obligation'], i['start'], i['end'], i['remaining_minutes'])
                          for i in adj1['items']],
                         [('原派工/2', 20, 40, 1), ('原派工/3', 0, 40, 3)])
        # 实际分钟与刀耗按原回执规则入白班台账和刀具台账。
        self.assertEqual(self.show('shift', '白班')['data']['consumed'], 2)
        self.assertEqual(self.show('blade', '夜刀')['data']['wear'], 10)
        successor = self.show('order', 'ho-3/原派工')['data']
        self.assertEqual([(i['item'], i['obligation'], i['start'], i['end'], i['remaining_minutes'])
                          for i in successor['items']],
                         [('ho-3/原派工/1', '原派工/2', 20, 40, 1),
                          ('ho-3/原派工/2', '原派工/3', 0, 40, 3)])
        # 重交相同补报只取回原回执，不重复入账。
        replay = self.call('work', 'receipt', body=body_r1)
        self.assertEqual(replay, r1)
        self.assertEqual(self.show('shift', '白班')['data']['consumed'], 2)
        self.assertEqual(len(self.show('order', '原派工')['receipts']), 1)

        # 第二笔白班补报：清完乙的后 20 米；乙从夜班待做清单消失，预留分钟归还。
        order_version = self.show('order', '原派工')['version']
        r2 = self.cmd('late-b2', 12, order_version, 'work receipt', order='原派工', item='原派工/2',
                      start=20, end=40, start_at=at(8), end_at=at(9), minutes=1,
                      clear='success', passes=1, width=310, snow=0, ice=False)
        self.assertEqual(r2['code'], 'RECEIPT_RECORDED')
        self.assertEqual(r2['adjustment']['released'], [])
        self.assertEqual([(i['obligation'], i['start'], i['end'], i['remaining_minutes'])
                          for i in r2['adjustment']['items']],
                         [('原派工/3', 0, 40, 3)])
        successor = self.show('order', 'ho-3/原派工')['data']
        self.assertEqual(successor['status'], 'active')
        self.assertEqual([(i['item'], i['obligation'], i['start'], i['end'], i['remaining_minutes'])
                          for i in successor['items']],
                         [('ho-3/原派工/1', '原派工/3', 0, 40, 3)])
        self.assertEqual(sum(i['remaining_minutes'] for i in successor['items']), 3)
        self.assertEqual(self.show('shift', '白班')['data']['consumed'], 3)
        self.assertEqual(self.show('blade', '夜刀')['data']['wear'], 20)

        # 原签认仍是当时接下整段乙（3 分钟预留），并留有两笔补报调整轨迹；
        # 交接时释放的甲没有被重新占回。
        doc = self.show('handover', 'ho-3')['data']
        self.assertEqual([(o['obligation'], o['status'], o['reserved_minutes']) for o in doc['obligations']],
                         [('原派工/1', 'released', 0), ('原派工/2', 'inherited', 3),
                          ('原派工/3', 'inherited', 3)])
        self.assertEqual([a['receipt'] for a in doc['adjustments']], ['late-b1', 'late-b2'])
        self.assertEqual([a['kept'] for a in doc['adjustments']],
                         [['原派工/2', '原派工/3'], ['原派工/3']])
        self.assertEqual([i['obligation'] for i in successor['items']], ['原派工/3'])
        self.assertEqual(self.show('order', 'ho-3/原派工/released')['data']['status'], 'released')

        # 丙仍在原接班派工上正常报完工（使用调整后的当前项标识）。
        c_item = successor['items'][0]['item']
        succ_version = self.show('order', 'ho-3/原派工')['version']
        r3 = self.cmd('late-c', 14, succ_version, 'work receipt', order='ho-3/原派工', item=c_item,
                      start=0, end=40, start_at=at(10), end_at=at(13), minutes=3,
                      clear='success', passes=1, width=320, snow=0, ice=False)
        self.assertEqual(r3['code'], 'RECEIPT_RECORDED')
        self.assertEqual(r3['status'], 'completed')
        final_order = self.show('order', 'ho-3/原派工')['data']
        self.assertEqual(final_order['status'], 'completed')
        self.assertEqual([r['id'] for r in self.show('order', 'ho-3/原派工')['receipts']], ['late-c'])
        self.assertEqual(self.show('shift', '夜班')['data']['consumed'], 3)
        self.assertEqual(self.show('blade', '夜刀')['data']['wear'], 30)

        # 原有审计核对实际消耗与完成区间。
        audit = self.call('verify')
        self.assertEqual(audit['errors'], [])
        services = {s['obligation']: s['clear'] for s in audit['services']}
        self.assertEqual(services['原派工/1'], dict(assigned_m=70, confirmed_m=0, remaining_m=70))
        self.assertEqual(services['原派工/2'], dict(assigned_m=40, confirmed_m=40, remaining_m=0))
        self.assertEqual(services['原派工/3'], dict(assigned_m=40, confirmed_m=40, remaining_m=0))
        coverage = {d['direction']: d for d in audit['direction_coverage']}
        self.assertEqual(coverage['乙']['spans'], [dict(start=0, end=40)])
        self.assertEqual(coverage['乙']['confirmed_m'], 40)
        self.assertEqual(coverage['丙']['spans'], [dict(start=0, end=40)])
        self.assertEqual(coverage['丙']['confirmed_m'], 40)
        self.assertEqual(sum(s['clear']['confirmed_m'] for s in audit['services']), 80)

        # 全库派工实体只有原派工、接班派工与交接时释放甲的单据：两笔补报始终
        # 挂在原义务身份上，没有另立乙的任务，也没有补报后新冒出来的释放单。
        with sqlite3.connect(self.database) as db:
            order_ids = [r[0] for r in db.execute(
                "SELECT id FROM entities WHERE kind='order' ORDER BY id")]
            receipt_obligations = [r[0] for r in db.execute(
                "SELECT DISTINCT json_extract(data,'$.obligation') FROM entities WHERE kind='receipt'")]
        self.assertEqual(order_ids, ['ho-3/原派工', 'ho-3/原派工/released', '原派工'])
        self.assertEqual(sorted(receipt_obligations), ['原派工/2', '原派工/3'])

    def test_late_report_that_breaks_remaining_feasibility_trims_by_principle(self):
        # 高磨耗率刀具：交接时乙丙在预计磨耗下仍满足宽度；一笔整乙补报实际用
        # 6 遍，刀磨耗到 120，丙目标宽度 300 的可用宽度只剩 280。
        self.configure_chain('ho4', wear_per_pass=20)
        self.dispatch_abc(a_target=300, b_target=260, c_target=300)
        ho = self.handover_bc('ho-4')
        self.assertEqual(ho['selection'][0]['chosen'], ['原派工/2', '原派工/3'])

        order_version = self.show('order', '原派工')['version']
        r1 = self.cmd('trim-b', 10, order_version, 'work receipt', order='原派工', item='原派工/2',
                      start=0, end=40, start_at=at(6), end_at=at(8), minutes=3,
                      clear='success', passes=6, width=300, snow=0, ice=False)
        self.assertEqual(r1['code'], 'RECEIPT_RECORDED')
        self.assertEqual(self.show('blade', '夜刀')['data']['wear'], 120)
        adj = r1['adjustment']
        self.assertEqual(adj['state'], 'released')
        self.assertEqual([(x['obligation'], x['reason']) for x in adj['released']],
                         [('原派工/3', 'BLADE_LIMIT')])
        released_order = self.show('order', 'ho-4/原派工/late-released/trim-b')['data']
        self.assertEqual((released_order['status'], released_order['reason']),
                         ('released', 'LATE_FACT_RELEASED'))
        self.assertEqual([i['obligation'] for i in released_order['items']], ['原派工/3'])
        self.assertEqual(self.show('order', 'ho-4/原派工')['data']['status'], 'released')
        doc = self.show('handover', 'ho-4')['data']
        self.assertEqual(doc['adjustments'][0]['released'][0]['obligation'], '原派工/3')
        self.assertEqual(self.call('verify')['errors'], [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
