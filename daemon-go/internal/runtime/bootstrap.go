package runtime

import (
	"context"
	"fmt"
	"github.com/aws/aws-sdk-go-v2/aws"
	awsretry "github.com/aws/aws-sdk-go-v2/aws/retry"
	"github.com/aws/aws-sdk-go-v2/credentials/ec2rolecreds"
	"github.com/aws/aws-sdk-go-v2/feature/ec2/imds"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

func nativeMetadata() *imds.Client {
	return imds.New(imds.Options{Endpoint: "http://169.254.169.254", HTTPClient: &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{Proxy: nil}}, EnableFallback: aws.FalseTernary, Retryer: awsretry.NewStandard(func(o *awsretry.StandardOptions) { o.MaxAttempts = 1 })})
}
func NativeUserData(data []byte) (M, error) {
	m, e := decode(data)
	if e != nil {
		return nil, e
	}
	if len(m) != 2 || m["schema_version"] != "go-bootstrap-v1" || len(obj(m["config"])) == 0 {
		return nil, fmt.Errorf("unsupported native startup envelope")
	}
	c := obj(m["config"])
	if c["propagation_backend"] != "ec2" || c["daemon_delivery_mode"] != "baked" {
		return nil, fmt.Errorf("native bootstrap requires baked EC2 configuration")
	}
	return c, nil
}
func WriteBootstrap(root string, c M) error {
	path := filepath.Join(root, "etc/cloud-glider/bootstrap.json")
	if e := os.MkdirAll(filepath.Dir(path), 0750); e != nil {
		return e
	}
	f, e := os.OpenFile(path+".pending", os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0640)
	if e != nil {
		return e
	}
	_, e = f.Write(append(canonical(c), '\n'))
	if e == nil {
		e = f.Sync()
	}
	closeErr := f.Close()
	if e == nil {
		e = closeErr
	}
	if e != nil {
		return e
	}
	return os.Rename(path+".pending", path)
}
func ApplyNativeConfig(root string, c, entry M, start func() error) error {
	if err := WriteBootstrap(root, c); err != nil {
		return err
	}
	if err := VerifyAndRecord(root, "/etc/cloud-glider/bootstrap.json", "", "user_data", entry); err != nil {
		return err
	}
	return start()
}
func NativeBootstrap(ctx context.Context, sourceCommit string) error {
	entered := time.Now()
	entry := M{"schema_version": 1, "event": "boot_timing", "phase": "user_data_entry", "boot_context": "user_data", "timestamp": entered.UTC().Format("2006-01-02T15:04:05.000000+00:00"), "boot_elapsed_seconds": uptime(), "outcome": "OBSERVED"}
	output, e := nativeMetadata().GetUserData(ctx, &imds.GetUserDataInput{})
	if e != nil {
		return fmt.Errorf("IMDSv2 startup lookup failed: %w", e)
	}
	defer output.Content.Close()
	data, e := io.ReadAll(io.LimitReader(output.Content, 16385))
	if e != nil {
		return e
	}
	if len(data) > 16384 {
		return fmt.Errorf("oversized startup data")
	}
	payload, e := decode(data)
	if e != nil {
		return e
	}
	if payload["schema_version"] == "go-smoke-v1" {
		if len(payload) != 3 {
			return fmt.Errorf("unexpected smoke fields")
		}
		callback := text(payload["callback_url"])
		if !validSmokeCallback(callback) {
			return fmt.Errorf("invalid smoke callback destination")
		}
		result, e := NativeSmoke(text(payload["expected_sha256"]), sourceCommit)
		status := "SUCCESS"
		if e != nil {
			status = "FAILURE"
			result = M{"result": "CLOUD_GLIDER_AMI_SMOKE_FAIL", "reason": "NativeSmokeContractFailed"}
			fmt.Fprintln(os.Stderr, e)
		}
		fmt.Println(string(canonical(result)))
		if delivery := sendSmokeCallback(ctx, callback, status, result); delivery != nil {
			return delivery
		}
		if e != nil {
			return e
		}
		return exec.Command("shutdown", "-h", "now").Run()
	}
	c, e := NativeUserData(data)
	if e != nil {
		return e
	}
	e = ApplyNativeConfig("/", c, entry, func() error { return exec.Command("systemctl", "start", "--no-block", "cloud-glider.service").Run() })
	if e != nil {
		_ = FailedBootExport(ctx, "/etc/cloud-glider/bootstrap.json", true)
		return e
	}
	return nil
}
func validSmokeCallback(s string) bool {
	u, e := url.Parse(s)
	if e != nil || u.Scheme != "https" || u.User != nil || u.Port() != "" {
		return false
	}
	switch u.Hostname() {
	case "cloudformation-waitcondition-us-west-2.s3.amazonaws.com", "cloudformation-waitcondition-us-west-2.s3.us-west-2.amazonaws.com", "cloudformation-waitcondition-us-west-2.s3-us-west-2.amazonaws.com":
		return true
	default:
		return false
	}
}
func sendSmokeCallback(ctx context.Context, target, status string, result M) error {
	if !validSmokeCallback(target) {
		return fmt.Errorf("invalid callback host")
	}
	body := canonical(M{"Status": status, "Reason": "Native Go image smoke checks", "UniqueId": "runtime", "Data": string(canonical(result))})
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{Proxy: nil}, CheckRedirect: func(*http.Request, []*http.Request) error { return fmt.Errorf("callback redirect refused") }}
	for i := 0; i < 3; i++ {
		request, e := http.NewRequestWithContext(ctx, "PUT", target, strings.NewReader(string(body)))
		if e != nil {
			return fmt.Errorf("invalid callback request")
		}
		r, e := client.Do(request)
		if e == nil {
			io.Copy(io.Discard, io.LimitReader(r.Body, 4096))
			r.Body.Close()
			if r.StatusCode == 200 {
				return nil
			}
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(250 * time.Millisecond):
		}
	}
	return fmt.Errorf("smoke callback delivery failed")
}
func noPython() error {
	for _, pattern := range []string{"/usr/bin/python*", "/usr/local/bin/python*", "/usr/lib/python*", "/usr/local/lib/python*", "/usr/lib/*/libpython*", "/opt/cloud-glider/venv", "/opt/cloud-glider/cloud_glider"} {
		paths, _ := filepath.Glob(pattern)
		if len(paths) > 0 {
			return fmt.Errorf("Python path remains: %s", paths[0])
		}
	}
	b, e := exec.Command("dpkg-query", "-W", "-f=${binary:Package} ${db:Status-Abbrev}\n").Output()
	if e != nil {
		return e
	}
	for _, line := range strings.Split(string(b), "\n") {
		parts := strings.Fields(line)
		if len(parts) > 1 && strings.HasPrefix(parts[1], "ii") && (strings.HasPrefix(parts[0], "python") || strings.HasPrefix(parts[0], "libpython") || parts[0] == "cloud-init" || parts[0] == "netplan.io") {
			return fmt.Errorf("Python-dependent package installed: %s", parts[0])
		}
	}
	return nil
}
func NativeSmoke(expected, sourceCommit string) (M, error) {
	manifest, e := VerifyImage("/", expected)
	if e != nil {
		return nil, e
	}
	if manifest["source_commit"] != sourceCommit {
		return nil, fmt.Errorf("boot helper source differs")
	}
	if e = ContractSmoke(); e != nil {
		return nil, e
	}
	if e = noPython(); e != nil {
		return nil, e
	}
	if _, e = os.Stat("/etc/cloud-glider/bootstrap.json"); !os.IsNotExist(e) {
		return nil, fmt.Errorf("baked generation configuration")
	}
	entries, e := os.ReadDir("/var/lib/cloud-glider")
	if e != nil || len(entries) > 0 {
		return nil, fmt.Errorf("baked runtime state")
	}
	if exec.Command("systemctl", "is-active", "--quiet", "cloud-glider").Run() == nil || exec.Command("systemctl", "is-enabled", "--quiet", "cloud-glider").Run() == nil {
		return nil, fmt.Errorf("daemon must be inactive and disabled")
	}
	for _, unit := range []string{"systemd-networkd.service", "systemd-resolved.service"} {
		if e := exec.Command("systemctl", "is-active", "--quiet", unit).Run(); e != nil {
			return nil, fmt.Errorf("required networking service inactive: %s", unit)
		}
	}
	b, e := exec.Command("/opt/cloud-glider/bin/cloud-glider-go", "--build-info").Output()
	if e != nil {
		return nil, e
	}
	build, e := decode(b)
	if e != nil {
		return nil, e
	}
	if build["goos"] != "linux" || build["goarch"] != "arm64" || build["go_version"] != "go1.26.0" || build["source_commit"] != manifest["source_commit"] {
		return nil, fmt.Errorf("native daemon build identity differs")
	}
	profile := CollectBootProfile(0)
	counts := M{}
	kernel := map[string]float64{}
	for _, r := range profile {
		if r["outcome"] == "OBSERVED" {
			p := text(r["phase"])
			counts[p] = number(counts[p]) + 1
			if p == "kernel_milestone" {
				kernel[text(r["unit"])] = r["value_seconds"].(float64)
			}
		}
	}
	if len(kernel) != 3 || kernel["kernel_start"] > kernel["init_process_started"] || number(counts["systemd_unit"]) == 0 {
		return nil, fmt.Errorf("native boot profile contract incomplete")
	}
	var disk syscall.Statfs_t
	if e = syscall.Statfs("/", &disk); e != nil {
		return nil, e
	}
	total := uint64(disk.Blocks) * uint64(disk.Bsize)
	free := uint64(disk.Bavail) * uint64(disk.Bsize)
	if total > 2*1024*1024*1024 || free < 384*1024*1024 {
		return nil, fmt.Errorf("root size/headroom contract failed")
	}
	return M{"result": "CLOUD_GLIDER_AMI_SMOKE_PASS", "free_bytes": int64(free), "daemon_sha256": manifest["daemon_sha256"], "ec2_contract": "EC2_BAKED_CONTRACT_PASS", "go_contract": "GO_EC2_FAMILY_CONTRACT_PASS", "runtime_language": "go", "bootstrap_runtime": "go-native-v1", "python_present": false, "cloud_init_present": false, "boot_profile_contract": counts, "go_build": M{"source_commit": build["source_commit"], "go_version": build["go_version"], "goos": build["goos"], "goarch": build["goarch"]}}, nil
}
func FailedBootExport(ctx context.Context, path string, verifierFailed bool) error {
	if !verifierFailed && os.Getenv("SERVICE_RESULT") == "success" {
		return nil
	}
	b, e := os.ReadFile(path)
	if e != nil {
		return e
	}
	c, e := decode(b)
	if e != nil {
		return e
	}
	b, e = os.ReadFile("/proc/sys/kernel/random/boot_id")
	if e != nil {
		return e
	}
	boot := strings.TrimSpace(string(b))
	invocation := os.Getenv("INVOCATION_ID")
	if invocation == "" {
		invocation = "manual"
	}
	if _, e = os.Stat("/var/lib/cloud-glider/timing-started-" + boot + "-" + invocation); e == nil {
		return nil
	}
	metadata := nativeMetadata()
	identity, e := metadata.GetInstanceIdentityDocument(ctx, &imds.GetInstanceIdentityDocumentInput{})
	if e != nil {
		return e
	}
	doc := identity.InstanceIdentityDocument
	cfg := aws.Config{Region: doc.Region, HTTPClient: &http.Client{Timeout: 500 * time.Millisecond}, RetryMaxAttempts: 1, Credentials: aws.NewCredentialsCache(ec2rolecreds.New(func(o *ec2rolecreds.Options) { o.Client = metadata }))}
	sdk := NewSDK(cfg)
	response, e := sdk.Call(ctx, "ec2", "describe_instances", M{"InstanceIds": []string{doc.InstanceID}})
	if e != nil {
		return e
	}
	all := []M{}
	for _, res := range list(response["Reservations"]) {
		for _, i := range list(obj(res)["Instances"]) {
			all = append(all, instance(obj(i)))
		}
	}
	if len(all) != 1 || all[0]["InstanceId"] != doc.InstanceID {
		return fmt.Errorf("failed boot identity incomplete")
	}
	tags := obj(all[0]["Tags"])
	if !matches(text(tags["bootstrap-request-id"]), `^[1-9][0-9]{0,17}$`) || !matches(text(tags["generation"]), `^[0-9]{6}$`) {
		return fmt.Errorf("invalid failed boot correlation")
	}
	b, e = os.ReadFile("/etc/cloud-glider/image.json")
	if e != nil {
		return e
	}
	m, e := decode(b)
	if e != nil {
		return e
	}
	id := M{"environment": c["environment"], "request_id": tags["bootstrap-request-id"], "generation": tags["generation"], "instance_id": doc.InstanceID, "boot_id": boot, "source_commit": m["source_commit"], "daemon_sha256": m["daemon_sha256"], "runtime_language": "go"}
	stream := "timing/" + text(tags["bootstrap-request-id"]) + "/" + text(tags["generation"]) + "/" + doc.InstanceID + "/" + boot
	exporter := NewExporter(sdk, text(c["daemon_operations_log_group"]), stream, id)
	exporter.BootProfile = false
	if f, e := os.Open("/var/lib/cloud-glider/boot-timing/" + boot + ".jsonl"); e == nil {
		b, _ := io.ReadAll(io.LimitReader(f, 65536))
		f.Close()
		for _, line := range strings.Split(strings.TrimSpace(string(b)), "\n") {
			r, e := decode([]byte(line))
			if e == nil && (r["boot_context"] == "user_data" || r["startup_invocation"] == os.Getenv("INVOCATION_ID")) {
				exporter.Enqueue(r, false)
			}
		}
	}
	code := "InterpreterOrStartupFailure"
	if verifierFailed {
		code = "VerifierFailure"
	}
	exporter.Enqueue(M{"event": "boot_timing", "phase": "failed_boot_export", "outcome": "FAILED", "error_code": code}, false)
	exporter.Start()
	exporter.Close(800 * time.Millisecond)
	return nil
}
