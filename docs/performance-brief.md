# How we sped up Cloud Glider

Cloud Glider passes ownership down a chain of EC2 instances. The biggest gains came from changing **when the next instance could launch**, then **how much work the guest did before it became ready**. The two clocks sometimes moved in opposite directions.

| Change, in trial order | Mean time between successive owners | Mean guest boot → functional readiness |
|---|---:|---:|
| October CloudFormation → baked image and preflight fix | 61.80 → 39.48 s | Unavailable |
| Direct EC2 serialized retirement → overlapped retirement → faster polling → functional readiness | 56.39 → 38.78 → 34.17 → 31.01 s | Unavailable |
| Ubuntu Python → Python-free Go (34→37) | 29.36 → 21.84 s | 15.44 → 7.93 s |
| Alpine original → GRUB/Chrony changes → BusyBox DHCP (40→41→42) | 48.56 → 37.09 → 35.56 s | 30.54 → 18.44 → 13.51 s |
| Alpine fixed drivers → one-read EBS alias (45→48) | 32.60 → 35.15 s | 13.37 → 4.01 s |
| Alpine three-live → unlimited launch → fast boot plus overlapping retirement (49→50→51) | 35.69 → 21.65 → 11.83 s | 13.65 → 13.55 → 4.43 s |
| Alpine skip-OS reference (52) → Nanos 250 ms retry arm (seven chains) | 11.75 → 9.95 s | 4.24 → 3.53 s |

## What changed in each trial

- **Baked image and preflight fix (October).** We baked the daemon and its dependencies into the AMI and removed the disposable CloudFormation change set that previewed the next generation.
- **Direct EC2.** The daemon began launching successors through the EC2 API, initially waiting for the previous instance to finish terminating before issuing the next launch.
- **Overlapped launch and retirement.** The owner could launch its successor while its predecessor was shutting down, with ownership transfer still gated on confirmed retirement.
- **Faster polling.** The daemon checked readiness and ownership every second and batched instance-status reads while keeping heartbeats five seconds apart.
- **Functional readiness.** The successor published proof that it had passed its identity, control, ownership and continuation checks, removing the wait for a second heartbeat.
- **Python-free Ubuntu (34→37).** Native Go executables handled bootstrap, verification and propagation, allowing us to remove Python, boto3 and cloud-init from the guest.
- **GRUB and Chrony (40→41).** Alpine booted its default kernel immediately and synchronized its clock in the background using the Amazon Time Sync Service.
- **BusyBox DHCP (41→42).** Alpine switched to BusyBox for IPv4 address acquisition and kept the client running to renew the lease.
- **Fixed drivers (43→45).** Alpine preloaded the drivers required on EC2 Nitro, including the Graviton power-button driver needed for ordinary shutdown.
- **One-read EBS alias (45→48).** Alpine read each disk or partition’s EC2 compatibility name once, and the completed trial also bounded retries for transient startup reads.
- **Unlimited launch admission (49→50).** The single-successor sandbox lifted its three-live-instance cap so a child could launch before an ancestor freed a slot, while the ten-generation depth stayed fixed.
- **Fast boot and overlapping retirements (50→51).** We combined the faster Alpine image with a rule allowing an owner to retire once its own parent was confirmed shutting down and its successor had proved it could continue.
- **Skip-OS retirement (51→52).** After verifying handoff and draining timing records, eligible predecessors requested EC2 termination with guest shutdown skipped, while the terminal node used ordinary cleanup.
- **Nanos unikernel (52→Nanos).** The Go daemon ran directly on Nanos, retaining IMDSv2, artifact verification and the same ownership and retirement checks.
- **Metadata retry cap (Nanos paired trials).** We compared maximum waits of 100 and 250 ms between metadata retries while keeping the same 15-second deadline.

**Small changes with large returns.** Two Alpine boot settings removed a ten-second GRUB countdown and a blocking public-NTP check. A later change read each EBS device alias once, eliminating roughly nine seconds of sleeps. The latter took significant investigation but little code. Faster children then waited longer for a free slot. Lifting the sandbox's live cap while keeping chain depth fixed cut about 14 seconds from ownership cadence with virtually identical guest boot time.

**Large investments that paid off.** Baking pinned artifacts and dependencies moved setup out of every boot. Porting the daemon and bootstrap to Go removed Python and cloud-init from the generation image, roughly halving Ubuntu boot-to-ready. Durable timing made it possible to trace stalls after the instances disappeared. The Nanos unikernel needed native boot, networking, IMDSv2, TLS and lifecycle qualification. Its repeated 250 ms arm completed chains in a median **84.69 s**, versus **105.60 s** for the historical Alpine reference. A repeated, interleaved Linux control would strengthen that comparison.

**Large effort with little return on the target metric.** Replacing Alpine driver discovery with a fixed list moved mean boot-to-ready only **13.40 → 13.37 s** and initially broke shutdown. Skip-OS termination brought mean ownership cadence from **11.83 to 11.75 s**, though it released instances about **21 s sooner** after the termination request. Seven paired Nanos trials per arm found little payoff from shortening the metadata retry cap: **3.41 versus 3.53 s** mean boot-to-ready at 100 versus 250 ms, for **1,070 versus 561 token requests**.

**Reading the numbers.** October used the published nine-interval means with slightly different generation windows. Later means use eight acceptance-to-acceptance intervals (generations 1–9) and ten per-instance boot-to-ready measurements per complete chain. Each Linux row describes individual release trials. Several changed more than one component. [Full performance retrospective](performance-retrospective.md) · [Historical generation timing log](performance-log.md)
