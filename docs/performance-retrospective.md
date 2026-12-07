# Cloud Glider performance retrospective

For the timing table and a shorter walkthrough, see the [performance brief](performance-brief.md). Some later sandbox results are summarized from locally retained trial records.

## Short summary

Cloud Glider replaces running EC2 instances with successors. The benchmark I cared about was how quickly ten instances could pass responsibility down a chain and still leave every predecessor accounted for. In the first CloudFormation trial, seed creation through generation 9 ownership took **584.782 seconds**. Baking the runtime into an image, changing how the daemon provisioned and retired instances, and revising readiness brought that same October benchmark to **310.247 seconds**. The first direct-EC2 implementation actually made the chain slower. It put an EC2 termination wait in front of every new launch.

Later we instrumented the interval from launch through guest boot, daemon readiness, accepted handoff and physical retirement. A Python-free Go image completed a comparable Ubuntu chain in **232.635 seconds**, versus **305.155** for Python, measured from root launch submission. On Alpine, one device-name lookup explained roughly nine seconds of boot. Fixing it brought median child submission-to-acceptance to **10.83 seconds**, yet the full chain got longer because ancestors were still retiring. In the subsequent depth-limited experiment, combining faster startup with overlapping shutdown brought **root readiness to final acceptance to 106.27 seconds**. On December 6 the Nanos unikernel completed a first chain in **75.49 seconds** on that last boundary. Across seven subsequent chains per retry setting, the median was **83.56–84.69 seconds**. Those timing boundaries answer different questions. The thread connecting them is how often the next owner had to wait, what it was waiting for, and what evidence made it safe to proceed.

## 1. What counts as a handoff?

Most of the benchmarks use a single-successor chain of ten ARM64 `t4g.micro` instances in us-west-2. The root is generation 0. Reaching generation 9 requires nine accepted handoffs. Binary fan-out changes the workload substantially: each nonterminal node creates two children, siblings can progress at different rates, and a single generation label can cover many simultaneous launches.

A successful launch gives the parent an EC2 instance identity. A ready child has booted the approved artifact and validated its identity and configuration. At an accepted handoff the protocol has durably recorded ownership. Retirement has two further observable boundaries: the termination request and EC2's positive confirmation that the exact instance terminated. An instance in `shutting-down` can continue occupying a live slot. Final cleanup reconciles instances, root volumes, interfaces, alarms and lifecycle records. Faster movement at any one boundary can leave the next boundary unchanged.

## 2. From per-call processes and CloudFormation to a baked daemon

