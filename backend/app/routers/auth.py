import logging
import secrets
import uuid
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.dependencies import get_db, get_current_user
from app.models.client import Client
from app.models.user import User
from app.schemas.auth import (
    AuthConfig,
    ChangeCredentialsRequest,
    ConfirmEmailChangeRequest,
    ForgotPasswordRequest,
    LoginRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    SignupRequest,
    SignupResponse,
    TenantSummary,
    TokenResponse,
    UserInfo,
    VerifyEmailRequest,
    is_email_address,
)
from app.routers.support import demo_client_id
from app.services import rate_limit
from app.services import google_service
from app.services.auth_service import (
    RESET_PASSWORD_MINUTES,
    burn_password_check,
    create_access_token,
    create_email_change_token,
    create_email_verification_token,
    create_password_reset_token,
    email_change_token_matches,
    email_matches_token,
    has_usable_password,
    hash_password,
    read_email_change_token,
    read_email_verification_token,
    read_password_reset_token,
    reset_token_matches,
    unusable_password,
    verify_password,
)
from app.services.email_service import (
    send_email_change_confirmation,
    send_email_changed_notice,
    send_password_reset_email,
    send_verification_email,
)
from app.services.tenant_service import create_tenant_with_owner, find_login, login_taken, normalise_login
from app.services.usage_service import get_usage

router = APIRouter()
logger = logging.getLogger("app.auth")

UNVERIFIED = "Confirm your email address first. We sent you a link when you signed up."


def _needs_verification(user: User) -> bool:
    """Only enforced once the platform can actually send email; the operator is never locked out by it."""
    return settings.email_enabled and not user.is_superadmin and user.email_verified_at is None


def _send_verification(user: User, background: BackgroundTasks) -> None:
    token = create_email_verification_token(str(user.id), user.email)
    background.add_task(send_verification_email, user.email, f"{settings.public_base_url}/verify-email?token={quote(token)}")


def _marketing_url() -> Optional[str]:
    url = settings.MARKETING_URL.strip()
    return url if url.startswith(("https://", "http://")) else None     # never a javascript: link


@router.get("/config", response_model=AuthConfig)
def auth_config(db: Session = Depends(get_db)):
    return AuthConfig(
        allow_signup=settings.signup_open, demo_client_id=demo_client_id(db),
        google_enabled=settings.google_enabled, google_signup=settings.google_signup_open,
        email_verification=settings.email_enabled,
        marketing_url=_marketing_url(),
    )


@router.post("/login", response_model=TokenResponse)
def login(body: LoginRequest, request: Request, db: Session = Depends(get_db)):
    detail = "Too many login attempts. Try again in a few minutes."
    rate_limit.enforce("login-ip", rate_limit.client_ip(request), settings.RATE_LOGIN_PER_IP_PER_5MIN, 300, detail)
    rate_limit.enforce("login-acct", body.email.strip().lower(), settings.RATE_LOGIN_PER_ACCOUNT_PER_5MIN, 300, detail)

    user = find_login(body.email, db)
    if not user:
        burn_password_check(body.password)
    correct = user is not None and verify_password(body.password, user.hashed_password)

    # A customer who ends up on the console's page is simply in the wrong place, and their own password
    # proves it, so they are told where to go. The reverse is never spelled out: an operator account typed
    # into the public page answers exactly like a wrong password, so that page cannot reveal one exists.
    if correct and user.is_active and body.console and not user.is_superadmin:
        logger.info("customer account used on the console page: %s", user.id)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This page is for the platform operator. Customers sign in at /login.",
            headers={"X-Auth-Reason": "wrong-door"},
        )

    if not correct or not user.is_active or user.is_superadmin != body.console:
        # why, for the server log only: the answer to the caller stays the same either way
        reason = ("no such login" if user is None else "wrong password" if not correct
                  else "account switched off" if not user.is_active else "operator account on the public page")
        logger.info("login refused (%s), console=%s", reason, body.console)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_superadmin and (user.tenant is None or not user.tenant.is_active):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This account is suspended.")
    if _needs_verification(user):
        # only reachable with the right password, so this tells a stranger nothing
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=UNVERIFIED, headers={"X-Auth-Reason": "email-unverified"})
    return TokenResponse(access_token=create_access_token(str(user.id), user.hashed_password))


