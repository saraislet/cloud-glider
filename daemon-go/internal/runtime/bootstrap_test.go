package runtime

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func imageFixture(t *testing.T) (string, string) {
	root := t.TempDir()
	expected := strings.Repeat("a", 64)
	for _, p := range []string{"etc/cloud-glider", "var/lib/cloud-glider", "proc/sys/kernel/random"} {
		if e := os.MkdirAll(filepath.Join(root, p), 0750); e != nil {
			t.Fatal(e)
		}
	}
	os.WriteFile(filepath.Join(root, "proc/sys/kernel/random/boot_id"), []byte("fixture-boot"), 0644)
	os.WriteFile(filepath.Join(root, "payload"), []byte("approved"), 0644)
	h, _ := fileDigest(filepath.Join(root, "payload"))
	m := M{"daemon_sha256": expected, "files": M{"payload": h}}
	os.WriteFile(filepath.Join(root, "etc/cloud-glider/image.json"), canonical(m), 0644)
	return root, expected
}
func TestNativeConfigurationRoundTripHasNoExecutableStartup(t *testing.T) {
	c := NewConfig(fixture(t))
	data := c.UserData()
	config, e := NativeUserData([]byte(data))
	if e != nil {
		t.Fatal(e)
	}
	if config["propagation_backend"] != "ec2" || config["inherited_configuration"] == nil {
		t.Fatal("configuration lost")
	}
	if strings.Contains(data, "python") || strings.Contains(data, "#!/") || strings.Contains(data, "systemctl") {
		t.Fatal("executable startup data present")
	}
}
func TestNativeStartupRejectsUnknownAndMalformedSchemas(t *testing.T) {
	for _, data := range []string{`{`, `null`, `{"schema_version":"unknown","config":{}}`, `{"schema_version":"go-bootstrap-v1","config":{"propagation_backend":"ec2","daemon_delivery_mode":"baked"},"extra":true}`, "#!/bin/bash\necho unsafe"} {
		if _, e := NativeUserData([]byte(data)); e == nil {
			t.Fatal("accepted malformed startup", data)
		}
	}
}
func TestNativeBootstrapNeverStartsBeforeSuccessfulVerification(t *testing.T) {
	for _, mode := range []string{"success", "wrong_digest", "missing_manifest", "changed_file", "missing_file"} {
		t.Run(mode, func(t *testing.T) {
			root, expected := imageFixture(t)
			config := M{"daemon_artifact_sha256": expected}
			switch mode {
			case "wrong_digest":
				config["daemon_artifact_sha256"] = strings.Repeat("b", 64)
			case "missing_manifest":
				os.Remove(filepath.Join(root, "etc/cloud-glider/image.json"))
			case "changed_file":
				os.WriteFile(filepath.Join(root, "payload"), []byte("changed"), 0644)
			case "missing_file":
				os.Remove(filepath.Join(root, "payload"))
			}
			started := false
			e := ApplyNativeConfig(root, config, nil, func() error { started = true; return nil })
			if (e == nil) != (mode == "success") || started != (mode == "success") {
				t.Fatal("verification/start ordering failed", e, started)
			}
			spool, e := os.ReadFile(filepath.Join(root, "var/lib/cloud-glider/boot-timing/fixture-boot.jsonl"))
			if e != nil {
				t.Fatal(e)
			}
			if mode != "success" && !strings.Contains(string(spool), `"outcome":"FAILED"`) {
				t.Fatal("failed verification timing missing")
			}
		})
	}
}
func TestNativeVerifierRejectsUnsafePathsAndEmptyManifests(t *testing.T) {
	for _, files := range []M{{}, {"../outside": "x"}, {"/etc/passwd": "x"}} {
		root, expected := imageFixture(t)
		os.WriteFile(filepath.Join(root, "etc/cloud-glider/image.json"), canonical(M{"daemon_sha256": expected, "files": files}), 0644)
		if _, e := VerifyImage(root, expected); e == nil {
			t.Fatal("unsafe manifest accepted", files)
		}
	}
}
func TestSmokeCallbackCannotRedirectToOtherDestinations(t *testing.T) {
	for _, value := range []string{"http://cloudformation-waitcondition-us-west-2.s3.amazonaws.com/", "https://evil.example/", "https://cloudformation-waitcondition-us-west-2.s3evil.amazonaws.com/", "https://cloudformation-waitcondition-us-west-2.s3.amazonaws.com.evil.example/", "https://user:password@cloudformation-waitcondition-us-west-2.s3.amazonaws.com/"} {
		if validSmokeCallback(value) {
			t.Fatal("invalid callback accepted", value)
		}
	}
	if !validSmokeCallback("https://cloudformation-waitcondition-us-west-2.s3.amazonaws.com/fixture") {
		t.Fatal("AWS callback rejected")
	}
}
