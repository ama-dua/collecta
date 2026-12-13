"""Collecta tests: Google / Apple social sign-in.

Authlib's token exchange is mocked at the client object — no
network. The mock returns the token dict Authlib would produce
after parsing the id_token, i.e. {"userinfo": {...claims}}.
"""
import json
import os
from unittest import mock

import pytest

os.environ.setdefault("COLLECTA_TODAY", "2026-12-12")

from flask import redirect

from app import create_app, mint_apple_client_secret
from models import User, UserIdentity, db

GOOGLE_USER = {
    "sub": "google-sub-001",
    "email": "ama@example.org",
    "email_verified": True,
    "name": "Ama Serwaa",
}

APPLE_USER = {
    "sub": "apple-sub-001",
    "email": "efua@example.org",
    "email_verified": "true",
}


# ---------------- fixtures & helpers ----------------


@pytest.fixture(scope="module")
def apple_key_pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def build_app(tmp_path, name, **overrides):
    config = {
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/{name}",
        "SECRET_KEY": "test",
        "TESTING": True,
        # Hermetic: no provider unless a test turns one on.
        "GOOGLE_CLIENT_ID": None,
        "GOOGLE_CLIENT_SECRET": None,
        "APPLE_CLIENT_ID": None,
        "APPLE_TEAM_ID": None,
        "APPLE_KEY_ID": None,
        "APPLE_PRIVATE_KEY": None,
    }
    config.update(overrides)
    return create_app(config)


@pytest.fixture()
def plain_app(tmp_path):
    return build_app(tmp_path, "plain.db")


@pytest.fixture()
def plain_client(plain_app):
    return plain_app.test_client()


@pytest.fixture()
def oauth_app(tmp_path, apple_key_pem):
    return build_app(
        tmp_path,
        "oauth.db",
        **{
            "GOOGLE_CLIENT_ID": "google-client-id",
            "GOOGLE_CLIENT_SECRET": "google-secret",
            "APPLE_CLIENT_ID": "com.collecta.signin",
            "APPLE_TEAM_ID": "TEAMID1234",
            "APPLE_KEY_ID": "KEYID12345",
            "APPLE_PRIVATE_KEY": apple_key_pem,
        },
    )


@pytest.fixture()
def oauth_client(oauth_app):
    return oauth_app.test_client()


def google_callback(app, client, userinfo):
    with mock.patch.object(
        app.oauth.google,
        "authorize_access_token",
        return_value={"userinfo": userinfo},
    ):
        return client.get("/auth/google/callback")


def apple_callback(app, client, userinfo, form_user=None):
    data = {}
    if form_user is not None:
        data["user"] = json.dumps(form_user)
    with mock.patch.object(
        app.oauth.apple,
        "authorize_access_token",
        return_value={"userinfo": userinfo},
    ):
        return client.post("/auth/apple/callback", data=data)


def get_user(app, email):
    with app.app_context():
        user = User.query.filter_by(email=email).first()
        if user is None:
            return None
        return {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "has_password": user.password_hash is not None,
            "identities": [
                (i.provider, i.subject) for i in user.identities
            ],
        }


def user_count(app):
    with app.app_context():
        return User.query.count()


def logged_in(client):
    return client.get("/dashboard").status_code == 200


# ---------------- Google ----------------


def test_google_new_user_created_and_logged_in(oauth_app, oauth_client):
    resp = google_callback(oauth_app, oauth_client, dict(GOOGLE_USER))
    assert resp.status_code == 302
    assert "/dashboard" in resp.headers["Location"]
    assert logged_in(oauth_client)
    user = get_user(oauth_app, "ama@example.org")
    assert user is not None
    assert user["name"] == "Ama Serwaa"
    assert user["has_password"] is False
    assert user["identities"] == [("google", "google-sub-001")]


def test_google_returning_user_logs_in_without_duplicating(
    oauth_app, oauth_client
):
    google_callback(oauth_app, oauth_client, dict(GOOGLE_USER))
    oauth_client.get("/logout")
    assert not logged_in(oauth_client)
    resp = google_callback(oauth_app, oauth_client, dict(GOOGLE_USER))
    assert resp.status_code == 302
    assert logged_in(oauth_client)
    assert user_count(oauth_app) == 1


