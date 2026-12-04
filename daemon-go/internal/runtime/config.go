package runtime

import (
	"fmt"
	"regexp"
	"strings"
)

type Config struct {
	Raw, Settings M
	SHA           string
}

func (c *Config) S(k string) string  { return text(c.Raw[k]) }
func (c *Config) N(k string) int64   { return number(c.Settings[k]) }
func (c *Config) Audit() string      { return "cloud-glider-" + c.S("environment") + "-audit" }
func matches(s, pattern string) bool { return regexp.MustCompile(pattern).MatchString(s) }
func NewConfig(raw M) *Config {
	c := &Config{Raw: clone(raw)}
	if _, ok := c.Raw["daemon_delivery_mode"]; !ok {
		c.Raw["daemon_delivery_mode"] = "baked"
	}
	if _, ok := c.Raw["node_path"]; !ok {
		c.Raw["node_path"] = "r"
	}
	delete(c.Raw, "propagation_backend")
	c.Validate()
	return c
}
func (c *Config) Validate() {
	fields := "environment request_id generation_table_name owner generation instance_id predecessor_instance_id handoff_token launch_template_id launch_template_version state_table_name bootstrap_version template_version template_bucket template_key template_s3_version_id template_sha256 template_build_id daemon_artifact_bucket daemon_artifact_key daemon_artifact_version_id daemon_artifact_sha256 emergency_hold_function_name propagation_audit_log_group daemon_operations_log_group operational_alerts_topic_arn daemon_delivery_mode inherited_configuration node_path"
	require(allowedFields(c.Raw, fields), "CONFIG_INVALID", "unknown configuration field")
	for _, k := range strings.Fields(fields) {
		_, ok := c.Raw[k]
		require(ok, "CONFIG_INVALID", "missing configuration field "+k)
	}
	require(c.S("daemon_delivery_mode") == "baked", "CONFIG_INVALID", "Go daemon requires baked delivery")
	require(c.S("generation_table_name") == "cloud-glider-"+c.S("environment")+"-generations", "CONFIG_INVALID", "unexpected generation table")
	require(matches(c.S("request_id"), `^[1-9][0-9]{0,17}$`) && len(c.S("owner")) > 0 && len(c.S("owner")) <= 64, "CONFIG_INVALID", "invalid request or owner")
	require(matches(c.S("generation"), `^[0-9]{6}$`) && matches(c.S("instance_id"), `^i-[0-9a-f]{17}$`), "CONFIG_INVALID", "invalid generation or instance")
	require(c.S("predecessor_instance_id") == "NONE" || matches(c.S("predecessor_instance_id"), `^i-[0-9a-f]{17}$`), "CONFIG_INVALID", "invalid predecessor")
	require((c.S("generation") == "000000") == (c.S("predecessor_instance_id") == "NONE"), "CONFIG_INVALID", "only root may lack predecessor")
	require(matches(c.S("launch_template_id"), `^lt-[0-9a-f]{17}$`) && matches(c.S("launch_template_version"), `^[1-9][0-9]*$`), "CONFIG_INVALID", "numeric launch pin required")
	require(len(c.S("handoff_token")) > 0 && len(c.S("handoff_token")) <= 128, "CONFIG_INVALID", "invalid handoff token")
	for _, k := range []string{"template_sha256", "daemon_artifact_sha256"} {
		require(matches(c.S(k), `^[0-9a-f]{64}$`), "CONFIG_INVALID", "invalid digest "+k)
	}
	envelope := obj(c.Raw["inherited_configuration"])
	require(len(envelope) == 2 && envelope["settings"] != nil && envelope["sha256"] != nil, "INHERITED_CONFIG_INVALID", "Go runtime supports inherited EC2 schema 3 only")
	settings := obj(envelope["settings"])
	require(digest(settings) == text(envelope["sha256"]), "INHERITED_CONFIG_INVALID", "configuration digest differs")
	for _, k := range strings.Fields("schema_version request_id binary_fanout_enabled max_generation audit_table_name readiness_poll_seconds readiness_timeout_seconds heartbeat_interval_seconds control_poll_seconds control_max_age_seconds initial_propagation_enabled retry_backoff_max_seconds launch_template_id launch_template_version launch_template_sha256 daemon_artifact_sha256 approved_account_id approved_region environment") {
		_, ok := settings[k]
		require(ok, "INHERITED_CONFIG_INVALID", "missing setting "+k)
	}
	require(settings["schema_version"] == "3", "INHERITED_CONFIG_INVALID", "schema 3 required")
	require(settings["audit_table_name"] == c.Audit(), "AUDIT_TABLE_MISMATCH", "audit destination differs")
	for _, k := range []string{"binary_fanout_enabled", "initial_propagation_enabled"} {
		_, ok := settings[k].(bool)
		require(ok, "INHERITED_CONFIG_INVALID", "invalid Boolean "+k)
	}
	for _, k := range strings.Fields("max_generation readiness_poll_seconds readiness_timeout_seconds heartbeat_interval_seconds control_poll_seconds control_max_age_seconds retry_backoff_max_seconds") {
		n, ok := integer(settings[k])
		minimum := int64(1)
		if k == "max_generation" {
			minimum = 0
		}
		require(ok && n >= minimum, "INHERITED_CONFIG_INVALID", "invalid integer "+k)
	}
	require(number(settings["max_generation"]) <= 9 && number(settings["control_max_age_seconds"]) >= number(settings["control_poll_seconds"]) && number(settings["retry_backoff_max_seconds"]) >= number(settings["readiness_poll_seconds"]), "INHERITED_CONFIG_INVALID", "unsupported bound or timing")
	path := c.S("node_path")
	require(matches(path, `^r[01]{0,9}$`) && c.S("generation") == fmt.Sprintf("%06d", len(path)-1), "LINEAGE_INVALID", "node path does not match generation")
	require(settings["binary_fanout_enabled"] == true || !strings.Contains(path, "1"), "LINEAGE_INVALID", "right branch in single mode")
	for _, k := range strings.Fields("request_id launch_template_id launch_template_version daemon_artifact_sha256 environment") {
		require(equal(settings[k], c.Raw[k]), "INHERITED_CONFIG_INVALID", "configuration pin differs: "+k)
	}
	aliases := map[string]string{"template_sha256": "template_sha256", "template_s3_version_id": "template_s3_version_id", "template_s3_bucket": "template_bucket", "template_s3_key": "template_key", "template_build_id": "template_build_id", "desired_template_version": "template_version", "desired_bootstrap_version": "bootstrap_version", "generation_table_name": "generation_table_name", "daemon_artifact_version_id": "daemon_artifact_version_id", "daemon_artifact_bucket": "daemon_artifact_bucket", "daemon_artifact_key": "daemon_artifact_key"}
	for setting, field := range aliases {
		if v, ok := settings[setting]; ok {
			require(equal(v, c.Raw[field]), "INHERITED_CONFIG_INVALID", "artifact pin differs: "+setting)
		}
	}
	require(settings["approved_region"] == "us-west-2" && matches(text(settings["approved_account_id"]), `^[0-9]{12}$`), "INHERITED_CONFIG_INVALID", "invalid account/Region")
	require(int64(len(path)-1) <= number(settings["max_generation"]), "LINEAGE_INVALID", "node exceeds depth")
	if c.Settings == nil {
		c.Settings = settings
		c.SHA = text(envelope["sha256"])
	} else {
		require(equal(c.Settings, settings) && c.SHA == text(envelope["sha256"]), "INHERITED_CONFIG_INVALID", "immutable envelope changed")
	}
	require(settings["binary_fanout_enabled"] == true || number(settings["max_generation"]) < 2 || number(settings["max_live_generations"]) == 3, "LIVE_CONTINUATION_CAPACITY_INVALID", "single mode requires three-generation ceiling")
}
func (c *Config) Children(path string) []string {
	if int64(len(path)-1) >= c.N("max_generation") {
		return []string{}
	}
	r := []string{path + "0"}
	if c.Settings["binary_fanout_enabled"] == true {
		r = append(r, path+"1")
	}
	return r
}
func (c *Config) Spec(path, parent, handoff string) M {
	c.Validate()
	token := "cg-tree-" + digest(M{"cycle": c.S("request_id"), "path": path, "parent": parent, "config": c.SHA})[:40]
	generation := fmt.Sprintf("%06d", len(path)-1)
	return M{"request_id": c.S("request_id"), "generation": generation, "node_path": path, "launch_template_id": c.S("launch_template_id"), "launch_template_version": c.S("launch_template_version"), "client_token": token,
		"tags": M{"project": "cloud-glider", "environment": c.S("environment"), "owner": c.S("owner"), "purpose": "generation-compute", "propagation-backend": "ec2", "bootstrap-request-id": c.S("request_id"), "generation": generation, "node-path": path, "configuration-sha256": c.SHA, "predecessor-instance-id": parent, "handoff-token": handoff, "template-sha256": c.S("template_sha256"), "Name": "cloud-glider-" + c.S("environment") + "-" + c.S("request_id") + "-" + path}}
}
func (c *Config) UserData() string {
	raw := clone(c.Raw)
	for _, k := range strings.Fields("instance_id request_id generation predecessor_instance_id handoff_token launch_template_id launch_template_version node_path") {
		delete(raw, k)
	}
	raw["propagation_backend"] = "ec2"
	script := `#cloud-boothook
#!/bin/bash
set -euo pipefail
CLOUD_GLIDER_USER_DATA_UPTIME=
{ read -r CLOUD_GLIDER_USER_DATA_UPTIME _ </proc/uptime; } 2>/dev/null || true
export CLOUD_GLIDER_USER_DATA_UPTIME
if [ "$BASH_VERSINFO" -ge 5 ]; then export CLOUD_GLIDER_USER_DATA_EPOCH=$EPOCHREALTIME; fi
test "$(uname -m)" = aarch64
install -d -m 0750 /etc/cloud-glider /var/lib/cloud-glider
cat >/etc/cloud-glider/bootstrap.json.pending <<'JSON'
` + string(canonical(raw)) + `
JSON
chmod 0640 /etc/cloud-glider/bootstrap.json.pending
mv /etc/cloud-glider/bootstrap.json.pending /etc/cloud-glider/bootstrap.json
/usr/bin/python3 /usr/local/lib/cloud-glider/verify_image.py --config /etc/cloud-glider/bootstrap.json --context user_data
systemctl start --no-block cloud-glider.service
`
	require(len(script) <= 16384, "INHERITED_CONFIG_INVALID", "user data exceeds EC2 limit")
	return script
}
