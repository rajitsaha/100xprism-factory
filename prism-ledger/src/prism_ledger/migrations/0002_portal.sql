-- 0002: portal accounts, machines, browser sessions and audit. Existing data is unchanged.
--
-- Roles. ledger_user holds every privilege a signed-in member needs and cannot log in.
-- portal_login is the portal's own login: it holds nothing itself (NOINHERIT), so a query
-- that has not switched to ledger_user with the caller's verified claims can read nothing.
-- Supabase's API roles (anon, authenticated) get no privileges on schema ledger.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_user') THEN
    CREATE ROLE ledger_user NOLOGIN NOINHERIT;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'portal_login') THEN
    CREATE ROLE portal_login LOGIN NOINHERIT NOBYPASSRLS NOCREATEROLE NOCREATEDB;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
    EXECUTE 'REVOKE ALL ON SCHEMA ledger FROM anon';
    EXECUTE 'REVOKE ALL ON ALL TABLES IN SCHEMA ledger FROM anon';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
    EXECUTE 'REVOKE ALL ON SCHEMA ledger FROM authenticated';
    EXECUTE 'REVOKE ALL ON ALL TABLES IN SCHEMA ledger FROM authenticated';
  END IF;
END $$;
ALTER ROLE portal_login NOINHERIT NOBYPASSRLS NOCREATEROLE NOCREATEDB;
GRANT ledger_user TO portal_login;
REVOKE ALL ON SCHEMA ledger FROM PUBLIC;
GRANT USAGE ON SCHEMA ledger TO ledger_user, portal_login;

CREATE TABLE IF NOT EXISTS ledger.settings (
  key    TEXT PRIMARY KEY,
  value  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger.members (
  user_id       UUID PRIMARY KEY,
  email         TEXT NOT NULL,
  provider      TEXT,
  role          TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
  status        TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'active', 'declined', 'suspended')),
  requested_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  decided_by    UUID,
  decided_at    TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS ledger.allowed_emails (
  kind      TEXT NOT NULL CHECK (kind IN ('email', 'domain')),
  value     TEXT NOT NULL CHECK (value = lower(value)),
  added_by  UUID,
  added_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (kind, value)
);

