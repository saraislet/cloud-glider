package runtime

import (
	"time"
)

func (g *Gateway) PublishReadiness(now int64, children bool) {
	if g.FirstReady == 0 {
		old := g.node(g.selfPath(), "STATE")
		g.FirstReady = now
		if old["instance_id"] == g.InstanceID {
			if _, ok := old["ready_at"]; ok {
				g.ReadinessTimed = true
				g.FirstReady = number(old["ready_at"])
			}
			if _, ok := old["first_ready_at"]; ok {
				g.FirstReady = number(old["first_ready_at"])
			}
		}
	}
	continuation := "BOUNDARY"
	if children {
		continuation = "DAEMON_READY"
	}
	state := M{"PK": "GEN#" + g.selfPath(), "SK": "STATE", "request_id": g.id(), "instance_id": g.InstanceID, "configuration_sha256": g.C.SHA, "node_path": g.selfPath(), "generation": g.C.S("generation"), "predecessor_instance_id": g.C.S("predecessor_instance_id"), "handoff_token": g.C.S("handoff_token"), "ready_at": now, "first_ready_at": g.FirstReady, "daemon_live": true, "continuation": continuation}
	g.transact([]M{put(g.table(), state, "attribute_not_exists(PK) OR (instance_id = :instance AND attribute_not_exists(error_code))", M{":instance": g.InstanceID})}, false, false)
	if !g.ReadinessTimed {
		g.ReadinessTimed = true
		g.milestone("ready", g.selfPath(), g.InstanceID)
	}
}
func (g *Gateway) Eligible(path, id string, now time.Time) M {
	state := g.node(path, "STATE")
	ready, valid := integer(state["ready_at"])
	continuation := "DAEMON_READY"
	if int64(len(path)-1) >= g.C.N("max_generation") {
		continuation = "BOUNDARY"
	}
	age := now.Sub(time.Unix(ready, 0)).Seconds()
	if state["request_id"] != g.id() || truthy(state["error_code"]) || state["status"] == "ERROR" || state["instance_id"] != id || state["node_path"] != path || state["configuration_sha256"] != g.C.SHA || state["predecessor_instance_id"] != g.InstanceID || state["handoff_token"] != "handoff-"+path || state["generation"] != g.C.Spec(path, g.InstanceID, "handoff-"+path)["generation"] || state["daemon_live"] != true || !valid || age < 0 || age > 15 || state["continuation"] != continuation {
		return nil
	}
	i := g.Describe(id)
	if obj(i["State"])["Name"] != "running" {
		return nil
	}
	g.VerifyInstance(i, g.C.Spec(path, g.InstanceID, "handoff-"+path), false)
	return state
}
func (g *Gateway) Accept(spec M, id string, now time.Time) bool {
	path := text(spec["node_path"])
	state := g.Eligible(path, id, now)
	if state == nil {
		return false
	}
	child := g.node(path, "NODE")
	if child["owner"] == id {
		return true
	}
	g.transact([]M{g.ownerCheck(), g.noStop(path), g.exact(path, "STATE", state, true), update(g.table(), nodeKey(path, "NODE"), "SET #owner = :instance, #status = :owner, handoff_at = :now", "instance_id = :instance AND #owner = :empty AND configuration_sha256 = :config", M{"#owner": "owner", "#status": "status"}, M{":instance": id, ":owner": "OWNER", ":empty": "", ":config": g.C.SHA, ":now": now.Unix()})}, true, false)
	g.milestone("accept", path, id)
	return true
}
func (g *Gateway) launchEvidence(path, id string, children []any) []M {
	paths := g.C.Children(path)
	require(len(children) == len(paths), "PROPAGATION_IDENTITY_MISMATCH", "incorrect child set")
	unique := map[string]bool{}
	for _, v := range children {
		child := obj(v)
		cid := text(child["instance_id"])
		require(cid != "" && !unique[cid], "PROPAGATION_IDENTITY_MISMATCH", "missing or duplicate child identity")
		unique[cid] = true
	}
	checks := []M{}
	for n, path := range paths {
		child := obj(children[n])
		spec := g.C.Spec(path, id, "handoff-"+path)
		require(len(child) == 3 && child["node_path"] == path && child["client_token"] == spec["client_token"] && text(child["instance_id"]) != "", "PROPAGATION_IDENTITY_MISMATCH", "incorrect child lineage or token")
		sub := g.node(path, "SUBMISSION")
		resource := g.node(path, "RESOURCE#"+text(child["instance_id"]))
		if sub["request_id"] != g.id() || sub["token"] != spec["client_token"] || sub["settled"] != true || sub["instance_id"] != child["instance_id"] || truthy(sub["aborted"]) || truthy(sub["launch_rejected"]) {
			retry("continuation lacks settled submission")
		}
		for k, v := range (M{"request_id": g.id(), "instance_id": child["instance_id"], "client_token": spec["client_token"], "launch_template_id": spec["launch_template_id"], "launch_template_version": spec["launch_template_version"]}) {
			if !equal(resource[k], v) {
				retry("continuation lacks exact resource evidence")
			}
		}
		i := g.Describe(text(child["instance_id"]))
		state := obj(i["State"])["Name"]
		if state != "pending" && state != "running" {
			retry("continuation child not provisioned")
		}
		g.VerifyInstance(i, spec, false)
		checks = append(checks, g.exact(path, "SUBMISSION", sub, false), g.exact(path, "RESOURCE#"+text(child["instance_id"]), resource, false))
	}
	return checks
}
func (g *Gateway) propagationChecks(path, id string) ([]M, bool) {
	if len(g.C.Children(path)) == 0 {
		return []M{}, true
	}
	receipt := g.node(path, "PROPAGATION")
	if len(receipt) == 0 {
		return nil, false
	}
	demonstrated, ok := integer(receipt["demonstrated_at"])
	require(ok && demonstrated >= 0 && demonstrated <= g.Now().Unix(), "PROPAGATION_IDENTITY_MISMATCH", "invalid receipt time")
	for k, v := range (M{"request_id": g.id(), "instance_id": id, "node_path": path, "configuration_sha256": g.C.SHA, "result": "LIVE_LAUNCH_PASSED"}) {
		require(equal(receipt[k], v), "PROPAGATION_IDENTITY_MISMATCH", "receipt belongs to another identity")
	}
	children, ok := receipt["children"].([]any)
	require(ok, "PROPAGATION_IDENTITY_MISMATCH", "invalid continuation child set")
	checks := g.launchEvidence(path, id, children)
	return append([]M{g.exact(path, "PROPAGATION", receipt, false)}, checks...), true
}
func (g *Gateway) PublishPropagation(paths, instances []string, now int64) {
	require(equal(paths, g.C.Children(g.selfPath())) && len(paths) == len(instances) && len(paths) > 0, "PROPAGATION_LINEAGE_INVALID", "incorrect real launch set")
	if _, ok := g.propagationChecks(g.selfPath(), g.InstanceID); ok {
		return
	}
	children := []any{}
	for i, path := range paths {
		children = append(children, M{"node_path": path, "instance_id": instances[i], "client_token": g.C.Spec(path, g.InstanceID, "handoff-"+path)["client_token"]})
	}
	checks := g.launchEvidence(g.selfPath(), g.InstanceID, children)
	receipt := M{"PK": "GEN#" + g.selfPath(), "SK": "PROPAGATION", "request_id": g.id(), "instance_id": g.InstanceID, "node_path": g.selfPath(), "configuration_sha256": g.C.SHA, "result": "LIVE_LAUNCH_PASSED", "children": children, "demonstrated_at": now}
	ops := append([]M{g.ownerCheck()}, checks...)
	ops = append(ops, put(g.table(), receipt, "attribute_not_exists(PK)", nil))
	g.transact(ops, true, false)
}
func (g *Gateway) SingleLaunchReady() bool {
	path := g.selfPath()
	if len(path) <= 2 {
		return true
	}
	parent := g.node(path[:len(path)-1], "STATE")
	grandparent := g.node(path[:len(path)-2], "NODE")
	require(parent["instance_id"] == g.C.S("predecessor_instance_id") && parent["request_id"] == g.id() && parent["configuration_sha256"] == g.C.SHA && grandparent["instance_id"] == parent["predecessor_instance_id"], "PARENT_RETIREMENT_IDENTITY_MISMATCH", "grandparent lineage ambiguous")
	return g.ancestorState(path[:len(path)-2], text(parent["predecessor_instance_id"]), false) == "terminated"
}
func (g *Gateway) ParentTerminated() bool {
	if g.C.S("predecessor_instance_id") == "NONE" {
		return true
	}
	path := g.selfPath()
	return g.ancestorState(path[:len(path)-1], g.C.S("predecessor_instance_id"), true) == "terminated"
}
func (g *Gateway) ancestorState(path, id string, record bool) string {
	parent := g.Describe(id)
	tags := obj(parent["Tags"])
	spec := g.C.Spec(path, text(tags["predecessor-instance-id"]), text(tags["handoff-token"]))
	state := text(obj(parent["State"])["Name"])
	if state == "shutting-down" || state == "terminated" {
		receipt := g.node(path, "NODE")
		require(parent["InstanceId"] == id, "PARENT_RETIREMENT_IDENTITY_MISMATCH", "parent identity differs")
		for k, v := range (M{"request_id": g.id(), "instance_id": id, "owner": id, "configuration_sha256": g.C.SHA, "status": "RETIRING"}) {
			require(equal(receipt[k], v), "PARENT_RETIREMENT_IDENTITY_MISMATCH", "retirement receipt differs")
		}
		require(equal(receipt["retirement_children"], g.C.Children(path)), "PARENT_RETIREMENT_IDENTITY_MISMATCH", "retirement children differ")
		for k, v := range obj(spec["tags"]) {
			require(equal(tags[k], v), "PARENT_RETIREMENT_IDENTITY_MISMATCH", "retiring lineage tag differs: "+k)
		}
		if state == "shutting-down" {
			g.VerifyInstance(parent, spec, true)
			return state
		}
		if record && !g.ParentConfirmed {
			g.transact([]M{update(g.table(), nodeKey(path, "RESOURCE#"+id), "SET termination_confirmed = :yes, termination_observed_at = if_not_exists(termination_observed_at, :at), termination_evidence_sha256 = if_not_exists(termination_evidence_sha256, :sha)", "request_id = :id AND instance_id = :instance AND launch_template_id = :lt AND launch_template_version = :version AND client_token = :token", nil, M{":yes": true, ":at": g.Now().UTC().Format(time.RFC3339Nano), ":sha": digest(parent), ":id": g.id(), ":instance": id, ":lt": g.C.S("launch_template_id"), ":version": g.C.S("launch_template_version"), ":token": text(parent["ClientToken"])})}, false, true)
			g.ParentConfirmed = true
		}
	} else {
		g.VerifyInstance(parent, spec, false)
	}
	return state
}
func (g *Gateway) AuthorizeRetirement(children []string, now time.Time, retiring bool) bool {
	require(equal(children, g.C.Children(g.selfPath())), "RETIREMENT_LINEAGE_INVALID", "incorrect retirement children")
	ops := []M{}
	for _, path := range children {
		child := g.node(path, "NODE")
		state := g.Eligible(path, text(child["instance_id"]), now)
		if state == nil || child["owner"] != state["instance_id"] {
			return false
		}
		continuation, ok := g.propagationChecks(path, text(state["instance_id"]))
		if !ok {
			return false
		}
		ops = append(ops, continuation...)
		ops = append(ops, g.noStop(path), g.exact(path, "STATE", state, true), condition(g.table(), nodeKey(path, "NODE"), "#owner = :instance AND #status IN (:owner, :leaf)", M{"#owner": "owner", "#status": "status"}, M{":instance": state["instance_id"], ":owner": "OWNER", ":leaf": "LEAF"}))
	}
	status := "OWNER"
	if retiring {
		status = "RETIRING"
	}
	ops = append(ops, update(g.table(), nodeKey(g.selfPath(), "NODE"), "SET #status = :retiring, retirement_children = :children, retirement_at = if_not_exists(retirement_at, :now)", "#owner = :instance AND #status = :owner", M{"#owner": "owner", "#status": "status"}, M{":instance": g.InstanceID, ":owner": status, ":retiring": "RETIRING", ":children": children, ":now": now.Unix()}))
	g.transact(ops, true, false)
	return true
}
func (g *Gateway) Retire() {
	g.VerifyInstance(g.Describe(g.InstanceID), g.OwnSpec(), false)
	node := g.node(g.selfPath(), "NODE")
	children := stringsOf(node["retirement_children"])
	require(node["status"] == "RETIRING" && len(children) > 0, "RETIREMENT_NOT_AUTHORIZED", "missing retirement intent")
	if !g.ParentTerminated() || !g.AuthorizeRetirement(children, g.Now(), true) {
		retry("retirement proof changed")
	}
	r := g.call("ec2", "terminate_instances", M{"InstanceIds": []string{g.InstanceID}})
	changes := list(r["TerminatingInstances"])
	if len(changes) != 1 || obj(changes[0])["InstanceId"] != g.InstanceID {
		retry("termination result ambiguous; preserve retirement state")
	}
}
func (g *Gateway) MarkLeaf() {
	g.transact([]M{update(g.table(), nodeKey(g.selfPath(), "NODE"), "SET #status = :leaf, leaf_at = if_not_exists(leaf_at, :now)", "#owner = :instance AND #status IN (:owner, :leaf)", M{"#owner": "owner", "#status": "status"}, M{":instance": g.InstanceID, ":owner": "OWNER", ":leaf": "LEAF", ":now": g.Now().Unix()})}, false, false)
	g.milestone("leaf", g.selfPath(), g.InstanceID)
}
