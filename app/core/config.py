from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def settings_secret_is_live(secret_key: str) -> bool:
    """True only for a key that is positively identifiable as live.

    Anything unset, malformed or unrecognised reads as not-live. A key we
    cannot classify must not be assumed to move real money.
    """
    return (secret_key or "").strip().startswith("sk_live_")


class Settings(BaseSettings):
    database_url: str
    secret_key: str
    jwt_algorithm: str
    access_token_expire_minutes: int
    #: Browser origins the API will answer. Local dev-server origins only.
    #:
    #: Every deployed environment sets CORS_ORIGINS explicitly, so this default is
    #: what a laptop, a test run or a new environment gets — and listing a deployed
    #: host here helps none of them. `https://odos-admin.onrender.com` used to be in
    #: this list; that host now returns 404, so it granted access to nothing while
    #: implying Render was still part of the deployment.
    #:
    #: 5173 is the admin dev server (Vite), 3000 the website (Next.js), 4173 a Vite
    #: preview build. Both spellings of loopback, because a browser treats
    #: localhost and 127.0.0.1 as different origins.
    cors_origins: str = (
        "http://localhost:5173,"
        "http://127.0.0.1:5173,"
        "http://localhost:3000,"
        "http://127.0.0.1:3000,"
        "http://localhost:4173,"
        "http://127.0.0.1:4173"
    )
    # Coolify injects these into the running container. Absent everywhere else —
    # locally, in CI, and in any other host — which is why both default to empty
    # and /api/health reports "unknown" rather than pretending to know.
    #
    # Read at runtime, not baked in at build time: Coolify withholds SOURCE_COMMIT
    # from the Docker build by default to keep layer caching, and turning that on
    # would make every commit a cache miss. Runtime costs nothing.
    source_commit: str = ""
    coolify_branch: str = ""
    media_root: str = "uploads"
    #: Minimum level for the application's own log records.
    #:
    #: WARNING by default, which is exactly what the app did before this setting
    #: existed: nothing configures logging, so the root logger sits at WARNING
    #: with no handlers and every `logger.info(...)` in the codebase is DISCARDED.
    #: Errors still surface through Python's last-resort handler, so this has
    #: been invisible.
    #:
    #: It stops one documented feature from working. sms_service says of phone
    #: OTP: "Uses Arkesel OTP when configured; otherwise logs the code for
    #: local/dev testing" -- and that log line has never been emitted anywhere,
    #: so a box without Arkesel credentials cannot complete phone verification
    #: at all. The code itself is stored hashed, so it cannot be read from the
    #: database either. Set LOG_LEVEL=INFO to get it.
    log_level: str = "WARNING"
    # GlitchTip / Sentry error reporting. Empty DSN = disabled (local, CI, tests).
    sentry_dsn: str = ""
    sentry_environment: str = "production"
    sentry_traces_sample_rate: float = 0.0
    # Opt in with SENTRY_ENABLE_LOGS=true: ships WARNING+ log records to the Logs tab.
    sentry_enable_logs: bool = False
    # S3-compatible object storage (Contabo). When all of these are set it is
    # used for uploads; otherwise Cloudinary is used. Production sets them,
    # dev and test leave them empty.
    s3_endpoint_url: str = ""
    s3_region: str = "usc1"
    s3_bucket: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    # Public prefix objects are served from, e.g.
    # https://usc1.contabostorage.com/<tenant-id>:<bucket>
    s3_public_base_url: str = ""
    cloudinary_cloud_name: str = ""
    cloudinary_api_key: str = ""
    cloudinary_api_secret: str = ""
    google_client_ids: str = ""
    #: Comma-separated Apple audiences. For the app this is the iOS bundle id
    #: (com.paul.odos); a web Services ID would be added here too. Empty means
    #: Apple sign-in stays off — the endpoint refuses rather than guessing an
    #: audience, which is the one check stopping a token minted for someone
    #: else's app from being accepted as ours.
    apple_audiences: str = ""
    #: Keep email in the admin "Email outbox" instead of sending it. Staging
    #: turns this on by itself (COOLIFY_BRANCH=staging); production never does,
    #: whatever this says. See app/services/email_outbox.py.
    email_outbox_enabled: bool = False
    brevo_api_key: str = ""
    brevo_sender_name: str = "ODOS"
    brevo_sender_email: str = ""
    #: The mailbox people write to, shown in emails and on the support page.
    #: Replies to every email go here, so somebody must be reading it.
    support_email: str = "support@odos.market"
    #: The Gmail account that receives the support address. With an app password
    #: here, its email is read into the admin's support desk. Empty: it is not.
    support_mailbox_host: str = "imap.gmail.com"
    support_mailbox_user: str = ""
    support_mailbox_password: str = ""
    #: Sends support replies. Brevo's ordinary API can't mark an email as an
    #: answer to another, so without these a reply may arrive as a new
    #: conversation in the customer's inbox.
    support_smtp_host: str = "smtp-relay.brevo.com"
    support_smtp_port: int = 587
    support_smtp_user: str = ""
    support_smtp_password: str = ""
    #: Questions about the policies.
    legal_email: str = "legal@odos.market"
    #: Brevo's transactional-send endpoint. Configurable for one reason: local
    #: development could not otherwise complete a signup at all. Email goes over
    #: Brevo's HTTP API rather than SMTP, so a mail catcher has nothing to
    #: receive; with Brevo unconfigured the send raises and the caller logs it;
    #: and the verification code is stored only as a hash, so it cannot be read
    #: back out of the database. Pointing this at a local stub is the one way to
    #: exercise the real email path without a real key.
    #:
    #: Defaults to the live endpoint, so every deployed environment behaves
    #: exactly as before unless it deliberately sets this.
    brevo_base_url: str = "https://api.brevo.com/v3/smtp/email"
    #: Where emails send people. Every link in a transactional email is built
    #: from this, so staging must set it or its emails will walk testers onto
    #: production -- which is how a test password reset ends up being a real one.
    storefront_url: str = "https://odos.market"
    #: Where admin alerts point. The old default was a Render host that now
    #: 404s, so an alert sent without this configured arrived with a dead link
    #: on the one button it exists to offer.
    admin_panel_url: str = "https://admin.odos.market"
    email_verification_code_expire_minutes: int = 10
    phone_verification_code_expire_minutes: int = 10
    arkesel_api_key: str = ""
    arkesel_sender_id: str = "ODOS"
    arkesel_otp_message: str = "Your ODOS verification code is %otp_code%. Do not share it."
    password_reset_code_expire_minutes: int = 10
    password_reset_token_expire_minutes: int = 15
    # ODOS takes 1% of the goods subtotal (was 0.1%, itself temporarily reduced
    # from 4%). Delivery fees are never commissioned — see vendor_allocation_map
    # in services/finance_math.py.
    #
    # Overridable per environment via VENDOR_COMMISSION_RATE. Changing this
    # default does NOT change a deployment that already sets that variable.
    #
    # NOTE: commission is recomputed at read time, not stored per order. A
    # settled order's real commission is frozen on its VendorWalletTransaction,
    # but the vendor-facing order view recalculates from this rate, so orders
    # settled at the old rate now *display* 1% while their wallet entry (and the
    # money actually paid) still reflects 0.1%. Accepted deliberately when this
    # rate changed; persisting the rate per order is the fix if that drift ever
    # needs to go away.
    vendor_commission_rate: float = 0.01
    #: How long an accepted negotiated price stays good for. The shopper is shown
    #: this deadline; after it the agreement can no longer create an order.
    negotiation_agreement_hours: int = 24
    #: How long an unpaid order stays payable before it lapses and its stock
    #: goes back on the shelf. KutanaPay checkouts are short-lived, so this is
    #: deliberately generous enough to cover a slow mobile-money confirmation.
    order_payment_window_minutes: int = 60
    #: Share of a refund withheld to cover the payment-gateway charge. ODOS
    #: policy puts this on the shopper. Left at zero until someone sets the
    #: real KutanaPay rate, so nothing is silently deducted on a guess.
    refund_gateway_fee_rate: float = 0.0
    vendor_withdrawal_minimum: float = 20.0
    #: Smallest MoMo payout a rider may request from their ODOS wallet.
    courier_withdrawal_minimum: float = 10.0
    #: Share of a trip's pay an ODOS rider gets when the customer wasn't there to
    #: take it and the rider brought the package back.
    failed_trip_pay_percent: float = 50.0
    # How many of our own proxies stand in front of the app. 0: unknown, so the
    # first X-Forwarded-For entry is believed, which a caller can invent.
    trusted_proxy_hops: int = 0
    # Shared with the website, which signs people in through its own server. With it
    # the address the site passes on is believed. Empty: never.
    site_proxy_key: str = ""
    # The longest trip a rider is paid for by distance. The customer's map pin sets
    # the distance, so without a ceiling a pin in another region sets the pay.
    rider_pay_max_km: float = 40.0
    # A rider who accepted and hasn't reached the shop: warned, then the delivery
    # goes to someone else.
    late_pickup_warn_minutes: int = 25
    late_pickup_release_minutes: int = 45

    # Loyalty tier discounts (silver 5%, gold 10%) are ADVERTISED in the app's
    # loyalty screen but have never been applied to an order. Applying them
    # costs ODOS real margin on every eligible order, so turning them on is a
    # business decision, not a code default: set LOYALTY_TIER_DISCOUNTS_ENABLED
    # =true when that decision is made. The discount is platform-funded --
    # vendor settlement is computed as if it did not exist (see
    # finance_math.vendor_funded_discount).
    loyalty_tier_discounts_enabled: bool = False
    # "Request ODOS courier" (D16, BIZ-039). Off until courier onboarding,
    # pickup/delivery verification and courier pay exist: the run cannot be
    # finished today, and the vendor is still credited the delivery fee.
    # Vendors deliver themselves meanwhile.
    courier_dispatch_enabled: bool = False
    # How many live deliveries one rider may hold at once (D16, BIZ-037).
    courier_max_active_deliveries: int = 1
    #: OSRM-compatible server for rider routes; empty turns road routes off and
    #: every route is a straight line. The default is a shared public server
    #: limited to one request a second: run our own before volume grows.
    routing_base_url: str = "https://routing.openstreetmap.de/routed-car"
    #: The public server asks apps to say who they are.
    routing_user_agent: str = "delivery-routing/1.0"
    # Per-order ceiling on the tier discount, in GHS. A gold customer placing a
    # GHS 5,000 order would otherwise take GHS 500 off a single basket.
    loyalty_tier_discount_cap: float = 50.0

    # How long after delivery a customer may open a return. Without a limit a
    # request can arrive a year later, by which point the goods, the vendor's
    # settlement and any evidence are long gone.
    return_window_days: int = 14
    # A vendor may settle small refunds themselves; above this an admin has to
    # approve. Protects against a compromised seller account draining value,
    # and gives ODOS sight of the expensive cases.
    vendor_self_refund_limit: float = 200.0

    # How long a vendor has after a shopper opens a return before ODOS approves it for
    # them. Not a decision window — vendors cannot refuse a refund — but time to arrange
    # collection, contact the shopper, or escalate a suspected abuse.
    #
    # 24 hours spans a night, so an alert arriving at 9pm is not held against anyone,
    # while the shopper has a definite worst case. Longer windows are the norm where a
    # vendor gets a vote; here the extra days would cost the shopper and buy the vendor
    # nothing. Moving to "under_review" hands it to an admin and stops this clock.
    return_vendor_response_hours: int = 24

    # How long an admin may undo a shop deletion. Deletion is final for the vendor —
    # they cannot restore it themselves — but a shop deleted in frustration on a
    # Tuesday is often wanted back on Thursday, and re-registering loses its
    # reviews, ratings and order history for good.
    store_deletion_grace_days: int = 30
    paystack_secret_key: str = ""
    paystack_public_key: str = ""
    paystack_webhook_secret: str = ""
    paystack_currency: str = "GHS"
    paystack_payouts_enabled: bool = True
    # Allows wallet top-ups against a TEST Paystack key. Only ever correct on a
    # staging environment, where crediting a wallet without real money is the
    # point. In production this hands out free spendable balance -- see
    # wallet_topups_are_allowed.
    wallet_topups_allow_test_gateway: bool = False
    # KutanaPay collects payments only -- its public API covers checkouts and
    # nothing else, so Paystack stays responsible for vendor transfers.
    kutanapay_api_key: str = ""
    kutanapay_webhook_secret: str = ""
    # The API host, and the default below is the SANDBOX one.
    #
    # Established by calling it: a key issued in the live portal is rejected
    # there with 401 {"detail":"Invalid API key"}, while the older key succeeds
    # and returns checkout_url values on dev.kutanapay.com. Sandbox API,
    # sandbox checkout page. Checkouts created against it never deliver a real
    # mobile money prompt -- they sit at "Waiting" until they expire, with no
    # error anywhere, which is an expensive thing to diagnose twice.
    #
    # dev.kutanapay.com is not the API host either, despite their docs naming
    # it as the sandbox one: it serves the dashboard and the customer-facing
    # checkout page, and answers API calls with an HTML 404.
    #
    # The production host IS now known: https://prod.api.kutanapay.com. It was
    # recorded here as unknown and undiscoverable, which stopped being true once
    # production went live on it -- read back from the running service with
    # GET /api/health/payments, which reports `base_url`.
    #
    # The default below stays on the SANDBOX host deliberately. It is the value
    # a laptop, a test run or a new environment should get, and going live is a
    # pair of settings that have to be made together anyway: the live host is
    # useless without the live key and vice versa.
    kutanapay_base_url: str = "https://api.kutanapay.com"
    #: Declares that KUTANAPAY_API_KEY is live credentials, which is what lets
    #: wallet top-ups run through KutanaPay -- see wallet_topups_are_allowed
    #: for why crediting a balance from a sandbox gateway is not survivable.
    #:
    #: It has to be a flag. A KutanaPay key carries no mode the way Paystack's
    #: `sk_live_` prefix does, and the host is not a signal either: live and
    #: sandbox are both served from api.kutanapay.com, distinguished only by
    #: which key you present. So there is nothing to infer from, and guessing
    #: here either blocks a working gateway or credits balance from a fake one.
    kutanapay_live: bool = False
    kutanapay_currency: str = "GHS"
    # Staging only. Replaces the gateway with a page that asks whether the payment
    # succeeded, then runs the real reconciliation against the answer — the same code
    # the live webhook runs, including the amount check. See payments_are_simulated:
    # the flag alone is not enough to turn it on.
    payments_simulated: bool = False
    redis_url: str = ""
    rate_limit_enabled: bool = True
    cache_enabled: bool = True
    db_pool_size: int = 5
    db_max_overflow: int = 15
    db_pool_timeout: int = 20
    # Neon closes idle connections at its proxy well before 30 minutes, so a
    # connection recycled at 5 minutes is never handed to a query after the far
    # end has already gone away. pool_pre_ping catches the rest.
    db_pool_recycle: int = 300
    # Run the five periodic jobs as in-process asyncio loops in the API process.
    #
    # True (the default) preserves the existing behaviour exactly. Set to FALSE when running
    # the Celery worker + beat pair, which schedules the same five jobs — leaving both enabled
    # runs every job twice. See app/core/celery_app.py.
    scheduler_enabled: bool = True

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        normalized = value.strip()
        if normalized.startswith("postgres://"):
            return "postgresql+psycopg://" + normalized[len("postgres://") :]
        if normalized.startswith("postgresql://") and not normalized.startswith("postgresql+"):
            return "postgresql+psycopg://" + normalized[len("postgresql://") :]
        return normalized

    @field_validator("redis_url", mode="before")
    @classmethod
    def normalize_redis_url(cls, value: str | None) -> str:
        if not value:
            return ""

        normalized = str(value).strip().strip('"').strip("'")
        if normalized.upper().startswith("REDIS_URL="):
            normalized = normalized.split("=", 1)[1].strip()
        return normalized

    @property
    def google_client_id_list(self) -> list[str]:
        return [item.strip() for item in self.google_client_ids.split(",") if item.strip()]

    @property
    def apple_audience_list(self) -> list[str]:
        return [item.strip() for item in self.apple_audiences.split(",") if item.strip()]

    @property
    def apple_auth_is_configured(self) -> bool:
        return bool(self.apple_audience_list)

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def brevo_is_configured(self) -> bool:
        return bool(
            self.brevo_api_key.strip()
            and self.brevo_sender_name.strip()
            and self.brevo_sender_email.strip()
        )

    @property
    def support_mailbox_is_configured(self) -> bool:
        return bool(self.support_mailbox_user.strip() and self.support_mailbox_password.strip())

    @property
    def support_smtp_is_configured(self) -> bool:
        return bool(self.support_smtp_user.strip() and self.support_smtp_password.strip())

    @property
    def s3_is_configured(self) -> bool:
        return bool(
            self.s3_endpoint_url.strip()
            and self.s3_bucket.strip()
            and self.s3_access_key.strip()
            and self.s3_secret_key.strip()
            and self.s3_public_base_url.strip()
        )

    @property
    def cloudinary_is_configured(self) -> bool:
        return bool(
            self.cloudinary_cloud_name.strip()
            and self.cloudinary_api_key.strip()
            and self.cloudinary_api_secret.strip()
        )

    @property
    def outbox_is_active(self) -> bool:
        """Staging keeps email and texts in the admin outbox instead of sending them.

        Never in production, whatever EMAIL_OUTBOX_ENABLED says.
        """
        if self.environment_is_production:
            return False
        return self.email_outbox_enabled or self.coolify_branch.strip().lower() == "staging"

    @property
    def arkesel_is_configured(self) -> bool:
        # With the outbox on, phone codes are generated and checked locally and
        # land in the outbox, and no real text reaches anyone's phone from a test.
        if self.outbox_is_active:
            return False
        return bool(
            self.arkesel_api_key.strip()
            and self.arkesel_sender_id.strip()
            and "%otp_code%" in self.arkesel_otp_message
        )

    @property
    def rate_limit_is_active(self) -> bool:
        return self.rate_limit_enabled and bool(self.redis_url.strip())

    @property
    def cache_is_active(self) -> bool:
        return self.cache_enabled and bool(self.redis_url.strip())

    @property
    def payments_are_simulated(self) -> bool:
        """True only where taking a real payment is impossible.

        Simulation and live collection are mutually exclusive by construction rather
        than by discipline: this returns False whenever KutanaPay could actually charge
        someone, so setting PAYMENTS_SIMULATED on a box that holds a real key does
        nothing. The flag opts in; the absence of a gateway is what permits it.
        """
        if not self.payments_simulated:
            return False
        if self.kutanapay_live:
            return False
        return not self.kutanapay_api_key.strip()

    @property
    def paystack_is_configured(self) -> bool:
        return bool(
            self.paystack_secret_key.strip()
            and self.paystack_public_key.strip()
        )

    @property
    def paystack_is_live(self) -> bool:
        """Whether Paystack would move real money.

        Paystack states its mode in the key prefix, which is the only reliable
        signal -- a test key and a live key are otherwise identical in shape.
        """
        return settings_secret_is_live(self.paystack_secret_key)

    @property
    def wallet_topups_are_allowed(self) -> bool:
        """Wallet top-ups must not run on a test gateway in a live app.

        Not a style rule -- a test-mode top-up credits a real wallet balance.
        Paystack's test cards are published in their own documentation, so the
        chain is: top up with a public test card, Paystack test verifies it as
        a success, `_reconcile_wallet_topup` adds the amount to
        `available_balance`, and that balance then buys real goods from real
        vendors through `create_wallet_checkout`. Free money, and a vendor owed
        a real settlement against none.

        So top-ups are gated on Paystack actually being live.
        `WALLET_TOPUPS_ALLOW_TEST_GATEWAY=true` forces them on for a staging
        environment where fake credit is the point. It has to be set
        deliberately, which an `sk_test_` key left in place does not.
        """
        if self.wallet_topups_allow_test_gateway:
            return True
        return self.wallet_topup_provider is not None

    @property
    def environment_is_production(self) -> bool:
        """Whether this box is the one real customers use.

        Two signals, because neither is reliable alone. `COOLIFY_BRANCH` is set
        by the deployment and is the honest one -- staging reports "staging" --
        but it is empty on a laptop. `SENTRY_ENVIRONMENT` defaults to
        "production", so a box that declares nothing is treated as the careful
        case rather than the chatty one.

        A branch that is clearly not production therefore wins over the
        default: staging says "staging" and should not be made to also set
        SENTRY_ENVIRONMENT before it will tell a tester what is wrong.

        Used only to decide how much an error message may say out loud -- a
        shopper does not need to know which of our keys is missing; a tester
        on staging does. Never used to gate access to anything.
        """
        branch = self.coolify_branch.strip().lower()
        if branch and branch not in ("main", "master", "production"):
            return False
        return self.sentry_environment.strip().lower() == "production"

    @property
    def kutanapay_is_configured(self) -> bool:
        # The webhook secret is not required to create a checkout, so it is not
        # checked here -- but without it signatures cannot be verified, which
        # the webhook route refuses on separately.
        return bool(self.kutanapay_api_key.strip())

    @property
    def kutanapay_is_live(self) -> bool:
        """KutanaPay is configured and declared to be on live credentials.

        Fails closed: `KUTANAPAY_LIVE` has to be set deliberately, so a sandbox
        key left in place never satisfies it.
        """
        return self.kutanapay_is_configured and self.kutanapay_live

    @property
    def wallet_topup_provider(self) -> str | None:
        """Which gateway takes wallet top-ups, or None when none may.

        KutanaPay is the collections provider, so it is preferred when it is
        live. Paystack remains the fallback, on the same live-only terms it
        always had -- see `wallet_topups_are_allowed` for why that matters.
        """
        if self.kutanapay_is_live:
            return "kutanapay"
        if self.paystack_is_live or self.wallet_topups_allow_test_gateway:
            return "paystack"
        return None

    assistant_enabled: bool = True
    assistant_provider: str = "gemini"
    assistant_model: str = "gemini-3.1-flash-lite"
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    ollama_base_url: str = "http://127.0.0.1:11434"
    openai_api_key: str = ""
    openai_assistant_model: str = "gpt-4o-mini"

    @property
    def assistant_provider_normalized(self) -> str:
        value = self.assistant_provider.strip().lower()
        if value in {"gemini", "openrouter", "ollama", "openai"}:
            return value
        return "gemini"

    @property
    def assistant_model_name(self) -> str:
        if self.assistant_provider_normalized == "openai":
            return self.openai_assistant_model.strip() or self.assistant_model.strip()
        if self.assistant_provider_normalized == "gemini":
            return self.assistant_model.strip() or "gemini-3.1-flash-lite"
        return self.assistant_model.strip() or "gemini-3.1-flash-lite"

    @property
    def gemini_api_base(self) -> str:
        return (
            self.gemini_base_url.strip().rstrip("/")
            or "https://generativelanguage.googleapis.com/v1beta"
        )

    @property
    def openrouter_api_base(self) -> str:
        url = self.openrouter_base_url.strip().rstrip("/") or "https://openrouter.ai/api/v1"
        if url.endswith("/api"):
            return f"{url}/v1"
        if "/api/v1" not in url and "openrouter.ai" in url:
            return "https://openrouter.ai/api/v1"
        return url

    @property
    def assistant_is_configured(self) -> bool:
        if not self.assistant_enabled:
            return False
        provider = self.assistant_provider_normalized
        if provider == "gemini":
            return bool(self.gemini_api_key.strip())
        if provider == "openrouter":
            return bool(self.openrouter_api_key.strip())
        if provider == "ollama":
            return bool(self.ollama_base_url.strip())
        return bool(self.openai_api_key.strip())


settings = Settings()
