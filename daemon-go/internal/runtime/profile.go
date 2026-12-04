package runtime

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var profileUnits = []string{"cloud-glider-bootstrap.service", "cloud-glider.service", "systemd-networkd.service", "systemd-networkd-wait-online.service", "systemd-resolved.service", "systemd-udev-trigger.service", "systemd-udevd.service", "systemd-journald.service", "systemd-remount-fs.service", "sysinit.target", "basic.target", "network.target", "network-online.target", "multi-user.target"}
var managerProperties = []string{"FirmwareTimestampMonotonic", "LoaderTimestampMonotonic", "KernelTimestampMonotonic", "InitRDTimestampMonotonic", "UserspaceTimestampMonotonic", "FinishTimestampMonotonic"}
var unitProperties = []string{"Id", "LoadState", "ActiveState", "SubState", "InactiveExitTimestampMonotonic", "ExecMainStartTimestampMonotonic", "ExecMainExitTimestampMonotonic", "ActiveEnterTimestampMonotonic"}

func diagnosticRun(args []string, limit int) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 700*time.Millisecond)
	defer cancel()
	cmd := exec.CommandContext(ctx, args[0], args[1:]...)
	cmd.Env = append(os.Environ(), "LC_ALL=C")
	b, e := cmd.Output()
	if e != nil {
		return "", e
	}
	if len(b) > limit {
		return "", fmt.Errorf("oversized boot diagnostic")
	}
	return string(b), nil
}
func properties(s string) M {
	r := M{}
	for _, line := range strings.Split(s, "\n") {
		p := strings.SplitN(line, "=", 2)
		if len(p) == 2 {
			r[p[0]] = p[1]
		}
	}
	return r
}
func microseconds(v any) (float64, bool) {
	n, e := strconv.ParseFloat(text(v), 64)
	return n / 1e6, e == nil && n >= 0 && n < 1e12
}
func CollectBootProfile(snapshot int) []M {
	started := time.Now()
	rows := []M{}
	record := func(phase string, fields M) {
		r := clone(fields)
		r["event"] = "boot_profile"
		r["phase"] = phase
		r["snapshot"] = snapshot
		rows = append(rows, r)
	}
	unavailable := func(phase string) { record(phase, M{"outcome": "UNAVAILABLE"}) }
	s, e := diagnosticRun([]string{"systemctl", "show", "--no-pager", "--property=" + strings.Join(managerProperties, ",")}, 8192)
	if e != nil {
		unavailable("systemd_manager")
	} else {
		m := properties(s)
		for _, p := range managerProperties {
			n, ok := microseconds(m[p])
			u, _ := uptime().(float64)
			if ok && n <= u+1 {
				outcome := "OBSERVED"
				if n == 0 && p != "KernelTimestampMonotonic" {
					outcome = "IN_PROGRESS"
				}
				record("systemd_manager", M{"unit": "manager", "property": p, "value_seconds": n, "clock": "boot_monotonic", "outcome": outcome})
			}
		}
	}
	args := append([]string{"systemctl", "show"}, profileUnits...)
	args = append(args, "--no-pager", "--property="+strings.Join(unitProperties, ","))
	s, e = diagnosticRun(args, 131072)
	if e != nil {
		unavailable("systemd_units")
	} else {
		seen := map[string]bool{}
		for _, block := range strings.Split(strings.TrimSpace(s), "\n\n") {
			m := properties(block)
			unit := text(m["Id"])
			allowed := false
			for _, u := range profileUnits {
				if u == unit {
					allowed = true
				}
			}
			if !allowed {
				continue
			}
			seen[unit] = true
			for _, p := range unitProperties[4:] {
				if n, ok := microseconds(m[p]); ok && n > 0 {
					record("systemd_unit", M{"unit": unit, "property": p, "value_seconds": n, "clock": "boot_monotonic", "outcome": "OBSERVED"})
				}
			}
			outcome := "OBSERVED"
			if m["LoadState"] != "loaded" {
				outcome = "UNAVAILABLE"
			}
			record("systemd_unit_state", M{"unit": unit, "outcome": outcome, "active_state": m["ActiveState"], "sub_state": m["SubState"]})
		}
		for _, u := range profileUnits {
			if !seen[u] {
				record("systemd_unit_state", M{"unit": u, "outcome": "UNAVAILABLE"})
			}
		}
	}
	markers := map[string]*regexp.Regexp{"kernel_start": regexp.MustCompile(`^Linux version `), "root_filesystem_mounted": regexp.MustCompile(`^(VFS: Mounted root|EXT4-fs .*mounted filesystem)`), "init_process_started": regexp.MustCompile(`^Run /(sbin/init|init) as init process`)}
	s, e = diagnosticRun([]string{"journalctl", "-b", "-k", "--no-pager", "-o", "json", "--output-fields=_SOURCE_MONOTONIC_TIMESTAMP,MESSAGE", "-n", "32", "--grep=^(Linux version |VFS: Mounted root|EXT4-fs .*mounted filesystem|Run /(sbin/init|init) as init process)"}, 131072)
	if e != nil {
		unavailable("kernel_milestones")
	} else {
		seen := map[string]bool{}
		for _, line := range strings.Split(strings.TrimSpace(s), "\n") {
			m, e := decode([]byte(line))
			if e != nil {
				continue
			}
			for name, pattern := range markers {
				if !seen[name] && pattern.MatchString(text(m["MESSAGE"])) {
					if n, ok := microseconds(m["_SOURCE_MONOTONIC_TIMESTAMP"]); ok {
						seen[name] = true
						record("kernel_milestone", M{"unit": name, "value_seconds": n, "clock": "boot_monotonic", "outcome": "OBSERVED"})
					}
				}
			}
		}
		for name := range markers {
			if !seen[name] {
				record("kernel_milestone", M{"unit": name, "outcome": "UNAVAILABLE"})
			}
		}
	}
	record("cloud_init_stages", M{"outcome": "NOT_APPLICABLE"})
	s, e = diagnosticRun([]string{"systemd-analyze", "time", "--no-pager"}, 8192)
	if e != nil {
		unavailable("systemd_boot_duration")
	} else {
		components := regexp.MustCompile(`((?:[0-9]+(?:\.[0-9]+)?(?:h|min|ms|us|s)\s*)+)\((firmware|loader|kernel|initrd|userspace)\)`).FindAllStringSubmatch(s, -1)
		for _, match := range components {
			sum := 0.0
			for _, v := range regexp.MustCompile(`([0-9]+(?:\.[0-9]+)?)(min|ms|us|h|s)`).FindAllStringSubmatch(match[1], -1) {
				n, _ := strconv.ParseFloat(v[1], 64)
				sum += n * map[string]float64{"h": 3600, "min": 60, "s": 1, "ms": .001, "us": .000001}[v[2]]
			}
			record("systemd_boot_duration", M{"unit": match[2], "duration_seconds": sum, "outcome": "OBSERVED"})
		}
		if len(components) == 0 {
			unavailable("systemd_boot_duration")
		}
	}
	record("boot_profile_collection", M{"duration_seconds": time.Since(started).Seconds(), "outcome": "OBSERVED"})
	for _, r := range rows {
		r["timestamp"] = time.Now().UTC().Format("2006-01-02T15:04:05.000000+00:00")
		r["boot_elapsed_seconds"] = uptime()
	}
	return rows
}
