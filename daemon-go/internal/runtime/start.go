package runtime

import (
	"context"
	"fmt"
	"github.com/aws/aws-sdk-go-v2/aws"
	awsretry "github.com/aws/aws-sdk-go-v2/aws/retry"
	"github.com/aws/aws-sdk-go-v2/credentials/ec2rolecreds"
	"github.com/aws/aws-sdk-go-v2/feature/ec2/imds"
	"net"
	"net/http"
	"os"
	"syscall"
	"time"
)

// Start accepts no endpoint or credential flags. Production uses only the EC2
// role provider with refreshable credentials and IMDSv1 fallback disabled.
// Tests inject Caller/HTTPClient directly, never an ambient default chain.
func Start(ctx context.Context, path string, timingSmoke bool) int {
	entered := time.Now()
	cpuStarted := processCPU()
	telemetry := NewTelemetry()
	telemetry.Emit("boot_timing", M{"phase": "entrypoint_started"})
	code := 1
	err := protocolError(func() {
		b, e := os.ReadFile(path)
		if e != nil {
			panic(&Transient{e})
		}
		raw, e := decode(b)
		if e != nil {
			panic(&Transient{e})
		}
		require(raw["propagation_backend"] == "ec2" && obj(obj(raw["inherited_configuration"])["settings"])["schema_version"] == "3", "CONFIG_INVALID", "Go release supports inherited EC2 schema 3 only")
		transport := &http.Transport{Proxy: nil, DialContext: (&net.Dialer{Timeout: 2 * time.Second, KeepAlive: 30 * time.Second}).DialContext, TLSHandshakeTimeout: 2 * time.Second, ResponseHeaderTimeout: 5 * time.Second, MaxIdleConnsPerHost: 10}
		defer transport.CloseIdleConnections()
		httpClient := &http.Client{Transport: transport, Timeout: 7 * time.Second}
		metadata := imds.New(imds.Options{Endpoint: "http://169.254.169.254", HTTPClient: &http.Client{Transport: transport, Timeout: 2 * time.Second}, EnableFallback: aws.FalseTernary, Retryer: awsretry.NewStandard(func(o *awsretry.StandardOptions) { o.MaxAttempts = 1 })})
		identity, e := metadata.GetInstanceIdentityDocument(ctx, &imds.GetInstanceIdentityDocumentInput{})
		if e != nil {
			panic(&Transient{e})
		}
		document := identity.InstanceIdentityDocument
		require(matches(document.InstanceID, `^i-[0-9a-f]{17}$`), "SELF_IDENTITY_MISMATCH", "invalid IMDS instance identity")
		settings := obj(obj(raw["inherited_configuration"])["settings"])
		require(document.Region == "us-west-2" && document.Region == settings["approved_region"] && document.AccountID == settings["approved_account_id"], "SELF_IDENTITY_MISMATCH", "IMDS account/Region differs from pinned configuration")
		initialized := time.Now()
		cfg := aws.Config{Region: document.Region, HTTPClient: httpClient, RetryMaxAttempts: 1, Credentials: aws.NewCredentialsCache(ec2rolecreds.New(func(o *ec2rolecreds.Options) { o.Client = metadata }))}
		sdk := NewSDK(cfg)
		telemetry.Emit("boot_timing", M{"phase": "sdk_initialization", "duration_seconds": rounded(time.Since(initialized)), "outcome": "PASSED"})
		emit := func(event string, r M) {
			r = clone(r)
			for _, k := range []string{"environment", "request_id", "generation"} {
				if _, ok := r[k]; !ok {
					r[k] = raw[k]
				}
			}
			if _, ok := r["instance_id"]; !ok {
				r["instance_id"] = document.InstanceID
			}
			telemetry.Emit(event, r)
		}
		temporary := &Gateway{AWS: sdk, Context: ctx, Emit: emit}
		self := temporary.Describe(document.InstanceID)
		tags := obj(self["Tags"])
		delete(raw, "propagation_backend")
		for field, tag := range map[string]string{"request_id": "bootstrap-request-id", "generation": "generation", "predecessor_instance_id": "predecessor-instance-id", "handoff_token": "handoff-token", "node_path": "node-path"} {
			raw[field] = text(tags[tag])
		}
		raw["instance_id"] = document.InstanceID
		raw["launch_template_id"] = obj(self["LaunchTemplate"])["LaunchTemplateId"]
		raw["launch_template_version"] = obj(self["LaunchTemplate"])["Version"]
		c := NewConfig(raw)
		require(tags["configuration-sha256"] == c.SHA, "INHERITED_CONFIG_INVALID", "configuration tag differs")
		telemetry.Emit("boot_timing", M{"phase": "configuration_load", "duration_seconds": rounded(time.Since(entered)), "outcome": "PASSED"})
		g := &Gateway{C: c, AWS: sdk, Context: ctx, InstanceID: document.InstanceID, AccountID: document.AccountID, Region: document.Region, Emit: emit, Now: time.Now, Submissions: map[string]bool{}}
		if e := telemetry.Configure(g); e != nil {
			fmt.Fprintln(os.Stderr, "timing exporter unavailable:", e)
		}
		if timingSmoke {
			g.call("ec2", "describe_instances", M{"InstanceIds": []string{g.InstanceID}})
			emit("phase_timing", M{"phase": "collector_smoke", "outcome": "PASSED", "duration_seconds": 0})
			code = 0
			return
		}
		code = NewDaemon(g).Run(ctx)
	})
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		if _, ok := err.(*Safety); ok {
			code = 2
		}
	}
	started := time.Now()
	drained := telemetry.Close(3 * time.Second)
	telemetry.Emit("collector_shutdown", M{"drain_seconds": rounded(time.Since(started)), "entry_to_exit_seconds": rounded(time.Since(entered)), "process_cpu_seconds": processCPU() - cpuStarted, "drained": drained})
	return code
}
func processCPU() float64 {
	var r syscall.Rusage
	if syscall.Getrusage(syscall.RUSAGE_SELF, &r) != nil {
		return 0
	}
	return float64(r.Utime.Sec+r.Stime.Sec) + float64(r.Utime.Usec+r.Stime.Usec)/1e6
}