def test_google_links_existing_password_account(oauth_app, oauth_client):
    # A treasurer who signed up with a password first.
    oauth_client.post(
        "/signup",
        data={
            "name": "Ama Serwaa",
            "email": "ama@example.org",
            "password": "hunter22",
        },
    )
    before = get_user(oauth_app, "ama@example.org")
    assert before["has_password"] is True
    oauth_client.get("/logout")

    # Same email arrives via Google: one account, identity linked.
    google_callback(oauth_app, oauth_client, dict(GOOGLE_USER))
    assert logged_in(oauth_client)
    after = get_user(oauth_app, "ama@example.org")
    assert after["id"] == before["id"]
    assert after["identities"] == [("google", "google-sub-001")]
    assert user_count(oauth_app) == 1

    # …and the password still works afterwards.
    oauth_client.get("/logout")
    resp = oauth_client.post(
        "/login", data={"email": "ama@example.org", "password": "hunter22"}
    )
    assert resp.status_code == 302
    assert logged_in(oauth_client)


def test_google_unverified_email_never_links(oauth_app, oauth_client):
    oauth_client.post(
        "/signup",
        data={
            "name": "Ama Serwaa",
            "email": "ama@example.org",
            "password": "hunter22",
        },
    )
    oauth_client.get("/logout")
    claims = dict(GOOGLE_USER, email_verified=False)
    resp = google_callback(oauth_app, oauth_client, claims)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
    assert not logged_in(oauth_client)
    user = get_user(oauth_app, "ama@example.org")
    assert user["identities"] == []


def test_google_missing_email_is_a_friendly_error(oauth_app, oauth_client):
    claims = {"sub": "google-sub-noemail", "name": "No Email"}
    resp = google_callback(oauth_app, oauth_client, claims)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
    page = oauth_client.get("/login")
    assert b"finish signing you in" in page.data
    assert user_count(oauth_app) == 0


def test_oauth_failure_redirects_friendly_never_500(oauth_app, oauth_client):
    with mock.patch.object(
        oauth_app.oauth.google,
        "authorize_access_token",
        side_effect=Exception("provider exploded"),
    ):
        resp = oauth_client.get("/auth/google/callback")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
    page = oauth_client.get("/login")
    assert page.status_code == 200
    assert b"finish signing you in with Google" in page.data


def test_google_start_route_redirects_to_callback(oauth_app, oauth_client):
    seen = {}

    def fake_authorize_redirect(redirect_uri, **kwargs):
        seen["redirect_uri"] = redirect_uri
        return redirect("https://accounts.google.com/o/oauth2/v2/auth")

    with mock.patch.object(
        oauth_app.oauth.google,
        "authorize_redirect",
        side_effect=fake_authorize_redirect,
    ):
        resp = oauth_client.get("/auth/google")
    assert resp.status_code == 302
    assert seen["redirect_uri"].endswith("/auth/google/callback")


# ---------------- Apple ----------------


def test_apple_first_login_stores_the_name(oauth_app, oauth_client):
    form_user = {"name": {"firstName": "Efua", "lastName": "Mensah"}}
    resp = apple_callback(oauth_app, oauth_client, dict(APPLE_USER), form_user)
    assert resp.status_code == 302
    assert "/dashboard" in resp.headers["Location"]
    assert logged_in(oauth_client)
    user = get_user(oauth_app, "efua@example.org")
    assert user["name"] == "Efua Mensah"
    assert user["has_password"] is False
    assert user["identities"] == [("apple", "apple-sub-001")]


def test_apple_second_login_without_name_keeps_account(
    oauth_app, oauth_client
):
    form_user = {"name": {"firstName": "Efua", "lastName": "Mensah"}}
    apple_callback(oauth_app, oauth_client, dict(APPLE_USER), form_user)
    oauth_client.get("/logout")

    # Apple never sends the name again — and may send no `user` at all.
    resp = apple_callback(oauth_app, oauth_client, dict(APPLE_USER))
    assert resp.status_code == 302
    assert logged_in(oauth_client)
    assert user_count(oauth_app) == 1
    user = get_user(oauth_app, "efua@example.org")
    assert user["name"] == "Efua Mensah"


def test_apple_private_relay_email_is_the_account_email(
    oauth_app, oauth_client
):
    claims = dict(
        APPLE_USER,
        sub="apple-sub-relay",
        email="dpdcnf87dt@privaterelay.appleid.com",
    )
    resp = apple_callback(oauth_app, oauth_client, claims)
    assert resp.status_code == 302
    assert logged_in(oauth_client)
    user = get_user(oauth_app, "dpdcnf87dt@privaterelay.appleid.com")
    assert user is not None
    assert user["identities"] == [("apple", "apple-sub-relay")]


