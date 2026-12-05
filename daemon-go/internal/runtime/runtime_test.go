package runtime

import (
	"context"
	"encoding/json"
	"fmt"
	"github.com/aws/smithy-go"
	"os"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"
)

func fixture(t *testing.T) M {
	t.Helper()
	b, e := contracts.ReadFile("testdata/python-family-contract.json")
	if e != nil {
		t.Fatal(e)
	}
	m, e := decode(b)
	if e != nil {
		t.Fatal(e)
	}
	return obj(m["config"])
}
func copyMap(m M) M {
	r, e := decode(canonical(m))
	if e != nil {
		panic(e)
	}
	return r
}
func TestPythonContracts(t *testing.T) {
	if e := ContractSmoke(); e != nil {
		t.Fatal(e)
	}
}
func TestInvalidConfigurationFailsClosed(t *testing.T) {
	changes := []func(M){func(m M) { m["inherited_configuration"] = nil }, func(m M) { m["node_path"] = "r1" }, func(m M) { m["generation"] = "000001" }, func(m M) { m["launch_template_version"] = "$Latest" }, func(m M) { m["unknown"] = true }, func(m M) { obj(m["inherited_configuration"])["sha256"] = "wrong" }, func(m M) { obj(obj(m["inherited_configuration"])["settings"])["max_generation"] = 10 }, func(m M) { m["daemon_delivery_mode"] = "download" }}
	for i, change := range changes {
		t.Run(fmt.Sprint(i), func(t *testing.T) {
			m := fixture(t)
			change(m)
			if protocolError(func() { NewConfig(m) }) == nil {
				t.Fatal("accepted malformed configuration")
			}
		})
	}
}

type fixedControl struct{ stopped bool }

func (f *fixedControl) Tick() bool { return f.stopped }
func (f *fixedControl) Start()     {}
func (f *fixedControl) Stop()      { f.stopped = true }
func (f *fixedControl) Close()     {}

type world struct {
	mu                                  sync.Mutex
	config                              M
	template                            M
	records                             map[string]M
	instances                           map[string]M
	paths                               map[string]string
	now                                 time.Time
	launchCalls, peak                   int
	lost, throttle, rejectionWriteFails bool
	transactions                        [][]M
}

