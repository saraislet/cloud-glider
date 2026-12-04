package runtime

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"sync"
	"testing"
	"time"
)

type capturedLogs struct {
	mu      sync.Mutex
	records []M
}

func (c *capturedLogs) Call(_ context.Context, service, operation string, p M) (M, error) {
	if service != "logs" {
		panic("non-diagnostic call")
	}
	if operation == "put_log_events" {
		c.mu.Lock()
		defer c.mu.Unlock()
		for _, v := range list(p["LogEvents"]) {
			r, e := decode([]byte(text(obj(v)["Message"])))
			if e != nil {
				panic(e)
			}
			c.records = append(c.records, r)
		}
	}
	return M{}, nil
}
func TestTimingReceiptsValidateWithPython(t *testing.T) {
	logger := &capturedLogs{}
	identity := M{"environment": "sandbox", "request_id": "1", "generation": "000000", "instance_id": "i-11111111111111111", "boot_id": "fixture-boot", "source_commit": "fixture-source", "daemon_sha256": "fixture-digest", "runtime_language": "go"}
	exporter := NewExporter(logger, "fixture", "fixture", identity)
	for _, phase := range []string{"entrypoint_started", "configuration_load", "sdk_initialization"} {
		exporter.Enqueue(M{"event": "boot_timing", "phase": phase, "outcome": "PASSED", "duration_seconds": 0.000001, "boot_elapsed_seconds": 1.0}, false)
	}
	for _, context := range []string{"user_data", "service_pre"} {
		exporter.Enqueue(M{"event": "boot_timing", "phase": "baked_image_verification", "boot_context": context, "outcome": "PASSED", "duration_seconds": 0.000003, "boot_elapsed_seconds": 1.0}, false)
	}
	exporter.Milestone(M{"event": "family_milestone", "phase": "ready", "node_path": "r", "timestamp": 100.0, "subject_instance_id": "i-11111111111111111"})
	exporter.mu.Lock()
	exporter.sealed = true
	close(exporter.seal)
	exporter.mu.Unlock()
	exporter.Start()
	if !exporter.Close(3 * time.Second) {
		t.Fatal("exporter did not drain")
	}
	path := filepath.Join(t.TempDir(), "records.json")
	if e := os.WriteFile(path, canonicalSlice(logger.records), 0600); e != nil {
		t.Fatal(e)
	}
	wd, _ := os.Getwd()
	validator := filepath.Join(wd, "../../../scripts/verify_timing_collection.py")
	script := "import importlib.util,json,sys;s=importlib.util.spec_from_file_location('verify',sys.argv[1]);m=importlib.util.module_from_spec(s);s.loader.exec_module(m);print(m.validate(json.load(open(sys.argv[2]))))"
	out, e := exec.Command("python3", "-c", script, validator, path).CombinedOutput()
	if e != nil {
		t.Fatalf("Python timing validator rejected Go receipt: %s %v", out, e)
	}
}
func canonicalSlice(rows []M) []byte {
	v := make([]any, len(rows))
	for i, r := range rows {
		v[i] = r
	}
	return canonical(v)
}
func TestTelemetryQueueIsBoundedAndReportsDrops(t *testing.T) {
	e := NewExporter(&capturedLogs{}, "fixture", "fixture", M{})
	for i := 0; i < 3000; i++ {
		e.Enqueue(M{"event": "boot_timing", "phase": "fixture", "duration_seconds": 1.0}, false)
	}
	if e.accepted > 2048 || e.dropped == 0 || e.bytes > 2*1024*1024 {
		t.Fatal("unbounded diagnostics", e.accepted, e.dropped, e.bytes)
	}
}
