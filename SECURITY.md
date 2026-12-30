# Private data and support

This single-administrator tool has privileged access to the node. It is intended for a trusted private management environment. Use the loopback binding and authenticated SSH forwarding. Do not forward the service through a public reverse proxy. Keep the workstation, administrator account and local shell trusted.

Never attach an entire checkout, configuration directory, terminal recording or original screenshot to an issue. In particular keep the following private.

- The site and mail environment files, auth.json, authenticator key, TLS key and certificate, the WPA configuration and its backups. A derived Wi-Fi key can grant access.
- Router and guest addresses, SSIDs, private DNS names, serial numbers, adapter names derived from MACs, logs, route output and sender or recipient addresses.
- All usage histories, provider readings, session cookies, mail state, backups and live machine snapshots.

Use the synthetic demo to illustrate a problem. Describe the software version, OS family, symptoms, expected result and minimal reproduction with fictional names. Use private security reporting on the hosting platform if enabled. If unavailable, request a private contact channel without posting sensitive details.

If a secret is disclosed, revoke or rotate it first. Stop sharing the affected files, check access and follow the host's [sensitive-data removal guidance](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository). Removing a file from the latest revision does not remove older copies.

Installation never sends mail. The dashboard reads local counters and optional local PVE records. Opt-in probes contact external services. Activated failover sends ICMP probes, associates with the configured Wi-Fi network and acquires a DHCP lease. Your configured mail transport determines how reports are delivered. See the [usage guide](README.md) before enabling any of these.