CREATE TABLE IF NOT EXISTS ledger.devices (
  id            TEXT PRIMARY KEY,
  user_id       UUID NOT NULL,
  name          TEXT NOT NULL,
  os            TEXT,
  cli_version   TEXT,
  token_hmac    TEXT NOT NULL,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at  TIMESTAMPTZ,
  last_ip       TEXT,
  revoked_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS devices_user ON ledger.devices (user_id);

-- A machine asking to be connected (prism-ledger login). Loopback requests are redeemed
-- with a grant that only reaches the requesting machine's own 127.0.0.1 listener;
-- device-code requests are approved by typing the code shown in the terminal.
CREATE TABLE IF NOT EXISTS ledger.device_requests (
  id             TEXT PRIMARY KEY,
  mode           TEXT NOT NULL CHECK (mode IN ('loopback', 'device')),
  verifier_hash  TEXT NOT NULL,
  user_code      TEXT NOT NULL UNIQUE,
  machine        TEXT NOT NULL,
  os             TEXT,
  cli_version    TEXT,
  ip             TEXT,
  port           INTEGER CHECK (port BETWEEN 1024 AND 65535),
  requested_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at     TIMESTAMPTZ NOT NULL,
  decision       TEXT CHECK (decision IN ('approved', 'denied')),
  decided_by     UUID,
  decided_at     TIMESTAMPTZ,
  grant_hash     TEXT,
  device_id      TEXT,
  consumed_at    TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS ledger.portal_sessions (
  id_hash     TEXT PRIMARY KEY,
  user_id     UUID NOT NULL,
  aal         TEXT NOT NULL DEFAULT 'aal1',
  csrf        TEXT NOT NULL,
  sb_access   TEXT,
  sb_refresh  TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_seen   TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS portal_sessions_user ON ledger.portal_sessions (user_id);

CREATE TABLE IF NOT EXISTS ledger.audit (
  id      BIGSERIAL PRIMARY KEY,
  at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  actor   UUID,
  action  TEXT NOT NULL,
  target  TEXT,
  detail  JSONB
);
CREATE INDEX IF NOT EXISTS audit_target ON ledger.audit (target, at DESC);

-- Members' auth rows, when this database is a Supabase project.
DO $$
BEGIN
  IF to_regclass('auth.users') IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM pg_constraint WHERE conname = 'members_user_fk') THEN
    ALTER TABLE ledger.members ADD CONSTRAINT members_user_fk
      FOREIGN KEY (user_id) REFERENCES auth.users (id) ON DELETE CASCADE;
  END IF;
END $$;

-- ------------------------------------------------------------------ identity helpers
-- The portal sets request.jwt.claims (transaction-local) to the verified caller:
-- {"sub": user id, "aal": "aal1"|"aal2", "scope": "all" | user id (admins only)}.

CREATE OR REPLACE FUNCTION ledger.claims() RETURNS jsonb
  LANGUAGE sql STABLE SET search_path = '' AS $$
  SELECT COALESCE(NULLIF(current_setting('request.jwt.claims', true), '')::jsonb, '{}'::jsonb)
$$;

CREATE OR REPLACE FUNCTION ledger.uid() RETURNS uuid
  LANGUAGE sql STABLE SET search_path = '' AS $$
  SELECT NULLIF(ledger.claims()->>'sub', '')::uuid
$$;

CREATE OR REPLACE FUNCTION ledger.scope() RETURNS text
  LANGUAGE sql STABLE SET search_path = '' AS $$
  SELECT ledger.claims()->>'scope'
$$;

CREATE OR REPLACE FUNCTION ledger.is_active() RETURNS boolean
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT EXISTS (SELECT 1 FROM ledger.members WHERE user_id = ledger.uid() AND status = 'active')
$$;

-- Admin rights need an active admin account and a session verified with a second factor.
CREATE OR REPLACE FUNCTION ledger.is_admin() RETURNS boolean
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT ledger.claims()->>'aal' = 'aal2' AND EXISTS (
    SELECT 1 FROM ledger.members WHERE user_id = ledger.uid() AND status = 'active' AND role = 'admin')
$$;

-- Internal: called only by the definer functions below (members cannot execute it).
CREATE OR REPLACE FUNCTION ledger.audit_write(p_action text, p_target text, p_detail jsonb)
  RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = '' AS $$
  INSERT INTO ledger.audit (actor, action, target, detail) VALUES (ledger.uid(), p_action, p_target, p_detail)
$$;

-- An admin looking at someone else's data ('all' or a member id) is recorded before the read.
CREATE OR REPLACE FUNCTION ledger.audit_admin_view(p_scope text)
  RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
  IF NOT ledger.is_admin() THEN
    RAISE EXCEPTION 'admin only' USING ERRCODE = '42501';
  END IF;
  IF p_scope <> 'all' AND NOT EXISTS (SELECT 1 FROM ledger.members WHERE user_id::text = p_scope) THEN
    RAISE EXCEPTION 'no such member' USING ERRCODE = 'P0002';
  END IF;
  PERFORM ledger.audit_write('admin.view', p_scope, NULL);
END $$;

-- ------------------------------------------------------------------ members
-- Called by the portal after Supabase Auth has verified the sign-in. p_verified is true
-- only for a confirmed email; p_hd is Google's Workspace domain claim, when present.
CREATE OR REPLACE FUNCTION ledger.ensure_member(p_uid uuid, p_email text, p_verified boolean,
                                                p_provider text, p_hd text)
  RETURNS TABLE (role text, status text) LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
  v_email text := lower(trim(p_email));
  v_domain text := split_part(lower(trim(p_email)), '@', 2);
  v_status text := 'pending';
  v_role text := 'user';
BEGIN
  IF EXISTS (SELECT 1 FROM ledger.members m WHERE m.user_id = p_uid) THEN
    -- A pending account becomes active once its email is confirmed and allowed.
    IF p_verified AND (EXISTS (SELECT 1 FROM ledger.allowed_emails a WHERE a.kind = 'email' AND a.value = v_email)
        OR (p_provider = 'google' AND lower(p_hd) = v_domain
            AND EXISTS (SELECT 1 FROM ledger.allowed_emails a WHERE a.kind = 'domain' AND a.value = v_domain))) THEN
      UPDATE ledger.members m SET status = 'active', decided_at = now()
        WHERE m.user_id = p_uid AND m.status = 'pending';
    END IF;
    RETURN QUERY SELECT m.role, m.status FROM ledger.members m WHERE m.user_id = p_uid;
    RETURN;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('ledger.ensure_member'));
  IF p_verified AND v_email = (SELECT s.value FROM ledger.settings s WHERE s.key = 'bootstrap_admin_email')
      AND NOT EXISTS (SELECT 1 FROM ledger.settings s WHERE s.key = 'bootstrap_owner') THEN
    v_role := 'admin';  -- bound once, to the first verified sign-in with that email
    v_status := 'active';
    INSERT INTO ledger.settings (key, value) VALUES ('bootstrap_owner', p_uid::text);
  ELSIF p_verified AND (EXISTS (SELECT 1 FROM ledger.allowed_emails a WHERE a.kind = 'email' AND a.value = v_email)
        OR (p_provider = 'google' AND lower(p_hd) = v_domain
            AND EXISTS (SELECT 1 FROM ledger.allowed_emails a WHERE a.kind = 'domain' AND a.value = v_domain))) THEN
    v_status := 'active';
  END IF;
  INSERT INTO ledger.members (user_id, email, provider, role, status, decided_at)
    VALUES (p_uid, v_email, p_provider, v_role, v_status, CASE WHEN v_status = 'active' THEN now() END);
  INSERT INTO ledger.audit (actor, action, target, detail)
    VALUES (p_uid, 'member.signup', p_uid::text, jsonb_build_object('status', v_status, 'role', v_role,
                                                                     'provider', p_provider));
  RETURN QUERY SELECT v_role, v_status;
END $$;

CREATE OR REPLACE FUNCTION ledger.admin_set_member(p_target uuid, p_role text, p_status text)
  RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
  v_old ledger.members;
BEGIN
  IF NOT ledger.is_admin() THEN
    RAISE EXCEPTION 'admin only' USING ERRCODE = '42501';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtext('ledger.ensure_member'));
  SELECT * INTO v_old FROM ledger.members WHERE user_id = p_target FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no such member' USING ERRCODE = 'P0002';
  END IF;
  IF v_old.role = 'admin' AND v_old.status = 'active' AND (p_role <> 'admin' OR p_status <> 'active')
      AND (SELECT count(*) FROM ledger.members WHERE role = 'admin' AND status = 'active') <= 1 THEN
    RAISE EXCEPTION 'the last active admin cannot be removed' USING ERRCODE = '23514';
  END IF;
  UPDATE ledger.members SET role = p_role, status = p_status, decided_by = ledger.uid(), decided_at = now()
    WHERE user_id = p_target;
  IF p_status <> 'active' THEN
    DELETE FROM ledger.portal_sessions WHERE user_id = p_target;
  END IF;
  PERFORM ledger.audit_write('member.set', p_target::text,
    jsonb_build_object('from', jsonb_build_object('role', v_old.role, 'status', v_old.status),
                       'to', jsonb_build_object('role', p_role, 'status', p_status)));
