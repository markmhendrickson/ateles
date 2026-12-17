# Fly read-only browser jobs

## Decision

A read-only dispatch may request a fresh, headless Chromium session. The
operator enables exact roles with `APIS_FLY_BROWSER_ROLES`, a comma-separated
list such as `cicada,waxwing`. Unset, empty, wildcard, or malformed values
admit nobody. The individual dispatch must also pass `browser` with
`origins`, `loopback_port`, and `public_data`; the role switch alone changes no
job. A browser request is admitted only for a Fly read-only job without a
repository delivery. A rejected request never falls back to a local job.

The default is `origins: []`: the read-only agent clones its repository with
its existing read-class GitHub access, builds or serves those files on
`127.0.0.1:<loopback_port>`, and measures that page. It can start the repository's
existing build or dev server within its job and connect using
Playwright's Python `chromium.connect_over_cdp(os.environ["ATELES_BROWSER_CDP_URL"])`.
The runner creates a fresh browser profile and supplies no cookies or browser
credentials. `ATELES_BROWSER_CDP_URL` appears only in an enabled job. The
browser's files are in the image; no run installs software.

Chromium and Python Playwright are installed at image build from
`playwright==1.55.0`, which pins the Chromium revision. The extra browser,
shared libraries, and fonts are expected to add hundreds of MB to the image
(rough planning range 300–600 MB) and seconds to a cold start. These are
**estimates**, not measurements. Before any image rollout, build the image and
record compressed image delta, machine start to CDP readiness, and first-page
load against the existing image. A failed build or unacceptable cold-start
cost returns to the design panel; no job may install at run time.

## Network boundary

The browser runs as a dedicated `browser` UID; the agent UID cannot execute the
browser binary. Before starting Chromium, the root entrypoint installs kernel
OUTPUT rules for that UID. New IPv4 connections may reach only the job's HTTP
proxy on loopback; IPv6 is denied; established response traffic is allowed.
The proxy admits plain HTTP only to the single declared loopback port, or
HTTPS CONNECT to an exact lowercase hostname in `origins` on port 443. No
wildcards, userinfo, arbitrary ports, or HTTP to an outbound host are accepted.
The proxy resolves each hostname itself and connects to the resolved address;
*every* answer must be globally routable. This rejects private, loopback,
link-local, metadata, reserved, and DNS rebinding to those ranges. TLS remains
between Chromium and the named host. A cross-host redirect causes a new proxy
request and is refused unless the destination was separately named. A direct
socket request from Chromium is rejected by the UID firewall.

This constrains the browser process, not the model CLI's existing model-provider
and GitHub transports. The per-job proxy is not a general job network policy.
A browser job with `origins` must explicitly declare `public_data: true`;
otherwise only loopback is admitted. Client data and private repository pages
use loopback only. The operator must classify any outbound preview as public
before dispatch. External pages can run scripts and make requests to their
own named origin, so they cannot be treated as a private-data sandbox.

The job may retain only page measurements, accessibility findings, redacted
console errors, and screenshots needed for the task in its own job output.
It must not upload page HTML, screenshots, cookies, or client records to an
outside service. Output is subject to the runner's existing cap and secret
scrubbing; the private profile is deleted at job end. Browser URLs and page
contents are never logged by the proxy. The page server must bind loopback
only and must not expose the runner's control endpoints.

## Failure handling and rollout

The runner refuses the CLI when the browser contract is malformed, the UID or
firewall is unavailable, the proxy fails, Chromium fails to start, or the CDP
endpoint does not answer its readiness request. Failure does not silently launch an unguarded
browser. Chromium's sandbox is not disabled; if it cannot start in the Fly
guest, the job is refused. DNS errors and any non-public result refuse the request. A redirect
is checked as a new request. Process exit kills Chromium, closes the proxy,
removes the per-job firewall rules, and deletes the profile. Fly Machines are
one-shot; an interrupted cleanup ends with machine termination. The image
should not be deployed until a five-lens panel has reviewed the security
boundary, an image build has verified the pinned browser, and an integrated
Fly probe has confirmed the kernel grants the firewall operations. If Fly
omits that capability, jobs refuse; the design must be revised before rollout.

This change does not push an image, deploy, or set `APIS_FLY_BROWSER_ROLES`.
