"""The operator adding, resetting and removing a workspace's logins."""
from app.models.user import User
from tests.conftest import PASSWORD, auth, login, make_tenant

SECOND = "colleague@acme.com"
SECOND_PASSWORD = "second-user-passphrase"
CHANGED = "a-freshly-set-passphrase"


def tenant_id(api, superadmin, name="Acme", email="owner@acme.com"):
    return make_tenant(api, superadmin, name, email)["id"]


def add_user(api, superadmin, tid, email=SECOND, password=SECOND_PASSWORD):
    return api.post(f"/api/admin/tenants/{tid}/users", headers=auth(superadmin), json={"email": email, "password": password})


def test_a_user_added_by_the_operator_can_sign_in_at_once(api, superadmin):
    tid = tenant_id(api, superadmin)
    created = add_user(api, superadmin, tid)
    assert created.status_code == 201, created.text

    token = login(api, SECOND, SECOND_PASSWORD)          # the public door, and no email to confirm first
    me = api.get("/api/auth/me", headers=auth(token)).json()
    assert me["role"] == "tenant_admin" and me["tenant"]["name"] == "Acme"
    assert api.post("/api/auth/login", json={"email": SECOND, "password": SECOND_PASSWORD, "console": True}).status_code == 403


def test_an_address_can_only_be_used_once(api, superadmin):
    tid = tenant_id(api, superadmin)
    add_user(api, superadmin, tid)
    assert add_user(api, superadmin, tid).status_code == 409
    assert add_user(api, superadmin, tid, email="owner@acme.com").status_code == 409     # the owner's own address
    assert add_user(api, superadmin, tid, password="short").status_code == 422


def test_the_operator_resets_a_password_and_the_old_sessions_die(api, superadmin):
    tid = tenant_id(api, superadmin)
    add_user(api, superadmin, tid)
    user_id = api.get(f"/api/admin/tenants/{tid}", headers=auth(superadmin)).json()["users"][-1]["id"]
    old_session = login(api, SECOND, SECOND_PASSWORD)

    done = api.post(f"/api/admin/tenants/{tid}/users/{user_id}/reset-password", headers=auth(superadmin),
                    json={"new_password": CHANGED})
    assert done.status_code == 204
    assert api.get("/api/auth/me", headers=auth(old_session)).status_code == 401          # signed out everywhere
    assert api.post("/api/auth/login", json={"email": SECOND, "password": SECOND_PASSWORD}).status_code == 401
    assert login(api, SECOND, CHANGED)


def test_removing_a_user_ends_their_access_and_leaves_the_workspace(api, db, superadmin):
    tid = tenant_id(api, superadmin)
    add_user(api, superadmin, tid)
    user_id = api.get(f"/api/admin/tenants/{tid}", headers=auth(superadmin)).json()["users"][-1]["id"]
    session = login(api, SECOND, SECOND_PASSWORD)

    gone = api.delete(f"/api/admin/tenants/{tid}/users/{user_id}", headers=auth(superadmin))
    assert gone.status_code == 204
    assert api.get("/api/auth/me", headers=auth(session)).status_code == 401
    assert api.post("/api/auth/login", json={"email": SECOND, "password": SECOND_PASSWORD}).status_code == 401
    assert db.query(User).filter(User.email == SECOND).first() is None
    assert login(api, "owner@acme.com")                                                   # the owner is untouched
    assert api.get(f"/api/admin/tenants/{tid}", headers=auth(superadmin)).status_code == 200


def test_only_the_operator_may_manage_logins(api, superadmin, two_tenants):
    tid = api.get("/api/admin/tenants", headers=auth(superadmin)).json()[0]["id"]
    customer = two_tenants["acme"]["token"]
    assert api.post(f"/api/admin/tenants/{tid}/users", headers=auth(customer), json={"email": "x@y.com", "password": PASSWORD}).status_code == 403
    assert api.post(f"/api/admin/tenants/{tid}/users", json={"email": "x@y.com", "password": PASSWORD}).status_code == 401


def test_a_user_cannot_be_reached_through_another_workspace(api, superadmin):
    acme = tenant_id(api, superadmin)
    globex = tenant_id(api, superadmin, "Globex", "owner@globex.com")
    add_user(api, superadmin, acme)
    user_id = api.get(f"/api/admin/tenants/{acme}", headers=auth(superadmin)).json()["users"][-1]["id"]

    assert api.delete(f"/api/admin/tenants/{globex}/users/{user_id}", headers=auth(superadmin)).status_code == 404
    assert api.post(f"/api/admin/tenants/{globex}/users/{user_id}/reset-password", headers=auth(superadmin),
                    json={"new_password": CHANGED}).status_code == 404
    assert login(api, SECOND, SECOND_PASSWORD)      # untouched by either attempt