END $$;

CREATE OR REPLACE FUNCTION ledger.admin_allow(p_kind text, p_value text, p_allow boolean)
  RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
  IF NOT ledger.is_admin() THEN
    RAISE EXCEPTION 'admin only' USING ERRCODE = '42501';
  END IF;
  IF p_allow THEN
    INSERT INTO ledger.allowed_emails (kind, value, added_by) VALUES (p_kind, lower(trim(p_value)), ledger.uid())
      ON CONFLICT DO NOTHING;
  ELSE
    DELETE FROM ledger.allowed_emails WHERE kind = p_kind AND value = lower(trim(p_value));
  END IF;
  PERFORM ledger.audit_write(CASE WHEN p_allow THEN 'allow.add' ELSE 'allow.remove' END, p_kind || ':' || lower(p_value), NULL);
END $$;

-- ------------------------------------------------------------------ browser sessions
CREATE OR REPLACE FUNCTION ledger.session_create(p_hash text, p_uid uuid, p_aal text, p_csrf text,
                                                 p_access text, p_refresh text, p_ttl interval)
  RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = '' AS $$
  DELETE FROM ledger.portal_sessions WHERE expires_at < now();
  INSERT INTO ledger.portal_sessions (id_hash, user_id, aal, csrf, sb_access, sb_refresh, expires_at)
    VALUES (p_hash, p_uid, p_aal, p_csrf, p_access, p_refresh, now() + p_ttl);
$$;

