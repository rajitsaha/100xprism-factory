"""Isolation is enforced by Postgres itself: every check here runs with no application filter."""

import json
import secrets
import uuid
from contextlib import contextmanager

import pytest

from prism_ledger import collect as c
from prism_ledger import migrate
from test_lineage import OWNER, env, factory, ledger, server  # noqa: F401  (fixtures)

B = "00000000-0000-4000-8000-00000000000b"
C = "00000000-0000-4000-8000-00000000000c"
PASSWORD = secrets.token_urlsafe(32)
DATA_TABLES = ("raw_rows", "raw_history", "session_usage", "runs", "sources_seen", "owner_versions")
VIEWS = ("factory_usage", "factory_infra_costs", "spend_by_task", "spend_by_day", "session_tokens_by_day")


@pytest.fixture
def portal(ledger):
    """The ledger reached as the portal's own login (no privileges of its own)."""
    migrate.set_portal_password(ledger, PASSWORD)
    return ledger.replace("postgres:t@", f"portal_login:{PASSWORD}@", 1)


@contextmanager
def owner_db(url):
    import psycopg
    with psycopg.connect(url, autocommit=True) as pg:
        yield pg


@contextmanager
def member(portal_url, uid, aal="aal1", scope=None):
    """One request as a signed-in member: role switch plus verified claims, transaction-local."""
    import psycopg
    with psycopg.connect(portal_url, prepare_threshold=None) as pg:
        with pg.transaction():
            pg.execute("SET LOCAL ROLE ledger_user")
            claims = {"sub": uid, "aal": aal, **({"scope": scope} if scope else {})}
            pg.execute("SELECT set_config('request.jwt.claims', %s, true)", (json.dumps(claims),))
            yield pg


def add_member(url, uid, email, role="user", status="active"):
    with owner_db(url) as pg:
        pg.execute("INSERT INTO ledger.members (user_id, email, role, status) VALUES (%s, %s, %s, %s)",
                   (uid, email, role, status))


def two_owners(env, ledger, monkeypatch):
    """Owner A and member B each collect a machine called "mac" with different data."""
    env(factory(repo="github.com/a/a"), "a")
    c.collect(ledger)
    add_member(ledger, B, "b@example.com")
    monkeypatch.setenv("PRISM_LEDGER_OWNER_ID", B)
    env(factory(repo="github.com/b/b", invocations=("INV-b1",), cost="9"), "b")
    c.collect(ledger)
    monkeypatch.delenv("PRISM_LEDGER_OWNER_ID")


def test_catalog_forces_row_security_everywhere(ledger, portal):
    with owner_db(ledger) as pg:
        tables = pg.execute("""SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'ledger' AND c.relkind = 'r'""").fetchall()
        assert len(tables) == 16 and all(r[1] and r[2] for r in tables), tables
        views = pg.execute("""SELECT c.relname, c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'ledger' AND c.relkind IN ('v', 'm')""").fetchall()
        assert {v[0] for v in views} == set(VIEWS)
        assert all("security_invoker=true" in (v[1] or []) for v in views)
        role = pg.execute("""SELECT rolinherit, rolbypassrls, rolcreaterole, rolsuper, rolcanlogin
                             FROM pg_roles WHERE rolname = 'portal_login'""").fetchone()
        assert role == (False, False, False, False, True)
        assert not any(pg.execute("SELECT has_table_privilege('portal_login', %s, 'SELECT')",
                                  (f"ledger.{t[0]}",)).fetchone()[0] for t in tables)


def test_each_member_reads_only_their_own_rows(env, ledger, portal, monkeypatch):
    two_owners(env, ledger, monkeypatch)
    for uid, repo in ((OWNER, "github.com/a/a"), (B, "github.com/b/b")):
        with member(portal, uid) as pg:
            for t in (*DATA_TABLES, *VIEWS):
                owners = {r[0] for r in pg.execute(f"SELECT DISTINCT owner_id::text FROM ledger.{t}")}
                assert owners <= {uid}, (t, owners)
            assert {r[0] for r in pg.execute("SELECT repo FROM ledger.factory_usage")} == {repo}
            assert pg.execute("SELECT count(*) FROM ledger.raw_rows").fetchone()[0] > 0


