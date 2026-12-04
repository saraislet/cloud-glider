package runtime

import (
	"context"
	"fmt"
	"sort"
	"sync"
	"time"
)

type Gateway struct {
	C                               *Config
	AWS                             Caller
	Context                         context.Context
	InstanceID, AccountID, Region   string
	Template                        M
	Emit                            func(string, M)
	Now                             func() time.Time
	mu                              sync.Mutex
	FirstReady                      int64
	ReadinessTimed, ParentConfirmed bool
	Submissions                     map[string]bool
}

func (g *Gateway) call(service, operation string, p M) M {
	r, e := timedCall(g.Context, g.AWS, service, operation, p, g.Emit)
	if e != nil {
		panic(&Transient{e})
	}
	return r
}
func (g *Gateway) allow(service, operation string, p M) M {
	r, e := timedCall(g.Context, g.AWS, service, operation, p, g.Emit)
	if e == nil {
		return r
	}
	code := errorCode(e)
	if code == "TransportError" {
		panic(&Transient{e})
	}
	return M{"_code": code}
}
func (g *Gateway) stateTable() string { return g.C.S("state_table_name") }
func (g *Gateway) table() string      { return g.C.S("generation_table_name") }
func (g *Gateway) selfPath() string   { return g.C.S("node_path") }
func (g *Gateway) id() string         { return g.C.S("request_id") }
func (g *Gateway) get(table string, key M) M {
	return obj(g.call("dynamodb", "get_item", M{"TableName": table, "Key": key})["Item"])
}
func (g *Gateway) node(path, sk string) M { return g.get(g.table(), nodeKey(path, sk)) }
func (g *Gateway) cycleCheck(final, bookkeeping bool) M {
	values := M{":id": g.id(), ":no": false, ":idle": "IDLE", ":complete": "COMPLETE", ":config": g.C.SHA}
	expr := "request_id = :id AND cleanup_requested = :no AND cleanup_status IN (:idle, :complete)"
	if final {
		expr += " AND propagation_enabled = :yes"
		values[":yes"] = true
	}
	if bookkeeping {
		expr = "request_id = :id AND cleanup_status IN (:idle, :complete, :quiescing)"
		values = M{":id": g.id(), ":idle": "IDLE", ":complete": "COMPLETE", ":quiescing": "QUIESCING", ":config": g.C.SHA}
	}
	expr += " AND cycle_configuration_sha256 = :config"
	return condition(g.stateTable(), M{"PK": "BOOTSTRAP", "SK": "REQUEST"}, expr, nil, values)
}
func (g *Gateway) noStop(path string) M {
	return condition(g.table(), nodeKey(path, "STOP"), "attribute_not_exists(PK)", nil, nil)
}
func (g *Gateway) transact(operations []M, final, bookkeeping bool) {
	gates := []M{g.cycleCheck(final, bookkeeping)}
	if final {
		gates = append(gates, g.noStop(g.selfPath()), condition(g.stateTable(), M{"PK": "HOLD", "SK": "ACTIVE"}, "attribute_not_exists(PK)", nil, nil), condition(g.stateTable(), M{"PK": "CONTROL", "SK": "GLOBAL"}, "stop_requested = :no AND cleanup_requested = :no", nil, M{":no": false}))
	}
	items := []any{}
	for _, op := range append(gates, operations...) {
		items = append(items, op)
	}
	g.call("dynamodb", "transact_write_items", M{"TransactItems": items})
}
func (g *Gateway) PollStopped() bool {
	items := []any{}
	for _, pair := range [][2]string{{"CONTROL", "GLOBAL"}, {"HOLD", "ACTIVE"}, {"BOOTSTRAP", "REQUEST"}} {
		items = append(items, M{"Get": M{"TableName": g.stateTable(), "Key": M{"PK": pair[0], "SK": pair[1]}}})
	}
	paths := []string{g.selfPath()}
	if g.selfPath() != "r" {
		paths = append(paths, g.selfPath()[:len(g.selfPath())-1])
	}
	for _, path := range paths {
		items = append(items, M{"Get": M{"TableName": g.table(), "Key": nodeKey(path, "STOP")}})
	}
	r := list(g.call("dynamodb", "transact_get_items", M{"TransactItems": items})["Responses"])
	if len(r) != len(items) {
		retry("incomplete asynchronous controls")
	}
	control, hold, cycle := obj(obj(r[0])["Item"]), obj(obj(r[1])["Item"]), obj(obj(r[2])["Item"])
	if control["audit_table_name"] != g.C.Audit() || len(hold) > 0 || cycle["request_id"] != g.id() || cycle["cycle_configuration_sha256"] != g.C.SHA || cycle["propagation_enabled"] != true || cycle["cleanup_requested"] != false || control["stop_requested"] != false || control["cleanup_requested"] != false {
		return true
	}
	for _, x := range r[3:] {
		if obj(obj(x)["Item"])["request_id"] == g.id() {
			return true
		}
	}
	return false
}
func (g *Gateway) StopNode(path string) {
	g.transact([]M{put(g.table(), M{"PK": "GEN#" + path, "SK": "STOP", "request_id": g.id(), "configuration_sha256": g.C.SHA}, "attribute_not_exists(PK) OR request_id = :id", M{":id": g.id()})}, false, true)
}
func instance(raw M) M {
	r := clone(raw)
	tags := M{}
	for _, v := range list(raw["Tags"]) {
		t := obj(v)
		tags[text(t["Key"])] = t["Value"]
	}
	r["Tags"] = tags
	r["LaunchTemplate"] = M{"LaunchTemplateId": text(tags["aws:ec2launchtemplate:id"]), "Version": text(tags["aws:ec2launchtemplate:version"])}
	return r
}
func (g *Gateway) Describe(id string) M {
	r := g.call("ec2", "describe_instances", M{"InstanceIds": []string{id}})
	all := []M{}
	for _, reservation := range list(r["Reservations"]) {
		for _, i := range list(obj(reservation)["Instances"]) {
			all = append(all, obj(i))
		}
	}
	if len(all) != 1 || all[0]["InstanceId"] != id {
		retry("exact instance lookup incomplete")
	}
	return instance(all[0])
}
func (g *Gateway) VerifyTemplate() {
	s := g.C.Settings
	r := g.call("ec2", "describe_launch_template_versions", M{"LaunchTemplateId": s["launch_template_id"], "Versions": []string{text(s["launch_template_version"])}})
	versions := list(r["LaunchTemplateVersions"])
	require(len(versions) == 1, "LAUNCH_TEMPLATE_IDENTITY_MISMATCH", "exact numeric version missing")
	v := obj(versions[0])
	require(v["LaunchTemplateId"] == s["launch_template_id"] && fmt.Sprint(v["VersionNumber"]) == s["launch_template_version"], "LAUNCH_TEMPLATE_IDENTITY_MISMATCH", "numeric version differs")
	data := obj(v["LaunchTemplateData"])
	require(digest(data) == s["launch_template_sha256"], "LAUNCH_TEMPLATE_DIGEST_MISMATCH", "approved template differs")
	meta := obj(data["MetadataOptions"])
	networks, disks := list(data["NetworkInterfaces"]), list(data["BlockDeviceMappings"])
	require(len(networks) == 1 && len(disks) == 1, "LAUNCH_TEMPLATE_POLICY_MISMATCH", "network or disk count differs")
	network, disk := obj(networks[0]), obj(disks[0])
	ebs := obj(disk["Ebs"])
	profile := M{"Name": "cloud-glider-" + g.C.S("environment") + "-daemon"}
	require(data["InstanceType"] == "t4g.micro" && meta["HttpTokens"] == "required" && meta["HttpEndpoint"] == "enabled" && number(meta["HttpPutResponseHopLimit"]) == 1 && meta["InstanceMetadataTags"] == "enabled" && number(network["DeviceIndex"]) == 0 && network["AssociatePublicIpAddress"] == true && network["DeleteOnTermination"] == true && text(network["SubnetId"]) != "" && len(list(network["Groups"])) == 1 && equal(data["IamInstanceProfile"], profile) && disk["DeviceName"] == "/dev/sda1" && ebs["Encrypted"] == true && ebs["DeleteOnTermination"] == true && ebs["VolumeType"] == "gp3" && number(ebs["VolumeSize"]) == 2 && len(obj(data["InstanceMarketOptions"])) == 0 && data["DisableApiTermination"] != true && obj(data["Monitoring"])["Enabled"] != true, "LAUNCH_TEMPLATE_POLICY_MISMATCH", "template violates sandbox policy")
	images := list(g.call("ec2", "describe_images", M{"ImageIds": []string{text(data["ImageId"])}})["Images"])
	if len(images) != 1 {
		retry("approved AMI unavailable")
	}
	image := obj(images[0])
	if image["Architecture"] != "arm64" || image["State"] != "available" || image["RootDeviceType"] != "ebs" || image["RootDeviceName"] != disk["DeviceName"] {
		retry("approved AMI differs")
	}
	tags := M{}
	for _, t := range list(image["Tags"]) {
		m := obj(t)
		tags[text(m["Key"])] = m["Value"]
	}
	require(tags["project"] == "cloud-glider" && tags["purpose"] == "daemon-image" && tags["daemon-sha256"] == s["daemon_artifact_sha256"], "BAKED_IMAGE_IDENTITY_MISMATCH", "AMI does not contain approved daemon")
	g.Template = data
}
func (g *Gateway) VerifyInstance(i, spec M, retiring bool) {
	if g.Template == nil {
		retry("launch template not verified")
	}
	d := g.Template
	require(spec["generation"] == "000000" || i["ClientToken"] == spec["client_token"], "INSTANCE_SUBMISSION_MISMATCH", "instance differs from deterministic request")
	network := obj(list(d["NetworkInterfaces"])[0])
	meta := obj(i["MetadataOptions"])
	groups := []string{}
	for _, x := range list(i["SecurityGroups"]) {
		groups = append(groups, text(obj(x)["GroupId"]))
	}
	sort.Strings(groups)
	expectedGroups := stringsOf(network["Groups"])
	sort.Strings(expectedGroups)
	pairs := map[string][2]any{
		"launch_template": {i["LaunchTemplate"], M{"LaunchTemplateId": spec["launch_template_id"], "Version": spec["launch_template_version"]}},
		"image_id":        {i["ImageId"], d["ImageId"]}, "instance_type": {i["InstanceType"], "t4g.micro"}, "architecture": {i["Architecture"], "arm64"},
		"subnet_id": {i["SubnetId"], network["SubnetId"]}, "security_groups": {groups, expectedGroups},
		"instance_profile": {obj(i["IamInstanceProfile"])["Arn"], "arn:aws:iam::" + g.AccountID + ":instance-profile/cloud-glider/" + text(obj(d["IamInstanceProfile"])["Name"])},
		"http_tokens":      {meta["HttpTokens"], "required"}, "http_endpoint": {meta["HttpEndpoint"], "enabled"}, "metadata_hop_limit": {meta["HttpPutResponseHopLimit"], 1}, "metadata_tags": {meta["InstanceMetadataTags"], "enabled"},
	}
	for k, v := range obj(spec["tags"]) {
		pairs["tag:"+k] = [2]any{obj(i["Tags"])[k], v}
	}
	for name, pair := range pairs {
		detached := retiring && obj(i["State"])["Name"] == "shutting-down" && (name == "subnet_id" || name == "security_groups" || name == "instance_profile") && (pair[0] == nil || equal(pair[0], []string{}) || equal(pair[0], ""))
		require(equal(pair[0], pair[1]) || detached, "INSTANCE_IDENTITY_MISMATCH", "EC2 identity differs: "+name)
	}
}
func (g *Gateway) OwnSpec() M {
	return g.C.Spec(g.selfPath(), g.C.S("predecessor_instance_id"), g.C.S("handoff_token"))
}
func (g *Gateway) VerifySelf() {
	g.C.Validate()
	require(g.InstanceID == g.C.S("instance_id") && g.AccountID == g.C.Settings["approved_account_id"] && g.Region == g.C.Settings["approved_region"], "SELF_IDENTITY_MISMATCH", "IMDS identity differs")
	started := time.Now()
	g.VerifyTemplate()
	self := g.Describe(g.InstanceID)
	g.Emit("boot_timing", M{"phase": "self_validation_reads_serial", "outcome": "PASSED", "duration_seconds": time.Since(started).Seconds()})
	started = time.Now()
	g.VerifyInstance(self, g.OwnSpec(), false)
	g.Emit("boot_timing", M{"phase": "instance_identity_validation", "outcome": "PASSED", "duration_seconds": time.Since(started).Seconds()})
}
func (g *Gateway) Initialize() {
	n := g.node(g.selfPath(), "NODE")
	if len(n) > 0 {
		require(n["instance_id"] == g.InstanceID && n["configuration_sha256"] == g.C.SHA, "NODE_IDENTITY_CONFLICT", "node belongs to another identity")
		return
	}
	i := g.Describe(g.InstanceID)
	owner, status := "", "CANDIDATE"
	if g.selfPath() == "r" {
		owner = g.InstanceID
		status = "OWNER"
	}
	resource := M{"PK": "GEN#" + g.selfPath(), "SK": "RESOURCE#" + g.InstanceID, "request_id": g.id(), "instance_id": g.InstanceID, "client_token": text(i["ClientToken"]), "launch_template_id": g.C.S("launch_template_id"), "launch_template_version": g.C.S("launch_template_version")}
	n = M{"PK": "GEN#" + g.selfPath(), "SK": "NODE", "request_id": g.id(), "instance_id": g.InstanceID, "configuration_sha256": g.C.SHA, "started_at": g.Now().Unix(), "owner": owner, "status": status}
	g.transact([]M{put(g.table(), n, "attribute_not_exists(PK)", nil), put(g.table(), resource, "", nil)}, false, false)
}
func (g *Gateway) ownerCheck() M {
	return condition(g.table(), nodeKey(g.selfPath(), "NODE"), "#owner = :instance AND #status = :owner AND request_id = :id", M{"#owner": "owner", "#status": "status"}, M{":instance": g.InstanceID, ":owner": "OWNER", ":id": g.id()})
}
func (g *Gateway) exact(path, sk string, record M, fresh bool) M {
	names, values := M{}, M{}
	expressions := []string{}
	for i, k := range keys(record) {
		n, v := index("#r", i), index(":r", i)
		names[n] = k
		values[v] = record[k]
		expressions = append(expressions, n+" = "+v)
	}
	if fresh {
		values[":fresh"] = g.Now().Unix() - 15
		values[":now"] = g.Now().Unix()
		expressions = append(expressions, "ready_at BETWEEN :fresh AND :now")
	}
	expr := ""
	for _, x := range expressions {
		if expr != "" {
			expr += " AND "
		}
		expr += x
	}
	return condition(g.table(), nodeKey(path, sk), expr, names, values)
}