-- The session's member, refreshed on every request; idle sessions end after p_idle.
CREATE OR REPLACE FUNCTION ledger.session_get(p_hash text, p_idle interval)
  RETURNS TABLE (user_id uuid, aal text, csrf text, email text, role text, status text)
  LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
  UPDATE ledger.portal_sessions s SET last_seen = now()
    WHERE s.id_hash = p_hash AND s.expires_at > now() AND s.last_seen > now() - p_idle;
  RETURN QUERY SELECT s.user_id, s.aal, s.csrf, m.email, m.role, m.status
    FROM ledger.portal_sessions s JOIN ledger.members m ON m.user_id = s.user_id
    WHERE s.id_hash = p_hash AND s.expires_at > now() AND s.last_seen > now() - p_idle;
END $$;

CREATE OR REPLACE FUNCTION ledger.session_tokens(p_hash text)
  RETURNS TABLE (access text, refresh text) LANGUAGE sql SECURITY DEFINER SET search_path = '' AS $$
  SELECT sb_access, sb_refresh FROM ledger.portal_sessions WHERE id_hash = p_hash AND expires_at > now()
$$;

CREATE OR REPLACE FUNCTION ledger.session_update(p_hash text, p_aal text, p_access text, p_refresh text)
  RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = '' AS $$
  UPDATE ledger.portal_sessions SET aal = p_aal, sb_access = p_access, sb_refresh = p_refresh
    WHERE id_hash = p_hash AND expires_at > now()
$$;

CREATE OR REPLACE FUNCTION ledger.session_delete(p_hash text)
  RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = '' AS $$
  DELETE FROM ledger.portal_sessions WHERE id_hash = p_hash
$$;

-- ------------------------------------------------------------------ machines
CREATE OR REPLACE FUNCTION ledger.device_request_create(p_id text, p_mode text, p_verifier_hash text,
    p_user_code text, p_machine text, p_os text, p_cli text, p_ip text, p_port integer, p_ttl interval)
  RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
  DELETE FROM ledger.device_requests WHERE expires_at < now() - interval '1 day';
  IF (SELECT count(*) FROM ledger.device_requests WHERE ip = p_ip AND requested_at > now() - interval '10 minutes') >= 10 THEN
    RAISE EXCEPTION 'too many requests' USING ERRCODE = '53400';
  END IF;
  IF (p_mode = 'loopback') <> (p_port IS NOT NULL) THEN
    RAISE EXCEPTION 'a loopback request needs its port, a device-code request none' USING ERRCODE = '22023';
  END IF;
  INSERT INTO ledger.device_requests (id, mode, verifier_hash, user_code, machine, os, cli_version, ip, port, expires_at)
    VALUES (p_id, p_mode, p_verifier_hash, p_user_code, left(p_machine, 100), left(p_os, 60), left(p_cli, 40),
            left(p_ip, 64), p_port, now() + p_ttl);
END $$;

-- What the approval page shows. A loopback request is found by its id; a device-code
-- request only by the code the person typed.
CREATE OR REPLACE FUNCTION ledger.device_request_show(p_id text, p_user_code text)
  RETURNS TABLE (id text, mode text, user_code text, machine text, os text, cli_version text, ip text,
                 requested_at timestamptz, expires_at timestamptz, decision text, port integer)
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT r.id, r.mode, r.user_code, r.machine, r.os, r.cli_version, r.ip, r.requested_at, r.expires_at, r.decision,
         r.port
  FROM ledger.device_requests r
  WHERE ledger.is_active() AND r.consumed_at IS NULL
    AND ((p_id IS NOT NULL AND r.id = p_id AND r.mode = 'loopback')
      OR (p_user_code IS NOT NULL AND r.user_code = upper(p_user_code)))
$$;

-- Decided by the same rule the page looks it up by: a loopback request by its id, a
-- device-code request only together with the code the person typed.
CREATE OR REPLACE FUNCTION ledger.device_request_decide(p_id text, p_user_code text, p_approve boolean,
                                                        p_grant_hash text)
  RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
  v ledger.device_requests;
