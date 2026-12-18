# Gate 2 loop record, 2026-11-30

Runbook: [first-signed-answer-loop.md](../first-signed-answer-loop.md). Placeholders only; no real
hostnames, paths, names or secrets.

```
Gate 2 loop record
date (UTC):                       2026-11-30
run by (role, not a name):        same human wearing both hats; the commands were executed on their behalf
                                  by an AI coding assistant over SSH from machine A to machine B
machine A (company hub) role:     laptop-class desktop, macOS, agentco 57ca22a, server+envelope extras
machine B (partition) role:       laptop, macOS, agentco 57ca22a, envelope extra, no database or key table
network between them:             same LAN, A behind a local TLS proxy (internal CA, root certificate
                                  copied to B and trusted only by B's partition process), B calls A only
hub id (first 8 hex):             ca0e1926
key id:                           06df35dd; fingerprint compared on a second channel: no (see below)
envelope nonce (first 8 hex):     d7b4116b
receipt (status from `partition receipt`): applied
steps 1-7:                        pass
step 8 refusals tried:            not_terminal (second answer), key_unknown (wrong key), key_revoked (revoked key)
changes the run needed to code or this runbook, if any:   none to code
```

## Caveats, stated plainly

- **Second channel.** The fingerprint and hub id were read from the command output rather than over a
  separate human channel, because one assistant ran both ends. The substitution defence that channel
  exists for was therefore not exercised. The pin on machine B was set from the hub id the operator side
  printed, and the hub id in the stored attestation matches it.
- **Author independence.** Gate 2 asks for a person other than the code's author. Here the same human
  owned both machines and an assistant drove them; the assistant did not write the hub code. Whether that
  satisfies the gate is the maintainer's call.
- **Check 6 (no outbound call from A to B).** The hub and proxy only listen; the orchestration's own SSH
  from A to B is not the hub. A firewall or proxy log was not inspected.
- **Runbook friction.** The runbook's example port clashed with another listener, so the hub ran on a
  different loopback port behind the proxy. Without root, the proxy could not install its CA, so the CA
  root was handed to B by file and used via `SSL_CERT_FILE`.