def test_admin_scope_needs_a_second_factor_and_is_explicit(env, ledger, portal, monkeypatch):
    two_owners(env, ledger, monkeypatch)
    owners = "SELECT DISTINCT owner_id::text FROM ledger.raw_rows"
    with member(portal, OWNER, aal="aal1", scope="all") as pg:  # no second factor: own rows only
        assert {r[0] for r in pg.execute(owners)} == {OWNER}
    with member(portal, OWNER, aal="aal2") as pg:  # no scope: own rows only
        assert {r[0] for r in pg.execute(owners)} == {OWNER}
    with member(portal, OWNER, aal="aal2", scope="all") as pg:
        assert {r[0] for r in pg.execute(owners)} == {OWNER, B}
        assert len({r[0] for r in pg.execute("SELECT repo FROM ledger.factory_usage")}) == 2
    with member(portal, OWNER, aal="aal2", scope=B) as pg:  # one member: theirs only, not mixed with the admin's
        assert {r[0] for r in pg.execute(owners)} == {B}
    with member(portal, B, aal="aal2", scope="all") as pg:  # not an admin
        assert {r[0] for r in pg.execute(owners)} == {B}


@pytest.mark.parametrize("status", ["pending", "declined", "suspended"])
def test_inactive_accounts_read_and_write_nothing(env, ledger, portal, monkeypatch, status):
    import psycopg
    two_owners(env, ledger, monkeypatch)
    with owner_db(ledger) as pg:
        pg.execute("UPDATE ledger.members SET status = %s WHERE user_id = %s", (status, B))
    with member(portal, B) as pg:
        for t in (*DATA_TABLES, *VIEWS, "devices", "audit"):
            assert pg.execute(f"SELECT count(*) FROM ledger.{t}").fetchone()[0] == 0, t
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B) as pg:
        pg.execute("INSERT INTO ledger.runs (owner_id, host) VALUES (%s, 'x')", (B,))


def test_forged_owner_reset_role_and_self_promotion_fail(env, ledger, portal, monkeypatch):
    import psycopg
    two_owners(env, ledger, monkeypatch)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B) as pg:
        pg.execute("INSERT INTO ledger.runs (owner_id, host) VALUES (%s, 'x')", (OWNER,))
    with member(portal, B) as pg:  # updating someone else's rows touches nothing
        assert pg.execute("UPDATE ledger.raw_rows SET row_hash = 'x' WHERE owner_id = %s", (OWNER,)).rowcount == 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B) as pg:
        pg.execute("DELETE FROM ledger.raw_history")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B) as pg:
        pg.execute("UPDATE ledger.members SET role = 'admin' WHERE user_id = %s", (B,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B) as pg:
        pg.execute("RESET ROLE")
        pg.execute("SELECT count(*) FROM ledger.raw_rows")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), psycopg.connect(portal) as pg:
        pg.execute("SELECT count(*) FROM ledger.raw_rows")  # the login itself holds nothing
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B) as pg:
        pg.execute("SELECT ledger.admin_set_member(%s, 'admin', 'active')", (B,))


def ensure(portal, uid, email, verified=True, provider="email", hd=None):
    import psycopg
    with psycopg.connect(portal) as pg:
        return pg.execute("SELECT * FROM ledger.ensure_member(%s, %s, %s, %s, %s)",
                          (uid, email, verified, provider, hd)).fetchone()


def test_sign_up_rules(server):
    import psycopg
    url = f"{server}/l_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f"CREATE DATABASE {url.rsplit('/', 1)[1]}")
    assert migrate.apply(url, bootstrap_admin_email="Boss@Example.com")["version"] == 2
    migrate.set_portal_password(url, PASSWORD)
    portal = url.replace("postgres:t@", f"portal_login:{PASSWORD}@", 1)
    a, x, y, z = (str(uuid.uuid4()) for _ in range(4))
    assert ensure(portal, x, "boss@example.com", verified=False) == ("user", "pending")  # unconfirmed: not bound
    assert ensure(portal, a, "BOSS@example.com") == ("admin", "active")  # the first verified sign-in
    assert ensure(portal, y, "boss@example.com") == ("user", "pending")  # bound once
    with owner_db(url) as pg:
        pg.execute("INSERT INTO ledger.allowed_emails (kind, value) VALUES ('email', 'ok@example.com'),"
                   " ('domain', 'corp.example')")
    assert ensure(portal, z, "ok@example.com", verified=False) == ("user", "pending")
    assert ensure(portal, z, "ok@example.com") == ("user", "active")  # confirmed later: activated
    assert ensure(portal, str(uuid.uuid4()), "p@corp.example") == ("user", "pending")  # password: no domain rule
    assert ensure(portal, str(uuid.uuid4()), "p@corp.example", provider="google") == ("user", "pending")  # no hd
    assert ensure(portal, str(uuid.uuid4()), "g@corp.example", provider="google", hd="corp.example") == ("user", "active")
    assert ensure(portal, str(uuid.uuid4()), "g@corp_example", provider="google", hd="corp_example") == ("user", "pending")
    assert migrate.apply(url)["version"] == migrate.LATEST  # the admin exists: ownership can now apply
    with owner_db(url) as pg:
        assert pg.execute("SELECT value FROM ledger.settings WHERE key = 'bootstrap_owner'").fetchone()[0] == a
        assert pg.execute("SELECT count(*) FROM ledger.audit WHERE action = 'member.signup'").fetchone()[0] == 8


