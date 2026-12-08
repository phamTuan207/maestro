# Browser-open provider contract

Some agent work needs a browser window opened without taking focus from
the person using the machine. How a host achieves that is machine
specific: browser lifecycle, compositor rules, profiles, and recovery
policy differ per installation. This repo therefore defines only the
invocation and readiness contract. A host may supply a provider; a
fresh clone without one reports the capability as unavailable.

## Contract

The provider is an executable named by the `BROWSER_OPEN_PROVIDER`
environment variable. It receives arguments as data, never shell text:

```text
<provider> check
<provider> open <url>
```

- `check` verifies readiness without opening anything.
- `open` requests one new window for one validated `http` or `https`
  URL and returns only after the result is verified.
- Exit `0`: ready, or the window opened and was verified.
- Exit `3`: unavailable. No provider is configured, or the provider
  reports the capability is not present on this host.
- Exit `4`: indeterminate. The request may have taken effect; the
  caller must not retry blindly.
- Exit `2`: usage error, including an invalid URL.

No workspace assignment, browser profile, port, or host path belongs in
this interface. Those values, and any implementation that depends on
them, stay in the machine-local layer.

## Adapter

`tools/browser-open/browser-open.sh` is the generic adapter:

```bash
tools/browser-open/browser-open.sh check
tools/browser-open/browser-open.sh open https://example.com/
```

With no provider configured it exits `3`. It never falls back to a
default browser handler: silently opening a window the wrong way is
worse than reporting the capability unavailable.

## Applying Maestro on a host

Applying this repo on a machine means applying both layers: this
generic checkout and the machine-local layer that holds host
configuration and any provider implementation. The local layer is a
separate, local-only git repository that is never pushed. Before
browser work on a host, run the adapter `check`; a missing or
incompatible provider means the deployment is incomplete, not that a
default browser should be used instead.

## Publication guard

`tools/browser-open/publication-check.sh <base> <head>` checks the
exact outgoing objects before publication: every newly reachable
commit message, tree path, symlink target, and blob in the range, not
only the tip diff. It rejects archives, gitlinks, machine-local paths,
and generic personal-data shapes. An optional private dictionary file
(named by `BROWSER_OPEN_PRIVATE_DICTIONARY`, kept outside the repo)
adds host-specific forbidden terms; the checker never prints matched
terms or lines.