def test_apple_start_route_requests_form_post(oauth_app, oauth_client):
    seen = {}

    def fake_authorize_redirect(redirect_uri, **kwargs):
        seen.update(kwargs)
        seen["redirect_uri"] = redirect_uri
        return redirect("https://appleid.apple.com/auth/authorize")

    with mock.patch.object(
        oauth_app.oauth.apple,
        "authorize_redirect",
        side_effect=fake_authorize_redirect,
    ):
        resp = oauth_client.get("/auth/apple")
    assert resp.status_code == 302
    assert seen["response_mode"] == "form_post"
    assert seen["redirect_uri"].endswith("/auth/apple/callback")


def test_apple_client_secret_is_a_verifiable_es256_jwt(apple_key_pem):
    from joserfc import jwt as jose_jwt
    from joserfc.jwk import ECKey

    token_value = mint_apple_client_secret(
        team_id="TEAMID1234",
        key_id="KEYID12345",
        client_id="com.collecta.signin",
        private_key=apple_key_pem,
    )
    # Verify the signature against the public half of the key.
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private = serialization.load_pem_private_key(apple_key_pem.encode(), None)
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    decoded = jose_jwt.decode(token_value, ECKey.import_key(public_pem))
    assert decoded.claims["iss"] == "TEAMID1234"
    assert decoded.claims["aud"] == "https://appleid.apple.com"
    assert decoded.claims["sub"] == "com.collecta.signin"
    assert decoded.claims["exp"] > decoded.claims["iat"]
    import base64

    raw_header = json.loads(
        base64.urlsafe_b64decode(token_value.split(".")[0] + "==")
    )
    assert raw_header["alg"] == "ES256"
    assert raw_header["kid"] == "KEYID12345"
    assert isinstance(private, ec.EllipticCurvePrivateKey)


# ---------------- configuration gating ----------------


def test_unconfigured_providers_have_no_routes_or_buttons(plain_app, plain_client):
    assert plain_client.get("/auth/google").status_code == 404
    assert plain_client.get("/auth/apple").status_code == 404
    assert plain_client.post("/auth/apple/callback").status_code == 404
    page = plain_client.get("/login")
    assert page.status_code == 200
    assert b"Continue with Google" not in page.data
    assert b"Continue with Apple" not in page.data
    assert b"Log in" in page.data  # the email form is unchanged


def test_google_only_configuration_shows_only_google(tmp_path):
    app = build_app(
        tmp_path,
        "google-only.db",
        **{
            "GOOGLE_CLIENT_ID": "google-client-id",
            "GOOGLE_CLIENT_SECRET": "google-secret",
        },
    )
    client = app.test_client()
    page = client.get("/login")
    assert b"Continue with Google" in page.data
    assert b"Continue with Apple" not in page.data
    assert client.get("/auth/apple").status_code == 404
    signup = client.get("/signup")
    assert b"Continue with Google" in signup.data


def test_configured_login_and_signup_show_both_buttons(oauth_client):
    for path in ("/login", "/signup"):
        page = oauth_client.get(path)
        assert b"Continue with Google" in page.data
        assert b"Continue with Apple" in page.data


# ---------------- password login is untouched ----------------


def test_demo_password_login_still_works(plain_app, plain_client):
    with plain_app.app_context():
        demo = User(name="Demo Treasurer", email="demo@collecta.app")
        demo.set_password("demo1234")
        db.session.add(demo)
        db.session.commit()
    resp = plain_client.post(
        "/login", data={"email": "demo@collecta.app", "password": "demo1234"}
    )
    assert resp.status_code == 302
    assert "/dashboard" in resp.headers["Location"]
    assert logged_in(plain_client)


def test_social_only_account_cannot_password_login(oauth_app, oauth_client):
    google_callback(oauth_app, oauth_client, dict(GOOGLE_USER))
    oauth_client.get("/logout")
    resp = oauth_client.post(
        "/login", data={"email": "ama@example.org", "password": "whatever1"}
    )
    assert resp.status_code == 200  # form re-rendered with the flash
    assert not logged_in(oauth_client)
