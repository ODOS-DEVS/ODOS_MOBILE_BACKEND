# Payments on staging

Two ways a non-production box can take a booking through to paid. Which one
is active is reported by `/api/health` as `payments`, so it is answerable
without making a booking:

```
curl -s https://appbe-staging.odos.market/api/health
```

| `payments` | What it means |
|---|---|
| `unconfigured` | No gateway and no simulator. Pressing Pay says so and names the variable to set. |
| `simulated` | A page asks whether the payment succeeded. The answer runs through the real settlement. |
| `test` | KutanaPay, test credentials. Real redirect, real webhook, no real money. |
| `live` | KutanaPay, live credentials. Production only. |

## Switching from the simulator to KutanaPay test mode

Set one variable on the staging backend:

```
KUTANAPAY_API_KEY=<the test key>
```

That is the whole switch. `PAYMENTS_SIMULATED` can be left exactly as it is —
a configured gateway always takes precedence, so there is no half-switched
state and nothing to remember to unset. Confirm it took by reading `/health`
back: it should say `test`.

`KUTANAPAY_LIVE` stays `false`. A test key does not become a live one by
being present; live collection is its own deliberate act.

## What is worth testing once it is on `test`

The simulator settles server-side, so two things only the real gateway
exercises:

1. **The redirect.** KutanaPay's dashboard holds one redirect URL for the
   whole merchant account, so a per-checkout `redirect_url` may be ignored.
   If it is, the shopper returns to `/payment/return` with no `kind`,
   `bookingId` or `payment`. That degrades in three steps rather than
   failing: the stash in the browser names the booking; failing that, the
   order result page recognises a booking reference and links to the booking;
   failing that, `/account?tab=bookings`.

2. **The webhook.** It dispatches on `booking_id` to the booking settlement,
   the same function the return page's verify call uses, so a webhook landing
   first or second reaches the same place. Worth watching that both arrive
   and that the booking is credited exactly once.

## Why the simulator exists at all

A decline cannot be triggered on demand against a real gateway. The simulator
is how that branch gets exercised — it fakes one sentence, the gateway's
answer, and runs the real amount check, booking lock, escrow hold and wallet
credit underneath. Keep it available on staging even after the test key
lands; `payments_are_simulated` turns itself off while the key is there and
back on if it is ever removed.
