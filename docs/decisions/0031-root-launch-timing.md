# 0031 — Common timing boundary for root and child launches

**Status** Proposed

Today the bootstrap Lambda submits a CloudFormation seed stack for generation
zero. Child launches use EC2 directly. The proposed change is to submit the
root through EC2 too, so request-submission timestamps have the same meaning.
The intended benefit is shorter root-to-leaf elapsed time. The nine-hop budget
starts at root readiness and therefore excludes root provisioning.

Evaluate the proposed timing boundary using matched isolated cold boots of the
same AMI. Record the launch mechanism with each measurement so historical
seed-stack timings remain interpretable. Compare submission to root readiness
and retain sample counts. A speedup remains unmeasured.

Before adoption, review how the replacement preserves single-root ownership,
recovery after an ambiguous submission, and exact resource cleanup. The
shared-AMI release record in decision 0030 is independent of this choice.
