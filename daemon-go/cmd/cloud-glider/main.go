package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	glider "github.com/saraislet/cloud-glider/daemon-go/internal/runtime"
	"os"
	"os/signal"
	"runtime"
	"runtime/debug"
	"syscall"
)

var sourceCommit = "development"

func main() {
	config := flag.String("config", "", "required bootstrap configuration")
	smoke := flag.Bool("timing-smoke", false, "read-only isolated guest timing smoke")
	contract := flag.Bool("contract-smoke", false, "local contract smoke; no credentials or metadata")
	buildInfo := flag.Bool("build-info", false, "print immutable build identity without AWS or metadata access")
	flag.Parse()
	if *buildInfo {
		info, _ := debug.ReadBuildInfo()
		json.NewEncoder(os.Stdout).Encode(map[string]any{"source_commit": sourceCommit, "go_version": runtime.Version(), "goos": runtime.GOOS, "goarch": runtime.GOARCH, "modules": info.Deps, "settings": info.Settings})
		return
	}
	if *contract {
		if e := glider.ContractSmoke(); e != nil {
			fmt.Fprintln(os.Stderr, e)
			os.Exit(1)
		}
		fmt.Println("GO_EC2_FAMILY_CONTRACT_PASS")
		return
	}
	if *config == "" {
		flag.Usage()
		os.Exit(2)
	}
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer cancel()
	os.Exit(glider.Start(ctx, *config, *smoke))
}
