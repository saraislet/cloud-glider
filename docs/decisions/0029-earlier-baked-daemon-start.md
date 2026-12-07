# Earlier baked EC2 daemon start

Status: proposed; locally tested, awaiting isolated cold-boot validation.

The baked EC2 Launch Template currently configures and starts the daemon from
cloud-init final-stage shell user data. Move that small script to a cloud boothook,
which runs in the network stage before cloud-init modules. Apply the same early header, atomic config publication and nonblocking start to
`inherited.user_data`, because family successors override Launch Template user
data. Inherited seeds also override it in `cfn/ec2-seed.yaml`; publish the same hook changes in that approved seed template. Keep the CloudFormation S3/download path in its existing final stage.

Publish bootstrap.json with an atomic rename and retain both image-verification
contexts. Queue `systemctl start --no-block` only after successful verification.
Keep the unit disabled: the hook runs on every boot and is responsible for each
start request. Repeated starts of an active unit do not restart it. The unit waits
for `network-online.target` and Ubuntu 24.04's `cloud-init.service` (network stage),
so configuration cannot race startup and cloud-init does not wait on a service
ordered after itself. No cloud-config/cloud-final dependency is added.

This can avoid waiting for config/final modules; it cannot avoid firmware, kernel,
local cloud-init, networking, or the rest of the network stage. A dedicated IMDS
configuration fetcher would duplicate cloud-init parsing and identity work without
a measured reason, so it is not introduced. The runtime still verifies IMDSv2,
launch identity, inherited configuration, fresh control, health and ownership.
No lifecycle, IAM, retirement, or resource-admission gate changes.

The historical roughly 24-second launch-to-Python gap is not an attribution to
cloud-init final. No speedup is measured locally. Approval requires an immutable
AMI with the revised unit and a matching immutable Launch Template; the unchanged
AMI is insufficient. Roll back the image and template together through the
approved operator release path while propagation is disabled and provisioning idle.

See [boot optimization validation](../boot-optimization-validation.md).
