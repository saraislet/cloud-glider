package runtime

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"hash"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

func randomID() string {
	b := make([]byte, 16)
	if _, e := rand.Read(b); e != nil {
		panic(e)
	}
	return hex.EncodeToString(b)
}
func uptime() any {
	b, e := os.ReadFile("/proc/uptime")
	if e != nil {
		return nil
	}
	s := strings.Fields(string(b))
	if len(s) == 0 {
		return nil
	}
	n, e := strconv.ParseFloat(s[0], 64)
	if e != nil || math.IsNaN(n) || math.IsInf(n, 0) {
		return nil
	}
	return n
}
func rounded(d time.Duration) float64 { return math.Round(d.Seconds()*1e6) / 1e6 }

type Telemetry struct {
	mu           sync.Mutex
	early        []M
	earlyDropped int
	exporter     *Exporter
	Enabled      bool
}

func NewTelemetry() *Telemetry {
	return &Telemetry{Enabled: os.Getenv("CLOUD_GLIDER_TIMING_EXPORT") == "1"}
}
func (t *Telemetry) Emit(event string, fields M) {
	if event == "family_milestone" {
		if !t.Enabled {
			return
		}
		if v, ok := os.LookupEnv("CLOUD_GLIDER_FAMILY_MILESTONES"); ok && v != "1" {
			return
		}
		t.mu.Lock()
		exporter := t.exporter
		t.mu.Unlock()
		if exporter != nil {
			r := clone(fields)
			r["event"] = event
			exporter.Milestone(r)
		}
		return
	}
	r := clone(fields)
	r["event"] = event
	r["schema_version"] = 1
	if _, ok := r["timestamp"]; !ok {
		r["timestamp"] = time.Now().UTC().Format("2006-01-02T15:04:05.000000+00:00")
	}
	r["boot_elapsed_seconds"] = uptime()
	fmt.Println(string(canonical(r)))
	if !t.Enabled {
		return
	}
	if sanitize(r) == nil {
		return
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.exporter != nil {
		t.exporter.Enqueue(r, false)
	} else if len(t.early) < 128 {
		t.early = append(t.early, r)
	} else {
		t.earlyDropped++
	}
}
func (t *Telemetry) Configure(g *Gateway) error {
	if !t.Enabled {
		return nil
	}
	b, e := os.ReadFile("/etc/cloud-glider/image.json")
	if e != nil {
		return e
	}
	manifest, e := decode(b)
	if e != nil {
		return e
	}
	b, e = os.ReadFile("/proc/sys/kernel/random/boot_id")
	if e != nil {
		return e
	}
	boot := strings.TrimSpace(string(b))
	if !matches(boot, `^[A-Za-z0-9-]+$`) {
		return fmt.Errorf("invalid boot ID")
	}
	identity := M{"environment": g.C.S("environment"), "request_id": g.id(), "generation": g.C.S("generation"), "instance_id": g.InstanceID, "boot_id": boot, "source_commit": manifest["source_commit"], "daemon_sha256": manifest["daemon_sha256"], "runtime_language": "go"}
	stream := "timing/" + g.id() + "/" + g.C.S("generation") + "/" + g.InstanceID + "/" + boot
	exporter := NewExporter(g.AWS, g.C.S("daemon_operations_log_group"), stream, identity)
	t.mu.Lock()
	defer t.mu.Unlock()
	t.exporter = exporter
	exporter.mu.Lock()
	exporter.dropped += t.earlyDropped
	exporter.mu.Unlock()
	spool := filepath.Join("/var/lib/cloud-glider/boot-timing", boot+".jsonl")
	if f, e := os.Open(spool); e == nil {
		data, e := io.ReadAll(io.LimitReader(f, 65536))
		f.Close()
		if e == nil {
			for _, line := range strings.Split(strings.TrimSpace(string(data)), "\n") {
				r, e := decode([]byte(line))
				if e != nil {
					exporter.Drop()
					break
				}
				var invocation any
				if v, ok := os.LookupEnv("INVOCATION_ID"); ok {
					invocation = v
				}
				if r["boot_context"] == "user_data" || r["startup_invocation"] == invocation {
					exporter.Enqueue(r, false)
				}
			}
		} else {
			exporter.Drop()
		}
	} else if !os.IsNotExist(e) {
		exporter.Drop()
	}
	marker := "/var/lib/cloud-glider/timing-started-" + boot + "-" + os.Getenv("INVOCATION_ID")
	if os.Getenv("INVOCATION_ID") == "" {
		marker += "manual"
	}
	if e = os.WriteFile(marker, []byte{}, 0600); e != nil {
		exporter.Drop()
	}
	for _, r := range t.early {
		exporter.Enqueue(r, false)
	}
	t.early = nil
	exporter.Start()
	return nil
}
func (t *Telemetry) Close(timeout time.Duration) bool {
	t.mu.Lock()
	e := t.exporter
	t.mu.Unlock()
	if e == nil {
		return false
	}
	return e.Close(timeout)
}

type queued struct {
	message string
	size    int
}
type Exporter struct {
	caller                                              Caller
	group, stream, producer                             string
	identity                                            M
	mu                                                  sync.Mutex
	queue                                               chan queued
	milestones                                          chan M
	bytes, accepted, dropped, uploaded, errors, retries int
	digest                                              hash.Hash
	sealed                                              bool
	seal                                                chan struct{}
	done                                                chan struct{}
}

func NewExporter(c Caller, group, stream string, identity M) *Exporter {
	return &Exporter{caller: c, group: group, stream: stream, producer: randomID(), identity: clone(identity), queue: make(chan queued, 2048), milestones: make(chan M, 16), digest: sha256.New(), seal: make(chan struct{}), done: make(chan struct{})}
}
func (e *Exporter) Milestone(r M) {
	select {
	case e.milestones <- clone(r):
	default:
		e.Drop()
	}
}

var timingEvents = map[string]bool{"boot_timing": true, "api_timing": true, "phase_timing": true, "family_milestone": true, "boot_profile": true}
var safeText = regexp.MustCompile(`^[A-Za-z0-9_:.+ /-]*$`)
var safeFields = strings.Fields("snapshot unit property value_seconds clock active_state sub_state start_seconds finish_seconds start_epoch_seconds finish_epoch_seconds error_count node_path subject_instance_id event phase service operation duration_seconds outcome boot_context startup_invocation error_code dry_run timestamp started_at boot_elapsed_seconds ec2_state retiring inspected_instance_id mismatch_fields")

func sanitize(raw M) M {
	if !timingEvents[text(raw["event"])] {
		return nil
	}
	r := M{}
	for _, k := range safeFields {
		v, ok := raw[k]
		if !ok {
			continue
		}
		switch x := v.(type) {
		case nil:
			r[k] = nil
		case bool:
			r[k] = x
		case string:
			if len(x) <= 128 && safeText.MatchString(x) {
				r[k] = x
			}
		default:
			n, valid := integer(v)
			if valid && n > -1e12 && n < 1e12 {
				r[k] = v
				continue
			}
			var f float64
			switch y := v.(type) {
			case float64:
				f = y
			case interface{ Float64() (float64, error) }:
				var err error
				f, err = y.Float64()
				if err != nil {
					continue
				}
			default:
				continue
			}
			if !math.IsNaN(f) && !math.IsInf(f, 0) && math.Abs(f) < 1e12 {
				r[k] = v
			}
		}
	}
	return r
}
func (e *Exporter) Drop() { e.mu.Lock(); e.dropped++; e.mu.Unlock() }
func (e *Exporter) Enqueue(raw M, internal bool) bool {
	r := sanitize(raw)
	if r == nil {
		return false
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.sealed && !internal {
		e.dropped++
		return false
	}
	for k, v := range e.identity {
		r[k] = v
	}
	r["schema_version"] = 2
	r["producer_id"] = e.producer
	r["sequence"] = e.accepted + 1
	r["record_id"] = e.producer + ":" + strconv.Itoa(e.accepted+1)
	message := string(canonical(r))
	size := len(message) + 26
	if size > 16384 || e.bytes+size > 2*1024*1024 {
		e.dropped++
		return false
	}
	select {
	case e.queue <- queued{message, size}:
		e.bytes += size
		e.accepted++
		e.digest.Write([]byte(message + "\n"))
		return true
	default:
		e.dropped++
		return false
	}
}
func (e *Exporter) upload(messages []string) error {
	events := []any{}
	for _, m := range messages {
		events = append(events, M{"Timestamp": time.Now().UnixMilli(), "Message": m})
	}
	for attempt := 0; attempt < 3; attempt++ {
		ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
		r, err := e.caller.Call(ctx, "logs", "put_log_events", M{"LogGroupName": e.group, "LogStreamName": e.stream, "LogEvents": events})
		cancel()
		if err == nil && len(obj(r["RejectedLogEventsInfo"])) == 0 {
			return nil
		}
		if err == nil {
			return fmt.Errorf("RejectedTimingBatch")
		}
		if attempt == 2 {
			return err
		}
		e.retries++
		time.Sleep(time.Duration(50*(1<<attempt)) * time.Millisecond)
	}
	return nil
}
func (e *Exporter) Start() { go e.run() }
func (e *Exporter) Close(timeout time.Duration) bool {
	e.mu.Lock()
	if !e.sealed {
		e.sealed = true
		close(e.seal)
	}
	e.mu.Unlock()
	select {
	case <-e.done:
		return true
	case <-time.After(timeout):
		return false
	}
}
func (e *Exporter) profile(snapshot int) {
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	script := "import sys,json;sys.path.insert(0,'/opt/cloud-glider');from cloud_glider.boot_profile import collect;print(json.dumps(collect(int(sys.argv[1]))))"
	cmd := exec.CommandContext(ctx, "/usr/bin/python3", "-c", script, strconv.Itoa(snapshot))
	b, err := cmd.Output()
	if err != nil || len(b) > 131072 {
		e.Enqueue(M{"event": "boot_profile", "phase": "boot_profile_collection", "snapshot": snapshot, "outcome": "UNAVAILABLE"}, true)
		return
	}
	// Decode through an object to retain number kinds used by Python's canonical JSON.
	m, err := decode(append(append([]byte(`{"records":`), b...), '}'))
	if err != nil {
		e.Drop()
		return
	}
	for _, r := range list(m["records"]) {
		e.Enqueue(obj(r), true)
	}
}
func (e *Exporter) run() {
	defer close(e.done)
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	_, err := e.caller.Call(ctx, "logs", "create_log_stream", M{"LogGroupName": e.group, "LogStreamName": e.stream})
	cancel()
	if err != nil && errorCode(err) != "ResourceAlreadyExistsException" {
		e.errors++
		return
	}
	snapshot := 0
	due := time.Now()
	for {
		e.mu.Lock()
		sealed := e.sealed
		e.mu.Unlock()
		if !sealed && snapshot < 2 && !time.Now().Before(due) {
			e.profile(snapshot)
			snapshot++
			due = time.Now().Add(5 * time.Second)
		}
	drain:
		for {
			select {
			case r := <-e.milestones:
				e.Enqueue(r, true)
			default:
				break drain
			}
		}
		batch := []string{}
		deadline := time.NewTimer(200 * time.Millisecond)
	collect:
		for len(batch) < 32 {
			select {
			case q := <-e.queue:
				e.mu.Lock()
				e.bytes -= q.size
				e.mu.Unlock()
				batch = append(batch, q.message)
			case <-deadline.C:
				break collect
			case <-e.seal:
				if len(e.queue) == 0 {
					break collect
				}
				q := <-e.queue
				e.mu.Lock()
				e.bytes -= q.size
				e.mu.Unlock()
				batch = append(batch, q.message)
			}
		}
		if !deadline.Stop() {
			select {
			case <-deadline.C:
			default:
			}
		}
		if len(batch) > 0 {
			if err := e.upload(batch); err != nil {
				e.errors++
			} else {
				e.uploaded += len(batch)
			}
		}
		e.mu.Lock()
		finished := e.sealed && len(e.queue) == 0 && len(e.milestones) == 0
		if finished {
			marker := clone(e.identity)
			for k, v := range (M{"schema_version": 2, "event": "timing_collection_complete", "producer_id": e.producer, "accepted": e.accepted, "uploaded": e.uploaded, "dropped": e.dropped, "upload_errors": e.errors, "upload_retries": e.retries, "sha256": hex.EncodeToString(e.digest.Sum(nil)), "complete": e.dropped == 0 && e.errors == 0 && e.uploaded == e.accepted}) {
				marker[k] = v
			}
			e.mu.Unlock()
			if err := e.upload([]string{string(canonical(marker))}); err != nil {
				e.errors++
			}
			return
		}
		e.mu.Unlock()
	}
}