BEGIN
  IF NOT ledger.is_active() THEN
    RAISE EXCEPTION 'active members only' USING ERRCODE = '42501';
  END IF;
  SELECT * INTO v FROM ledger.device_requests r WHERE r.id = p_id
    AND (r.mode = 'loopback' OR r.user_code = upper(COALESCE(p_user_code, ''))) FOR UPDATE;
  IF NOT FOUND OR v.consumed_at IS NOT NULL THEN
    RETURN 'missing';
  ELSIF v.expires_at < now() THEN
    RETURN 'expired';
  ELSIF v.decision IS NOT NULL THEN
    RETURN v.decision;
  END IF;
  UPDATE ledger.device_requests SET decision = CASE WHEN p_approve THEN 'approved' ELSE 'denied' END,
         decided_by = ledger.uid(), decided_at = now(), grant_hash = CASE WHEN p_approve THEN p_grant_hash END
    WHERE id = p_id;
  PERFORM ledger.audit_write(CASE WHEN p_approve THEN 'device.approve' ELSE 'device.deny' END, ledger.uid()::text,
                             jsonb_build_object('machine', v.machine, 'ip', v.ip, 'mode', v.mode));
  RETURN CASE WHEN p_approve THEN 'approved' ELSE 'denied' END;
END $$;

-- The CLI exchanges its verifier (and, for loopback, the grant it received) for a device.
-- Returns the outcome; on 'approved' the device row now exists with p_token_hmac.
CREATE OR REPLACE FUNCTION ledger.device_redeem(p_id text, p_verifier_hash text, p_grant_hash text,
                                                p_device_id text, p_token_hmac text)
  RETURNS TABLE (outcome text, user_id uuid, machine text)
  LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
  v ledger.device_requests;
  v_status text;
BEGIN
  SELECT * INTO v FROM ledger.device_requests r WHERE r.id = p_id FOR UPDATE;
  IF NOT FOUND OR v.verifier_hash <> p_verifier_hash OR v.consumed_at IS NOT NULL THEN
    RETURN QUERY SELECT 'missing'::text, NULL::uuid, NULL::text; RETURN;
  ELSIF v.decision = 'denied' THEN
    RETURN QUERY SELECT 'denied'::text, NULL::uuid, NULL::text; RETURN;
  ELSIF v.expires_at < now() THEN
    RETURN QUERY SELECT 'expired'::text, NULL::uuid, NULL::text; RETURN;
  ELSIF v.decision IS NULL THEN
    RETURN QUERY SELECT 'waiting'::text, NULL::uuid, NULL::text; RETURN;
  ELSIF v.mode = 'loopback' AND (p_grant_hash IS NULL OR v.grant_hash <> p_grant_hash) THEN
    RETURN QUERY SELECT 'missing'::text, NULL::uuid, NULL::text; RETURN;
  END IF;
  SELECT m.status INTO v_status FROM ledger.members m WHERE m.user_id = v.decided_by;
  IF v_status IS DISTINCT FROM 'active' THEN
    RETURN QUERY SELECT 'account_pending'::text, NULL::uuid, NULL::text; RETURN;
  END IF;
  INSERT INTO ledger.devices (id, user_id, name, os, cli_version, token_hmac, last_ip)
    VALUES (p_device_id, v.decided_by, v.machine, v.os, v.cli_version, p_token_hmac, v.ip);
  UPDATE ledger.device_requests SET consumed_at = now(), device_id = p_device_id WHERE id = p_id;
  INSERT INTO ledger.audit (actor, action, target, detail)
    VALUES (v.decided_by, 'device.connect', v.decided_by::text, jsonb_build_object('device', p_device_id, 'machine', v.machine));
  RETURN QUERY SELECT 'approved'::text, v.decided_by, v.machine;
END $$;

-- An upload's device: its owner and registered name, if it may still upload.
CREATE OR REPLACE FUNCTION ledger.device_lookup(p_id text, p_idle interval)
  RETURNS TABLE (user_id uuid, name text, token_hmac text)
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT d.user_id, d.name, d.token_hmac FROM ledger.devices d JOIN ledger.members m ON m.user_id = d.user_id
  WHERE d.id = p_id AND d.revoked_at IS NULL AND m.status = 'active'
    AND COALESCE(d.last_used_at, d.created_at) > now() - p_idle
$$;

CREATE OR REPLACE FUNCTION ledger.device_touch(p_id text, p_ip text)
  RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = '' AS $$
  UPDATE ledger.devices SET last_used_at = now(), last_ip = left(p_ip, 64) WHERE id = p_id
$$;

