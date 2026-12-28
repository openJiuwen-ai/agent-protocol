-- One opaque token per group. The only retry material is a digest of the
-- signed operation. Its response is reconstructed from version, lease and keys.
CREATE TABLE IF NOT EXISTS binding_sessions (
    sid TEXT PRIMARY KEY,
    generation TEXT NOT NULL REFERENCES users(generation) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK(state IN ('pending','cancelled','active','replaced','closed')),
    pending_end INTEGER NOT NULL,
    session_end INTEGER NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    last_method TEXT,
    last_digest TEXT,
    last_kid TEXT,
    route TEXT,
    version INTEGER NOT NULL DEFAULT 0,
    lease_end INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS binding_generation ON binding_sessions(generation);
CREATE INDEX IF NOT EXISTS binding_expiry ON binding_sessions(session_end);
CREATE INDEX IF NOT EXISTS binding_pending ON binding_sessions(pending_end)
    WHERE state IN ('pending','cancelled');

CREATE TABLE IF NOT EXISTS binding_versions (
    generation TEXT PRIMARY KEY REFERENCES users(generation) ON DELETE CASCADE,
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS binding_members (
    sid TEXT NOT NULL REFERENCES binding_sessions(sid) ON DELETE CASCADE,
    agent TEXT NOT NULL,
    position INTEGER NOT NULL,
    assigned INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(sid,agent)
);
CREATE INDEX IF NOT EXISTS binding_agent ON binding_members(agent);
CREATE UNIQUE INDEX IF NOT EXISTS binding_owner ON binding_members(agent) WHERE assigned=1;

-- Lookup callers must compare lease_end against the RPC's snapshot time.
CREATE VIEW IF NOT EXISTS binding_online AS
    SELECT m.agent,s.sid,s.route,s.version,s.lease_end
    FROM binding_members m JOIN binding_sessions s USING(sid)
    WHERE m.assigned=1 AND s.state='active';

-- A retained key has no session after retirement. Never recycle a kid, nor
-- re-register a public key even if its username has since been re-created.
CREATE TABLE IF NOT EXISTS binding_keys (
    kid TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    generation TEXT NOT NULL,
    public_key TEXT NOT NULL UNIQUE,
    sid TEXT REFERENCES binding_sessions(sid) ON DELETE SET NULL,
    position INTEGER NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS binding_key_session ON binding_keys(sid,position);
CREATE INDEX IF NOT EXISTS binding_key_generation ON binding_keys(generation) WHERE sid IS NOT NULL;

-- Each key is valid at most once for each agent. The exclusive upper bound
-- starts at session expiry and may be shortened by a move, retirement or revoke.
CREATE TABLE IF NOT EXISTS binding_grants (
    kid TEXT NOT NULL REFERENCES binding_keys(kid),
    agent TEXT NOT NULL,
    valid_from INTEGER NOT NULL,
    valid_to INTEGER NOT NULL,
    PRIMARY KEY(kid,agent)
);
