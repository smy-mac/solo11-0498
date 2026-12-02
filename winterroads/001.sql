CREATE TABLE commands (
 seq INTEGER PRIMARY KEY, command_id TEXT UNIQUE NOT NULL, operation TEXT NOT NULL,
 payload TEXT NOT NULL, actor TEXT NOT NULL, happened TEXT NOT NULL, received TEXT NOT NULL,
 result TEXT
);
CREATE TABLE entities (
 kind TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL CHECK(version > 0),
 data TEXT NOT NULL, seq INTEGER NOT NULL REFERENCES commands(seq), PRIMARY KEY(kind,id)
);
CREATE TABLE revisions (
 kind TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL, data TEXT NOT NULL,
 seq INTEGER NOT NULL REFERENCES commands(seq), PRIMARY KEY(kind,id,version),
 FOREIGN KEY(kind,id) REFERENCES entities(kind,id)
);
CREATE INDEX revision_seq ON revisions(seq);
CREATE TABLE stock_moves (
 seq INTEGER NOT NULL REFERENCES commands(seq), line INTEGER NOT NULL,
 location TEXT NOT NULL, batch TEXT NOT NULL, grams INTEGER NOT NULL, salt TEXT NOT NULL,
 reason TEXT NOT NULL, reference TEXT NOT NULL, PRIMARY KEY(seq,line)
);
CREATE TABLE fixture_rejections (
 entry TEXT PRIMARY KEY, result TEXT NOT NULL
);
