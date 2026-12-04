# Environment variables

Names and purposes only. **No values appear in this file, and none should
ever be added.** Real values live in the Coolify dashboard per application.

A ✱ marks a secret: rotate it if it is ever exposed, do not email it,
and never commit it.

## Database

| Variable | Secret | Notes |
|---|---|---|
| `DATABASE_URL` | ✱ | |
| `NEON_DATABASE_URL` | ✱ | |
| `RENDER_DATABASE_URL` | ✱ | |

## Authentication

| Variable | Secret | Notes |
|---|---|---|
| `SECRET_KEY` | ✱ | |
| `JWT_ALGORITHM` |  | |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | ✱ | |
| `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` | ✱ | |
| `PASSWORD_RESET_CODE_EXPIRE_MINUTES` | ✱ | |
| `EMAIL_VERIFICATION_CODE_EXPIRE_MINUTES` |  | |
| `GOOGLE_CLIENT_IDS` |  | |

## Payments

| Variable | Secret | Notes |
|---|---|---|
| `PAYSTACK_SECRET_KEY` | ✱ | |
| `PAYSTACK_PUBLIC_KEY` | ✱ | |
| `PAYSTACK_CURRENCY` |  | |
| `KUTANAPAY_API_KEY` | ✱ | |
| `KUTANAPAY_BASE_URL` |  | |
| `KUTANAPAY_WEBHOOK_SECRET` | ✱ | |

## Email and SMS

| Variable | Secret | Notes |
|---|---|---|
| `BREVO_API_KEY` | ✱ | |
| `BREVO_SENDER_NAME` |  | |
| `BREVO_SENDER_EMAIL` |  | |
| `ARKESEL_API_KEY` | ✱ | |
| `ARKESEL_SENDER_ID` |  | |
| `ARKESEL_OTP_MESSAGE` |  | |

## Media

| Variable | Secret | Notes |
|---|---|---|
| `CLOUDINARY_CLOUD_NAME` |  | |
| `CLOUDINARY_API_KEY` | ✱ | |
| `CLOUDINARY_API_SECRET` | ✱ | |

## Infrastructure

| Variable | Secret | Notes |
|---|---|---|
| `REDIS_URL` | ✱ | |
| `CORS_ORIGINS` |  | |
| `RATE_LIMIT_ENABLED` |  | |

## Other

| Variable | Secret | Notes |
|---|---|---|
| `ODOS_MPA` |  | |
| `ODOS_MPA_PUBLIC` |  | |
