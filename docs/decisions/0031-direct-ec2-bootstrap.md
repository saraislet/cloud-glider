# 0031: Bootstrap and clean up the root through EC2

Accepted by Anna Sarai. This supersedes decision 0019's retained CloudFormation
seed for EC2 cycles. CloudFormation continues to manage persistent infrastructure.
The bootstrap Lambda has no CloudFormation client, generation-stack permissions,
service-role dependency or generation-template URL setting.

CONTROL remains the approval record for the AMI, numeric launch-template version,
digest and artifact identity. BOOTSTRAP references its release revision and pins
inherited cycle configuration before launch. The Lambda checks the approved AMI,
artifacts, exact numeric launch-template data and deployed allow-list, then issues
RunInstances for exactly one root. It preserves the verified template's executable
startup and replaces only its JSON with the inherited configuration.

A conditional CREATING claim and durable LOCK/PROVISIONING marker fence duplicate
submissions and cleanup. The marker includes a deterministic EC2 client token.
A retry never reissues RunInstances: it discovers the exact client token, validates
instance identity and tags, repairs inventory and acknowledges submission. Missing,
multiple or conflicting results require operator inspection. AWS acceptance can
race a subsequent stop or hold; the durable marker remains until bookkeeping is
complete. A hold does not revoke an accepted EC2 request.

The Lambda records GEN#r RESOURCE#instance-id (or GEN#000000 for noninherited EC2)
and BOOTSTRAP.instance_id, creates the root status alarm, and releases the marker.
Cleanup validates every instance against exact inventory, cycle and numeric launch
pins before terminating it. It waits for termination and residual-resource checks,
removes status alarms and obsolete records, then advances the cycle conditionally.
Active legacy stack-owned cycles require external operator cleanup and offline
migration. The Lambda cannot adopt or delete their stacks.

IAM and the bootstrap boundary allow only the approved image, template, network,
t4g.micro, IMDSv2, generation-zero launch tags, and passing the daemon role to EC2.
Tagging existing resources and changing launch templates remain unavailable. IAM
pins resource identity; the Lambda verifies the numeric version and full digest.

The existing image's inherited startup supports this change; changing Lambda code,
permissions and release tooling alone does not require an AMI rebuild. Changes to
the software baked into the image still require the normal build/smoke/release gate.
