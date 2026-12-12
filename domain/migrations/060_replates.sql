-- 060 换版交接 · 调版单：登记本批工位的装箱与送校情况，并从甲款抽调
-- 指定工位改领乙款。单号确定、工位唯一：同一张调版单对同一工位最多一条
-- 签收，签收重试不重复记领。
-- 领样台账此前只保存 reader 的哈希；保留原始工位号，签单与查询才能写明站号。

ALTER TABLE proof_assignments ADD COLUMN reader_key TEXT;
CREATE INDEX proof_assignments_reader_key
    ON proof_assignments (campaign, variant, reader_key);

CREATE TABLE replates_revisions (
    ref TEXT NOT NULL CHECK(length(ref) BETWEEN 1 AND 80),
    revision INTEGER NOT NULL CHECK(revision > 0),
    withdrawn INTEGER NOT NULL DEFAULT 0 CHECK(withdrawn IN (0,1)),
    source TEXT NOT NULL CHECK(length(source) BETWEEN 1 AND 80),
    prior INTEGER,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    campaign TEXT NOT NULL CHECK(length(campaign) BETWEEN 1 AND 80),
    from_variant TEXT NOT NULL CHECK(length(from_variant) BETWEEN 1 AND 80),
    to_variant TEXT NOT NULL CHECK(length(to_variant) BETWEEN 1 AND 80),
    reason TEXT NOT NULL CHECK(length(reason) BETWEEN 1 AND 400),
    day TEXT NOT NULL DEFAULT '' CHECK(length(day) <= 10),
    lane TEXT NOT NULL DEFAULT '' CHECK(length(lane) <= 80),
    station_count INTEGER NOT NULL CHECK(station_count >= 0),
    packed_count INTEGER NOT NULL CHECK(packed_count >= 0),
    moved_count INTEGER NOT NULL CHECK(moved_count >= 0),
    unpack_trips INTEGER NOT NULL CHECK(unpack_trips >= 0),
    sign_digest TEXT NOT NULL CHECK(length(sign_digest) = 64),
    rank INTEGER NOT NULL,
    score INTEGER NOT NULL CHECK(score BETWEEN 0 AND 100),
    PRIMARY KEY (ref, revision),
    CHECK (prior IS NULL OR prior = revision - 1),
    FOREIGN KEY (ref, prior) REFERENCES replates_revisions (ref, revision)
);

CREATE INDEX replates_by_campaign ON replates_revisions (campaign, ref, revision DESC);
CREATE INDEX replates_by_timestamp ON replates_revisions (recorded_at, ref, revision);

CREATE VIEW replates_current AS
    SELECT r.* FROM replates_revisions AS r
    WHERE r.revision = (
        SELECT MAX(v.revision) FROM replates_revisions AS v WHERE v.ref=r.ref
    );

-- 签单上的工位明细：已装箱的工位改版前要拆箱；moved 的工位再领时改拿乙款。
CREATE TABLE replate_stations (
    replate_ref TEXT NOT NULL,
    replate_revision INTEGER NOT NULL CHECK(replate_revision > 0),
    workstation TEXT NOT NULL CHECK(length(workstation) BETWEEN 1 AND 400),
    position INTEGER NOT NULL CHECK(position >= 0),
    packed INTEGER NOT NULL CHECK(packed IN (0,1)),
    moved INTEGER NOT NULL CHECK(moved IN (0,1)),
    school TEXT NOT NULL CHECK(length(school) BETWEEN 1 AND 200),
    requires_unpack INTEGER NOT NULL CHECK(requires_unpack IN (0,1)),
    PRIMARY KEY (replate_ref, workstation),
    FOREIGN KEY (replate_ref, replate_revision)
        REFERENCES replates_revisions (ref, revision)
);

CREATE INDEX replate_stations_by_workstation
    ON replate_stations (workstation, replate_ref);
CREATE INDEX replate_stations_by_school
    ON replate_stations (replate_ref, school, position);

-- 签收登记：一站一行，(单号, 工位) 唯一，重试只回放既有签收，不重复记领。
CREATE TABLE replate_receipts (
    replate_ref TEXT NOT NULL,
    replate_revision INTEGER NOT NULL CHECK(replate_revision > 0),
    workstation TEXT NOT NULL CHECK(length(workstation) BETWEEN 1 AND 400),
    variant TEXT NOT NULL CHECK(length(variant) BETWEEN 1 AND 80),
    day TEXT NOT NULL CHECK(length(day) BETWEEN 1 AND 10),
    lane TEXT NOT NULL CHECK(length(lane) BETWEEN 1 AND 80),
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (replate_ref, workstation),
    FOREIGN KEY (replate_ref, replate_revision)
        REFERENCES replates_revisions (ref, revision)
);

CREATE INDEX replate_receipts_by_variant
    ON replate_receipts (replate_ref, variant);
