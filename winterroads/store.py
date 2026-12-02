import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


class Rejected(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def require(condition, message, code='INVALID'):
    if not condition:
        raise Rejected(code, message)


def timestamp(value):
    require(isinstance(value, str), '时间必须是带时区的字符串')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(parsed.utcoffset() is not None, '时间必须带时区')
    return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')


def plus(value, minutes):
    return (datetime.fromisoformat(value) + timedelta(minutes=minutes)).isoformat(timespec='microseconds')


def integer(value, minimum=0):
    require(type(value) is int and value >= minimum, '整数超出允许范围')
    return value


def identity(value):
    require(isinstance(value, str) and value.strip(), '标识不能为空')
    return value


def dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def normalize(value):
    time_fields = {'at', 'start_at', 'end_at', 'received_at', 'sample_at', 'effective_at',
                   'until_at', 'valid_from', 'valid_until'}
    body = {key: timestamp(item) if key in time_fields and item is not None else item
            for key, item in value.items()}
    if 'directions' in body and isinstance(body['directions'], list):
        body['directions'] = [normalize(item) if isinstance(item, dict) else item for item in body['directions']]
    return body


def overlap(a, b):
    return max(a['start'], b['start']) < min(a['end'], b['end'])


def covers(a, b):
    return a['start'] <= b['start'] and b['end'] <= a['end']


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')

    def close(self):
        self.db.close()

    def init(self):
        with self.transaction():
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            require(version <= 1, '数据库版本过新', 'SCHEMA_VERSION')
            if version == 0:
                migration = Path(__file__).with_name('001.sql').read_text(encoding='utf-8')
                for statement in migration.split(';'):
                    if statement.strip():
                        self.db.execute(statement)
                self.db.execute('PRAGMA user_version=1')
        return {'code': 'INITIALIZED', 'version': 1}

    def transaction(self, write=True):
        from contextlib import contextmanager

        @contextmanager
        def scope():
            self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
        return scope()

    def get(self, kind, key, optional=False):
        row = self.db.execute('SELECT * FROM entities WHERE kind=? AND id=?', (kind, key)).fetchone()
        require(row is not None or optional, f'找不到{kind} {key}', 'NOT_FOUND')
        return self.decode(row) if row else None

    def decode(self, row):
        return dict(json.loads(row['data']), id=row['id'], version=row['version'], seq=row['seq'])

    def all(self, kind, known=None, cutoff=None):
        if known is None and cutoff is None:
            rows = self.db.execute('SELECT * FROM entities WHERE kind=? ORDER BY id', (kind,))
        else:
            rows = self.db.execute('''SELECT * FROM (
                SELECT r.*, ROW_NUMBER() OVER(PARTITION BY id ORDER BY version DESC) AS rank
                FROM revisions r JOIN commands c USING(seq)
                WHERE kind=? AND c.received<=? AND r.seq<=?) WHERE rank=1 ORDER BY id''',
                (kind, known or '\uffff', cutoff if cutoff is not None else 9223372036854775807))
        return [self.decode(row) for row in rows]

    def put(self, kind, key, data):
        identity(key)
        current = self.get(kind, key, True)
        version = current['version'] + 1 if current else 1
        body = dump({k: v for k, v in data.items() if k not in {'id', 'version', 'seq'}})
        values = kind, key, version, body, self.seq
        self.db.execute('''INSERT INTO entities VALUES(?,?,?,?,?) ON CONFLICT(kind,id)
            DO UPDATE SET version=excluded.version,data=excluded.data,seq=excluded.seq''', values)
        self.db.execute('INSERT INTO revisions VALUES(?,?,?,?,?)', values)
        return self.get(kind, key)

    def create(self, kind, key, data):
        require(self.get(kind, key, True) is None, f'标识已存在 {key}', 'CONFLICT')
        return self.put(kind, key, data)

    def run(self, operation, payload, handler, target):
        p = normalize(payload)
        command = identity(p['command_id'])
        actor = identity(p['actor'])
        expected = integer(p['expected_version'])
        at = p['at']
        require(at is not None, '业务时点不能为空')
        received = p.get('received_at') or timestamp(datetime.now(timezone.utc).isoformat())
        require(at <= received, '收到时间早于业务时点')
        canon = dump(p)
        with self.transaction():
            old = self.db.execute('SELECT * FROM commands WHERE command_id=?', (command,)).fetchone()
            if old:
                require(old['payload'] == canon and old['operation'] == operation, '命令标识已用于不同载荷', 'COMMAND_CONFLICT')
                return json.loads(old['result'])
            kind, key = target(p)
            identity(key)
            current = self.get(kind, key, True)
            require(expected == (current['version'] if current else 0), '预期版本已变化', 'VERSION_CONFLICT')
            for ref, version in p.get('versions', {}).items():
                other_kind, other_key = ref.split('/', 1)
                require(self.get(other_kind, other_key)['version'] == integer(version), '关联实体版本已变化', 'VERSION_CONFLICT')
            self.seq = self.db.execute('''INSERT INTO commands(command_id,operation,payload,actor,happened,received)
                VALUES(?,?,?,?,?,?)''', (command, operation, canon, actor, at, received)).lastrowid
            self.line = 0
            self.at, self.received = at, received
            result = handler(self, p)
            entity = self.get(kind, key, True)
            result = dict(result, entity=key, version=entity['version'] if entity else expected,
                          command_id=command, seq=self.seq)
            result.setdefault('basis', [])
            self.db.execute('UPDATE commands SET result=? WHERE seq=?', (dump(result), self.seq))
            return result
