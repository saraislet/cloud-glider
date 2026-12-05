package runtime

import (
	"math/rand/v2"
	"time"
)

func (g *Gateway) milestone(phase, path, id string) {
	var subject any
	if id != "" {
		subject = id
	}
	g.Emit("family_milestone", M{"phase": phase, "node_path": path, "subject_instance_id": subject, "timestamp": float64(g.Now().UnixNano()) / 1e9})
}
func (g *Gateway) runRequest(spec M) M {
	tags := []any{}
	m := obj(spec["tags"])
	for _, k := range keys(m) {
		tags = append(tags, M{"Key": k, "Value": m[k]})
	}
	return M{"MinCount": 1, "MaxCount": 1, "LaunchTemplate": M{"LaunchTemplateId": spec["launch_template_id"], "Version": spec["launch_template_version"]}, "ClientToken": spec["client_token"], "TagSpecifications": []any{M{"ResourceType": "instance", "Tags": tags}, M{"ResourceType": "volume", "Tags": tags}}, "UserData": g.C.UserData()}
}
func (g *Gateway) Launch(spec M) string {
	path := text(spec["node_path"])
	intent := g.node(path, "SUBMISSION")
	if len(intent) > 0 {
		require(intent["token"] == spec["client_token"] && intent["request_id"] == g.id(), "SUBMISSION_CONFLICT", "child submission identity changed")
		var i M
		if text(intent["instance_id"]) != "" {
			i = g.Describe(text(intent["instance_id"]))
		} else {
			all := []M{}
			p := M{"Filters": []any{M{"Name": "client-token", "Values": []string{text(spec["client_token"])}}}}
			for {
				r := g.call("ec2", "describe_instances", p)
				for _, res := range list(r["Reservations"]) {
					for _, raw := range list(obj(res)["Instances"]) {
						all = append(all, instance(obj(raw)))
					}
				}
				if text(r["NextToken"]) == "" {
					break
				}
				p["NextToken"] = r["NextToken"]
			}
			if len(all) == 0 && intent["launch_rejected"] == true {
				g.transact([]M{g.ownerCheck(), update(g.table(), nodeKey(path, "SUBMISSION"), "REMOVE launch_rejected", "request_id = :id AND #token = :token AND launch_rejected = :yes AND attribute_not_exists(instance_id)", M{"#token": "token"}, M{":id": g.id(), ":token": spec["client_token"], ":yes": true})}, false, false)
				return g.submit(spec)
			}
			if len(all) != 1 {
				retry("ambiguous submission; do not resubmit child")
			}
			i = all[0]
		}
		g.VerifyInstance(i, spec, false)
		if intent["settled"] != true {
			g.recordChild(spec, i)
		}
		return text(i["InstanceId"])
	}
	intent = M{"PK": "GEN#" + path, "SK": "SUBMISSION", "request_id": g.id(), "token": spec["client_token"], "settled": false}
	g.transact([]M{g.ownerCheck(), put(g.table(), intent, "attribute_not_exists(PK)", nil)}, false, false)
	return g.submit(spec)
}
func (g *Gateway) submit(spec M) string {
	path := text(spec["node_path"])
	g.mu.Lock()
	first := !g.Submissions[path]
	g.Submissions[path] = true
	g.mu.Unlock()
	if first {
		g.milestone("launch_submit", path, "")
	}
	r := g.allow("ec2", "run_instances", g.runRequest(spec))
	if r["_code"] == "RequestLimitExceeded" {
		operations := []M{update(g.table(), nodeKey(path, "SUBMISSION"), "SET launch_rejected = :yes", "request_id = :id AND #token = :token AND attribute_not_exists(instance_id)", M{"#token": "token"}, M{":id": g.id(), ":token": spec["client_token"], ":yes": true})}
		for attempt := 0; attempt < 8; attempt++ {
			err := protocolError(func() { g.transact(operations, false, true) })
			if err == nil {
				break
			}
			if _, ok := err.(*Safety); ok {
				panic(err)
			}
			require(attempt < 7, "LAUNCH_REJECTION_RECEIPT_FAILED", "explicit launch rejection could not be recorded")
			maximum := min(1.0, .05*float64(int64(1)<<attempt))
			time.Sleep(time.Duration((.05 + rand.Float64()*(maximum-.05)) * float64(time.Second)))
		}
		retry("child launch throttled; exact request may retry after backoff")
	}
	if text(r["_code"]) != "" {
		retry("child launch requires reconciliation: " + text(r["_code"]))
	}
	instances := list(r["Instances"])
	if len(instances) != 1 {
		retry("ambiguous child launch response")
	}
	i := instance(obj(instances[0]))
	g.milestone("launch_return", path, text(i["InstanceId"]))
	g.VerifyInstance(i, spec, false)
	g.recordChild(spec, i)
	return text(i["InstanceId"])
}
func (g *Gateway) recordChild(spec, i M) {
	path, id := text(spec["node_path"]), text(i["InstanceId"])
	resource := M{"PK": "GEN#" + path, "SK": "RESOURCE#" + id, "request_id": g.id(), "instance_id": id, "client_token": spec["client_token"], "launch_template_id": spec["launch_template_id"], "launch_template_version": spec["launch_template_version"]}
	g.transact([]M{put(g.table(), resource, "attribute_not_exists(PK) OR (request_id = :id AND client_token = :token)", M{":id": g.id(), ":token": spec["client_token"]})}, false, true)
	g.EnsureAlarm(path, id)
	g.transact([]M{update(g.table(), nodeKey(path, "SUBMISSION"), "SET instance_id = :instance, settled = :yes", "request_id = :id AND #token = :token AND (attribute_not_exists(instance_id) OR instance_id = :instance)", M{"#token": "token"}, M{":id": g.id(), ":token": spec["client_token"], ":instance": id, ":yes": true})}, false, true)
}
func (g *Gateway) EnsureAlarm(path, id string) {
	name := "cloud-glider-" + g.C.S("environment") + "-gen-" + path + "-status-check"
	r := g.call("cloudwatch", "describe_alarms", M{"AlarmNames": []string{name}})
	alarms := list(r["MetricAlarms"])
	require(len(list(r["CompositeAlarms"])) == 0 && len(alarms) <= 1, "STATUS_ALARM_IDENTITY_CONFLICT", "alarm identity ambiguous")
	dimensions := []any{M{"Name": "InstanceId", "Value": id}}
	if len(alarms) > 0 {
		a := obj(alarms[0])
		require(a["AlarmName"] == name && a["Namespace"] == "AWS/EC2" && a["MetricName"] == "StatusCheckFailed" && equal(a["Dimensions"], dimensions), "STATUS_ALARM_IDENTITY_CONFLICT", "alarm belongs to another resource")
	}
	g.call("cloudwatch", "put_metric_alarm", M{"AlarmName": name, "AlarmDescription": "Generation " + path + " EC2 system or instance check failed.", "Namespace": "AWS/EC2", "MetricName": "StatusCheckFailed", "Dimensions": dimensions, "Statistic": "Maximum", "Period": 60, "EvaluationPeriods": 2, "DatapointsToAlarm": 2, "Threshold": 1, "ComparisonOperator": "GreaterThanOrEqualToThreshold", "TreatMissingData": "missing", "AlarmActions": []string{g.C.S("operational_alerts_topic_arn")}})
}