def test_admin_actions_are_guarded_and_audited(ledger, portal):
    import psycopg
    add_member(ledger, B, "b@example.com", status="pending")
    with member(portal, OWNER, aal="aal2") as pg:
        pg.execute("SELECT ledger.admin_set_member(%s, 'user', 'active')", (B,))
        pg.execute("SELECT ledger.admin_allow('email', ' New@Example.com ', true)")
        pg.execute("SELECT ledger.admin_allow('email', 'new@example.com', false)")
        pg.execute("SELECT ledger.admin_allow('domain', 'corp.example', true)")
        assert pg.execute("SELECT count(*) FROM ledger.allowed_emails").fetchone()[0] == 1
    with pytest.raises(psycopg.errors.CheckViolation), member(portal, OWNER, aal="aal2") as pg:
        pg.execute("SELECT ledger.admin_set_member(%s, 'user', 'active')", (OWNER,))  # the last admin
    with member(portal, OWNER, aal="aal2") as pg:
        pg.execute("SELECT ledger.admin_set_member(%s, 'admin', 'active')", (B,))
        pg.execute("SELECT ledger.admin_set_member(%s, 'admin', 'suspended')", (OWNER,))  # break-glass works
    with pytest.raises(psycopg.errors.NoDataFound), member(portal, B, aal="aal2") as pg:
        pg.execute("SELECT ledger.admin_set_member(%s, 'user', 'active')", (C,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B, aal="aal1") as pg:
        pg.execute("SELECT ledger.admin_allow('email', 'x@example.com', true)")
    with member(portal, B, aal="aal2") as pg:
        actions = [r[0] for r in pg.execute("SELECT action FROM ledger.audit ORDER BY id")]
        assert actions.count("member.set") == 3 and "allow.add" in actions and "allow.remove" in actions
    with member(portal, OWNER) as pg:  # suspended: reads nothing, not even its own audit trail
        assert pg.execute("SELECT count(*) FROM ledger.audit").fetchone()[0] == 0


def test_audit_cannot_be_forged_and_admin_views_are_visible(ledger, portal):
    import psycopg
    add_member(ledger, B, "b@example.com")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B) as pg:
        pg.execute("SELECT ledger.audit_write('member.set', 'x', NULL)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B, aal="aal2") as pg:
        pg.execute("SELECT ledger.audit_admin_view('all')")
    with pytest.raises(psycopg.errors.NoDataFound), member(portal, OWNER, aal="aal2") as pg:
        pg.execute("SELECT ledger.audit_admin_view(%s)", (C,))
    with member(portal, OWNER, aal="aal2") as pg:
        pg.execute("SELECT ledger.audit_admin_view('all')")
        pg.execute("SELECT ledger.audit_admin_view(%s)", (B,))
    with member(portal, B) as pg:  # who viewed my data: views of everyone, and of me
        assert sorted(r[0] for r in pg.execute("SELECT target FROM ledger.audit WHERE action = 'admin.view'")) == [B, "all"]


def device_request(portal, mode, code="ABCD-EFGH", rid=None, ttl="10 minutes", ip="1.2.3.4"):
    import psycopg
    rid = rid or uuid.uuid4().hex
    with psycopg.connect(portal) as pg:
        pg.execute("SELECT ledger.device_request_create(%s, %s, 'vh', %s, 'mac', 'macOS', '0.4', %s, %s, %s::interval)",
                   (rid, mode, code, ip, 4321 if mode == "loopback" else None, ttl))
    return rid


def redeem(portal, rid, verifier="vh", grant=None, device=None):
    import psycopg
    with psycopg.connect(portal) as pg:
        return pg.execute("SELECT * FROM ledger.device_redeem(%s, %s, %s, %s, 'hmac')",
                          (rid, verifier, grant, device or uuid.uuid4().hex)).fetchone()


def test_machine_sign_in(ledger, portal):
    import psycopg
    add_member(ledger, B, "b@example.com")
    loop = device_request(portal, "loopback", code="LOOP-0001")
    assert redeem(portal, loop)[0] == "waiting"
    with member(portal, B) as pg:
        shown = pg.execute("SELECT id, machine FROM ledger.device_request_show(%s, NULL)", (loop,)).fetchone()
        assert shown == (loop, "mac")
        assert pg.execute("SELECT ledger.device_request_decide(%s, NULL, true, 'g')", (loop,)).fetchone()[0] == "approved"
        assert pg.execute("SELECT ledger.device_request_decide(%s, NULL, false, NULL)", (loop,)).fetchone()[0] == "approved"
    assert redeem(portal, loop)[0] == "missing"  # loopback needs the grant sent to the machine's own listener
    assert redeem(portal, loop, verifier="wrong", grant="g")[0] == "missing"
    outcome, uid, machine = redeem(portal, loop, grant="g", device="dev1")
    assert (outcome, uid, machine) == ("approved", uuid.UUID(B), "mac")
    assert redeem(portal, loop, grant="g")[0] == "missing"  # single use

    code = device_request(portal, "device", code="TYPE-0002")
    with member(portal, B) as pg:  # a device code is found only by typing it, never by id
        assert pg.execute("SELECT count(*) FROM ledger.device_request_show(%s, NULL)", (code,)).fetchone()[0] == 0
        rid = pg.execute("SELECT id FROM ledger.device_request_show(NULL, 'type-0002')").fetchone()[0]
        # Knowing the id is not enough: a device-code request is decided only with its typed code.
        assert pg.execute("SELECT ledger.device_request_decide(%s, NULL, true, NULL)", (rid,)).fetchone()[0] == "missing"
        assert pg.execute("SELECT ledger.device_request_decide(%s, 'LOOP-0001', true, NULL)", (rid,)).fetchone()[0] == "missing"
        pg.execute("SELECT ledger.device_request_decide(%s, 'type-0002', false, NULL)", (rid,))
    assert redeem(portal, code)[0] == "denied"

    late = device_request(portal, "device", code="LATE-0003", ttl="-1 minute")
    with member(portal, B) as pg:
        assert pg.execute("SELECT ledger.device_request_decide(%s, 'LATE-0003', true, NULL)", (late,)).fetchone()[0] == "expired"
        assert pg.execute("SELECT ledger.device_request_decide('nope', NULL, true, NULL)").fetchone()[0] == "missing"
    assert redeem(portal, late)[0] == "expired"

    held = device_request(portal, "device", code="HELD-0004")
    with member(portal, B) as pg:
        pg.execute("SELECT ledger.device_request_decide(%s, 'HELD-0004', true, NULL)", (held,))
    with owner_db(ledger) as pg:
        pg.execute("UPDATE ledger.members SET status = 'suspended' WHERE user_id = %s", (B,))
    assert redeem(portal, held)[0] == "account_pending"
    with psycopg.connect(portal) as pg:
        assert pg.execute("SELECT count(*) FROM ledger.device_lookup('dev1', '90 days')").fetchone()[0] == 0
    with owner_db(ledger) as pg:
        pg.execute("UPDATE ledger.members SET status = 'active' WHERE user_id = %s", (B,))
    with psycopg.connect(portal) as pg:
        assert pg.execute("SELECT user_id, name FROM ledger.device_lookup('dev1', '90 days')").fetchone() == (
            uuid.UUID(B), "mac")
        pg.execute("SELECT ledger.device_touch('dev1', '5.6.7.8')")
        assert pg.execute("SELECT count(*) FROM ledger.device_lookup('dev1', '0 seconds')").fetchone()[0] == 0
    with member(portal, OWNER) as pg:  # someone else's machine: not found
        assert pg.execute("SELECT ledger.device_update('dev1', 'x', true)").fetchone()[0] is False
    with member(portal, B) as pg:
        assert pg.execute("SELECT ledger.device_update('dev1', ' laptop ', false)").fetchone()[0] is True
        assert pg.execute("SELECT name, last_ip FROM ledger.devices").fetchone() == ("laptop", "5.6.7.8")
        assert pg.execute("SELECT ledger.device_update('dev1', NULL, true)").fetchone()[0] is True
    with psycopg.connect(portal) as pg:
        assert pg.execute("SELECT count(*) FROM ledger.device_lookup('dev1', '90 days')").fetchone()[0] == 0
    for n in range(10):
        device_request(portal, "device", code=f"RATE-{n:04}", ip="9.9.9.9")
    with pytest.raises(psycopg.errors.ConfigurationLimitExceeded):
        device_request(portal, "device", code="RATE-9999", ip="9.9.9.9")
    with pytest.raises(psycopg.errors.InvalidParameterValue), psycopg.connect(portal) as pg:
        pg.execute("SELECT ledger.device_request_create('x', 'device', 'vh', 'PORT-0001', 'mac', NULL, NULL, '1.1.1.1',"
                   " 5000, '1 minute')")


def test_browser_sessions(ledger, portal):
    import psycopg
    add_member(ledger, B, "b@example.com")
    with psycopg.connect(portal) as pg:
        pg.execute("SELECT ledger.session_create('h1', %s, 'aal1', 'csrf', 'acc', 'ref', '1 day')", (B,))
        pg.execute("SELECT ledger.session_create('h2', %s, 'aal1', 'csrf', NULL, NULL, '-1 second')", (B,))
        row = pg.execute("SELECT * FROM ledger.session_get('h1', '1 hour')").fetchone()
        assert row == (uuid.UUID(B), "aal1", "csrf", "b@example.com", "user", "active")
        assert pg.execute("SELECT * FROM ledger.session_get('h2', '1 hour')").fetchone() is None  # expired
        assert pg.execute("SELECT * FROM ledger.session_get('h1', '0 seconds')").fetchone() is None  # idle
        assert pg.execute("SELECT * FROM ledger.session_tokens('h1')").fetchone() == ("acc", "ref")
        pg.execute("SELECT ledger.session_update('h1', 'aal2', 'a2', 'r2')")
        assert pg.execute("SELECT aal FROM ledger.session_get('h1', '1 hour')").fetchone() == ("aal2",)
        pg.execute("SELECT ledger.session_delete('h1')")
        assert pg.execute("SELECT * FROM ledger.session_tokens('h1')").fetchone() is None


def test_delete_member_data_and_purge(env, ledger, portal, monkeypatch):
    import psycopg
    two_owners(env, ledger, monkeypatch)
    with pytest.raises(psycopg.errors.CheckViolation), member(portal, OWNER, aal="aal2") as pg:
        pg.execute("SELECT ledger.delete_member_data(%s)", (OWNER,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), member(portal, B, aal="aal2") as pg:
        pg.execute("SELECT ledger.delete_member_data(%s)", (OWNER,))
    with member(portal, OWNER, aal="aal2") as pg:
        pg.execute("SELECT ledger.delete_member_data(%s)", (B,))
    with owner_db(ledger) as pg:
        for t in DATA_TABLES:
            assert pg.execute(f"SELECT count(*) FROM ledger.{t} WHERE owner_id = %s", (B,)).fetchone()[0] == 0, t
        assert pg.execute("SELECT count(*) FROM ledger.raw_rows WHERE owner_id = %s", (OWNER,)).fetchone()[0] > 0
        pg.execute("UPDATE ledger.raw_history SET observed_at = now() - interval '400 days'"
                   " WHERE id = (SELECT min(id) FROM ledger.raw_history)")
    with psycopg.connect(portal) as pg:
        assert pg.execute("SELECT ledger.purge_history('365 days')").fetchone()[0] == 1


def test_admins_see_other_members_machines_only_in_their_chosen_scope(ledger, portal):
    add_member(ledger, B, "b@example.com", status="active")
    with owner_db(ledger) as pg:
        pg.execute("INSERT INTO ledger.devices (id, user_id, name, token_hmac) VALUES ('da', %s, 'a-mac', 'x'),"
                   " ('db', %s, 'b-mac', 'y')", (OWNER, B))
    names = "SELECT name FROM ledger.devices ORDER BY name"
    for aal, scope, seen in (("aal2", None, ["a-mac"]), ("aal2", str(B), ["b-mac"]), ("aal2", "all", ["a-mac", "b-mac"]),
                             ("aal1", "all", ["a-mac"])):
        with member(portal, OWNER, aal=aal, scope=scope) as pg:
            assert [r[0] for r in pg.execute(names)] == seen, (aal, scope)
    with member(portal, B, aal="aal2", scope="all") as pg:  # not an admin: own machines whatever the claim
        assert [r[0] for r in pg.execute(names)] == ["b-mac"]
