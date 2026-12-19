# Application-local CDP connection transport

Build the pinned transport from the repository root:

```sh
python3 toolset/browser/native/build.py --test
```

The script downloads official agent-browser **v0.42.0**, commit
`e7519957b9067c541825afa21a792fbe1f483047`, checks the archive SHA-256,
applies [cdp-wait.patch](cdp-wait.patch), and builds with Cargo's locked
dependencies and upstream `ci` release profile. It installs only under
`.rpa/tools/agent-browser-cdp-wait/`. It never replaces the global CLI.
The adjacent manifest records source, patch, lockfile and binary checksums,
the Cargo version and the exact build command. Upstream's Apache-2.0
license is retained in [LICENSE.upstream](LICENSE.upstream).

The runtime verifies `patch_id`, binary filename and SHA-256 before using
this binary. Its version is `0.42.0+rpa-cdp-wait3`. An existing session
belonging to another build is rejected; the patch never kills that daemon
to replace it. Use a separate session when switching transports.

## Scope

Only an explicit CLI `connect` with private environment variable
`RPA_AGENT_BROWSER_CDP_WAIT=unbounded` produces the internal
`rpaCdpConnectionWait: true` request marker. The daemon validates that it
is a launch request with an explicit CDP URL or port. It does not consult
the activation environment, even when it inherited that environment at
startup.

For that request, the patch removes the IPC response deadline and uses a
Tokio task-local scope to await CDP discovery and initialization responses
without a timer. Exact WebSocket handshake already has no upstream timer.
It skips the upstream two-second TCP-refusal polling window and makes the
real connection attempt: refusals, closed transports and protocol errors
still fail. It does not retry a pending or failed browser action.

An EOF/error from the requesting IPC peer cancels the pending connect
future. An in-flight handshake is dropped. For cancellation after the
handshake, a scope guard shuts down only CDP transports created by that
request. It never sends `Browser.close`, closes Chrome, or shuts down a
previously attached client. Any partially initialized manager retained in
daemon state has a closed transport and cannot pass its liveness check.
The current unfinished flow marker is cleared; recorded history remains.

Ordinary browser actions retain upstream deadlines. Task-local activation
does not propagate into background tasks or future requests. Bounded
failure cleanup, daemon startup, optional browser-version advisory lookup,
and WebSocket keepalive are unchanged. Chrome's permission decision and
actual network/OS errors are unchanged. Waiting without an application
deadline does not guarantee the operating system or remote peer will keep
a broken connection open.

This Rust-only build uses upstream's dashboard placeholder, because the
browser adapter does not use the dashboard UI. Browser commands and their
catalog are unchanged. Native regression tests are included in the patch;
controlled real transport validation is in `tests/reports/cdp_no_timeout/`.

## Before-input evidence (v3)

The patch retains unbounded connection behavior and
`before_input_actionability_v1`, and adds `target_resolution_v1`. The adapter supplies a fresh private
`RPA_AGENT_BROWSER_DISPATCH_NONCE` for each eligible command. The native
parser binds it to the actual command and selector. Only native `click`
and `dblclick` are eligible; opening a new tab and WebDriver are excluded.

A task-local trace covers the entire request. The two native actionability
failure constructors record the failure's provenance. The CDP client marks
every `Input.*` attempt immediately before sending it, including pointer
movement. Unanswered or cancelled CDP calls, JavaScript exceptions, unknown CDP
methods, unobserved/raw sends and JavaScript outside the audited target
resolver all prevent a certificate. A subsequent connection/launch change
also prevents one. Error prose alone can never create evidence.

For an eligible typed failure, `data.rpa_dispatch_evidence` binds version,
command, selector and nonce, states `input_not_dispatched` at `before_input`,
and discloses `preparation.viewport_scroll_attempted`. It does not say the
page was unchanged: scrolling can already have happened. The runtime may
use verified evidence to let the specialist observe and choose a corrective
action. It does not authorize replaying the whole step or rewriting an old
operation's receipt. A failure after input dispatch remains uncertain.

Version 3 also records typed target-resolution failures at native constructors:
unknown/stale refs, nonunique or missing AX matches, missing backend IDs, and
literal-null results from the audited selector resolver. The request's original
selector remains the identity even when a stale ref is looked up by role/name.
These certificates use `reason=target_not_resolved`; matching error prose alone
never produces one.

During the audited resolver, an explicit, correlated CDP error response to
`DOM.getBoxModel` or `DOM.scrollIntoViewIfNeeded` can be accounted for without
claiming application input. The scroll attempt remains disclosed. A private
non-deserializable provenance flag distinguishes real parsed protocol responses
from locally synthesized parse errors. Timeouts, cancellation, closed channels,
malformed replies, JavaScript errors, arbitrary CDP methods and any attempted
`Input.*` retain the protection. No failed request is automatically repeated.

On machines with limited memory or system-disk space, the reproducible builder
accepts `--low-memory --temp-dir /path/on/external/disk`. This selects one Cargo
job (`CARGO_BUILD_JOBS=1`) and disables ThinLTO (`CARGO_PROFILE_CI_LTO=false`).
Both build and test commands also receive
`--config profile.ci.package.agent-browser.opt-level=0` and
`--config profile.ci.package.agent-browser.codegen-units=256`; dependencies retain
the `ci` profile settings. The manifest records the exact build command and
environment overrides, including `TMPDIR`. These compiler settings leave the
pinned source, locked dependencies and runtime behavior unchanged.

The installed binary, manifest, extracted source and build/test logs physically
reside in `/Volumes/2T Disk/rpa-agent-browser-runtime-v3`.
`.rpa/tools/agent-browser-cdp-wait` is a symlink to that directory. The relocation
verified all 567 source-cache files and symlinks before removing the original
cache; `relocation_receipt.json` in the external directory records the comparison.
The disk must remain mounted for this runtime to work. If it is unavailable, the
runtime refuses the missing verified CLI; it does not silently use a global one.

The rebuildable Cargo `target` cache remains at
`/Volumes/2T Disk/rpa-agent-browser-cdp-build-4heesasd/target` to free space
on the system disk, with a symlink at the extracted source's `cli/target` location.
This build used `/Volumes/2T Disk/rpa-agent-browser-cdp-build-4heesasd/tmp-v3`
for compiler temporaries. The builder preserves the target symlink; removing
that cache only requires a rebuild and does not remove execution journals or
user artifacts.

The installed v3 build passed all 16 focused native `rpa_` regression tests.
Their log is `/Volumes/2T Disk/rpa-agent-browser-runtime-v3/test.log`.