func (w *world) recordKey(table string, key M) string {
	return table + "/" + text(key["PK"]) + "/" + text(key["SK"])
}
func newWorld(t *testing.T, binary bool, depth int) *world {
	raw := fixture(t)
	settings := obj(obj(raw["inherited_configuration"])["settings"])
	settings["binary_fanout_enabled"] = binary
	settings["max_generation"] = depth
	template := M{"IamInstanceProfile": M{"Name": "cloud-glider-sandbox-daemon"}, "BlockDeviceMappings": []any{M{"DeviceName": "/dev/sda1", "Ebs": M{"Encrypted": true, "DeleteOnTermination": true, "VolumeSize": 2, "VolumeType": "gp3"}}}, "NetworkInterfaces": []any{M{"AssociatePublicIpAddress": true, "DeleteOnTermination": true, "DeviceIndex": 0, "Groups": []string{"sg-fixture"}, "SubnetId": "subnet-fixture"}}, "ImageId": "ami-fixture", "InstanceType": "t4g.micro", "MetadataOptions": M{"HttpTokens": "required", "HttpEndpoint": "enabled", "HttpPutResponseHopLimit": 1, "InstanceMetadataTags": "enabled"}}
	settings["launch_template_sha256"] = digest(template)
	envelope := obj(raw["inherited_configuration"])
	envelope["sha256"] = digest(settings)
	c := NewConfig(raw)
	w := &world{config: raw, template: template, records: map[string]M{}, instances: map[string]M{}, paths: map[string]string{}, now: time.Unix(100, 0)}
	w.records[w.recordKey(c.S("state_table_name"), M{"PK": "CONTROL", "SK": "GLOBAL"})] = M{"audit_table_name": c.Audit(), "stop_requested": false, "cleanup_requested": false}
	w.records[w.recordKey(c.S("state_table_name"), M{"PK": "BOOTSTRAP", "SK": "REQUEST"})] = M{"request_id": c.S("request_id"), "cycle_configuration_sha256": c.SHA, "propagation_enabled": true, "cleanup_requested": false, "cleanup_status": "COMPLETE"}
	spec := c.Spec("r", "NONE", c.S("handoff_token"))
	w.addInstance(c.S("instance_id"), spec, "root-client-token")
	return w
}
func (w *world) addInstance(id string, spec M, token string) {
	tags := []any{}
	for _, k := range keys(obj(spec["tags"])) {
		tags = append(tags, M{"Key": k, "Value": obj(spec["tags"])[k]})
	}
	tags = append(tags, M{"Key": "aws:ec2launchtemplate:id", "Value": spec["launch_template_id"]}, M{"Key": "aws:ec2launchtemplate:version", "Value": spec["launch_template_version"]})
	w.instances[id] = M{"InstanceId": id, "ClientToken": token, "Tags": tags, "ImageId": "ami-fixture", "InstanceType": "t4g.micro", "Architecture": "arm64", "SubnetId": "subnet-fixture", "SecurityGroups": []any{M{"GroupId": "sg-fixture"}}, "IamInstanceProfile": M{"Arn": "arn:aws:iam::111122223333:instance-profile/cloud-glider/cloud-glider-sandbox-daemon"}, "MetadataOptions": copyMap(obj(w.template["MetadataOptions"])), "State": M{"Name": "running"}}
	w.paths[text(spec["node_path"])] = id
	live := 0
	for _, i := range w.instances {
		if obj(i["State"])["Name"] != "terminated" {
			live++
		}
	}
	w.peak = max(w.peak, live)
}
func (w *world) guard(q M, item M) bool {
	expr := text(q["ConditionExpression"])
	v := obj(q["ExpressionAttributeValues"])
	n := obj(q["ExpressionAttributeNames"])
	if expr == "" {
		return true
	}
	absent := len(item) == 0
	if expr == "attribute_not_exists(PK)" {
		return absent
	}
	if strings.HasPrefix(expr, "attribute_not_exists(PK) OR") {
		if absent {
			return true
		}
		if strings.Contains(expr, "attribute_not_exists(error_code)") {
			_, has := item["error_code"]
			return item["instance_id"] == v[":instance"] && !has
		}
		if item["request_id"] != v[":id"] {
			return false
		}
		return !strings.Contains(expr, "client_token") || item["client_token"] == v[":token"]
	}
	// Exact recorded snapshots protect every field, including the key and payload.
	for name, field := range n {
		if strings.HasPrefix(name, "#r") {
			if !equal(item[text(field)], v[":"+name[1:]]) {
				return false
			}
		}
	}
	if strings.Contains(expr, "ready_at BETWEEN") {
		x := number(item["ready_at"])
		if x < number(v[":fresh"]) || x > number(v[":now"]) {
			return false
		}
	}
	if strings.Contains(expr, "request_id = :id") && item["request_id"] != v[":id"] {
		return false
	}
	if strings.Contains(expr, "cycle_configuration_sha256 = :config") && item["cycle_configuration_sha256"] != v[":config"] {
		return false
	}
	if strings.Contains(expr, "cleanup_status IN") {
		if item["cleanup_status"] != "IDLE" && item["cleanup_status"] != "COMPLETE" && !(v[":quiescing"] == "QUIESCING" && item["cleanup_status"] == "QUIESCING") {
			return false
		}
	}
	if strings.Contains(expr, "cleanup_requested = :no") && item["cleanup_requested"] != false {
		return false
	}
	if strings.Contains(expr, "stop_requested = :no") && item["stop_requested"] != false {
		return false
	}
	if strings.Contains(expr, "propagation_enabled = :yes") && item["propagation_enabled"] != true {
		return false
	}
	if strings.Contains(expr, "#owner = :instance") && item["owner"] != v[":instance"] {
		return false
	}
	if strings.Contains(expr, "#owner = :empty") && item["owner"] != "" {
		return false
	}
	if strings.Contains(expr, "#status = :owner") && item["status"] != v[":owner"] {
		return false
	}
	if strings.Contains(expr, "#status IN") && item["status"] != v[":owner"] && item["status"] != v[":leaf"] {
		return false
	}
	if strings.Contains(expr, "configuration_sha256 = :config") && !strings.Contains(expr, "cycle_configuration") && item["configuration_sha256"] != v[":config"] {
		return false
	}
	if strings.Contains(expr, "#token = :token") && item["token"] != v[":token"] {
		return false
	}
	if strings.Contains(expr, "launch_rejected = :yes") && item["launch_rejected"] != true {
		return false
	}
	_, hasInstance := item["instance_id"]
	if strings.Contains(expr, "attribute_not_exists(instance_id)") && hasInstance {
		if !strings.Contains(expr, "OR instance_id = :instance") || item["instance_id"] != v[":instance"] {
			return false
		}
	}
	if strings.Contains(expr, "instance_id = :instance") && !strings.Contains(expr, "attribute_not_exists(instance_id) OR") && item["instance_id"] != v[":instance"] {
		return false
	}
	for _, field := range []string{"launch_template_id", "launch_template_version", "client_token"} {
		placeholder := map[string]string{"launch_template_id": ":lt", "launch_template_version": ":version", "client_token": ":token"}[field]
		if strings.Contains(expr, field+" = "+placeholder) && item[field] != v[placeholder] {
			return false
		}
	}
	return true
}
func splitAssignments(s string) []string {
	r := []string{}
	level, start := 0, 0
	for i, c := range s {
		if c == '(' {
			level++
		}
		if c == ')' {
			level--
		}
		if c == ',' && level == 0 {
			r = append(r, strings.TrimSpace(s[start:i]))
			start = i + 1
		}
	}
	return append(r, strings.TrimSpace(s[start:]))
}
func (w *world) Call(_ context.Context, service, operation string, p M) (M, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	switch service + "." + operation {
	case "dynamodb.get_item":
		return M{"Item": copyMap(w.records[w.recordKey(text(p["TableName"]), obj(p["Key"]))])}, nil
	case "dynamodb.transact_get_items":
		r := []any{}
		for _, v := range list(p["TransactItems"]) {
			q := obj(obj(v)["Get"])
			r = append(r, M{"Item": copyMap(w.records[w.recordKey(text(q["TableName"]), obj(q["Key"]))])})
		}
		return M{"Responses": r}, nil
	case "dynamodb.transact_write_items":
		ops := []M{}
		for _, v := range list(p["TransactItems"]) {
			op := obj(v)
			ops = append(ops, copyMap(op))
			for _, kind := range []string{"ConditionCheck", "Put", "Update"} {
				if q, ok := op[kind]; ok {
					m := obj(q)
					key := obj(m["Key"])
					if kind == "Put" {
						key = obj(m["Item"])
					}
					item := w.records[w.recordKey(text(m["TableName"]), key)]
					if !w.guard(m, item) {
						return nil, &smithy.GenericAPIError{Code: "TransactionCanceledException", Message: "conditional conflict"}
					}
				}
			}
		}
		w.transactions = append(w.transactions, ops)
		for _, op := range ops {
			if q, ok := op["Put"]; ok {
				m := obj(q)
				w.records[w.recordKey(text(m["TableName"]), obj(m["Item"]))] = copyMap(obj(m["Item"]))
			}
			if q, ok := op["Update"]; ok {
				m := obj(q)
				key := w.recordKey(text(m["TableName"]), obj(m["Key"]))
				item := copyMap(w.records[key])
				names, values := obj(m["ExpressionAttributeNames"]), obj(m["ExpressionAttributeValues"])
				expression := text(m["UpdateExpression"])
				if strings.HasPrefix(expression, "REMOVE ") {
					delete(item, strings.TrimPrefix(expression, "REMOVE "))
				} else {
					for _, assignment := range splitAssignments(strings.TrimPrefix(expression, "SET ")) {
						kv := strings.SplitN(assignment, "=", 2)
						field, rhs := strings.TrimSpace(kv[0]), strings.TrimSpace(kv[1])
						if strings.HasPrefix(field, "#") {
							field = text(names[field])
						}
						if strings.HasPrefix(rhs, "if_not_exists(") {
							if _, ok := item[field]; ok {
								continue
							}
							rhs = strings.TrimSuffix(strings.SplitN(rhs, ",", 2)[1], ")")
							rhs = strings.TrimSpace(rhs)
						}
						item[field] = values[rhs]
					}
				}
				w.records[key] = item
			}
		}
		return M{}, nil
	case "ec2.describe_launch_template_versions":
		return M{"LaunchTemplateVersions": []any{M{"LaunchTemplateId": w.config["launch_template_id"], "VersionNumber": number(json.Number(text(obj(obj(w.config["inherited_configuration"])["settings"])["launch_template_version"]))), "LaunchTemplateData": copyMap(w.template)}}}, nil
	case "ec2.describe_images":
		return M{"Images": []any{M{"Architecture": "arm64", "State": "available", "RootDeviceType": "ebs", "RootDeviceName": "/dev/sda1", "Tags": []any{M{"Key": "project", "Value": "cloud-glider"}, M{"Key": "purpose", "Value": "daemon-image"}, M{"Key": "daemon-sha256", "Value": w.config["daemon_artifact_sha256"]}}}}}, nil
	case "ec2.describe_instances":
		found := []any{}
		ids := stringsOf(p["InstanceIds"])
		if len(ids) > 0 {
			for _, id := range ids {
				if i := w.instances[id]; i != nil {
					found = append(found, copyMap(i))
				}
			}
		} else {
			filters := list(p["Filters"])
			for _, i := range w.instances {
				if len(filters) == 1 && i["ClientToken"] == list(obj(filters[0])["Values"])[0] {
					found = append(found, copyMap(i))
				}
			}
		}
		return M{"Reservations": []any{M{"Instances": found}}}, nil
	case "ec2.run_instances":
		w.launchCalls++
		if w.throttle {
			w.throttle = false
			return nil, &smithy.GenericAPIError{Code: "RequestLimitExceeded", Message: "fixture throttle"}
		}
		tags := M{}
		for _, v := range list(obj(list(p["TagSpecifications"])[0])["Tags"]) {
			m := obj(v)
			tags[text(m["Key"])] = m["Value"]
		}
		path := text(tags["node-path"])
		id := "i-" + digest(M{"path": path})[:17]
		spec := M{"node_path": path, "tags": tags, "launch_template_id": obj(p["LaunchTemplate"])["LaunchTemplateId"], "launch_template_version": obj(p["LaunchTemplate"])["Version"]}
		w.addInstance(id, spec, text(p["ClientToken"]))
		if w.lost {
			w.lost = false
			return nil, fmt.Errorf("lost response after acceptance")
		}
		return M{"Instances": []any{copyMap(w.instances[id])}}, nil
	case "ec2.terminate_instances":
		id := stringsOf(p["InstanceIds"])[0]
		obj(w.instances[id]["State"])["Name"] = "terminated"
		return M{"TerminatingInstances": []any{M{"InstanceId": id}}}, nil
	case "cloudwatch.describe_alarms":
		return M{}, nil
	case "cloudwatch.put_metric_alarm":
		return M{}, nil
	default:
		return nil, fmt.Errorf("unexpected test operation %s.%s", service, operation)
	}
}
func (w *world) gateway(c *Config) *Gateway {
	return &Gateway{C: c, AWS: w, Context: context.Background(), InstanceID: c.S("instance_id"), AccountID: "111122223333", Region: "us-west-2", Emit: func(string, M) {}, Now: func() time.Time { return w.now }, Submissions: map[string]bool{}}
}
func TestSingleAndBinaryLifecycle(t *testing.T) {
	for _, test := range []struct {
		binary       bool
		depth, nodes int
	}{{false, 9, 10}, {true, 3, 15}} {
		t.Run(fmt.Sprintf("binary-%v", test.binary), func(t *testing.T) {
			w := newWorld(t, test.binary, test.depth)
			agents := map[string]*Daemon{}
			for tick := 0; tick < 150; tick++ {
				paths := []string{}
				for path := range w.paths {
					paths = append(paths, path)
				}
				sort.Strings(paths)
				for _, path := range paths {
					id := w.paths[path]
					if obj(w.instances[id]["State"])["Name"] == "terminated" {
						continue
					}
					d := agents[path]
					if d == nil {
						raw := copyMap(w.config)
						i := instance(w.instances[id])
						tags := obj(i["Tags"])
						raw["instance_id"] = id
						raw["node_path"] = path
						raw["generation"] = fmt.Sprintf("%06d", len(path)-1)
						raw["predecessor_instance_id"] = tags["predecessor-instance-id"]
						raw["handoff_token"] = tags["handoff-token"]
						g := w.gateway(NewConfig(raw))
						if e := protocolError(func() { g.VerifySelf(); g.Initialize() }); e != nil {
							t.Fatal(path, e)
						}
						d = NewDaemon(g)
						d.StateDir = t.TempDir()
						d.Monitor = &fixedControl{}
						agents[path] = d
					}
					if e := protocolError(func() { d.Cycle() }); e != nil {
						t.Fatal(path, tick, e)
					}
				}
				w.now = w.now.Add(time.Second)
			}
			if len(w.paths) != test.nodes || w.launchCalls != test.nodes-1 {
				t.Fatalf("unexpected propagation size: %d paths, %d launches", len(w.paths), w.launchCalls)
			}
			for path, id := range w.paths {
				state := obj(w.instances[id]["State"])["Name"]
				if len(path)-1 == test.depth {
					if state != "running" {
						t.Fatal("leaf retired", path)
					}
				} else if state != "terminated" {
					t.Fatal("predecessor not retired", path)
				}
			}
			if !test.binary && w.peak > 3 {
				t.Fatalf("single-mode live ceiling exceeded: %d", w.peak)
			}
		})
	}
}
func TestAmbiguousLaunchReconcilesAndNeverDuplicates(t *testing.T) {
	for _, mode := range []string{"lost", "throttle"} {
		t.Run(mode, func(t *testing.T) {
			w := newWorld(t, false, 2)
			g := w.gateway(NewConfig(w.config))
			g.VerifySelf()
			g.Initialize()
			spec := g.C.Spec("r0", g.InstanceID, "handoff-r0")
			if mode == "lost" {
				w.lost = true
			} else {
				w.throttle = true
			}
			if e := protocolError(func() { g.Launch(spec) }); e == nil {
				t.Fatal("injected failure not reported")
			}
			var id string
			if e := protocolError(func() { id = g.Launch(spec) }); e != nil {
				t.Fatal(e)
			}
			if e := protocolError(func() {
				if g.Launch(spec) != id {
					t.Fatal("identity changed")
				}
			}); e != nil {
				t.Fatal(e)
			}
			want := 1
			if mode == "throttle" {
				want = 2
			}
			if w.launchCalls != want || len(w.paths) != 2 {
				t.Fatal("duplicate launch", w.launchCalls, len(w.paths))
			}
		})
	}
}
func TestStoppedFamilyDoesNotLaunchOrRetire(t *testing.T) {
	w := newWorld(t, false, 2)
	g := w.gateway(NewConfig(w.config))
	g.VerifySelf()
	g.Initialize()
	d := NewDaemon(g)
	d.Monitor = &fixedControl{true}
	d.StateDir = t.TempDir()
	if d.Cycle() != "STOPPED" || w.launchCalls != 0 {
		t.Fatal("stopped family launched")
	}
	if _, e := os.Stat(d.stopFile()); e != nil {
		t.Fatal(e)
	}
}
func TestFinalFenceBlocksHandoffAndRetirement(t *testing.T) {
	w := newWorld(t, false, 2)
	g := w.gateway(NewConfig(w.config))
	g.VerifySelf()
	g.Initialize()
	w.records[w.recordKey(g.stateTable(), M{"PK": "HOLD", "SK": "ACTIVE"})] = M{"PK": "HOLD", "SK": "ACTIVE"}
	if protocolError(func() { g.transact([]M{g.ownerCheck()}, true, false) }) == nil {
		t.Fatal("HOLD bypassed")
	}
}
func TestReadinessRejectsStaleAndMalformedReceipts(t *testing.T) {
	w := newWorld(t, false, 2)
	g := w.gateway(NewConfig(w.config))
	g.VerifySelf()
	g.Initialize()
	spec := g.C.Spec("r0", g.InstanceID, "handoff-r0")
	id := g.Launch(spec)
	state := M{"PK": "GEN#r0", "SK": "STATE", "request_id": g.id(), "instance_id": id, "node_path": "r0", "generation": "000001", "configuration_sha256": g.C.SHA, "predecessor_instance_id": g.InstanceID, "handoff_token": "handoff-r0", "daemon_live": true, "ready_at": 100, "continuation": "DAEMON_READY"}
	key := w.recordKey(g.table(), nodeKey("r0", "STATE"))
	w.records[key] = state
	if g.Eligible("r0", id, time.Unix(115, 1)) != nil {
		t.Fatal("accepted readiness older than 15 seconds")
	}
	for _, change := range []M{{"error_code": true}, {"ready_at": "100"}, {"ready_at": true}, {"instance_id": "other"}, {"continuation": "DRY_RUN_PASSED"}, {"daemon_live": false}} {
		changed := copyMap(state)
		for k, v := range change {
			changed[k] = v
		}
		w.records[key] = changed
		if g.Eligible("r0", id, time.Unix(100, 0)) != nil {
			t.Fatal("accepted ambiguous readiness", change)
		}
	}
}
func TestCanonicalJSONIsValid(t *testing.T) {
	b := canonical(M{"float": 1.0, "integer": int64(1), "unicode": "😀"})
	if !json.Valid(b) {
		t.Fatal(string(b))
	}
}