@router.post("/signup", response_model=SignupResponse, status_code=status.HTTP_201_CREATED)
def signup(body: SignupRequest, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    if not settings.signup_open:
        # also the case when sign-up is switched on but no mail server is configured: an account must
        # never be created for an address nobody has proven they own
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sign-up is closed. Contact us for an account.")
    if body.website:
        # answered exactly like any other failed sign-up, so a bot learns nothing from it
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Could not create the account.")
    rate_limit.enforce(
        "signup-ip", rate_limit.client_ip(request), settings.RATE_SIGNUP_PER_IP_PER_HOUR, 3600,
        "Too many sign-ups from this address. Try again later.",
    )
    email = normalise_login(str(body.email))
    squatter = db.query(User).filter(User.email == email).first()
    if squatter is not None and _needs_verification(squatter) and squatter.tenant is not None:
        # Someone registered this address and never proved they own it. Whoever can open the inbox
        # wins: the new password replaces the old one, and only the emailed link activates it.
        squatter.hashed_password = hash_password(body.password)
        squatter.tenant.name = body.company_name.strip()
        db.commit()
        _send_verification(squatter, background)
        return SignupResponse(verification_required=True)

    _, user = create_tenant_with_owner(
        name=body.company_name,
        plan=settings.DEFAULT_SIGNUP_PLAN,
        owner_email=email,
        owner_password=body.password,
        db=db,
        verified=not settings.email_enabled,
    )
    if _needs_verification(user):
        _send_verification(user, background)
        return SignupResponse(verification_required=True)
    return SignupResponse(access_token=create_access_token(str(user.id), user.hashed_password))


@router.post("/verify-email", response_model=TokenResponse)
def verify_email(body: VerifyEmailRequest, request: Request, db: Session = Depends(get_db)):
    """The link in the email lands on the dashboard, which posts the token here. Confirms and signs in."""
    rate_limit.enforce("login-ip", rate_limit.client_ip(request), settings.RATE_LOGIN_PER_IP_PER_5MIN, 300)
    expired = HTTPException(status_code=400, detail="This link is not valid any more. Ask for a new one from the log in page.")
    try:
        payload = read_email_verification_token(body.token)
        user = db.query(User).filter(User.id == uuid.UUID(payload["sub"])).first()
    except Exception:
        raise expired
    if not user or not user.is_active or not email_matches_token(user.email, payload):
        raise expired
    if not user.is_superadmin and (user.tenant is None or not user.tenant.is_active):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This account is suspended.")
    # The link signs in once. A copy of the email found later (a forwarded message, a shared inbox) opens nothing.
    first_use = (
        db.query(User)
        .filter(User.id == user.id, User.email_verified_at.is_(None))
        .update({"email_verified_at": datetime.now(timezone.utc)}, synchronize_session=False)
    )
    db.commit()
    if not first_use:
        raise HTTPException(status_code=400, detail="This address is already confirmed. Log in with your email and password.")
    db.refresh(user)
    return TokenResponse(access_token=create_access_token(str(user.id), user.hashed_password))


@router.post("/resend-verification")
def resend_verification(body: ResendVerificationRequest, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    email = normalise_login(str(body.email))
    rate_limit.enforce("verify-ip", rate_limit.client_ip(request), settings.RATE_LOGIN_PER_IP_PER_5MIN, 300)
    rate_limit.enforce("verify-addr", email, settings.RATE_VERIFY_EMAIL_PER_ADDRESS_PER_HOUR, 3600,
                       "A link was sent a moment ago. Check your inbox and spam folder.")
    user = find_login(email, db)
    if user is not None and user.is_active and _needs_verification(user):
        _send_verification(user, background)
    # the same answer either way: this must not reveal who has an account
    return {"detail": "If that address is waiting to be confirmed, a new link is on its way."}


# ---------- Forgotten password ----------

# The same answer whatever happened: this endpoint must never say who has an account.
_RESET_SENT = {"detail": "If that address has a ZehnBot login, a link to choose a new password is on its way."}


@router.post("/forgot-password")
def forgot_password(body: ForgotPasswordRequest, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Emails a single-use link to choose a new password. Customers only: the operator's console
    account is not reachable from here, and neither is any address that has no login."""
    email = normalise_login(str(body.email))
    rate_limit.enforce("reset-ip", rate_limit.client_ip(request), settings.RATE_LOGIN_PER_IP_PER_5MIN, 300)
    rate_limit.enforce("reset-addr", email, settings.RATE_VERIFY_EMAIL_PER_ADDRESS_PER_HOUR, 3600,
                       "A link was sent a moment ago. Check your inbox and spam folder.")
    user = find_login(email, db)
    if (
        user is not None
        and user.is_active
        and not user.is_superadmin
        and user.tenant is not None
        and user.tenant.is_active
        and settings.email_enabled
    ):
        token = create_password_reset_token(str(user.id), user.hashed_password)
        link = f"{settings.public_base_url}/reset-password?token={quote(token)}"
        background.add_task(send_password_reset_email, user.email, link, RESET_PASSWORD_MINUTES)
    return _RESET_SENT


@router.post("/reset-password", response_model=TokenResponse)
def reset_password(body: ResetPasswordRequest, request: Request, db: Session = Depends(get_db)):
    """Sets the new password and signs the customer in. The link works once: it carries a fingerprint
    of the old password, which this very change invalidates, and every other session ends with it."""
    rate_limit.enforce("login-ip", rate_limit.client_ip(request), settings.RATE_LOGIN_PER_IP_PER_5MIN, 300)
    expired = HTTPException(status_code=400, detail="This link is not valid any more. Ask for a new one from the log in page.")
    try:
        payload = read_password_reset_token(body.token)
        user = db.query(User).filter(User.id == uuid.UUID(payload["sub"])).first()
    except Exception:
        raise expired
    if user is None or not user.is_active or user.is_superadmin or not reset_token_matches(user.hashed_password, payload):
        raise expired
    if user.tenant is None or not user.tenant.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This account is suspended.")

    user.hashed_password = hash_password(body.new_password)
    # Reaching the mailbox proves the address, so an account still waiting on confirmation is confirmed here
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(timezone.utc)
    db.commit()
    logger.info("password reset completed for %s", user.id)
    return TokenResponse(access_token=create_access_token(str(user.id), user.hashed_password))


# ---------- Sign in with Google ----------

_STATE_COOKIE = "zb_g_state"


def _back_to_login(reason: str) -> RedirectResponse:
    response = RedirectResponse(f"/login?google={reason}", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(_STATE_COOKIE, path="/api/auth/google")
    return response


@router.get("/google/start")
def google_start():
    if not settings.google_enabled:
        raise HTTPException(status_code=404, detail="Google sign-in is not set up.")
    state = secrets.token_urlsafe(32)
    response = RedirectResponse(google_service.authorization_url(state), status_code=status.HTTP_303_SEE_OTHER)
    # The state comes back from Google and must match this cookie: nobody else can start a sign-in for this browser
    response.set_cookie(_STATE_COOKIE, state, max_age=600, httponly=True, samesite="lax",
                        secure=settings.public_base_url.startswith("https://"), path="/api/auth/google")
    return response


@router.get("/google/callback")
def google_callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    saved_state: Optional[str] = Cookie(default=None, alias=_STATE_COOKIE),
    db: Session = Depends(get_db),
):
    if not settings.google_enabled:
        raise HTTPException(status_code=404, detail="Google sign-in is not set up.")
    if error or not code:
        return _back_to_login("cancelled")
    if not state or not saved_state or not secrets.compare_digest(state, saved_state):
        return _back_to_login("failed")
    try:
        identity = google_service.exchange_code(code)
    except google_service.GoogleSignInError as exc:
        logger.info("Google sign-in refused: %s", exc)
        return _back_to_login("failed")

    user = db.query(User).filter(User.google_sub == identity.sub).first()
    if user is not None and user.is_superadmin:
        return _back_to_login("no-account")      # Google sign-in is the customers' door, never the operator's
    if user is None:
        user = find_login(identity.email, db)
        if user is not None and user.is_superadmin:
            return _back_to_login("no-account")
        if user is not None:
            if user.email_verified_at is None:
                # This address was registered with a password but never confirmed. Google has now proven
                # who owns it, so whatever password was typed by whoever registered it stops working.
                user.hashed_password = unusable_password()
                user.email_verified_at = datetime.now(timezone.utc)
            user.google_sub = identity.sub
            db.commit()
    if user is None:
        if not settings.ALLOW_SIGNUP:
            return _back_to_login("no-account")
        workspace = (identity.name or identity.email.split("@")[0]).strip()[:255]
        _, user = create_tenant_with_owner(
            name=workspace if len(workspace) >= 2 else "My workspace", plan=settings.DEFAULT_SIGNUP_PLAN,
            owner_email=identity.email, owner_password=secrets.token_urlsafe(32), db=db, verified=True,
        )
        user.hashed_password = unusable_password()
        user.google_sub = identity.sub
        db.commit()

    if not user.is_active or (not user.is_superadmin and (user.tenant is None or not user.tenant.is_active)):
        return _back_to_login("suspended")
    # In the URL fragment: never sent to a server, never written to an access log
    token = create_access_token(str(user.id), user.hashed_password)
    response = RedirectResponse(f"/auth/callback#token={token}", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(_STATE_COOKIE, path="/api/auth/google")
    return response


@router.get("/me", response_model=UserInfo)
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    summary = None
    if user.tenant is not None:
        tenant = user.tenant
        usage = get_usage(tenant.id, db)
        summary = TenantSummary(
            id=str(tenant.id),
            name=tenant.name,
            plan=tenant.plan,
            monthly_message_quota=tenant.monthly_message_quota,
            max_bots=tenant.max_bots,
            bots_used=db.query(Client).filter(Client.tenant_id == tenant.id).count(),
            messages_this_month=usage.messages if usage else 0,
            platform_messages_this_month=usage.platform_messages if usage else 0,
        )
    return UserInfo(id=str(user.id), email=user.email, role=user.role, tenant=summary,
                    has_password=has_usable_password(user.hashed_password), google_linked=bool(user.google_sub))


@router.post("/change-credentials")
def change_credentials(
    body: ChangeCredentialsRequest,
    background: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rate_limit.enforce("change-login", str(user.id), settings.RATE_CREDENTIAL_CHANGES_PER_USER_PER_HOUR, 3600,
                       "That is a lot of changes in one hour. Try again later.")
    # A login that has only ever used Google has no password to confirm; it is setting its first one
    if has_usable_password(user.hashed_password) and not verify_password(body.current_password or "", user.hashed_password):
        raise HTTPException(status_code=401, detail="Current password is incorrect")

    new_email = normalise_login(body.new_email or "")
    changing_email = bool(new_email) and new_email != user.email
    # A customer's address only changes once its inbox says yes. The operator's own login is exempt, like everywhere else.
    by_link = changing_email and settings.email_enabled and not user.is_superadmin
    if by_link:
        if not is_email_address(new_email):
            raise HTTPException(status_code=400, detail="Enter a valid email address.")
        rate_limit.enforce("verify-addr", new_email, settings.RATE_VERIFY_EMAIL_PER_ADDRESS_PER_HOUR, 3600,
                           "A link was sent a moment ago. Check your inbox and spam folder.")
    elif changing_email:
        if login_taken(new_email, db, except_user_id=user.id):
            raise HTTPException(status_code=409, detail="Username already in use")
        user.email = new_email

    if body.new_password:
        user.hashed_password = hash_password(body.new_password)

    db.commit()
    db.refresh(user)
    if by_link and not login_taken(new_email, db, except_user_id=user.id):
        # Nothing is said when the address already has a login: that would tell any customer who our others are
        token = create_email_change_token(str(user.id), user.email, new_email, user.hashed_password)
        background.add_task(send_email_change_confirmation, new_email, f"{settings.public_base_url}/confirm-email?token={quote(token)}")
    # Changing the password kills every existing token, so hand back a fresh one
    return {
        "success": True,
        "email": user.email,
        "email_confirmation_sent": by_link,
        "access_token": create_access_token(str(user.id), user.hashed_password),
    }


@router.post("/confirm-email-change")
def confirm_email_change(body: ConfirmEmailChangeRequest, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    """The link sent to the new address. It makes the change and nothing else: it does not sign anyone in."""
    rate_limit.enforce("login-ip", rate_limit.client_ip(request), settings.RATE_LOGIN_PER_IP_PER_5MIN, 300)
    expired = HTTPException(status_code=400, detail="This link is not valid any more. Change your email again from Settings.")
    try:
        payload = read_email_change_token(body.token)
        user = db.query(User).filter(User.id == uuid.UUID(payload["sub"])).first()
    except Exception:
        raise expired
    if user is None or not user.is_active or not email_change_token_matches(user.email, user.hashed_password, payload):
        raise expired
    old_email, new_email = user.email, normalise_login(str(payload["new"]))
    taken = HTTPException(status_code=409, detail="That address already has a ZehnBot login.")    # only its own inbox gets to read this
    if login_taken(new_email, db, except_user_id=user.id):
        raise taken
    user.email = new_email
    user.email_verified_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise taken
    logger.info("login email changed for %s from %s", user.id, rate_limit.client_ip(request))
    if is_email_address(old_email):
        background.add_task(send_email_changed_notice, old_email, new_email)
    return {"success": True, "email": new_email}
