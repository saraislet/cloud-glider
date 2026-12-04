package runtime

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func imageFiles() []string {
	return []string{"opt/cloud-glider/daemon.tar.gz", "opt/cloud-glider/bin/cloud-glider-go", "opt/cloud-glider/bin/cloud-glider-boot", "etc/systemd/system/cloud-glider.service", "etc/systemd/system/cloud-glider-bootstrap.service", "etc/systemd/network/90-cloud-glider.network"}
}
func fileDigest(path string) (string, error) {
	b, e := os.ReadFile(path)
	if e != nil {
		return "", e
	}
	h := sha256.Sum256(b)
	return hex.EncodeToString(h[:]), nil
}
func VerifyImage(root, expected string) (M, error) {
	b, e := os.ReadFile(filepath.Join(root, "etc/cloud-glider/image.json"))
	if e != nil {
		return nil, e
	}
	m, e := decode(b)
	if e != nil {
		return nil, e
	}
	if m["daemon_sha256"] != strings.ToLower(expected) {
		return nil, fmt.Errorf("baked daemon differs from approved artifact")
	}
	files := obj(m["files"])
	if len(files) == 0 {
		return nil, fmt.Errorf("empty image manifest")
	}
	for path, want := range files {
		if filepath.IsAbs(path) {
			return nil, fmt.Errorf("invalid manifest path")
		}
		for _, part := range strings.Split(path, "/") {
			if part == ".." {
				return nil, fmt.Errorf("invalid manifest path")
			}
		}
		actual, e := fileDigest(filepath.Join(root, path))
		if e != nil {
			return nil, e
		}
		if actual != want {
			return nil, fmt.Errorf("baked file differs: %s", path)
		}
	}
	return m, nil
}
func WriteImageManifest(root, expected, source string) error {
	if !matches(expected, `^[0-9a-f]{64}$`) || !matches(source, `^[0-9a-f]{40}$`) {
		return fmt.Errorf("invalid build identity")
	}
	actual, e := fileDigest(filepath.Join(root, "opt/cloud-glider/daemon.tar.gz"))
	if e != nil {
		return e
	}
	if actual != expected {
		return fmt.Errorf("archive differs from build approval")
	}
	files := M{}
	for _, p := range imageFiles() {
		h, e := fileDigest(filepath.Join(root, p))
		if e != nil {
			return e
		}
		files[p] = h
	}
	m := M{"schema_version": 1, "source_commit": source, "daemon_sha256": expected, "runtime_language": "go", "bootstrap_runtime": "go-native-v1", "files": files}
	return os.WriteFile(filepath.Join(root, "etc/cloud-glider/image.json"), append(canonical(m), '\n'), 0644)
}
func spoolRecords(root string, records []M, invocation any) {
	payload := []byte{}
	for _, r := range records {
		line := append(canonical(r), '\n')
		fmt.Print(string(line))
		payload = append(payload, line...)
	}
	b, e := os.ReadFile(filepath.Join(root, "proc/sys/kernel/random/boot_id"))
	if e != nil {
		return
	}
	id := strings.TrimSpace(string(b))
	if !matches(id, `^[A-Za-z0-9-]+$`) {
		return
	}
	path := filepath.Join(root, "var/lib/cloud-glider/boot-timing", id+".jsonl")
	if e = os.MkdirAll(filepath.Dir(path), 0750); e != nil {
		return
	}
	size := int64(0)
	if st, e := os.Stat(path); e == nil {
		size = st.Size()
	}
	if size+int64(len(payload)) > 65536 {
		return
	}
	f, e := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0640)
	if e == nil {
		defer f.Close()
		_, _ = f.Write(payload)
	}
}
func VerifyAndRecord(root, config, expected, context string, entry M) error {
	if config != "" {
		b, e := os.ReadFile(filepath.Join(root, strings.TrimPrefix(config, "/")))
		if e != nil {
			return e
		}
		c, e := decode(b)
		if e != nil {
			return e
		}
		expected = text(c["daemon_artifact_sha256"])
	}
	if expected == "" {
		return fmt.Errorf("approved digest required")
	}
	started := time.Now()
	m, e := VerifyImage(root, expected)
	outcome := "FAILED"
	if e == nil {
		outcome = "PASSED"
		fmt.Println(string(canonical(m)))
	}
	var invocation any
	if v, ok := os.LookupEnv("INVOCATION_ID"); ok {
		invocation = v
	}
	r := M{"schema_version": 1, "event": "boot_timing", "phase": "baked_image_verification", "boot_context": context, "startup_invocation": invocation, "timestamp": time.Now().UTC().Format("2006-01-02T15:04:05.000000+00:00"), "boot_elapsed_seconds": uptime(), "duration_seconds": rounded(time.Since(started)), "outcome": outcome}
	rows := []M{}
	if context == "user_data" && entry != nil {
		rows = append(rows, entry)
	}
	rows = append(rows, r)
	if config != "" {
		spoolRecords(root, rows, invocation)
	} else {
		for _, r := range rows {
			fmt.Println(string(canonical(r)))
		}
	}
	return e
}