The original gateway started an AWS CLI process for each request. The Python daemon moved to persistent boto3 clients and reused HTTP connection pools. It retained refreshable instance-role credentials, consistent reads, transactional ownership changes and deterministic request tokens. Bounded network timeouts returned uncertain outcomes to lifecycle reconciliation, where the daemon could reread controls before replaying a mutation. That change removed repeated process and client setup. The early runs did not time its contribution independently. [SDK decision](https://github.com/saraislet/cloud-glider/blob/main/docs/decisions/0007-persistent-sdk-clients.md)

On October 2, eleven CloudFormation stacks reached generations 0–10 in 637.835 s from seed creation to final ownership. Median stack creation was 22.514 s, while median creation to handoff was 47.601 s. The original continuation preflight created a disposable change set for a possible future generation. A baked-image attempt stranded a preview after one handoff. The corrected release removed that disposable preflight, and the complete run used a private image with the daemon, pinned dependencies and service already installed. Each boot supplied the current configuration and verified the installed release. Package installation and archive downloads had moved to the image build.

| October single-chain trial | Seed creation → generation 9 ownership | Mean ownership interval |
|---|---:|---:|
| Oct 2 CloudFormation, matched at generation 9 | 584.782 s | 61.803 s* |
| Fixed baked image, CloudFormation | 405.991 s | 39.481 s |
| Direct EC2, serialized retirement | 544.756 s | 56.391 s |
| Direct EC2, retirement overlapped with launch | 385.187 s | 38.777 s |
| One-second polling and batched instance checks | 343.007 s | 34.168 s |
| Successor-produced functional readiness | 310.247 s | 31.012 s |

*The Oct 2 mean covers the nine recorded intervals from 1→2 through 9→10. Subsequent means cover 0→1 through 8→9. The total column matches the endpoint. Each row represents a release trial, so subtracting rows measures the observed difference across all changes in those releases.* [October performance log](https://github.com/saraislet/cloud-glider/blob/main/docs/performance-log.md)

**Why direct EC2 initially lost.** CloudFormation let the next owner provision while its predecessor's stack deleted. The first EC2 implementation waited for confirmed termination before calling `RunInstances`. Across eight intervals with a predecessor to retire, ownership to next launch averaged 26.104 s. The first interval, with nobody to retire, took 1.533 s to launch. The sampled live peak fell from three to two. Allowing the next candidate to boot during retirement restored concurrency while keeping the current owner responsible until the older retirement was confirmed. The first direct-launch attempt also caught an incorrectly scoped instance-profile path. It launched only the seed and was excluded from the timing comparison.

**Why readiness changed.** The early design used 30-second heartbeats and 15-second polling. The benchmarked two-heartbeat protocol used five-second heartbeat spacing and two-second polls. Moving eligible checks to one-second polling and batching exact instance lookups reduced detection delay. The next release let the successor publish a fresh functional proof covering identity, controls, ownership and continuation, removing a fixed wait for a second heartbeat. Five-second heartbeats continued as telemetry. Inherited families later strengthened continuation again: a nonterminal predecessor requires durable evidence that its successors actually launched the required children before it retires. A successful permissions dry run could never establish that an instance had actually appeared. [Functional readiness](https://github.com/saraislet/cloud-glider/blob/main/docs/ec2-functional-readiness.md) · [Verified family propagation](https://github.com/saraislet/cloud-glider/pull/34)

## 3. Building images we could benchmark and reproduce

Packer produced an encrypted 2 GiB ARM64 Ubuntu Minimal target with the selected AWS kernel, the exact daemon archive, a pinned Python virtual environment and a systemd unit. Initramfs generation used builder scratch space. The builder removed obsolete kernels and headers before capturing the target. Each instance checked the archive and installed-file manifest at bootstrap and again immediately before daemon start. A pristine image carried neither generation state nor credentials. A profile-free cold smoke exercised the real guest and returned an explicit pass, checked free space and confirmed the daemon stayed disabled without a generation configuration.

Source revision, archive digest and S3 version, image and snapshot, numeric launch-template version and approved configuration tied a timing result to a runnable release. Updating an idle sandbox meant coordinating those pins across bootstrap and control, restoring the stream listener, then verifying the release. A cold smoke proved the image booted. A bounded propagation run proved that a successor could take ownership and its predecessor could retire. Keeping those tests separate mattered when an image passed boot smoke but later broke ordinary shutdown. [Minimal AMI](https://github.com/saraislet/cloud-glider/blob/main/docs/minimal-ami.md) · [Build and release procedure](https://github.com/saraislet/cloud-glider/blob/main/docs/ami-build.md)

## 4. Finding the time inside a roughly 30-second hop

The first evidence came from CloudFormation events, EC2 launch times and DynamoDB ownership writes. Observer later retained DynamoDB Streams records in SQLite, letting us use the source ownership timestamp even if a browser connected late. One Observer run took 311.303 s for ten ownership-to-ownership intervals. Comparing that directly with 385.187 s for seed creation plus nine intervals would mix endpoints. On matching nine-hop boundaries the observed difference was 67.137 s.

The October combined-daemon runs D and E exposed a different problem. We could repeat the external timing, but internal journal spans disappeared with the terminated guests. Durable export added producer identity, sequence numbers, a digest, drop/error counts and completion receipts. Independent inventory supplied the expected instances, so an entirely missing producer could be detected. Sparse family milestones preserved branch progress without polling every node on the launch path. Run F retained **1,930 records and ten complete receipts** after termination. Mean ownership interval was 30.935 s versus 30.193 s in E, with overlapping ranges and a changed kernel. That was evidence of usable instrumentation. A one-pair smoke also measured roughly 0.263 s additional process CPU and 0.095 s of shutdown drain, too little evidence to assign a fixed overhead to future runs. [Durable timing rollout](https://github.com/saraislet/cloud-glider/blob/main/docs/durable-timing-rollout.md) · [Family milestones](https://github.com/saraislet/cloud-glider/pull/35)

Run F measured mean live child launch RPC at 1.282 s, conditional handoff at 0.132 s, and the median successor-readiness phase at 24.009 s. That distribution directed effort toward guest startup. The Python experiment selected the backend before importing legacy modules and overlapped two independent reads: exact self-instance lookup and template/image validation. Both had to finish before identity validation. The two-node trial observed 165 and 248 ms of read overlap. The successor's runtime imports took 353 ms and SDK initialization 258 ms. Those operations were real and measurable, but too small to explain the whole hop. [Read-overlap experiment](https://github.com/saraislet/cloud-glider/blob/main/docs/read-overlap-experiment.md)

A separate boot-order candidate moved the start hook into cloud-init's network stage and revised the baked unit. A native probe started before an intentionally delayed final stage on both the root and inherited-child paths. In the live pair, successor launch to Python entry fell from 28.886 to 23.945 s, while its uptime at Python entry was essentially unchanged, 11.55 versus 11.62 s. The earlier hook worked as designed. Those two boots could not assign the wall-time difference to that hook. A ten-node follow-up initially failed closed because bootstrap omitted the approved live-capacity field. After correcting the controller, all nine handoffs completed, averaging 26.778 s between accepted owners, with 3,545 validated records. [Candidate comparison](https://github.com/saraislet/cloud-glider/blob/main/docs/boot-candidate-comparison.md) · [Ten-generation follow-up](https://github.com/saraislet/cloud-glider/blob/main/docs/ten-generation-early-boot-run.md)

**Bootstrap had its own clock.** We timed stream delivery, Lambda entry, SDK imports, client setup, validation and seed submission independently. The handler reused clients in a warm environment, deferred scheduler construction and reused approved image metadata within a single invocation. A warm START measured 2.428 s inside the handler and 0.333 s for the CloudFormation CreateStack call. Later the root joined the successors on direct EC2 provisioning, while CloudFormation continued managing persistent infrastructure. Cycle 30 exercised direct root launch and cleanup at depth zero. It established functionality without measuring chain acceleration. [Bootstrap receipt](https://github.com/saraislet/cloud-glider/blob/main/docs/bootstrap-performance-receipt.md) · [Direct-root smoke](https://github.com/saraislet/cloud-glider/blob/main/docs/direct-ec2-bootstrap.md)

## 5. November 30: from EC2 launch to daemon entry

Cycle 33 added kernel source timestamps, systemd unit activation and execution, cloud-init's own stage times, and a consistent root entry marker. This corrected cycle 32's use of journal receipt time for kernel events and a mislabeled cloud-init clock. Cycle 33 completed nine handoffs, retained 4,554 timing records and ten receipts, and took 286.499 s from root submission to final acceptance. The post-cleanup “cycle 34 READY” identified the next request. The Python benchmark in the next section was a separate run.

| Cycle 33 observation | Median | Interpretation |
|---|---:|---|
| EC2 LaunchTime → inferred guest boot | 12.327 s | Residual across clocks, range 8.331–20.335 s |
| Guest boot → systemd userspace | 2.257 s | Kernel/early userspace boundary |
| systemd userspace → user-data entry | 6.860 s | Includes work before the application hook |
| cloud-init-local service execution | 3.298 s | Part of the guest interval above |
| Network wait-online activation / main-process execution | 1.542 s / 0.006 s | Activation includes dependency waits |
| User-data entry → daemon entry | 2.820 s | Guest initialization after the hook |
| Daemon entry → readiness publication | 2.168 s | Application startup and readiness |
| Child launch submission → accepted handoff | 25.050 s | Measured on the predecessor |

The slowest root reached daemon entry at 35.925 s, including about 20.335 s before inferred guest boot. A different node spent 11.806 s between systemd userspace and user data. The data gave us two distinct places to investigate. It supplied no independent clock-error bound or separate firmware, bootloader and initrd durations. Nor did the wait-online activation time establish DHCP latency. Nested service spans and independently computed medians cannot be added into a critical path. [November 30 trial and instrumentation](https://github.com/saraislet/cloud-glider/pull/45)

## 6. Removing Python from the generation image

The first prototype separated the verifier from AWS client initialization. The pinned Python verifier made no SDK or IMDS calls, so its faithful Go counterpart used the standard library. A separate DynamoDB probe measured modular SDK costs. Across 76 paired fixture scenarios the verifier preserved the tested decisions. With fresh processes and warm filesystem caches, median host time at the user-data boundary fell from 46.47 ms to 5.63 ms, while the emitted verification span fell only from 1.41 ms to 1.23 ms. Those distinct endpoints help explain why a faster local process and slower live artifact checks could both be observed.

The live experiment went further. The Ubuntu candidate built two static ARM64 executables with a pinned Go toolchain and modules, CGO disabled, source revision embedded and binary hashes recorded. One executable handled bootstrap, verification and failed-boot export. The other implemented the inherited EC2 family daemon. Versioned JSON user data, systemd-networkd and systemd-resolved replaced the Python/cloud-init boot path. Python, boto3, cloud-init and netplan came off the target. The bootstrap Lambda still used Python. Native ARM smoke checked execution and provenance before the chain test. [Native runtime design](https://github.com/saraislet/cloud-glider/blob/cd72d03350b907a9c212c1cbf98a13a110f702cc/docs/go-daemon.md) · [Go image and trial](https://github.com/saraislet/cloud-glider/pull/51)

| Ubuntu benchmark | Cycle 34 Python | Cycle 36 Go | Cycle 37 Go, same image |
|---|---:|---:|---:|
| Guest boot → daemon entry | 13.100 s | 7.335 s | 6.915 s |
| User-data entry → daemon entry | 3.395 s | 0.275 s | 0.295 s |
| Daemon entry → readiness | 2.202 s | 0.470 s | 0.427 s |
| Child submission → readiness | 29.029 s | 21.514 s | 18.898 s |
| Child submission → accepted handoff | 29.922 s | 22.600 s | 20.187 s |
| Child launch API call | 1.170 s | 1.153 s | 1.130 s |
| Image verification at bootstrap | 0.0162 s | 0.0907 s | 0.0846 s |
| Image verification before service start | 0.0051 s | 0.0373 s | 0.0361 s |
| **Root submission → final acceptance, elapsed** | **305.155 s** | **248.592 s** | **232.635 s** |

Stage rows are medians across ten nodes or nine children. Cycle 37 saved 72.520 s (23.8%) against Python and ran 15.957 s faster than cycle 36 on the same Go image. The child launch RPC changed by only 0.040 s between cycles 34 and 37. The larger changes occurred before daemon entry and between entry and readiness. Language, init, kernel/image contents, SDK construction and telemetry all changed together. The two verifiers actually took longer with Go: they hashed a different archive and native executables. Separating bytes hashed, file reads, cold-cache behavior and digest computation would resolve that regression more directly than a language microbenchmark.

Operator-perceived latency told a different story. In cycle 36 the START record took 53.706 s to reach its handler after the stream listener was restored. Cycle 37 left the listener enabled and saw 0.482 s to handler entry, followed by 8.27 s of imports and initial client setup in the first Lambda invocation. START through final acceptance was approximately 307.647 s for Python, 304.717 s for the first Go run, and 243.806 s for its repeat. The root-submission metric isolates the propagation portion more closely. All three runs validated ten timing receipts. [Published cycles 34, 36 and 37](https://github.com/saraislet/cloud-glider/blob/cd72d03350b907a9c212c1cbf98a13a110f702cc/docs/performance-log.md#cycle-37--go-ami-rerun-with-the-stream-listener-already-enabled)

## 7. Following the cost of boot through three distributions

The next comparison held ARM64 instance type, subnet, AZ, encrypted gp3 performance (3,000 IOPS, 125 MiB/s), IMDSv2 and chain depth fixed. Custom AL2023 Minimal was assembled from a digest-pinned AWS OCI base plus official kernel and boot packages. Alpine used an upstream disk, a 1 GiB root, Tiny Cloud, OpenRC and BusyBox. Ubuntu and AL2023 used 2 GiB roots. The Go candidates shared a rebuilt archive that checked the approved root size. The trials compare whole images, including their distinct snapshots.

| Image and experiment | Cycle | Boot → daemon entry | Child submission → ready | Child submission → accepted |
|---|---:|---:|---:|---:|
| Fresh Go Ubuntu reference | 38 | 6.30 s | 20.39 s | — |
| Custom Go AL2023 Minimal | 39 | 6.99 s | 15.70 s | 16.59 s |
| Upstream Alpine startup profile | 40 | 30.26 s | 46.96 s | 47.89 s |
| Alpine GRUB and Chrony changes | 41 | 17.98 s | 24.20 s | 25.29 s |
| Alpine BusyBox DHCP | 42 | 13.10 s | 19.29 s | 20.23 s |
| Alpine fixed Nitro drivers, corrected shutdown | 45 | 13.07 s | 18.98 s | 20.20 s |
| Alpine one-read EBS alias and bounded startup reads | 48 | 3.68 s | 9.40 s | 10.83 s |

Medians; dash indicates the comparison summary did not report that cell. The original Alpine image spent roughly 30 s before the Glider hook started. Across the three initial images, median entry-to-ready was already under half a second. That pointed directly at OS startup.

- **Bootloader, clock and network.** Alpine had a ten-second GRUB countdown and blocked OpenRC while Chrony tried public NTP. We booted the default entry immediately, used the local Amazon Time Sync Service and let synchronization proceed in the background. Root expansion moved to build time. The next variant kept lease renewal and bounded initial acquisition with BusyBox DHCP. Median networking-service time fell from 6.22 to 1.62 s. OpenRC uptime markers then located 9.88 s in early userspace.
- **Drivers, including the ones needed to stop.** Native cycle 43/45 measurements showed explicit Nitro drivers reduced driver scanning from 0.095 to 0.01 s. Device registration still took about 9.36 s. The first fixed list also broke ordinary shutdown in cycle 44: a predecessor spent over four minutes shutting down. ARM64 EFI tests and native probes traced the missing power-button path through PL061, button and evdev. With PL061 restored, an isolated ordinary deletion took 32.49 s versus 259.43 s without it. The fixed list by itself moved median handoff only from 20.12 to 20.20 s.
- **The device-name lookup.** Alpine's persistent-storage hook retried an EBS compatibility alias 30 times, sleeping 100 ms per attempt. One disk and two partitions produced 90 sleeps in a fixture. Reading once per device preserved recognized aliases and the root UUID link. Native smoke moved from 9.39 to 0.09 s in the device manager, and the full trial measured 9.36 to 0.10 s. Provisioned EBS performance stayed fixed.
- **The failures that a median would hide.** Cycles 46 and 47 each made three handoffs. EC2 launched generation 4, but neither fourth child produced a startup stream or performed an observed authenticated EC2 call. The next image bounded retries for transient metadata, identity and initial self-description reads while retaining permanent-error checks. Cycle 48 completed all nine handoffs with zero retry events. The failure location was narrowed; the root cause remains open.
- **AL2023's tail.** Two of nine accepted handoffs exceeded 25 s. One had a late systemd sysinit target (12.29 s versus a run median of 3.33 s). Another had a 15.36 s gap from network-online to the successful bootstrap process, consistent with its 15-second restart delay. The first attempt's exit status was missing. These warrant different traces before changing the image.
## 8. When faster startup exposed retirement as the constraint

Cycle 48's nine handoffs all landed between 9.77 and 12.72 s. Yet from root readiness to generation 9 acceptance it took **292.74 s**, versus **282.04 s** for cycle 45. Both recorded waits for an older parent in generations 2–8. With a three-live ceiling, a faster child could arrive earlier at a full set of occupied slots. In cycle 48 the median from accepting a successor to requesting self-termination was 27.97 s (eight predecessors). The median from request to observed termination was another 34.49 s (seven). These were separate opportunities.

For the supervised single-successor experiment we decoupled chain depth from the live limit. The unlimited-launch setting still enforced depth. The combined image let an owner retire once EC2 positively identified its own exact parent as shutting down or terminated, with durable retirement intent and matching lineage. The owner still needed an accepted, ready successor with actual continuation evidence and fresh stop/hold checks. Physical termination still required a separate receipt. Finite-capacity and binary paths kept their physical-parent gate.

| Sandbox single-successor experiment | Cycle 50, older Alpine and ordered retirement | Cycle 51, faster Alpine and overlapping retirement | Cycle 52, same recipe plus skip-OS termination |
|---|---:|---:|---:|
| Median launch submission → accepted handoff | 21.59 s | 11.59 s | 11.24 s |
| Median termination request → confirmed termination | 34.88 s | 35.45 s | 14.29 s |
| Root ready → generation 9 accepted | 197.41 s | 106.27 s | 105.60 s |
| Peak observed live instances | 6 | 6 | 4 |

The cycle 50/51 termination comparison used five matched predecessors because the control stopped after leaf acceptance. Among six matched predecessors, acceptance to self-termination request fell from **43.72 to 3.37 s**. The combined release both booted faster and submitted retirement earlier. EC2 still took roughly 35 s after receiving the request. Peak simultaneously shutting down went from one to four.

A separate disposable experiment paired four ordinary terminations with four skip-OS terminations from equivalent readiness markers on the same image. Skipping guest shutdown reached confirmed termination faster in every pair, saving a median paired **14.21 s**. Cycle 52 then applied it only to the eligible ephemeral predecessors. All nine requests were confirmed without force, the leaf received ordinary cleanup, and all ten disks and interfaces were verified gone. The chain improved by less than one second over cycle 51, while median launch-to-termination lifetime dropped from 63.45 to 40.84 s. Once shutdown was off the launch path, its main benefit was releasing occupied resources sooner. ENI disappearance had long outliers even in the paired tests, so physical cleanup still needed readback.

## 9. What the trials established, and what remains open

**Single-chain latency and fleet throughput are different engineering problems.** A ten-node chain exposed serial waits clearly. Binary fan-out adds bursty launch demand, vCPU occupancy, regional API limits and cleanup at scale. Run 54 produced a definitive EC2 vCPU-quota rejection. That is a capacity result, distinct from request throttling or guest latency. The follow-up recorded definitive launch rejections against the run, node and client token so a rejected branch could stop and cleanup could reconcile it. It would take matched fan-out trials to quantify the throughput effect of earlier resource release. [Quota bookkeeping](https://github.com/saraislet/cloud-glider/pull/58)

**The outstanding Linux comparison needs repeats.** Interleave matched AL2023 and Alpine chains with fixed image pins, storage settings, subnet, listener state, concurrency and retirement policy. Retain first-attempt bootstrap exits and serial or early-guest evidence even when the daemon never starts. Report accepted handoffs, failed launches, total chain time, lifetime and verified cleanup separately. Nine dependent hops from one chain give a useful range and count above 25 s, but little basis for a tail percentile. The AL2023 outliers and the Alpine generation-4 stalls remain worthwhile precisely because the successful samples cannot explain them.

## 10. December 6–7: x86 Alpine and a working Go unikernel

**The t2.nano comparison ran.** Cycle 56 ran the x86 Alpine candidate with BIOS/EXTLINUX and Xen disk and network support. The reference was Alpine on ARM t4g.micro, cycle 49, using the three-live configuration. Mean boot-to-ready improved from **13.65 to 10.84 s** on T2, although mean child submission-to-readiness grew from **19.38 to 27.18 s**. Mean successive ownership interval was **35.69 versus 33.73 s**, and root ready to final acceptance was **306.28 versus 297.66 s**. T2 booted the guest faster in this pair while taking longer to deliver a ready child from EC2 submission. These two runs changed architecture, virtualization, image and instance resources together.

**The AL2023 retry candidate also reached EC2.** Both the single-read control and five-second bounded IMDSv2 retry candidate passed native smoke. Isolated skip-OS probes reached confirmed termination in 10.50 and 9.12 s respectively (one instance per arm). The first propagation request was rejected for an unsupported live-cap setting. Cycle 58 then ran the candidate through one successor, observed the leaf about 62.8 s after START, confirmed predecessor retirement and verified cleanup. This qualifies the candidate for a longer experiment. One handoff supplies no successive ownership interval, and START-to-leaf includes controller delivery. The cycle 39 slow paths still lack a matched control/candidate chain comparison.

**Nanos advanced from a design question to a live propagation benchmark.** We built a bootable ARM64 disk with the Go daemon, Nanos kernel and UEFI loader. A role-free smoke exercised IMDSv2 and verified TLS to DynamoDB. A QEMU replay reproduced an early receipt-encoding panic. On the real guest, the native entry point read inherited configuration, verified the archive and executable and entered the daemon in-process. That removed Linux service ordering and Alpine device discovery. We carried forward the depth-nine unlimited-admission sandbox profile, actual continuation checks, stop/hold gates and verified retirement.

Cycle 59 completed nine handoffs. Against historical Alpine cycle 52, median child submission-to-acceptance fell **11.24 → 7.32 s**, median predecessor lifetime **40.84 → 37.96 s**, and root ready to final acceptance **105.60 → 75.49 s**. Its START spent another **71.43 s** reaching Lambda, outside the timed chain. Six of ten guests retried early metadata reads. That made identity acquisition an attractive target for the next controlled experiment.

**Failures changed what we measured.** Cycle 60 stopped after eight handoffs with an identity-mismatch hold. A continuation timestamp appeared a second ahead of the reporting host. The recorded error covered several predicates, so the exact failing check remains unknown. Cycle 61 completed after cross-host time was removed from the continuation decision, but one timing stream was missing. Cycle 63 delivered ten markers with one declared drop. We tightened exporter draining and added kernel boot-clock timestamps for platform entry, ENA readiness and IPv4 assignment, plus token-request start, outcome and retry delay. This let us place every recorded connection reset after IPv4 assignment and every network-unreachable attempt before it.

**Seven matched pairs tested a comparatively small knob.** Two otherwise matched Nanos builds capped IMDS retries at 100 or 250 ms within a 15-second deadline. Cycles 65–78 supplied 70 boots and 63 handoffs per arm. The 100 ms arm's boot-to-entry p95 was 6.66 s versus 7.57 s. Its pair-resampled difference had a 95% interval of −4.90 to +1.30 s. It generated 1,070 token requests versus 561. Median root-ready-to-final-acceptance was 83.56 versus 84.69 s. The larger cap offered a clear reduction in requests with unresolved latency tradeoffs. A more aggressive cap was a weak candidate for further optimization. Startup traces, on the other hand, made missing early-network evidence observable.

The planned twelve pairs stopped during pair eight. Run 80 completed its chain in 71.92 s and retained ten timing receipts, then hit a DynamoDB transaction conflict during cleanup. Conditional recovery verified the ten instances, disks and interfaces. It stays outside the seven clean pairs. The follow-up added a fenced cleanup-conflict retry. Cycle 81 completed nine handoffs, all nine predecessor retirements and verified cleanup; root readiness to final acceptance was 78.09 s. A clean follow-up run confirms the normal path, while reproducing the conflict is a separate recovery test.

## 11. Which changes earned their effort?

Effort here is a qualitative judgment about the implementation, investigation and native qualification visible in the trial history. No person-hours were recorded. The means below are recalculated from the retained per-generation events. “Ownership interval” runs from one predecessor's accepted-handoff timestamp to the next, across generations 1 through 9 (eight adjacent intervals). This excludes the root, whose ready event has a different meaning. “Boot → ready” uses each instance's guest uptime at daemon entry plus that same producer's entry-to-functional-readiness interval, averaged across all ten instances including the seed. It excludes platform time before the guest boot clock starts. Cross-host acceptance timestamps have no independent skew bound. For the paired Nanos arms the means pool 56 successive intervals and 70 boots each.

| Trial | Mean ownership interval | Mean boot → ready |
|---|---:|---:|
| Ubuntu Python 34 / Go 37 | 29.36 / 21.84 s | 15.44 / 7.93 s |
| Go AL2023 39 | 20.25 s | 10.60 s |
| Alpine 40 / GRUB and Chrony 41 / DHCP 42 | 48.56 / 37.09 / 35.56 s | 30.54 / 18.44 / 13.51 s |
| Driver control 43 / fixed drivers 45 / one-read 48 | 37.15 / 32.60 / 35.15 s | 13.40 / 13.37 / 4.01 s |
| Alpine live cap 49 / unlimited 50 / combined retirement 51 / skip-OS 52 | 35.69 / 21.65 / 11.83 / 11.75 s | 13.65 / 13.55 / 4.43 / 4.24 s |
| Alpine t2.nano 56 | 33.73 s | 10.84 s |
| Nanos first chain 59 | 8.66 s | 2.90 s |
| Nanos 100 ms / 250 ms retry arms, cycles 65–78 | 9.59 / 9.95 s | 3.41 / 3.53 s |

- **Low implementation effort, high reward.** Removing the GRUB countdown and blocking time check saved 12.10 s of mean guest boot-to-ready across the Alpine release pair. Replacing the EBS alias retry loop saved 9.36 s on the same metric. Tracing that loop and qualifying the faster boot took much more work than the patch. The three-live to unlimited configuration switch also paid off for single-chain cadence once the admission and cleanup support existed. Its cost was a larger peak live footprint.
- **High effort, high reward.** The Python-free image improved both clocks. The retirement protocol improved end-to-end cadence. Nanos qualified an entirely different boot environment and brought the repeated mean ownership interval below ten seconds. Its incremental benefit should be judged against the optimized Alpine rollout, and Linux-versus-Nanos replication remains open.
- **High effort, low startup reward.** Explicit driver selection saved roughly 0.03 s of mean boot-to-ready while creating a shutdown regression that required QEMU and native hardware diagnosis. The much larger difference between cycles 43 and 45 in whole-chain cadence cannot be assigned to driver scanning. Shortening the Nanos retry cap likewise yielded only 0.12 s difference in mean boot-to-ready after substantial measurement work. The paired test established the request-volume tradeoff.
- **Reward depends on the objective.** Skip-OS termination barely changed cadence once retirements overlapped, but cut median request-to-confirmed-termination by 21.16 s. That is meaningful for occupied capacity. Verification at both boot boundaries cost more on the Go image, yet the whole Ubuntu guest was faster and integrity checks stayed in place.

The most reusable result is the choice of endpoints. Time when the parent submits a launch, when the child can safely accept work, when the parent may retire, and when the platform actually releases the resources. Keeping those events separate explained both apparent contradictions in the project: direct EC2 initially made propagation slower, and a nine-second boot improvement initially made the full chain no faster.