CREATE OR REPLACE FUNCTION ledger.device_update(p_id text, p_name text, p_revoke boolean)
  RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
  UPDATE ledger.devices d SET name = COALESCE(left(NULLIF(trim(p_name), ''), 100), d.name),
         revoked_at = CASE WHEN p_revoke THEN COALESCE(d.revoked_at, now()) ELSE d.revoked_at END
    WHERE d.id = p_id AND (d.user_id = ledger.uid() OR ledger.is_admin()) AND ledger.is_active();
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  PERFORM ledger.audit_write(CASE WHEN p_revoke THEN 'device.revoke' ELSE 'device.rename' END,
                             (SELECT d.user_id::text FROM ledger.devices d WHERE d.id = p_id),
                             jsonb_build_object('device', p_id));
  RETURN true;
END $$;

-- ------------------------------------------------------------------ row security
ALTER TABLE ledger.settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE ledger.settings FORCE ROW LEVEL SECURITY;
ALTER TABLE ledger.members ENABLE ROW LEVEL SECURITY;
ALTER TABLE ledger.members FORCE ROW LEVEL SECURITY;
ALTER TABLE ledger.allowed_emails ENABLE ROW LEVEL SECURITY;
ALTER TABLE ledger.allowed_emails FORCE ROW LEVEL SECURITY;
ALTER TABLE ledger.devices ENABLE ROW LEVEL SECURITY;
ALTER TABLE ledger.devices FORCE ROW LEVEL SECURITY;
ALTER TABLE ledger.device_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE ledger.device_requests FORCE ROW LEVEL SECURITY;
ALTER TABLE ledger.portal_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE ledger.portal_sessions FORCE ROW LEVEL SECURITY;
ALTER TABLE ledger.audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE ledger.audit FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS members_read ON ledger.members;
CREATE POLICY members_read ON ledger.members FOR SELECT TO ledger_user
  USING (user_id = (SELECT ledger.uid()) OR (SELECT ledger.is_admin()));
DROP POLICY IF EXISTS allowed_read ON ledger.allowed_emails;
CREATE POLICY allowed_read ON ledger.allowed_emails FOR SELECT TO ledger_user
  USING ((SELECT ledger.is_admin()));
DROP POLICY IF EXISTS devices_read ON ledger.devices;
CREATE POLICY devices_read ON ledger.devices FOR SELECT TO ledger_user
  -- An admin who chose a scope (audited) sees exactly that scope's machines; otherwise your own.
  USING ((SELECT ledger.is_active()) AND CASE WHEN (SELECT ledger.is_admin()) AND (SELECT ledger.scope()) IS NOT NULL
    THEN (SELECT ledger.scope()) = 'all' OR (SELECT ledger.scope()) = user_id::text
    ELSE user_id = (SELECT ledger.uid()) END);
DROP POLICY IF EXISTS audit_read ON ledger.audit;
CREATE POLICY audit_read ON ledger.audit FOR SELECT TO ledger_user
  USING ((SELECT ledger.is_admin()) OR ((SELECT ledger.is_active())
    AND (target = (SELECT ledger.uid())::text OR (action = 'admin.view' AND target = 'all'))));

GRANT SELECT ON ledger.members, ledger.allowed_emails, ledger.devices, ledger.audit TO ledger_user;

-- Functions: nobody by default; members through ledger_user; the portal login for the
-- few it needs before it knows who is calling (sign-in, sessions, machine sign-in).
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA ledger FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ledger.claims(), ledger.uid(), ledger.scope(), ledger.is_active(), ledger.is_admin(),
  ledger.audit_admin_view(text), ledger.admin_set_member(uuid, text, text),
  ledger.admin_allow(text, text, boolean), ledger.device_request_show(text, text),
  ledger.device_request_decide(text, text, boolean, text), ledger.device_update(text, text, boolean)
  TO ledger_user;
GRANT EXECUTE ON FUNCTION ledger.claims(), ledger.uid(),
  ledger.ensure_member(uuid, text, boolean, text, text),
  ledger.session_create(text, uuid, text, text, text, text, interval), ledger.session_get(text, interval),
  ledger.session_tokens(text), ledger.session_update(text, text, text, text), ledger.session_delete(text),
  ledger.device_request_create(text, text, text, text, text, text, text, text, integer, interval),
  ledger.device_redeem(text, text, text, text, text), ledger.device_lookup(text, interval),
  ledger.device_touch(text, text)
  TO portal_login;
